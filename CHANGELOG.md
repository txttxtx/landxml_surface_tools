# Changelog

## Unreleased

- Declare QGIS 4 / Qt6 support in metadata (qgisMaximumVersion=4.99, supportsQt6).
- QC: with zero bias tolerance, report the measured bias instead of "No bias".
- QC: escape text taken from the LandXML file in the HTML report.
- QC: new band parameter for the source raster (was always band 1).
- QC: flag duplicate point ids; leave invisible faces (i="1") out of the checks.
- QC: say when the zero-area triangle count comes from a sample.
- QC: fewer false "looks like degrees" warnings on local site grids.
- Converter: at native resolution, snap the area of interest to the raster's
  pixel grid so nodes sit on pixel centres; log the cell size actually used.
- Converter: remove the half-written file when cancelled or when no triangles
  could be built.

## 1.0.2

- Parse LandXML with QXmlStreamReader instead of xml.etree.
- Use scoped enums for Qt6 compatibility.
- Add a linear units parameter to the converter.
- Report an exact raster match as a pass; zero tolerance skips the bias check.

## 1.0.0

- Initial release.
