"""
Raster DEM to LandXML surface.

Converts an elevation raster into a LandXML TIN surface. A raster is already
a regular grid, so no Delaunay triangulation is needed: every cell is split
into two triangles. Cells touching nodata are handled - four valid corners
give two triangles, three valid corners give one, fewer are skipped.

LandXML point order is "northing easting elevation". LandXML carries no CRS
and no vertical datum, so the raster must already be in the target projected
CRS and on the height system the receiving software works with.

The <Units> block is written from the "Linear units" parameter and must match
the actual units of the raster. Reprojecting a raster changes X and Y but
never the pixel values: a DEM delivered in metres and warped into a foot-based
projection still stores metres.
"""

import math
import os
from datetime import datetime

from qgis.PyQt.QtCore import QCoreApplication
from qgis.core import (
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterBand,
    QgsProcessingParameterEnum,
    QgsProcessingParameterExtent,
    QgsProcessingParameterFileDestination,
    QgsProcessingParameterNumber,
    QgsProcessingParameterRasterLayer,
    QgsProcessingParameterString,
    QgsRectangle,
)

from ._compat import qt_enum


NUMBER_DOUBLE = qt_enum(QgsProcessingParameterNumber, "Type", "Double")

UNIT_OPTIONS = ["Metre", "US survey foot", "International foot"]
UNIT_BLOCKS = {
    0: (
        '<Metric areaUnit="squareMeter" linearUnit="meter" volumeUnit="cubicMeter" '
        'temperatureUnit="celsius" pressureUnit="milliBars" '
        'angularUnit="decimal degrees" directionUnit="decimal degrees"/>'
    ),
    1: (
        '<Imperial areaUnit="squareFoot" linearUnit="USSurveyFoot" '
        'volumeUnit="cubicFeet" temperatureUnit="fahrenheit" pressureUnit="inHG" '
        'angularUnit="decimal degrees" directionUnit="decimal degrees"/>'
    ),
    2: (
        '<Imperial areaUnit="squareFoot" linearUnit="foot" '
        'volumeUnit="cubicFeet" temperatureUnit="fahrenheit" pressureUnit="inHG" '
        'angularUnit="decimal degrees" directionUnit="decimal degrees"/>'
    ),
}

UNIT_LABELS = {0: "m", 1: "ftUS", 2: "ft"}


class RasterToLandXmlAlgorithm(QgsProcessingAlgorithm):

    INPUT = "INPUT"
    BAND = "BAND"
    EXTENT = "EXTENT"
    CELL = "CELL"
    UNITS = "UNITS"
    ZOFFSET = "ZOFFSET"
    NAME = "NAME"
    OUTPUT = "OUTPUT"

    # Above this the LandXML becomes too heavy for a field controller.
    MAX_POINTS = 1500000

    def tr(self, string):
        return QCoreApplication.translate("RasterToLandXml", string)

    def createInstance(self):
        return RasterToLandXmlAlgorithm()

    def name(self):
        return "rastertolandxml"

    def displayName(self):
        return self.tr("Raster DEM to LandXML surface")

    def group(self):
        return self.tr("Survey tools")

    def groupId(self):
        return "surveytools"

    def shortHelpString(self):
        return self.tr(
            "Converts an elevation raster into a LandXML TIN surface for use in "
            "survey, CAD and machine-control software.\n\n"
            "Output cell size controls the file size: 0.5-1 m (or 2-3 ft) is "
            "usually enough for grading work and keeps the file light enough for "
            "a field controller. Leave it at 0 to keep the raster's native "
            "resolution.\n\n"
            "Linear units must match the raster. Reprojection changes X and Y but "
            "not the pixel values, so a DEM in metres warped into a foot-based "
            "projection still stores metres; convert the elevations first.\n\n"
            "LandXML stores no CRS and no vertical datum. The raster must already "
            "be in the target projected CRS and on the same height system the "
            "field software reports, otherwise every elevation will be offset by "
            "the geoid separation."
        )

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterRasterLayer(
                self.INPUT, self.tr("Elevation raster (DEM / DTM)")
            )
        )
        self.addParameter(
            QgsProcessingParameterBand(
                self.BAND,
                self.tr("Elevation band"),
                defaultValue=1,
                parentLayerParameterName=self.INPUT,
            )
        )
        self.addParameter(
            QgsProcessingParameterExtent(
                self.EXTENT,
                self.tr("Area of interest (optional, defaults to whole raster)"),
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.CELL,
                self.tr("Output cell size in map units (0 = native resolution)"),
                type=NUMBER_DOUBLE,
                defaultValue=0.0,
                minValue=0.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                self.UNITS,
                self.tr("Linear units of the raster"),
                options=UNIT_OPTIONS,
                defaultValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.ZOFFSET,
                self.tr("Constant elevation shift to apply (map units)"),
                type=NUMBER_DOUBLE,
                defaultValue=0.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterString(
                self.NAME, self.tr("Surface name"), defaultValue="Surface"
            )
        )
        self.addParameter(
            QgsProcessingParameterFileDestination(
                self.OUTPUT, self.tr("LandXML file"), fileFilter="LandXML (*.xml)"
            )
        )

    def processAlgorithm(self, parameters, context, feedback):
        layer = self.parameterAsRasterLayer(parameters, self.INPUT, context)
        if layer is None or not layer.isValid():
            raise QgsProcessingException(self.tr("Invalid input raster."))

        band = self.parameterAsInt(parameters, self.BAND, context)
        cell = self.parameterAsDouble(parameters, self.CELL, context)
        units_idx = self.parameterAsEnum(parameters, self.UNITS, context)
        zoff = self.parameterAsDouble(parameters, self.ZOFFSET, context)
        surface_name = (
            self.parameterAsString(parameters, self.NAME, context) or "Surface"
        )
        out_path = self.parameterAsFileOutput(parameters, self.OUTPUT, context)
        unit_label = UNIT_LABELS[units_idx]

        crs = layer.crs()
        if crs.isGeographic():
            feedback.reportError(
                self.tr(
                    "The raster is in a geographic CRS (degrees). A LandXML surface "
                    "must be in projected coordinates; reproject the raster first."
                ),
                fatalError=False,
            )

        extent = self.parameterAsExtent(parameters, self.EXTENT, context, crs)
        if extent.isEmpty():
            extent = layer.extent()
        else:
            extent = extent.intersect(layer.extent())
        if extent.isEmpty():
            raise QgsProcessingException(
                self.tr("The chosen area of interest does not overlap the raster.")
            )

        res_x = cell if cell > 0 else layer.rasterUnitsPerPixelX()
        res_y = cell if cell > 0 else layer.rasterUnitsPerPixelY()

        if cell <= 0:
            # At native resolution, align nodes with the source pixel centres.
            # An unaligned area of interest would put every node up to half a
            # pixel away from the pixel its elevation comes from.
            extent = self._snap_to_grid(extent, layer.extent(), res_x, res_y)

        # The epsilon absorbs float error when the width is a whole number of cells.
        cols = max(2, int(math.floor(extent.width() / res_x + 1e-6)))
        rows = max(2, int(math.floor(extent.height() / res_y + 1e-6)))

        if cols * rows > self.MAX_POINTS:
            raise QgsProcessingException(
                self.tr(
                    "This would produce {:,} grid nodes, which makes an unusably "
                    "large LandXML. Increase the output cell size or clip to a "
                    "smaller area (limit: {:,})."
                ).format(cols * rows, self.MAX_POINTS)
            )

        step_x = extent.width() / cols
        step_y = extent.height() / rows
        feedback.pushInfo(
            self.tr("Sampling {} x {} nodes at {:.3f} x {:.3f} {}").format(
                cols, rows, step_x, step_y, unit_label
            )
        )

        provider = layer.dataProvider()
        block = provider.block(band, extent, cols, rows)
        if block is None or not block.isValid():
            raise QgsProcessingException(self.tr("Could not read the raster band."))

        x0 = extent.xMinimum() + step_x / 2.0
        y0 = extent.yMaximum() - step_y / 2.0

        # Pass 1: collect valid nodes and assign LandXML point ids.
        ids = [[0] * cols for _ in range(rows)]
        zvals = [[0.0] * cols for _ in range(rows)]
        next_id = 1
        for r in range(rows):
            if feedback.isCanceled():
                return {}
            row_ids = ids[r]
            row_z = zvals[r]
            for c in range(cols):
                if block.isNoData(r, c):
                    continue
                v = block.value(r, c)
                if v is None or math.isnan(v):
                    continue
                row_ids[c] = next_id
                row_z[c] = v + zoff
                next_id += 1
            feedback.setProgress(40.0 * (r + 1) / rows)

        point_count = next_id - 1
        if point_count < 3:
            raise QgsProcessingException(
                self.tr("The raster holds fewer than three valid elevation values.")
            )

        # Pass 2: stream the file out.
        face_count = 0
        stamp = datetime.now()

        with open(out_path, "w", encoding="utf-8") as f:
            f.write('<?xml version="1.0" encoding="UTF-8"?>\n')
            f.write(
                '<LandXML xmlns="http://www.landxml.org/schema/LandXML-1.2" '
                'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
                'xsi:schemaLocation="http://www.landxml.org/schema/LandXML-1.2 '
                'http://www.landxml.org/schema/LandXML-1.2/LandXML-1.2.xsd" '
                'version="1.2" date="{}" time="{}">\n'.format(
                    stamp.strftime("%Y-%m-%d"), stamp.strftime("%H:%M:%S")
                )
            )
            f.write("  <Units>{}</Units>\n".format(UNIT_BLOCKS[units_idx]))
            if crs.isValid():
                epsg = (
                    crs.authid().split(":")[-1]
                    if crs.authid().startswith("EPSG:")
                    else ""
                )
                f.write(
                    '  <CoordinateSystem name="{}"{}/>\n'.format(
                        self._xml_escape(crs.description()),
                        ' epsgCode="{}"'.format(epsg) if epsg else "",
                    )
                )
            f.write('  <Application name="QGIS" desc="Raster DEM to LandXML"/>\n')
            f.write("  <Surfaces>\n")
            f.write('    <Surface name="{}">\n'.format(self._xml_escape(surface_name)))
            f.write('      <Definition surfType="TIN">\n')

            f.write("        <Pnts>\n")
            for r in range(rows):
                if feedback.isCanceled():
                    return self._discard(out_path)
                y = y0 - r * step_y
                row_ids = ids[r]
                row_z = zvals[r]
                chunk = []
                for c in range(cols):
                    pid = row_ids[c]
                    if pid:
                        chunk.append(
                            '          <P id="{}">{:.4f} {:.4f} {:.4f}</P>'.format(
                                pid, y, x0 + c * step_x, row_z[c]
                            )
                        )
                if chunk:
                    f.write("\n".join(chunk) + "\n")
                feedback.setProgress(40.0 + 30.0 * (r + 1) / rows)
            f.write("        </Pnts>\n")

            f.write("        <Faces>\n")
            for r in range(rows - 1):
                if feedback.isCanceled():
                    return self._discard(out_path)
                top = ids[r]
                bottom = ids[r + 1]
                chunk = []
                for c in range(cols - 1):
                    a = top[c]         # top-left
                    b = top[c + 1]     # top-right
                    d = bottom[c]      # bottom-left
                    e = bottom[c + 1]  # bottom-right
                    valid = (a != 0) + (b != 0) + (d != 0) + (e != 0)
                    if valid == 4:
                        chunk.append("          <F>{} {} {}</F>".format(a, d, e))
                        chunk.append("          <F>{} {} {}</F>".format(a, e, b))
                        face_count += 2
                    elif valid == 3:
                        if e == 0:
                            tri = (a, d, b)
                        elif b == 0:
                            tri = (a, d, e)
                        elif a == 0:
                            tri = (d, e, b)
                        else:  # d == 0
                            tri = (a, e, b)
                        chunk.append("          <F>{} {} {}</F>".format(*tri))
                        face_count += 1
                if chunk:
                    f.write("\n".join(chunk) + "\n")
                feedback.setProgress(70.0 + 30.0 * (r + 1) / (rows - 1))
            f.write("        </Faces>\n")

            f.write("      </Definition>\n")
            f.write("    </Surface>\n")
            f.write("  </Surfaces>\n")
            f.write("</LandXML>\n")

        if face_count == 0:
            self._discard(out_path)
            raise QgsProcessingException(
                self.tr("No triangles could be built; the raster may be all nodata.")
            )

        feedback.pushInfo(
            self.tr("Wrote {:,} points and {:,} triangles, units: {}.").format(
                point_count, face_count, unit_label
            )
        )
        feedback.pushInfo(
            self.tr("Run the QC tool on the result before sending it to the field.")
        )
        return {self.OUTPUT: out_path}

    @staticmethod
    def _snap_to_grid(extent, layer_extent, res_x, res_y):
        """Grow extent outwards to the raster's pixel edges (stays inside the raster)."""
        ox = layer_extent.xMinimum()
        oy = layer_extent.yMaximum()
        eps = 1e-6
        x_min = ox + math.floor((extent.xMinimum() - ox) / res_x + eps) * res_x
        x_max = ox + math.ceil((extent.xMaximum() - ox) / res_x - eps) * res_x
        y_max = oy - math.floor((oy - extent.yMaximum()) / res_y + eps) * res_y
        y_min = oy - math.ceil((oy - extent.yMinimum()) / res_y - eps) * res_y
        return QgsRectangle(x_min, y_min, x_max, y_max)

    @staticmethod
    def _discard(path):
        """Remove a half-written output so no invalid LandXML is left behind."""
        try:
            os.remove(path)
        except OSError:
            pass
        return {}

    @staticmethod
    def _xml_escape(text):
        return (
            str(text)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
        )
