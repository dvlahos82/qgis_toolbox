from pathlib import Path

from qgis.core import (
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsProcessingParameterFolderDestination,
    QgsProcessingParameterFolderDestination,
    QgsProcessingParameterNumber,
    QgsProcessingParameterBoolean,
)

from PyQt6.QtPdf import QPdfDocument
from PyQt6.QtCore import QSize, Qt
from PyQt6.QtGui import QImage, QPainter, QColor


class PdfToPngAlgorithm(QgsProcessingAlgorithm):

    INPUT_FOLDER = "INPUT_FOLDER"
    OUTPUT_FOLDER = "OUTPUT_FOLDER"

    DPI = "DPI"

    SKIP_FIRST = "SKIP_FIRST"
    SKIP_LAST = "SKIP_LAST"

    TRIM_BORDER = "TRIM_BORDER"
    TRIM_TOLERANCE = "TRIM_TOLERANCE"
    TRIM_STEP = "TRIM_STEP"

    RECT_WIDTH = "RECT_WIDTH"
    RECT_HEIGHT = "RECT_HEIGHT"

    def name(self):
        return "pdf_to_png"

    def displayName(self):
        return "PDF To PNG (Batch)"

    def group(self):
        return "PDF Tools"

    def groupId(self):
        return "pdf_tools"

    def createInstance(self):
        return PdfToPngAlgorithm()

    # --------------------------------------------------------------
    # FAST TRIM FUNCTIONS
    # --------------------------------------------------------------

    def is_row_white(self, img, y, tolerance=245, step=10):

        w = img.width()

        for x in range(0, w, step):

            c = QColor(img.pixel(x, y))

            if (
                c.red() < tolerance
                or c.green() < tolerance
                or c.blue() < tolerance
            ):
                return False

        return True

    def is_col_white(self, img, x, tolerance=245, step=10):

        h = img.height()

        for y in range(0, h, step):

            c = QColor(img.pixel(x, y))

            if (
                c.red() < tolerance
                or c.green() < tolerance
                or c.blue() < tolerance
            ):
                return False

        return True

    def trim_white_border(self, img, tolerance=245, step=10):

        w = img.width()
        h = img.height()

        top = 0

        while top < h and self.is_row_white(
            img,
            top,
            tolerance,
            step
        ):
            top += 1

        bottom = h - 1

        while bottom > top and self.is_row_white(
            img,
            bottom,
            tolerance,
            step
        ):
            bottom -= 1

        left = 0

        while left < w and self.is_col_white(
            img,
            left,
            tolerance,
            step
        ):
            left += 1

        right = w - 1

        while right > left and self.is_col_white(
            img,
            right,
            tolerance,
            step
        ):
            right -= 1

        if left >= right or top >= bottom:
            return img

        return img.copy(
            left,
            top,
            right - left + 1,
            bottom - top + 1
        )

    # --------------------------------------------------------------
    # PARAMETERS
    # --------------------------------------------------------------

    def initAlgorithm(self, config=None):

        self.addParameter(
            QgsProcessingParameterFolderDestination(
                self.INPUT_FOLDER,
                "PDF Folder"
            )
        )

        self.addParameter(
            QgsProcessingParameterFolderDestination(
                self.OUTPUT_FOLDER,
                "Output Folder"
            )
        )

        self.addParameter(
            QgsProcessingParameterNumber(
                self.DPI,
                "DPI",
                QgsProcessingParameterNumber.Integer,
                defaultValue=300
            )
        )

        self.addParameter(
            QgsProcessingParameterNumber(
                self.SKIP_FIRST,
                "Skip first pages",
                QgsProcessingParameterNumber.Integer,
                defaultValue=2
            )
        )

        self.addParameter(
            QgsProcessingParameterNumber(
                self.SKIP_LAST,
                "Skip last pages",
                QgsProcessingParameterNumber.Integer,
                defaultValue=5
            )
        )

        self.addParameter(
            QgsProcessingParameterBoolean(
                self.TRIM_BORDER,
                "Trim white border",
                defaultValue=True
            )
        )

        self.addParameter(
            QgsProcessingParameterNumber(
                self.TRIM_TOLERANCE,
                "Trim tolerance",
                QgsProcessingParameterNumber.Integer,
                defaultValue=245
            )
        )

        self.addParameter(
            QgsProcessingParameterNumber(
                self.TRIM_STEP,
                "Trim step",
                QgsProcessingParameterNumber.Integer,
                defaultValue=10
            )
        )

        self.addParameter(
            QgsProcessingParameterNumber(
                self.RECT_WIDTH,
                "Transparent rectangle width",
                QgsProcessingParameterNumber.Integer,
                defaultValue=1939
            )
        )

        self.addParameter(
            QgsProcessingParameterNumber(
                self.RECT_HEIGHT,
                "Transparent rectangle height",
                QgsProcessingParameterNumber.Integer,
                defaultValue=474
            )
        )

    # --------------------------------------------------------------
    # PROCESSING
    # --------------------------------------------------------------

    def processAlgorithm(self, parameters, context, feedback):

        input_folder = Path(
            self.parameterAsString(
                parameters,
                self.INPUT_FOLDER,
                context
            )
        )

        output_folder = Path(
            self.parameterAsString(
                parameters,
                self.OUTPUT_FOLDER,
                context
            )
        )

        output_folder.mkdir(
            parents=True,
            exist_ok=True
        )

        dpi = self.parameterAsInt(
            parameters,
            self.DPI,
            context
        )

        skip_first = self.parameterAsInt(
            parameters,
            self.SKIP_FIRST,
            context
        )

        skip_last = self.parameterAsInt(
            parameters,
            self.SKIP_LAST,
            context
        )

        trim_border = self.parameterAsBool(
            parameters,
            self.TRIM_BORDER,
            context
        )

        trim_tolerance = self.parameterAsInt(
            parameters,
            self.TRIM_TOLERANCE,
            context
        )

        trim_step = self.parameterAsInt(
            parameters,
            self.TRIM_STEP,
            context
        )

        rect_width = self.parameterAsInt(
            parameters,
            self.RECT_WIDTH,
            context
        )

        rect_height = self.parameterAsInt(
            parameters,
            self.RECT_HEIGHT,
            context
        )

        scale = dpi / 72.0

        pdf_files = sorted(
            input_folder.glob("*.pdf")
        )

        total = len(pdf_files)

        for idx, pdf_file in enumerate(pdf_files):

            if feedback.isCanceled():
                break

            feedback.pushInfo(
                f"Processing {pdf_file.name}"
            )

            pdf = QPdfDocument(None)

            result = pdf.load(str(pdf_file))

            if result != QPdfDocument.Error.None_:

                feedback.reportError(
                    f"Failed to load {pdf_file.name}"
                )

                continue

            page_count = pdf.pageCount()

            for page_num in range(
                skip_first,
                page_count - skip_last
            ):

                page_size = pdf.pagePointSize(page_num)

                width = int(
                    page_size.width() * scale
                )

                height = int(
                    page_size.height() * scale
                )

                rendered = pdf.render(
                    page_num,
                    QSize(width, height)
                )

                img = QImage(
                    width,
                    height,
                    QImage.Format.Format_ARGB32
                )

                img.fill(Qt.GlobalColor.white)

                painter = QPainter(img)
                painter.drawImage(
                    0,
                    0,
                    rendered
                )
                painter.end()

                if trim_border:

                    img = self.trim_white_border(
                        img,
                        trim_tolerance,
                        trim_step
                    )

                x = img.width() - rect_width
                y = img.height() - rect_height

                if x >= 0 and y >= 0:

                    painter = QPainter(img)

                    painter.setCompositionMode(
                        QPainter.CompositionMode.CompositionMode_Source
                    )

                    painter.fillRect(
                        x,
                        y,
                        rect_width,
                        rect_height,
                        QColor(0, 0, 0, 0)
                    )

                    painter.end()

                out_file = output_folder / (
                    f"{pdf_file.stem}_page_{page_num + 1:03d}.png"
                )

                img.save(
                    str(out_file),
                    "PNG"
                )

            feedback.setProgress(
                int((idx + 1) / total * 100)
            )

        return {}