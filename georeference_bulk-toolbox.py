from qgis.core import (
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterMultipleLayers,
    QgsProcessingParameterBoolean,
    QgsRasterLayer,
    QgsProject,
)
from osgeo import gdal
import os
import re


class BulkGeoreferenceByPage(QgsProcessingAlgorithm):

    INPUT = "INPUT"
    LOAD = "LOAD"
    OVERWRITE = "OVERWRITE"

    SOURCE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}

    def __init__(self):
        super().__init__()
        self.created_files = []

    def name(self):
        return "bulk_georeference_by_page"

    def displayName(self):
        return "Different pages"

    def group(self):
        return "Georeferencing"

    def groupId(self):
        return "georeferencing"

    def shortHelpString(self):
        return (
            "Takes georeferenced reference rasters named like "
            "<prefix>page_<N><suffix>_modified.tif and copies their "
            "georeferencing (geotransform + CRS) to all later pages "
            "(<prefix>page_<M><suffix>.png/jpg/tif/bmp, M > N) in the "
            "same folder, writing <name>_modified.tif.\n\n"
            "If no reference layers are selected, all loaded raster layers "
            "ending in _modified.tif/.tiff are used."
        )

    def flags(self):
        # Needed because layers are read from / added to the project
        return super().flags() | QgsProcessingAlgorithm.FlagNoThreading

    def createInstance(self):
        return BulkGeoreferenceByPage()

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterMultipleLayers(
                self.INPUT,
                "Reference layers (*_modified.tif) - leave empty to auto-detect",
                layerType=QgsProcessing.TypeRaster,
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.LOAD, "Load results into project", defaultValue=True
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.OVERWRITE, "Overwrite existing outputs", defaultValue=False
            )
        )

    def processAlgorithm(self, parameters, context, feedback):
        self.created_files = []
        self.load_results = self.parameterAsBool(parameters, self.LOAD, context)
        overwrite = self.parameterAsBool(parameters, self.OVERWRITE, context)

        layers = self.parameterAsLayerList(parameters, self.INPUT, context)

        if not layers:
            layers = [
                l for l in context.project().mapLayers().values()
                if isinstance(l, QgsRasterLayer)
                and l.source().lower().endswith(("_modified.tif", "_modified.tiff"))
            ]

        reference_paths = [l.source() for l in layers]

        if not reference_paths:
            raise QgsProcessingException(
                "No *_modified.tif or *_modified.tiff reference layers found."
            )

        feedback.pushInfo(f"Found {len(reference_paths)} reference layer(s)")

        ref_pattern = r"^(.*page_)(\d+)(.*?)_modified\.tiff?$"
        processed_sources = set()

        for i, ref_path in enumerate(reference_paths):
            if feedback.isCanceled():
                break
            feedback.setProgress(int(100 * i / len(reference_paths)))

            ref_name = os.path.basename(ref_path)
            folder = os.path.dirname(ref_path)
            feedback.pushInfo("=" * 60)
            feedback.pushInfo(f"Reference: {ref_name}")

            match = re.match(ref_pattern, ref_name, re.IGNORECASE)
            if not match:
                feedback.pushWarning(
                    f"Skipping {ref_name} (could not identify page number)"
                )
                continue

            prefix = match.group(1)
            reference_page = int(match.group(2))
            suffix = match.group(3)
            feedback.pushInfo(f"Reference page = {reference_page}")

            ref_ds = gdal.Open(ref_path)
            if ref_ds is None:
                feedback.pushWarning("Could not open reference raster")
                continue

            gt = ref_ds.GetGeoTransform()
            proj = ref_ds.GetProjection()
            ref_ds = None

            base_pattern = rf"^{re.escape(prefix)}(\d+){re.escape(suffix)}$"

            for file in sorted(os.listdir(folder)):
                if feedback.isCanceled():
                    break

                full_path = os.path.join(folder, file)
                if not os.path.isfile(full_path):
                    continue

                if os.path.splitext(file)[1].lower() not in self.SOURCE_EXTENSIONS:
                    continue

                if re.search(r"_modified\.tiff?$", file, re.IGNORECASE):
                    continue

                stem = os.path.splitext(file)[0]
                candidate = re.match(base_pattern, stem, re.IGNORECASE)
                if not candidate:
                    continue

                if int(candidate.group(1)) <= reference_page:
                    continue

                normalized = os.path.normcase(os.path.abspath(full_path))
                if normalized in processed_sources:
                    feedback.pushInfo(f"Already processed: {file}")
                    continue

                output_file = os.path.join(folder, stem + "_modified.tif")

                if os.path.exists(output_file) and not overwrite:
                    feedback.pushInfo(
                        f"Output exists: {os.path.basename(output_file)}"
                    )
                    processed_sources.add(normalized)
                    continue

                feedback.pushInfo(f"Creating GeoTIFF from {file}")

                src = gdal.Open(full_path)
                if src is None:
                    feedback.pushWarning(f"Could not open {file}")
                    continue

                driver = gdal.GetDriverByName("GTiff")
                out_ds = driver.CreateCopy(
                    output_file, src, options=["COMPRESS=LZW", "TILED=YES"]
                )
                if out_ds is None:
                    feedback.pushWarning(f"Failed to write {output_file}")
                    src = None
                    continue

                out_ds.SetGeoTransform(gt)
                out_ds.SetProjection(proj)
                out_ds.FlushCache()
                out_ds = None
                src = None

                processed_sources.add(normalized)
                self.created_files.append(output_file)
                feedback.pushInfo(f"Created: {os.path.basename(output_file)}")

        feedback.pushInfo(f"\nFinished. Created {len(self.created_files)} file(s).")
        return {}

    def postProcessAlgorithm(self, context, feedback):
        # Runs in the main thread: safe place to add layers to the project
        if self.load_results:
            project = context.project() or QgsProject.instance()
            existing = {
                os.path.normcase(os.path.abspath(l.source()))
                for l in project.mapLayers().values()
            }
            for path in self.created_files:
                if os.path.normcase(os.path.abspath(path)) in existing:
                    continue
                name = os.path.splitext(os.path.basename(path))[0]
                layer = QgsRasterLayer(path, name)
                if layer.isValid():
                    project.addMapLayer(layer)
                    feedback.pushInfo(f"Loaded: {name}")
                else:
                    feedback.pushWarning(f"Failed to load: {name}")
        return {}