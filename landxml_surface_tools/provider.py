"""Processing provider holding the LandXML surface algorithms."""

import os

from qgis.core import QgsProcessingProvider
from qgis.PyQt.QtGui import QIcon

from .algorithms.landxml_qc import LandXmlQcAlgorithm
from .algorithms.raster_to_landxml import RasterToLandXmlAlgorithm


class LandXmlProvider(QgsProcessingProvider):

    def loadAlgorithms(self):
        self.addAlgorithm(RasterToLandXmlAlgorithm())
        self.addAlgorithm(LandXmlQcAlgorithm())

    def id(self):
        return "landxmlsurfacetools"

    def name(self):
        return "LandXML Surface Tools"

    def longName(self):
        return self.name()

    def icon(self):
        return QIcon(os.path.join(os.path.dirname(__file__), "icon.svg"))
