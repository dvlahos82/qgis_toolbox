"""
Processing toolbox script: GeoPDF -> GeoTIFF without legend, white border and black frame.

Install: Processing Toolbox > Python icon > "Add Script to Toolbox..." and pick this file
(or copy it to <profile>/processing/scripts/). It then appears under
"Scripts > GeoPDF tools".

Requires PyMuPDF in QGIS's Python:  python -m pip install pymupdf   (OSGeo4W Shell)
"""

import os
import re

import numpy as np
from osgeo import gdal, osr
from qgis.core import (
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsProcessingContext,
    QgsProcessingException,
    QgsProcessingOutputMultipleLayers,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterMultipleLayers,
    QgsProcessingParameterNumber,
    QgsProcessingUtils,
)

SUFFIX = "_modified"


# ---------------------------------------------------------------- helpers
def _nums(s):
    return [float(x) for x in re.findall(r"-?\d+\.?\d*(?:[eE]-?\d+)?", s)]


def _ref(v):
    m = re.search(r"(\d+) 0 R", v)
    return int(m.group(1)) if m else None


def _read_geo(doc, page):
    """Georeferencing stored in the PDF: viewport BBox, corner coordinates, EPSG."""
    t, v = doc.xref_get_key(page.xref, "VP")
    if t == "null" or _ref(v) is None:
        raise ValueError("no /VP georeferencing found on the page")
    vp = _ref(v)
    bbox = _nums(doc.xref_get_key(vp, "BBox")[1])
    meas = _ref(doc.xref_get_key(vp, "Measure")[1])
    gpts = _nums(doc.xref_get_key(meas, "GPTS")[1])   # lat, lon pairs
    lpts = _nums(doc.xref_get_key(meas, "LPTS")[1])   # 0..1 positions inside BBox
    t, g = doc.xref_get_key(meas, "GCS")
    gobj = doc.xref_object(_ref(g)) if _ref(g) else g
    m = re.search(r"/EPSG\s+(\d+)", gobj)
    if not m:
        raise ValueError("no EPSG code in the PDF's GCS entry")
    return bbox, gpts, lpts, int(m.group(1))


class PdfLegendRemovalToGeoTiff(QgsProcessingAlgorithm):
    INPUT = "INPUT"
    DPI = "DPI"
    INSET = "FRAME_INSET"
    LOAD = "LOAD"
    OUTPUT = "OUTPUT_FILES"

    # ------------------------------------------------------------ metadata
    def name(self):
        return "geopdf_legend_removal_to_geotiff"

    def displayName(self):
        return "GeoPDF: remove legend, trim border, export GeoTIFF"

    def group(self):
        return "GeoPDF tools"

    def groupId(self):
        return "geopdf_tools"

    def createInstance(self):
        return PdfLegendRemovalToGeoTiff()

    def shortHelpString(self):
        return (
            "Removes the legend image from each selected GeoPDF, makes the white border "
            "and the black map frame transparent (page size unchanged) and saves a "
            "georeferenced RGBA GeoTIFF next to the PDF, named <pdf name>" + SUFFIX + ".tif.\n\n"
            "The georeferencing is taken from the PDF's own viewport (/VP) and written as a "
            "north-up geotransform in the PDF's CRS. The original PDFs are never modified.\n\n"
            "Needs PyMuPDF: python -m pip install pymupdf (OSGeo4W Shell)."
        )

    # ---------------------------------------------------------- parameters
    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterMultipleLayers(
            self.INPUT, "PDF files", layerType=QgsProcessing.TypeFile))

        self.addParameter(QgsProcessingParameterNumber(
            self.DPI, "Export resolution (dpi)",
            type=QgsProcessingParameterNumber.Integer,
            defaultValue=300, minValue=36, maxValue=600))

        self.addParameter(QgsProcessingParameterBoolean(
            self.LOAD, "Add results to QGIS", defaultValue=True))

        inset = QgsProcessingParameterNumber(
            self.INSET, "Trim inside the black frame (pt)",
            type=QgsProcessingParameterNumber.Double,
            defaultValue=1.0, minValue=0.0, maxValue=20.0)
        inset.setFlags(inset.flags() | QgsProcessingParameterNumber.FlagAdvanced)
        self.addParameter(inset)

        self.addOutput(QgsProcessingOutputMultipleLayers(self.OUTPUT, "Output GeoTIFFs"))

    # ------------------------------------------------------------ run
    def processAlgorithm(self, parameters, context, feedback):
        try:
            import pymupdf as fitz
        except ImportError:
            raise QgsProcessingException(
                "PyMuPDF is not installed. In the OSGeo4W Shell run: "
                "python -m pip install pymupdf")

        files = self.parameterAsFileList(parameters, self.INPUT, context)
        dpi = self.parameterAsInt(parameters, self.DPI, context)
        inset = self.parameterAsDouble(parameters, self.INSET, context)
        load = self.parameterAsBool(parameters, self.LOAD, context)

        if not files:
            raise QgsProcessingException("No PDF files selected.")

        gdal.UseExceptions()
        outputs, failed = [], 0

        for n, src in enumerate(files):
            if feedback.isCanceled():
                break
            feedback.pushInfo(f"--- {os.path.basename(src)}")
            try:
                out = self._process(fitz, src, dpi, inset, feedback)
                outputs.append(out)
                if load:
                    name = os.path.splitext(os.path.basename(out))[0]
                    details = QgsProcessingContext.LayerDetails(
                        name, context.project(), name, QgsProcessingUtils.LayerHint.Raster)
                    context.addLayerToLoadOnCompletion(out, details)
            except Exception as e:  # keep going with the other files
                failed += 1
                feedback.reportError(f"{os.path.basename(src)}: {e}", False)
            feedback.setProgress(100.0 * (n + 1) / len(files))

        if not outputs:
            raise QgsProcessingException("No file could be processed, see the log above.")
        if failed:
            feedback.pushWarning(f"{failed} file(s) failed, {len(outputs)} processed.")

        return {self.OUTPUT: outputs}

    # ------------------------------------------------------------ per file
    def _process(self, fitz, src, dpi, inset, feedback):
        out = os.path.splitext(src)[0] + SUFFIX + ".tif"
        doc = fitz.open(src)
        page = doc[0]
        if page.rotation:
            raise ValueError("rotated pages are not supported")

        bbox, gpts, lpts, epsg = _read_geo(doc, page)

        # map frame in page coordinates (origin top-left, y down)
        r = fitz.Rect(*bbox) * page.transformation_matrix
        r.normalize()

        # corner coordinates (PDF stores lat/lon) -> projected CRS
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(epsg)
        geo = srs.CloneGeogCS()
        for s_ in (srs, geo):
            s_.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        ct = osr.CoordinateTransformation(geo, srs)
        u = np.array(lpts[0::2])
        v = np.array(lpts[1::2])
        E, N = [], []
        for lat, lon in zip(gpts[0::2], gpts[1::2]):
            x, y = ct.TransformPoint(lon, lat)[:2]
            E.append(x)
            N.append(y)
        E, N = np.array(E), np.array(N)

        # north-up fit through the 4 corners: E = e0 + a*u, N = n0 + d*v
        a, e0 = np.polyfit(u, E, 1)
        d, n0 = np.polyfit(v, N, 1)
        res = max(np.abs(e0 + a * u - E).max(), np.abs(n0 + d * v - N).max())
        feedback.pushInfo(
            f"EPSG:{epsg}, map frame {a:.2f} x {d:.2f} m, corner fit residual {res:.2f} m")

        # legend removal (in memory only) + render
        self._remove_legend(page, feedback)
        s = dpi / 72.0
        pix = page.get_pixmap(matrix=fitz.Matrix(s, s), alpha=False)
        H, W = pix.height, pix.width
        rgba = np.empty((H, W, 4), np.uint8)
        rgba[..., :3] = np.frombuffer(pix.samples, np.uint8).reshape(H, W, 3)
        rgba[..., 3] = 255
        del pix
        doc.close()

        # white border + black frame -> transparent (page size unchanged)
        x0 = int(np.ceil((r.x0 + inset) * s))
        x1 = int(np.floor((r.x1 - inset) * s))
        y0 = int(np.ceil((r.y0 + inset) * s))
        y1 = int(np.floor((r.y1 - inset) * s))
        alpha = np.zeros((H, W), np.uint8)
        alpha[y0:y1, x0:x1] = 255
        rgba[..., 3] = alpha

        # geotransform: pixel (col,row) -> page (col/s, row/s) -> (u,v) -> E,N
        gt = (e0 + a * (0 - r.x0) / r.width, a / (r.width * s), 0.0,
              n0 + d * r.y1 / r.height, 0.0, -d / (r.height * s))

        ds = gdal.GetDriverByName("GTiff").Create(
            out, W, H, 4, gdal.GDT_Byte,
            options=["COMPRESS=DEFLATE", "TILED=YES", "BIGTIFF=IF_SAFER", "ALPHA=YES"])
        interp = [gdal.GCI_RedBand, gdal.GCI_GreenBand, gdal.GCI_BlueBand, gdal.GCI_AlphaBand]
        for i in range(4):
            band = ds.GetRasterBand(i + 1)
            band.WriteArray(rgba[..., i])
            band.SetColorInterpretation(interp[i])
        ds.SetGeoTransform(gt)
        ds.SetProjection(srs.ExportToWkt())
        ds.FlushCache()
        ds = None

        feedback.pushInfo(f"saved {out}  ({W} x {H} px, pixel {gt[1]:.4f} m)")
        return out

    @staticmethod
    def _remove_legend(page, feedback, max_fraction=0.25):
        page_area = page.rect.width * page.rect.height
        cands = []
        for i in page.get_image_info(xrefs=True):
            b = i["bbox"]
            if i["xref"] and (b[2] - b[0]) * (b[3] - b[1]) < max_fraction * page_area:
                cands.append(i)
        if not cands:
            feedback.pushWarning("no legend image found, nothing removed")
            return
        legend = max(cands, key=lambda i: (i["bbox"][2] - i["bbox"][0]) *
                                          (i["bbox"][3] - i["bbox"][1]))
        page.delete_image(legend["xref"])
        feedback.pushInfo(
            "legend image removed at " + str(tuple(round(v) for v in legend["bbox"])))
