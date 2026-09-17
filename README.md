# LandXML Surface Tools

QGIS Processing plugin for turning elevation rasters into LandXML TIN surfaces,
and for checking those surfaces before they reach the field.

## Algorithms

**Raster DEM to LandXML surface** - converts any GDAL-readable elevation raster
into a LandXML 1.2 TIN. The raster grid is triangulated directly (two triangles
per cell), so there is no mesh layer, no Delaunay step and no dependency on
other plugins. Parameters cover band, area of interest, output cell size,
linear units and a constant elevation shift.

**Check LandXML surface (QC)** - validates a LandXML file and optionally
compares it against the raster it came from. Reports declared units, point and
triangle counts, broken face references, degenerate and sliver triangles,
nodata leakage, transposed coordinates, vertical bias, RMS and metre/foot
scale mismatches. Produces an HTML report plus a point layer of the worst
residuals.

## Install

Plugins -> Manage and Install Plugins -> search for "LandXML Surface Tools".
The algorithms appear in the Processing Toolbox under "LandXML Surface Tools".

## Notes on correctness

LandXML stores no CRS and no vertical datum. The raster must already be in the
target projected CRS and on the height system the receiving software reports,
otherwise elevations will be offset by the geoid separation.

Reprojecting a raster changes X and Y but never the pixel values. A DEM
delivered in metres and warped into a foot-based projection still stores
metres; convert the elevations with the raster calculator first
(metres to US survey feet: multiply by 3.2808333333).

Structural validity is not accuracy. Compare the surface against independent
control points before anything is staked out.

## License

GNU General Public License v3.0 or later. See LICENSE.
