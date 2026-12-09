"""
Quality control for a LandXML TIN surface.

Validates the file structure and declared units, and optionally compares the
surface back against the raster it was generated from, reporting bias, RMS,
unit mix-ups and the worst residuals as a point layer.

Parsing uses QXmlStreamReader from Qt rather than xml.etree: it ships with
QGIS, streams the file instead of loading it whole, and does not resolve
external entities.
"""

import html
import math
import os

import numpy as np

from qgis.PyQt.QtCore import (
    QCoreApplication,
    QFile,
    QIODevice,
    QVariant,
    QXmlStreamReader,
)
from qgis.core import (
    QgsCoordinateTransform,
    QgsFeature,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsPointXY,
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterBand,
    QgsProcessingParameterCrs,
    QgsProcessingParameterEnum,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterFile,
    QgsProcessingParameterFileDestination,
    QgsProcessingParameterNumber,
    QgsProcessingParameterRasterLayer,
    QgsProject,
    QgsWkbTypes,
)

from ._compat import qt_enum

# Expected-unit parameter options and the LandXML linearUnit values they map to.
UNIT_OPTIONS = ["Any (report only)", "Metre", "US survey foot", "International foot"]
UNIT_EXPECTED = {1: "meter", 2: "ussurveyfoot", 3: "foot"}

M_TO_FTUS = 3937.0 / 1200.0  # 3.28083333...
RATIO_TOL = 0.02             # how close a ratio must be to flag a unit mismatch

TOKEN_START = qt_enum(QXmlStreamReader, "TokenType", "StartElement")
TOKEN_END = qt_enum(QXmlStreamReader, "TokenType", "EndElement")
MODE_READONLY = qt_enum(QIODevice, "OpenModeFlag", "ReadOnly")
NUMBER_INTEGER = qt_enum(QgsProcessingParameterNumber, "Type", "Integer")
NUMBER_DOUBLE = qt_enum(QgsProcessingParameterNumber, "Type", "Double")
WKB_POINT = qt_enum(QgsWkbTypes, "Type", "Point")
SOURCE_VECTOR_POINT = qt_enum(QgsProcessing, "SourceType", "TypeVectorPoint")

# QgsField takes QMetaType on Qt6 builds, where QVariant.Type no longer exists.
try:
    FIELD_DOUBLE = QVariant.Double
except AttributeError:  # pragma: no cover - Qt6 only
    from qgis.PyQt.QtCore import QMetaType

    FIELD_DOUBLE = QMetaType.Type.Double


class LandXmlQcAlgorithm(QgsProcessingAlgorithm):

    INPUT = "INPUT"
    SURFACE_CRS = "SURFACE_CRS"
    UNITS = "UNITS"
    RASTER = "RASTER"
    BAND = "BAND"
    SAMPLE = "SAMPLE"
    BIAS_TOL = "BIAS_TOL"
    KEEP = "KEEP"
    OUTPUT = "OUTPUT"
    REPORT = "REPORT"

    def tr(self, string):
        return QCoreApplication.translate("LandXmlQc", string)

    def createInstance(self):
        return LandXmlQcAlgorithm()

    def name(self):
        return "landxmlqc"

    def displayName(self):
        return self.tr("Check LandXML surface (QC)")

    def group(self):
        return self.tr("Survey tools")

    def groupId(self):
        return "surveytools"

    def shortHelpString(self):
        return self.tr(
            "Checks a LandXML TIN surface before it goes to the field.\n\n"
            "Structure: surface count, TIN type, declared units, point and "
            "triangle counts, broken face references, degenerate and sliver "
            "triangles, orphan points, nodata leaking in as -9999.\n\n"
            "Against the source raster (optional): samples the raster at the "
            "surface nodes and reports bias, RMS and the worst residuals. A "
            "constant bias points at a vertical datum or Z-offset problem. A "
            "median ratio near 3.281 or 0.3048 means metres and feet have been "
            "mixed. A non-zero RMS with no bias is simply the cost of resampling "
            "to a coarser grid.\n\n"
            "Symbolise the residual layer on dz: a spatial pattern means a shift "
            "or CRS mismatch, scattered spikes mean resampling across sharp "
            "features."
        )

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterFile(
                self.INPUT, self.tr("LandXML file"), extension="xml"
            )
        )
        self.addParameter(
            QgsProcessingParameterCrs(
                self.SURFACE_CRS,
                self.tr("CRS of the surface (LandXML stores none)"),
                defaultValue="ProjectCrs",
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                self.UNITS,
                self.tr("Expected linear units"),
                options=UNIT_OPTIONS,
                defaultValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterRasterLayer(
                self.RASTER,
                self.tr("Source raster to compare against (optional)"),
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterBand(
                self.BAND,
                self.tr("Elevation band of the source raster"),
                defaultValue=1,
                parentLayerParameterName=self.RASTER,
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.SAMPLE,
                self.tr("Maximum nodes to sample against the raster"),
                type=NUMBER_INTEGER,
                defaultValue=200000,
                minValue=1000,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.BIAS_TOL,
                self.tr("Bias tolerance in surface units (0 = skip the check)"),
                type=NUMBER_DOUBLE,
                defaultValue=0.02,
                minValue=0.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.KEEP,
                self.tr("Worst residuals to keep in the output layer"),
                type=NUMBER_INTEGER,
                defaultValue=5000,
                minValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUTPUT,
                self.tr("Residual points"),
                type=SOURCE_VECTOR_POINT,
                optional=True,
                createByDefault=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterFileDestination(
                self.REPORT,
                self.tr("QC report"),
                fileFilter="HTML (*.html)",
                optional=True,
                createByDefault=True,
            )
        )

    # ---------------------------------------------------------------- helpers

    def _log(self, level, text):
        self._messages.append((level, text))
        if level == "FAIL":
            self._feedback.reportError("FAIL  " + text, fatalError=False)
            self._failed = True
        elif level == "WARN":
            self._feedback.pushWarning("WARN  " + text)
        else:
            self._feedback.pushInfo(text)

    def _parse(self, path):
        """Stream the file with Qt's XML reader.

        QXmlStreamReader is used rather than xml.etree: it is part of Qt and
        therefore always present in QGIS, it streams like iterparse, and it
        does not resolve external entities, so hostile input cannot pull in
        remote or local resources.
        """
        points = {}
        faces = []
        surfaces = []
        surf_type = None
        linear_unit = None
        in_pnts = False
        in_faces = False
        malformed = 0
        duplicates = 0
        invisible = 0

        handle = QFile(path)
        if not handle.open(MODE_READONLY):
            raise QgsProcessingException(
                self.tr("Cannot open {}").format(os.path.basename(path))
            )

        reader = QXmlStreamReader(handle)
        try:
            while not reader.atEnd():
                token = reader.readNext()

                if token == TOKEN_END:
                    name = str(reader.name())
                    if name == "Pnts":
                        in_pnts = False
                    elif name == "Faces":
                        in_faces = False
                    continue

                if token != TOKEN_START:
                    continue

                tag = str(reader.name())
                attrs = reader.attributes()

                if tag in ("Metric", "Imperial"):
                    if linear_unit is None:
                        linear_unit = str(attrs.value("linearUnit")) or None
                elif tag == "Surface":
                    surfaces.append(str(attrs.value("name")) or "<unnamed>")
                elif tag == "Definition":
                    if surf_type is None:
                        surf_type = str(attrs.value("surfType")) or None
                elif tag == "Pnts":
                    in_pnts = True
                elif tag == "Faces":
                    in_faces = True
                elif tag == "P" and in_pnts and len(surfaces) <= 1:
                    pid = str(attrs.value("id"))
                    parts = reader.readElementText().split()
                    try:
                        key = int(pid)
                        if key in points:
                            duplicates += 1
                        # LandXML order: northing easting elevation
                        points[key] = (
                            float(parts[1]),
                            float(parts[0]),
                            float(parts[2]),
                        )
                    except (ValueError, IndexError):
                        malformed += 1
                elif tag == "F" and in_faces and len(surfaces) <= 1:
                    hidden = str(attrs.value("i")).strip() == "1"
                    parts = reader.readElementText().split()
                    if hidden:
                        # i="1" marks an invisible face (a hole or outside the
                        # boundary); it is not part of the surface.
                        invisible += 1
                        continue
                    try:
                        faces.append(
                            (int(parts[0]), int(parts[1]), int(parts[2]))
                        )
                    except (ValueError, IndexError):
                        malformed += 1

            if reader.hasError():
                raise QgsProcessingException(
                    self.tr("XML error on line {}: {}").format(
                        reader.lineNumber(), reader.errorString()
                    )
                )
        finally:
            handle.close()

        if malformed:
            self._log(
                "WARN",
                "{:,} <P> or <F> elements could not be read and were "
                "skipped.".format(malformed),
            )
        if duplicates:
            self._log(
                "FAIL",
                "{:,} point ids appear more than once; receiving software may "
                "keep either copy.".format(duplicates),
            )
        if invisible:
            self._log(
                "INFO",
                '{:,} faces are marked invisible (i="1") and were left out of '
                "the checks.".format(invisible),
            )

        return points, faces, surfaces, surf_type, linear_unit

    def _check_units(self, linear_unit, expected_idx):
        if not linear_unit:
            self._log(
                "WARN",
                "No <Units> block found. Software that honours declared units "
                "will fall back to its own default.",
            )
            return
        self._log("INFO", "Declared linear unit: {}".format(linear_unit))
        if expected_idx == 0:
            return
        want = UNIT_EXPECTED[expected_idx]
        if linear_unit.strip().lower().replace(" ", "") != want:
            self._log(
                "FAIL",
                'Declared unit "{}" does not match the expected {}. Coordinates '
                "would be scaled by the receiving software.".format(
                    linear_unit, UNIT_OPTIONS[expected_idx]
                ),
            )

    def _structure(self, points, faces, surfaces, surf_type):
        if not surfaces:
            self._log("FAIL", "No <Surface> element found.")
            return
        self._log("INFO", "Surface name: {}".format(surfaces[0]))
        if len(surfaces) > 1:
            self._log(
                "WARN",
                "File contains {} surfaces. Many field and CAD applications read "
                "only the first one ({}); split them into separate files if all "
                "are needed.".format(len(surfaces), surfaces[0]),
            )
        if surf_type != "TIN":
            self._log(
                "FAIL", 'Definition surfType is "{}", expected "TIN".'.format(surf_type)
            )

        self._log(
            "INFO", "Points: {:,}   Triangles: {:,}".format(len(points), len(faces))
        )
        if not points:
            self._log("FAIL", "No points in the surface.")
            return
        if not faces:
            self._log("FAIL", "No triangles. This will read as an empty surface.")
            return

        ratio = len(faces) / float(len(points))
        if ratio < 1.5:
            self._log(
                "WARN",
                "Only {:.2f} triangles per point; the surface probably has large "
                "nodata holes or a ragged edge.".format(ratio),
            )

        ids = set(points)
        missing = 0
        degenerate = 0
        used = set()
        for tri in faces:
            if len(set(tri)) < 3:
                degenerate += 1
            for pid in tri:
                if pid not in ids:
                    missing += 1
            used.update(tri)

        if missing:
            self._log(
                "FAIL",
                "{:,} face references point at ids that do not exist.".format(missing),
            )
        if degenerate:
            self._log(
                "FAIL", "{:,} triangles repeat a vertex (degenerate).".format(degenerate)
            )
        orphans = len(ids - used)
        if orphans:
            self._log("WARN", "{:,} points are not used by any triangle.".format(orphans))

        xs = np.fromiter((p[0] for p in points.values()), float, len(points))
        ys = np.fromiter((p[1] for p in points.values()), float, len(points))
        zs = np.fromiter((p[2] for p in points.values()), float, len(points))

        bad = int((~np.isfinite(zs)).sum())
        if bad:
            self._log("FAIL", "{:,} elevations are NaN or infinite.".format(bad))
        wild = int(((zs < -3000) | (zs > 30000)).sum())
        if wild:
            self._log(
                "FAIL",
                "{:,} elevations fall far outside any plausible range; nodata has "
                "probably leaked into the surface.".format(wild),
            )

        self._log(
            "INFO",
            "Extent  X {:.3f} .. {:.3f}   Y {:.3f} .. {:.3f}".format(
                xs.min(), xs.max(), ys.min(), ys.max()
            ),
        )
        self._log(
            "INFO",
            "Elevation  min {:.3f}   max {:.3f}   mean {:.3f}".format(
                zs.min(), zs.max(), zs.mean()
            ),
        )
        looks_geographic = (
            xs.min() >= -180 and xs.max() <= 360 and ys.min() >= -90 and ys.max() <= 90
        )
        # A projected site spans metres or feet; under 2 units across means degrees.
        if looks_geographic and np.ptp(xs) < 2 and np.ptp(ys) < 2:
            self._log(
                "WARN",
                "Coordinates look like degrees. A LandXML surface should be in "
                "projected coordinates.",
            )

        # Triangle plan geometry, subsampled on big surfaces.
        step = max(1, len(faces) // 200000)
        areas = []
        zero = 0
        for tri in faces[::step]:
            a, b, c = tri
            if a not in points or b not in points or c not in points:
                continue
            ax, ay, _ = points[a]
            bx, by, _ = points[b]
            cx, cy, _ = points[c]
            area = abs((bx - ax) * (cy - ay) - (cx - ax) * (by - ay)) / 2.0
            if area < 1e-9:
                zero += 1
            else:
                areas.append(area)
        if zero:
            if step > 1:
                self._log(
                    "FAIL",
                    "{:,} of {:,} sampled triangles have zero plan area (about "
                    "{:,} in the whole surface).".format(
                        zero, len(faces[::step]), zero * step
                    ),
                )
            else:
                self._log("FAIL", "{:,} triangles have zero plan area.".format(zero))
        if areas:
            arr = np.array(areas)
            med = float(np.median(arr))
            self._log(
                "INFO",
                "Triangle area  median {:.3f}   max {:.3f}  (square map units)".format(
                    med, float(arr.max())
                ),
            )
            if med > 0 and arr.max() > 50 * med:
                self._log(
                    "WARN",
                    "Largest triangle is far bigger than the median. Long triangles "
                    "bridge nodata holes and give misleading cut/fill inside them.",
                )

    def _compare(
        self, points, raster, band, surface_crs, max_sample, bias_tol, keep, sink
    ):
        provider = raster.dataProvider()
        r_extent = raster.extent()
        r_crs = raster.crs()

        transform = None
        if surface_crs.isValid() and r_crs.isValid() and surface_crs != r_crs:
            transform = QgsCoordinateTransform(
                surface_crs, r_crs, QgsProject.instance().transformContext()
            )
            self._log(
                "INFO",
                "Transforming surface from {} to raster CRS {}.".format(
                    surface_crs.authid() or surface_crs.description(),
                    r_crs.authid() or r_crs.description(),
                ),
            )

        items = list(points.values())
        step = max(1, len(items) // max_sample)
        sampled = items[::step]
        self._log("INFO", "Sampling {:,} of {:,} nodes.".format(len(sampled), len(items)))

        records = []
        inside = 0
        swapped_inside = 0
        total = 0

        for i, (x, y, z) in enumerate(sampled):
            if self._feedback.isCanceled():
                return
            total += 1
            pt = QgsPointXY(x, y)
            alt = QgsPointXY(y, x)
            if transform is not None:
                pt = transform.transform(pt)
                alt = transform.transform(alt)
            if r_extent.contains(pt):
                inside += 1
            if r_extent.contains(alt):
                swapped_inside += 1

            val, ok = provider.sample(pt, band)
            if ok and val is not None and not math.isnan(val):
                records.append((x, y, z, float(val), z - float(val)))
            if i % 5000 == 0:
                self._feedback.setProgress(60.0 * i / max(1, len(sampled)))

        if total and swapped_inside > inside + 0.2 * total:
            self._log(
                "FAIL",
                "Coordinates look transposed: swapping X and Y fits the raster much "
                "better. LandXML points must be northing easting elevation.",
            )
            return
        if total and inside / float(total) < 0.9:
            self._log(
                "WARN",
                "Only {:.0%} of sampled nodes fall inside the raster extent. Check "
                "the surface CRS.".format(inside / float(total)),
            )

        if not records:
            self._log(
                "FAIL",
                "No node could be sampled; every hit was nodata or outside the "
                "raster extent.",
            )
            return

        dz = np.array([r[4] for r in records])
        zs = np.array([r[2] for r in records])
        zr = np.array([r[3] for r in records])

        bias = float(dz.mean())
        rms = float(np.sqrt((dz ** 2).mean()))
        p95 = float(np.percentile(np.abs(dz), 95))
        mx = float(np.abs(dz).max())

        self._log("INFO", "Compared {:,} nodes against the raster.".format(dz.size))
        self._log(
            "INFO",
            "Residual (surface - raster)  bias {:+.4f}  RMS {:.4f}  p95 {:.4f}  "
            "max {:.4f}".format(bias, rms, p95, mx),
        )

        # Metre / foot mix-up shows up as a ratio, not an offset.
        usable = np.abs(zr) > 1.0
        if usable.any():
            med_ratio = float(np.median(zs[usable] / zr[usable]))
            if abs(med_ratio - M_TO_FTUS) < RATIO_TOL:
                self._log(
                    "FAIL",
                    "Median surface/raster ratio is {:.4f}: the surface is in feet "
                    "while the raster is in metres.".format(med_ratio),
                )
            elif abs(med_ratio - 1.0 / M_TO_FTUS) < RATIO_TOL / 3:
                self._log(
                    "FAIL",
                    "Median surface/raster ratio is {:.4f}: the surface is in metres "
                    "while the raster is in feet.".format(med_ratio),
                )

        if rms == 0.0:
            self._log(
                "INFO",
                "Surface reproduces the raster exactly; no vertical difference "
                "at any sampled node.",
            )
        elif bias_tol <= 0:
            self._log(
                "INFO",
                "Bias check skipped (tolerance 0). Measured bias is {:+.4f}; judge "
                "it against your own tolerance.".format(bias),
            )
        elif abs(bias) > bias_tol:
            self._log(
                "FAIL",
                "Constant vertical bias of {:+.3f}. That is a vertical datum or "
                "Z-offset problem, not a triangulation problem: check whether one "
                "side is ellipsoidal and the other orthometric.".format(bias),
            )
        elif rms > 0.001:
            self._log(
                "INFO",
                "No bias, non-zero RMS: the expected cost of resampling to a coarser "
                "grid. It should scale with terrain roughness.",
            )

        if sink is not None and keep:
            records.sort(key=lambda r: abs(r[4]), reverse=True)
            for x, y, z, zraster, d in records[:keep]:
                feat = QgsFeature(self._fields)
                feat.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(x, y)))
                feat.setAttributes(
                    [round(z, 4), round(zraster, 4), round(d, 4), round(abs(d), 4)]
                )
                sink.addFeature(feat)

    def _write_report(self, path, source):
        if not path:
            return
        rows = []
        for level, text in self._messages:
            colour = {"FAIL": "#c0392b", "WARN": "#b9770e"}.get(level, "#333")
            label = level if level != "INFO" else ""
            rows.append(
                '<tr><td style="color:{};white-space:nowrap;padding-right:12px;'
                'vertical-align:top"><b>{}</b></td><td style="padding-bottom:4px">'
                "{}</td></tr>".format(colour, label, html.escape(text))
            )
        verdict = "FAILED" if self._failed else "All checks passed"
        colour = "#c0392b" if self._failed else "#1e8449"
        page = (
            "<html><head><meta charset='utf-8'><title>LandXML QC</title></head>"
            "<body style='font-family:sans-serif'>"
            "<h2>LandXML QC report</h2>"
            "<p><b>File:</b> {}</p>"
            "<h3 style='color:{}'>{}</h3>"
            "<table style='border-collapse:collapse'>{}</table>"
            "</body></html>".format(
                html.escape(os.path.basename(source)), colour, verdict, "".join(rows)
            )
        )
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(page)

    # ------------------------------------------------------------------- main

    def processAlgorithm(self, parameters, context, feedback):
        self._feedback = feedback
        self._messages = []
        self._failed = False

        path = self.parameterAsFile(parameters, self.INPUT, context)
        if not path or not os.path.isfile(path):
            raise QgsProcessingException(self.tr("LandXML file not found."))

        surface_crs = self.parameterAsCrs(parameters, self.SURFACE_CRS, context)
        expected_idx = self.parameterAsEnum(parameters, self.UNITS, context)
        raster = self.parameterAsRasterLayer(parameters, self.RASTER, context)
        band = self.parameterAsInt(parameters, self.BAND, context) or 1
        max_sample = self.parameterAsInt(parameters, self.SAMPLE, context)
        bias_tol = self.parameterAsDouble(parameters, self.BIAS_TOL, context)
        keep = self.parameterAsInt(parameters, self.KEEP, context)
        report_path = self.parameterAsFileOutput(parameters, self.REPORT, context)

        size_mb = os.path.getsize(path) / 1048576.0
        self._log("INFO", "File: {}  ({:.1f} MB)".format(os.path.basename(path), size_mb))
        if size_mb > 50:
            self._log(
                "WARN",
                "Large file. It will transfer slowly and feel sluggish on a field "
                "controller; consider a coarser cell size.",
            )

        feedback.pushInfo("")
        feedback.pushInfo(self.tr("--- Structure ---"))
        points, faces, surfaces, surf_type, linear_unit = self._parse(path)

        self._check_units(linear_unit, expected_idx)
        self._structure(points, faces, surfaces, surf_type)
        feedback.setProgress(30)

        self._fields = QgsFields()
        self._fields.append(QgsField("z_surface", FIELD_DOUBLE))
        self._fields.append(QgsField("z_raster", FIELD_DOUBLE))
        self._fields.append(QgsField("dz", FIELD_DOUBLE))
        self._fields.append(QgsField("abs_dz", FIELD_DOUBLE))

        sink, sink_id = self.parameterAsSink(
            parameters,
            self.OUTPUT,
            context,
            self._fields,
            WKB_POINT,
            surface_crs,
        )

        if raster is not None and points:
            feedback.pushInfo("")
            feedback.pushInfo(self.tr("--- Against source raster ---"))
            self._compare(
                points, raster, band, surface_crs, max_sample, bias_tol, keep, sink
            )
        elif raster is None:
            self._log(
                "INFO",
                "No raster supplied, so only the structure was checked. The surface "
                "may still be on the wrong vertical datum.",
            )

        self._write_report(report_path, path)

        feedback.pushInfo("")
        feedback.pushInfo("FAILED" if self._failed else "All checks passed")
        feedback.pushInfo(
            self.tr(
                "Structure and raster agreement are not accuracy. Compare the "
                "surface against independent control points before anything is "
                "staked out."
            )
        )

        return {self.OUTPUT: sink_id, self.REPORT: report_path}
