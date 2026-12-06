r"""
QGIS Python-console script: crop + georeference Netze BW "Netzauskunft" PDF pages.

For every PDF page it
  1. reads the corner coordinates printed on the sheet (lower-left / upper-right, EPSG:4647),
  2. finds the map frame (the smallest drawn rectangle around the corner labels; if there is none,
     it is detected from the rendered image as the long straight dark lines),
  3. renders the page, making everything outside the frame transparent (page size unchanged),
  4. writes an RGBA GeoTIFF in EPSG:4647 and adds it to the QGIS project.

Georeferencing: the map is scaled to 1:SCALE (0.1764 m per PDF point at 1:500), its lower-left frame corner is
pinned to the printed lower-left coordinate, and it is rotated about that corner so that the upper-right
frame corner lands on the printed upper-right coordinate (rotation 0 when the sheet is north-up).
"""
import os, re, math
import numpy as np
import pymupdf as fitz          # on old PyMuPDF versions: import fitz
from osgeo import gdal, osr

# ------------------------- settings -------------------------
EPSG       = 4647
DPI        = 300
SCALE      = 500       # print scale 1:SCALE (maps are rendered at 1:500)
CROP_MARGIN_PT = 0.5   # extra crop inside the frame line, in PDF points (1 pt = 0.35 mm); raise it if a hairline remains
ADD_TO_QGIS = True
# ------------------------------------------------------------

COORD_RE = re.compile(r'\b(\d{7,8})[.,](\d{2})\b')


def read_corners(page):
    """Lower-left / upper-right corner from the numbers printed on the sheet."""
    nums = {m.group(0) for m in COORD_RE.finditer(page.get_text("text"))}
    east, north = [], []
    for s in nums:
        v = float(s.replace(",", "."))
        (east if len(s.split(",")[0].split(".")[0]) == 8 else north).append(v)
    if len(east) < 2 or len(north) < 2:
        raise ValueError("corner coordinates not found on page %d" % (page.number + 1))
    return min(east), min(north), max(east), max(north)      # xmin, ymin, xmax, ymax


def sheet_label(page):
    """Text line after the last coordinate (e.g. Strom, FTTX, Gas+KKS)."""
    lines = [l.strip() for l in page.get_text("text").splitlines()]
    idx = [i for i, l in enumerate(lines) if COORD_RE.fullmatch(l)]
    label = lines[idx[-1] + 1] if idx and idx[-1] + 1 < len(lines) else ""
    return re.sub(r'[^A-Za-z0-9]+', '_', label).strip('_') or "page%d" % (page.number + 1)


def find_frame(page):
    """Map frame as (rect in PDF points, line width). Vector method first, pixel method as fallback."""
    page_area = page.rect.width * page.rect.height
    labels = [fitz.Rect(w[:4]) for w in page.get_text("words") if COORD_RE.fullmatch(w[4])]
    if labels:
        need = labels[0]
        for r in labels[1:]:
            need |= r                                   # box around all four corner labels
        need = fitz.Rect(need.x0 + 3, need.y0 + 3, need.x1 - 3, need.y1 - 3)   # tolerate labels poking out a bit
        best, best_w = None, 0.0
        for d in page.get_drawings():
            r = d["rect"]
            if r.width * r.height < 0.3 * page_area or not r.contains(need):
                continue                                # too small / does not enclose the labels
            if best is None or r.width * r.height < best.width * best.height:
                best, best_w = r, (d.get("width") or 0.0)   # smallest enclosing rectangle = map frame
        if best is not None and best.width * best.height < 0.995 * page_area:
            return best, best_w
    print("  page %d: no vector frame, using image-based detection" % (page.number + 1))
    return find_frame_by_pixels(page), 1.0


def _longest_runs(mask):
    """Per column of a boolean array: (length, start, end) of the longest run of True."""
    n = mask.shape[1]
    length, start, end = np.zeros(n, int), np.zeros(n, int), np.zeros(n, int)
    for c in range(n):
        d = np.diff(np.concatenate(([0], mask[:, c].view(np.int8), [0])))
        st, en = np.where(d == 1)[0], np.where(d == -1)[0]
        if len(st):
            i = (en - st).argmax()
            length[c], start[c], end[c] = en[i] - st[i], st[i], en[i]
    return length, start, end


def find_frame_by_pixels(page, dpi=200):
    """Frame = the long straight dark vertical lines (longer than half the page, not the page border)
    plus the dark horizontal lines that join them at top and bottom."""
    z = dpi / 72.0
    pix = page.get_pixmap(matrix=fitz.Matrix(z, z), colorspace=fitz.csGRAY, alpha=False)
    g = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    dark = g < 110
    h, w = dark.shape
    vl, vs, ve = _longest_runs(dark)
    cols = np.where((vl > 0.5 * h) & (vl < 0.97 * h))[0]
    if len(cols) == 0 or cols.max() - cols.min() < 0.3 * w:
        raise ValueError("map frame not found on page %d (neither vector nor image method)" % (page.number + 1))
    x0, x1 = cols.min(), cols.max() + 1
    ytop, ybot = int(np.median(vs[cols])), int(np.median(ve[cols]))     # where the vertical lines end
    # horizontal lines: rows that are dark across (almost) the whole width between the vertical lines
    span = dark[:, x0:x1].mean(axis=1)
    rows = np.where(span > 0.9)[0]
    rows = rows[(rows > ytop - 0.01 * h) & (rows < ybot + 0.01 * h)]
    if len(rows) == 0 or rows.max() - rows.min() < 0.3 * h:
        raise ValueError("map frame not found on page %d (horizontal lines missing)" % (page.number + 1))
    y0, y1 = rows.min(), rows.max() + 1
    lw = 1.0 * z                              # ~1 pt line: move from the outer edge to the line centre
    return fitz.Rect((x0 + lw / 2) / z, (y0 + lw / 2) / z, (x1 - lw / 2) / z, (y1 - lw / 2) / z)


def process_page(page, stem, out_root):
    xmin, ymin, xmax, ymax = read_corners(page)
    frame, line_w = find_frame(page)

    # render page (RGB on white), then make everything outside the frame transparent
    pix = fitz.Pixmap(page.get_pixmap(matrix=fitz.Matrix(DPI / 72, DPI / 72), alpha=False))
    w, h = pix.width, pix.height
    rgb = np.frombuffer(pix.samples, dtype=np.uint8).reshape(h, w, pix.n)[:, :, :3]
    sx, sy = w / page.rect.width, h / page.rect.height          # pixels per PDF point
    c0, c1 = int(round(frame.x0 * sx)), int(round(frame.x1 * sx))
    r0, r1 = int(round(frame.y0 * sy)), int(round(frame.y1 * sy))
    inset = line_w / 2 + CROP_MARGIN_PT                          # hide the frame line itself
    a0, a1 = int(np.ceil((frame.x0 + inset) * sx)), int(np.floor((frame.x1 - inset) * sx))
    b0, b1 = int(np.ceil((frame.y0 + inset) * sy)), int(np.floor((frame.y1 - inset) * sy))
    alpha = np.zeros((h, w), dtype=np.uint8)
    alpha[b0:b1, a0:a1] = 255                                    # georeferencing below still uses the true frame

    # geotransform: scale, pin lower-left frame corner, rotate so the upper-right corner hits its printed coordinate
    p = 0.0254 / 72.0 * SCALE / sx                                # metres per output pixel at 1:SCALE
    dE, dN = xmax - xmin, ymax - ymin                             # printed diagonal (ground)
    theta = math.atan2(dN, dE) - math.atan2(r1 - r0, c1 - c0)     # ground angle minus page angle of the diagonal
    ct, st = math.cos(theta), math.sin(theta)
    ulx = xmin - p * ct * c0 - p * st * r1                        # pixel (0,0) in ground coordinates
    uly = ymin - p * st * c0 + p * ct * r1
    gt = (ulx, p * ct, p * st, uly, p * st, -p * ct)
    diag_map = p * math.hypot(c1 - c0, r1 - r0)
    if abs(diag_map / math.hypot(dE, dN) - 1) > 0.005:
        print("  WARNING: diagonal at 1:%d is %.2f m but printed corners are %.2f m apart" % (SCALE, diag_map, math.hypot(dE, dN)))
    print("  rotation %.3f deg" % math.degrees(theta))

    label = sheet_label(page)
    out_dir = os.path.join(out_root, label)
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, "%s_p%d.tif" % (stem, page.number + 1))
    ds = gdal.GetDriverByName("GTiff").Create(
        out, w, h, 4, gdal.GDT_Byte, ["COMPRESS=DEFLATE", "TILED=YES", "ALPHA=YES"])
    ds.SetGeoTransform(gt)
    srs = osr.SpatialReference(); srs.ImportFromEPSG(EPSG)
    ds.SetProjection(srs.ExportToWkt())
    for i in range(3):
        ds.GetRasterBand(i + 1).WriteArray(rgb[:, :, i])
    ds.GetRasterBand(4).WriteArray(alpha)
    ds.GetRasterBand(4).SetColorInterpretation(gdal.GCI_AlphaBand)
    ds.FlushCache(); ds = None
    print("p%d  frame %s  ->  E %.2f-%.2f  N %.2f-%.2f  |  %s"
          % (page.number + 1, tuple(round(v, 1) for v in frame), xmin, xmax, ymin, ymax, out))
    return label, out


from qgis.PyQt.QtWidgets import QFileDialog
from qgis.utils import iface

pdf_paths, _ = QFileDialog.getOpenFileNames(
    iface.mainWindow(), "Select Netzauskunft PDF(s)", "", "PDF files (*.pdf)")
out_root = ""
if pdf_paths:
    out_root = QFileDialog.getExistingDirectory(
        iface.mainWindow(), "Select output folder (one subfolder per sheet type)",
        os.path.dirname(pdf_paths[0]))

results = []                                   # (sheet type, tif path)
for pdf_path in (pdf_paths if out_root else []):
    stem = os.path.splitext(os.path.basename(pdf_path))[0]
    try:
        doc = fitz.open(pdf_path)
        results += [process_page(p, stem, out_root) for p in doc]
    except Exception as e:                     # keep going with the other PDFs
        print("FAILED %s: %s" % (pdf_path, e))
if not results:
    print("Nothing processed.")

if ADD_TO_QGIS and results:
    from qgis.core import QgsProject, QgsRasterLayer, QgsCoordinateReferenceSystem
    proj = QgsProject.instance()
    root = proj.layerTreeRoot()
    loaded = {os.path.normcase(os.path.normpath(l.source())) for l in proj.mapLayers().values()}
    for label, path in results:
        if os.path.normcase(os.path.normpath(path)) in loaded:
            continue                           # re-run: file was overwritten, layer already in project
        group = root.findGroup(label) or root.insertGroup(0, label)
        lyr = QgsRasterLayer(path, os.path.splitext(os.path.basename(path))[0])
        lyr.setCrs(QgsCoordinateReferenceSystem("EPSG:%d" % EPSG))
        if lyr.isValid():
            proj.addMapLayer(lyr, False)
            group.addLayer(lyr)
        else:
            print("could not load", path)
