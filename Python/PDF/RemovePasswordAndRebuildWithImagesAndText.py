#!/usr/bin/env python3
"""Remove the password from a PDF and rebuild it with only images and text.

The script does not clean the source file. It makes a new PDF from zero and
copies only two types of content into it:

* the pixels of each image, encoded again by this script, at the same
  position on the page;
* the text of each page (for example an OCR text layer), as invisible text
  that you can search, select and copy.

All other content of the source file stays out of the new file: JavaScript,
actions, links, forms, annotations, attached files, fonts, metadata, vector
graphics and all unknown objects.

Usage:
    pdf_sanitize.py INPUT.pdf [OUTPUT.pdf] [-p PASSWORD] [-r PERCENT]

Run "pdf_sanitize.py --help" or read README.md for all options.
"""

from __future__ import annotations

import argparse
import getpass
import io
import logging
import math
import os
import struct
import sys
import tempfile
import zlib
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import pikepdf
from pikepdf import Array, Dictionary, Name, Stream
from PIL import Image, ImageOps, JpegImagePlugin
from pdfminer.pdfdevice import PDFTextDevice
from pdfminer.pdfdocument import PDFDocument
from pdfminer.pdffont import PDFUnicodeNotDefined
from pdfminer.pdfinterp import PDFPageInterpreter, PDFResourceManager
from pdfminer.pdfpage import PDFPage
from pdfminer.pdfparser import PDFParser

log = logging.getLogger("pdf_sanitize")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_PASSWORD = 3

DEFAULT_MAX_IMAGE_PIXELS = 250_000_000
DECODED_CACHE_BYTES = 512 * 1024 * 1024
MAX_FORM_DEPTH = 12
MAX_PLACEMENTS_PER_PAGE = 100_000
MIN_SCALED_SIDE = 64
PNG_COMPRESS_LEVEL = 6

DEVICE_COLORSPACES = {"/DeviceGray", "/DeviceRGB", "/DeviceCMYK"}
PATH_PAINT_OPERATORS = {"S", "s", "f", "F", "f*", "B", "B*", "b", "b*", "sh"}
ACTION_TYPES = {
    "Launch", "URI", "SubmitForm", "ImportData", "GoToR", "GoToE", "ResetForm",
    "Rendition", "Sound", "Movie", "Hide", "SetOCGState", "RichMediaExecute",
    "GoTo3DView", "Named", "GoTo", "Thread", "Trans",
}

Matrix = tuple[float, float, float, float, float, float]
IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


class SanitizeError(Exception):
    """The script cannot make a safe output file."""


class WrongPasswordError(SanitizeError):
    """The password is missing or not correct."""


class ImageError(SanitizeError):
    """The script cannot decode one image."""


# ---------------------------------------------------------------------------
# Matrix helpers. A matrix (a, b, c, d, e, f) maps (x, y) to
# (a*x + c*y + e, b*x + d*y + f), as in the PDF specification.
# ---------------------------------------------------------------------------

def mat_mul(first: Matrix, then: Matrix) -> Matrix:
    """Return the matrix that applies `first` and then `then`."""
    a, b, c, d, e, f = first
    A, B, C, D, E, F = then
    return (
        a * A + b * C,
        a * B + b * D,
        c * A + d * C,
        c * B + d * D,
        e * A + f * C + E,
        e * B + f * D + F,
    )


def apply_pt(m: Matrix, x: float, y: float) -> tuple[float, float]:
    return (m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5])


def apply_vec(m: Matrix, x: float, y: float) -> tuple[float, float]:
    return (m[0] * x + m[2] * y, m[1] * x + m[3] * y)


def _to_matrix(values) -> Matrix | None:
    try:
        numbers = tuple(float(v) for v in values)
    except (TypeError, ValueError):
        return None
    if len(numbers) != 6 or not all(math.isfinite(v) for v in numbers):
        return None
    return numbers  # type: ignore[return-value]


def _num(value: float) -> str:
    """Format a number for a content stream."""
    if abs(value) < 1e-6:
        return "0"
    text = f"{value:.5f}".rstrip("0").rstrip(".")
    return text if text not in ("", "-0") else "0"


# ---------------------------------------------------------------------------
# Page geometry
# ---------------------------------------------------------------------------

@dataclass
class PageGeometry:
    """Size of the visible page and the map from PDF user space to it."""

    width: float
    height: float
    to_display: Matrix


def _inherited(page_obj, key: str):
    node = page_obj
    for _ in range(64):
        if not isinstance(node, Dictionary):
            return None
        if key in node:
            return node[key]
        node = node.get("/Parent")
    return None


def _rect(value) -> tuple[float, float, float, float] | None:
    try:
        x0, y0, x1, y1 = (float(v) for v in value)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
        return None
    rect = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
    if rect[2] - rect[0] <= 0 or rect[3] - rect[1] <= 0:
        return None
    return rect


def page_geometry(page_obj) -> PageGeometry:
    """Get the visible page box (CropBox inside MediaBox) and the rotation."""
    media = _rect(_inherited(page_obj, "/MediaBox")) or (0.0, 0.0, 612.0, 792.0)
    crop = _rect(_inherited(page_obj, "/CropBox")) or media
    box = _rect((max(crop[0], media[0]), max(crop[1], media[1]),
                 min(crop[2], media[2]), min(crop[3], media[3])))
    if box is None or not (crop[0] < media[2] and crop[2] > media[0]
                           and crop[1] < media[3] and crop[3] > media[1]):
        box = media
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    try:
        rotate = int(_inherited(page_obj, "/Rotate") or 0) % 360
    except (TypeError, ValueError):
        rotate = 0
    if rotate not in (0, 90, 180, 270):
        rotate = 0
    rotations = {
        0: (1.0, 0.0, 0.0, 1.0, 0.0, 0.0),
        90: (0.0, -1.0, 1.0, 0.0, 0.0, w),
        180: (-1.0, 0.0, 0.0, -1.0, w, h),
        270: (0.0, 1.0, -1.0, 0.0, h, 0.0),
    }
    shift = (1.0, 0.0, 0.0, 1.0, -x0, -y0)
    width, height = (h, w) if rotate in (90, 270) else (w, h)
    return PageGeometry(width, height, mat_mul(shift, rotations[rotate]))


# ---------------------------------------------------------------------------
# Image placements: walk the content streams and find every image.
# ---------------------------------------------------------------------------

@dataclass
class Placement:
    """One image drawn on a page."""

    key: tuple
    xobject: Stream | None
    matrix: Matrix
    fill: tuple[str, tuple[float, ...]] = ("g", (0.0,))
    error: str | None = None
    owner: pikepdf.Pdf | None = None  # keeps a scratch PDF open


def _copy_value(dst: pikepdf.Pdf, value):
    """Copy a PDF value into another PDF."""
    if isinstance(value, (Dictionary, Array, Stream)) and value.is_indirect:
        return dst.copy_foreign(value)
    if isinstance(value, Dictionary):
        return Dictionary({k: _copy_value(dst, v) for k, v in value.items()})
    if isinstance(value, Array):
        return Array([_copy_value(dst, v) for v in value])
    return value


def inline_to_xobject(inline, resources) -> tuple[Stream, pikepdf.Pdf]:
    """Make an image XObject (in a scratch PDF) from an inline image."""
    scratch = pikepdf.Pdf.new()
    xobj = scratch.make_stream(inline.read_raw_bytes())
    for key, value in inline.obj.items():
        xobj[key] = _copy_value(scratch, value)
    xobj.Type = Name.XObject
    xobj.Subtype = Name.Image
    colorspace = xobj.get("/ColorSpace")
    if isinstance(colorspace, Name) and str(colorspace) not in DEVICE_COLORSPACES:
        spaces = resources.get("/ColorSpace") if isinstance(resources, Dictionary) else None
        named = spaces.get(colorspace) if isinstance(spaces, Dictionary) else None
        if named is None:
            raise ImageError(f"inline image uses unknown color space {colorspace}")
        xobj.ColorSpace = _copy_value(scratch, named)
    return xobj, scratch


class ImageCollector:
    """Find all images on one page and the matrix that places each image."""

    def __init__(self, page_index: int):
        self.page_index = page_index
        self.placements: list[Placement] = []
        self.vector_ops = 0
        self.hidden = 0
        self._inline_count = 0
        self._width = 0.0
        self._height = 0.0

    def run(self, page: pikepdf.Page, geometry: PageGeometry) -> None:
        self._width, self._height = geometry.width, geometry.height
        resources = _inherited(page.obj, "/Resources")
        if not isinstance(resources, Dictionary):
            resources = Dictionary()
        try:
            instructions = pikepdf.parse_content_stream(page)
        except pikepdf.PdfError as exc:
            log.warning("Page %d: cannot read the page content (%s)", self.page_index + 1, exc)
            return
        self._walk(instructions, resources, geometry.to_display, ("g", (0.0,)), 0, frozenset())

    def _walk(self, instructions, resources, ctm: Matrix, fill, depth: int, active: frozenset) -> None:
        stack: list = []
        for operands, operator in instructions:
            op = str(operator)
            if op == "q":
                stack.append((ctm, fill))
            elif op == "Q":
                if stack:
                    ctm, fill = stack.pop()
            elif op == "cm":
                m = _to_matrix(operands)
                if m is not None:
                    ctm = mat_mul(m, ctm)
            elif op in ("g", "rg", "k"):
                values = _numbers(operands)
                if values is not None and len(values) == {"g": 1, "rg": 3, "k": 4}[op]:
                    fill = (op, values)
            elif op in ("sc", "scn"):
                values = _numbers(operands)
                if values is not None and len(values) in (1, 3, 4):
                    fill = ({1: "g", 3: "rg", 4: "k"}[len(values)], values)
            elif op == "cs":
                fill = ("g", (0.0,))
            elif op == "Do":
                self._do(operands, resources, ctm, fill, depth, active)
            elif op == "INLINE IMAGE":
                self._inline(operands[0], resources, ctm, fill)
            elif op in PATH_PAINT_OPERATORS:
                self.vector_ops += 1

    def _do(self, operands, resources, ctm, fill, depth, active) -> None:
        if not operands or not isinstance(operands[0], Name):
            return
        xobjects = resources.get("/XObject")
        xobj = xobjects.get(operands[0]) if isinstance(xobjects, Dictionary) else None
        if not isinstance(xobj, Stream):
            return
        subtype = xobj.get("/Subtype")
        if subtype == Name.Image:
            self._add(Placement(("x",) + tuple(xobj.objgen), xobj, ctm, fill))
        elif subtype == Name.Form:
            if depth >= MAX_FORM_DEPTH or xobj.objgen in active:
                log.warning("Page %d: form XObject nesting is too deep or loops, skipped",
                            self.page_index + 1)
                return
            form_matrix = _to_matrix(xobj.get("/Matrix", Array(IDENTITY))) or IDENTITY
            form_resources = xobj.get("/Resources")
            if not isinstance(form_resources, Dictionary):
                form_resources = resources
            try:
                instructions = pikepdf.parse_content_stream(xobj)
            except pikepdf.PdfError as exc:
                log.warning("Page %d: cannot read a form XObject (%s)", self.page_index + 1, exc)
                return
            self._walk(instructions, form_resources, mat_mul(form_matrix, ctm), fill,
                       depth + 1, active | {xobj.objgen})

    def _inline(self, inline, resources, ctm, fill) -> None:
        self._inline_count += 1
        key = ("i", self.page_index, self._inline_count)
        try:
            xobj, scratch = inline_to_xobject(inline, resources)
        except (ImageError, pikepdf.PdfError, ValueError, TypeError) as exc:
            self._add(Placement(key, None, ctm, fill, error=f"inline image: {exc}"))
            return
        self._add(Placement(key, xobj, ctm, fill, owner=scratch))

    def _add(self, placement: Placement) -> None:
        if not self._visible(placement.matrix):
            self.hidden += 1
            return
        if len(self.placements) >= MAX_PLACEMENTS_PER_PAGE:
            if len(self.placements) == MAX_PLACEMENTS_PER_PAGE:
                log.warning("Page %d: more than %d images, the rest is skipped",
                            self.page_index + 1, MAX_PLACEMENTS_PER_PAGE)
            self.hidden += 1
            return
        self.placements.append(placement)

    def _visible(self, m: Matrix) -> bool:
        if not all(math.isfinite(v) for v in m) or abs(m[0] * m[3] - m[1] * m[2]) < 1e-9:
            return False
        corners = [apply_pt(m, x, y) for x in (0, 1) for y in (0, 1)]
        xs = [p[0] for p in corners]
        ys = [p[1] for p in corners]
        return max(xs) > 0 and min(xs) < self._width and max(ys) > 0 and min(ys) < self._height


def _numbers(operands) -> tuple[float, ...] | None:
    values = []
    for value in operands:
        if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
            number = float(value)
            if not math.isfinite(number):
                return None
            values.append(min(max(number, 0.0), 1.0))
        else:
            return None
    return tuple(values)


# ---------------------------------------------------------------------------
# Text: read the text with pdfminer.six and group it into words.
# ---------------------------------------------------------------------------

@dataclass
class _Char:
    text: str
    ox: float
    oy: float
    ax: float
    ay: float
    hx: float
    hy: float

    @property
    def is_space(self) -> bool:
        return self.text.isspace()

    @property
    def height(self) -> float:
        return math.hypot(self.hx, self.hy)

    def direction(self) -> tuple[float, float]:
        length = math.hypot(self.ax, self.ay)
        if length > 1e-9:
            return (self.ax / length, self.ay / length)
        h = self.height
        if h > 1e-9:
            return (self.hy / h, -self.hx / h)
        return (1.0, 0.0)


@dataclass
class Word:
    """A word of the invisible text layer, in display space."""

    text: str
    ox: float
    oy: float
    ux: float
    uy: float
    hx: float
    hy: float
    length: float
    space: float = 0.0  # width of the trailing space, 0 if the line ends here

    @property
    def height(self) -> float:
        return math.hypot(self.hx, self.hy)


def _clean_text(text: str) -> str:
    out = []
    for ch in text:
        code = ord(ch)
        if code < 0x20 or 0x7F <= code < 0xA0:
            if ch in "\t\n\r":
                out.append(" ")
            continue
        if 0xD800 <= code <= 0xDFFF or code > 0xFFFF:
            out.append("�")
            continue
        out.append(ch)
    return "".join(out)


class _TextCollector(PDFTextDevice):
    """pdfminer device that records each character and its position."""

    def __init__(self, rsrcmgr):
        super().__init__(rsrcmgr)
        self.chars: list[_Char] = []
        self.visible_chars = 0
        self._render_mode = 0

    def reset(self) -> None:
        self.chars = []
        self.visible_chars = 0

    def render_string(self, textstate, seq, ncs, graphicstate):
        self._render_mode = textstate.render
        super().render_string(textstate, seq, ncs, graphicstate)

    def render_char(self, matrix, font, fontsize, scaling, rise, cid, ncs, graphicstate):
        try:
            adv = float(font.char_width(cid)) * fontsize * scaling
        except (TypeError, ValueError, KeyError):
            adv = 0.0
        try:
            text = font.to_unichr(cid)
        except (PDFUnicodeNotDefined, KeyError, ValueError, TypeError):
            text = ""
        text = _clean_text(text if isinstance(text, str) else "")
        if text:
            if font.is_vertical():
                self._add_vertical(matrix, font, fontsize, rise, cid, adv, text)
            else:
                ox, oy = apply_pt(matrix, 0, rise)
                ax, ay = apply_vec(matrix, adv, 0)
                hx, hy = apply_vec(matrix, 0, fontsize)
                self._append(_Char(text, ox, oy, ax, ay, hx, hy))
            if self._render_mode not in (3, 7) and not text.isspace():
                self.visible_chars += 1
        return adv

    def _add_vertical(self, matrix, font, fontsize, rise, cid, adv, text) -> None:
        try:
            vx, vy = font.char_disp(cid)
        except (TypeError, ValueError):
            vx, vy = None, 880
        vx = fontsize * 0.5 if vx is None else vx * fontsize * 0.001
        vy = (1000 - (vy or 0)) * fontsize * 0.001
        points = [apply_pt(matrix, x, y)
                  for x in (-vx, -vx + fontsize) for y in (vy + rise + adv, vy + rise)]
        x0 = min(p[0] for p in points)
        x1 = max(p[0] for p in points)
        y0 = min(p[1] for p in points)
        y1 = max(p[1] for p in points)
        self._append(_Char(text, x0, y0, x1 - x0, 0.0, 0.0, y1 - y0))

    def _append(self, char: _Char) -> None:
        values = (char.ox, char.oy, char.ax, char.ay, char.hx, char.hy)
        if all(math.isfinite(v) for v in values):
            self.chars.append(char)


class _DisplayInterpreter(PDFPageInterpreter):
    """Interpreter that uses our page matrix, so text and images agree."""

    def process_page_with_ctm(self, page, ctm: Matrix) -> None:
        self.device.begin_page(page, ctm)
        self.render_contents(page.resources, page.contents, ctm=ctm)
        self.device.end_page(page)


def _continues(prev: _Char, char: _Char) -> bool:
    """True if `char` follows `prev` in the same word."""
    hp = prev.height or 1.0
    up = prev.direction()
    uc = char.direction()
    if up[0] * uc[0] + up[1] * uc[1] < 0.95:
        return False
    if not 0.5 <= (char.height or hp) / hp <= 2.0:
        return False
    dx = char.ox - (prev.ox + prev.ax)
    dy = char.oy - (prev.oy + prev.ay)
    along = dx * up[0] + dy * up[1]
    across = up[0] * dy - up[1] * dx
    return abs(across) <= 0.3 * hp and -0.5 * hp <= along <= 0.2 * hp


def _make_word(chars: list[_Char]) -> Word | None:
    first, last = chars[0], chars[-1]
    ux, uy = first.direction()
    height = max(c.height for c in chars)
    if height < 1e-3:
        return None
    scale = height / (first.height or height)
    text = "".join(c.text for c in chars)
    ex, ey = last.ox + last.ax - first.ox, last.oy + last.ay - first.oy
    length = ex * ux + ey * uy
    units = len(text.encode("utf-16-be")) // 2
    if length < 0.05 * height:
        length = 0.5 * height * units
    return Word(text, first.ox, first.oy, ux, uy, first.hx * scale, first.hy * scale, length)


def _same_line(w1: Word, w2: Word) -> bool:
    if w1.ux * w2.ux + w1.uy * w2.uy < 0.95:
        return False
    dx, dy = w2.ox - w1.ox, w2.oy - w1.oy
    across = w1.ux * dy - w1.uy * dx
    along = dx * w1.ux + dy * w1.uy
    gap = along - w1.length
    return abs(across) <= 0.5 * w1.height and -0.5 * w1.height <= gap <= 6 * w1.height


def chars_to_words(chars: list[_Char]) -> list[Word]:
    """Group characters into words. A word gets a trailing space that fills
    the gap to the next word if the next word is on the same line."""
    groups: list[list[_Char]] = []
    current: list[_Char] = []
    for char in chars:
        if char.is_space:
            if current:
                groups.append(current)
                current = []
            continue
        if current and not _continues(current[-1], char):
            groups.append(current)
            current = []
        current.append(char)
    if current:
        groups.append(current)
    words = [w for w in (_make_word(g) for g in groups) if w is not None]
    for w1, w2 in zip(words, words[1:]):
        if _same_line(w1, w2):
            along = (w2.ox - w1.ox) * w1.ux + (w2.oy - w1.oy) * w1.uy
            w1.space = max(along - w1.length, 0.05 * w1.height)
    return words


@dataclass
class PageText:
    words: list[Word] = field(default_factory=list)
    visible_chars: int = 0
    error: str | None = None


def extract_text(pdf_bytes: bytes, geometries: list[PageGeometry]) -> list[PageText]:
    """Read the words of each page. Errors make that page text-free."""
    results: list[PageText] = []
    try:
        document = PDFDocument(PDFParser(io.BytesIO(pdf_bytes)))
        manager = PDFResourceManager(caching=True)
        device = _TextCollector(manager)
        interpreter = _DisplayInterpreter(manager, device)
        for index, page in enumerate(PDFPage.create_pages(document)):
            if index >= len(geometries):
                break
            device.reset()
            try:
                interpreter.process_page_with_ctm(page, geometries[index].to_display)
                results.append(PageText(chars_to_words(device.chars), device.visible_chars))
            except Exception as exc:  # pdfminer raises many exception types
                results.append(PageText(error=f"{type(exc).__name__}: {exc}"))
    except Exception as exc:  # pdfminer raises many exception types
        reason = f"{type(exc).__name__}: {exc}"
        log.warning("Cannot read the text of the document (%s)", reason)
        return [PageText(error=reason) for _ in geometries]
    while len(results) < len(geometries):
        results.append(PageText(error="the text parser did not find this page"))
    return results


# ---------------------------------------------------------------------------
# Image decoding and encoding
# ---------------------------------------------------------------------------

@dataclass
class DecodedImage:
    kind: str  # "image" or "stencil"
    pixels: Image.Image
    alpha: Image.Image | None = None
    jpeg_tables: dict | None = None
    jpeg_sampling: int = -1

    @property
    def nbytes(self) -> int:
        size = self.pixels.width * self.pixels.height * len(self.pixels.getbands())
        if self.alpha is not None:
            size += self.alpha.width * self.alpha.height
        return size


def _fresh(img: Image.Image) -> Image.Image:
    """Copy only the pixel data. No metadata, ICC profile or EXIF stays."""
    out = Image.frombytes(img.mode, img.size, img.tobytes())
    if img.mode == "P":
        out.putpalette(img.getpalette() or [])
    return out


def _normalize(img: Image.Image) -> tuple[Image.Image, Image.Image | None]:
    """Return (pixels, alpha) with pixels in mode 1, L, RGB, CMYK or P."""
    mode = img.mode
    if mode == "P" and ("transparency" in img.info
                        or (img.palette is not None and img.palette.mode == "RGBA")):
        img = img.convert("RGBA")
        mode = "RGBA"
    if mode in ("1", "L", "RGB", "CMYK", "P"):
        return _fresh(img), None
    if mode == "PA":
        img = img.convert("RGBA")
        mode = "RGBA"
    if "A" in img.getbands():
        alpha = _fresh(img.getchannel("A"))
        base = img.convert("L" if mode in ("LA", "La") else "RGB")
        return _fresh(base), alpha
    if mode.startswith("I;16"):
        img = img.convert("I").point(lambda v: v * (1 / 256))
        return _fresh(img.convert("L")), None
    if mode in ("I", "F"):
        return _fresh(img.convert("L")), None
    return _fresh(img.convert("RGB")), None


def _check_size(stream: Stream, max_pixels: int) -> None:
    try:
        width, height = int(stream.get("/Width", 0)), int(stream.get("/Height", 0))
    except (TypeError, ValueError) as exc:
        raise ImageError("image has no valid size") from exc
    if width <= 0 or height <= 0:
        raise ImageError("image has no valid size")
    if width * height > max_pixels:
        raise ImageError(f"image is too large ({width} x {height} pixels)")


def _decode_bilevel(stream: Stream) -> Image.Image:
    """Decode a stencil mask as a 1-bit image. Pixel 0 means 'paint'."""
    scratch = pikepdf.Pdf.new()
    tmp = scratch.copy_foreign(stream)
    for key in ("/ImageMask", "/SMask", "/Mask", "/ColorSpace", "/Intent", "/Alternates"):
        if key in tmp:
            del tmp[key]
    tmp.ColorSpace = Name.DeviceGray
    tmp.BitsPerComponent = 1
    img = pikepdf.PdfImage(tmp).as_pil_image()
    return _fresh(img if img.mode == "1" else img.convert("1"))


def _decode_error(exc: Exception) -> ImageError:
    if isinstance(exc, ImageError):
        return exc
    text = str(exc) or type(exc).__name__
    if "jbig2dec" in text:
        text += " (install the jbig2dec program to read JBIG2 images)"
    return ImageError(text)


def decode_image(xobject: Stream, max_pixels: int) -> DecodedImage:
    """Decode an image XObject to pixels."""
    _check_size(xobject, max_pixels)
    try:
        if bool(xobject.get("/ImageMask", False)):
            return DecodedImage("stencil", _decode_bilevel(xobject))
        source = pikepdf.PdfImage(xobject).as_pil_image()
        tables, sampling = None, -1
        if isinstance(source, JpegImagePlugin.JpegImageFile) and source.quantization:
            tables = {k: list(v) for k, v in source.quantization.items()}
            sampling = JpegImagePlugin.get_sampling(source)
        pixels, alpha = _normalize(source)
        smask = xobject.get("/SMask")
        mask = xobject.get("/Mask")
        if isinstance(smask, Stream):
            _check_size(smask, max_pixels)
            alpha = _fresh(pikepdf.PdfImage(smask).as_pil_image().convert("L"))
        elif isinstance(mask, Stream):
            _check_size(mask, max_pixels)
            alpha = ImageOps.invert(_decode_bilevel(mask).convert("L"))
        return DecodedImage("image", pixels, alpha, tables, sampling)
    except Exception as exc:  # pikepdf and Pillow raise many exception types
        raise _decode_error(exc) from exc


@dataclass(frozen=True)
class Compression:
    """quality None keeps the quality close to the source."""

    quality: int | None = None
    scale: float = 1.0

    def describe(self) -> str:
        if self.quality is None:
            return "kept close to the original"
        if self.scale >= 1.0:
            return f"JPEG quality {self.quality}, full resolution"
        return f"JPEG quality {self.quality}, {round(self.scale * 100)}% resolution"


BASELINE = Compression()
LEVELS: list[Compression] = [
    BASELINE,
    Compression(90), Compression(85), Compression(80), Compression(75),
    Compression(70), Compression(65), Compression(60), Compression(55),
    Compression(50), Compression(45), Compression(40),
    Compression(40, 0.85), Compression(40, 0.7), Compression(40, 0.6),
    Compression(35, 0.5), Compression(35, 0.4), Compression(30, 0.33),
    Compression(30, 0.25),
]


@dataclass
class EncodedStream:
    data: bytes
    params: dict


@dataclass
class EncodedImage:
    main: EncodedStream
    smask: EncodedStream | None = None

    @property
    def size(self) -> int:
        return len(self.main.data) + (len(self.smask.data) if self.smask else 0)

    def add_to(self, pdf: pikepdf.Pdf) -> Stream:
        stream = pdf.make_stream(self.main.data, **self.main.params)
        if self.smask is not None:
            stream.SMask = pdf.make_stream(self.smask.data, **self.smask.params)
        return stream


def _png_parts(img: Image.Image) -> tuple[bytes, int, int, bytes | None]:
    """Encode as PNG and return (IDAT data, bit depth, colors, palette)."""
    buf = io.BytesIO()
    img.save(buf, "PNG", compress_level=PNG_COMPRESS_LEVEL)
    data = buf.getvalue()
    pos = 8
    idat: list[bytes] = []
    palette = None
    depth = color_type = 0
    while pos + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            depth, color_type = body[8], body[9]
            if body[12] != 0:
                raise ValueError("interlaced PNG output is not supported")
        elif kind == b"PLTE":
            palette = body
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
    colors = {0: 1, 2: 3, 3: 1}.get(color_type)
    if colors is None:
        raise ValueError(f"unexpected PNG color type {color_type}")
    return b"".join(idat), depth, colors, palette


def encode_lossless(img: Image.Image) -> EncodedStream:
    """Flate with PNG predictors. CMYK uses plain Flate."""
    base = {"Type": Name.XObject, "Subtype": Name.Image,
            "Width": img.width, "Height": img.height}
    if img.mode == "CMYK":
        return EncodedStream(zlib.compress(img.tobytes(), PNG_COMPRESS_LEVEL), {
            **base, "ColorSpace": Name.DeviceCMYK, "BitsPerComponent": 8,
            "Filter": Name.FlateDecode})
    data, depth, colors, palette = _png_parts(img)
    if img.mode == "P":
        colorspace = Array([Name.Indexed, Name.DeviceRGB, len(palette or b"") // 3 - 1,
                            pikepdf.String(palette or b"")])
    elif img.mode == "RGB":
        colorspace = Name.DeviceRGB
    else:
        colorspace = Name.DeviceGray
    return EncodedStream(data, {
        **base, "ColorSpace": colorspace, "BitsPerComponent": depth,
        "Filter": Name.FlateDecode,
        "DecodeParms": Dictionary(Predictor=15, Colors=colors,
                                  BitsPerComponent=depth, Columns=img.width)})


def encode_jpeg(img: Image.Image, quality: int | None,
                tables: dict | None = None, sampling: int = -1) -> EncodedStream:
    options: dict = {"optimize": True}
    if quality is None and tables:
        options["qtables"] = tables
        if sampling >= 0 and img.mode == "RGB":
            options["subsampling"] = sampling
    else:
        options["quality"] = quality or 90
    buf = io.BytesIO()
    img.save(buf, "JPEG", **options)
    return EncodedStream(buf.getvalue(), {
        "Type": Name.XObject, "Subtype": Name.Image,
        "Width": img.width, "Height": img.height,
        "ColorSpace": Name.DeviceGray if img.mode == "L" else Name.DeviceRGB,
        "BitsPerComponent": 8, "Filter": Name.DCTDecode})


def _scale(img: Image.Image, factor: float) -> Image.Image:
    if factor >= 1.0:
        return img
    width, height = img.size
    new_size = (max(1, round(width * factor)), max(1, round(height * factor)))
    if min(new_size) < MIN_SCALED_SIDE or new_size == img.size:
        return img
    if img.mode == "1":
        gray = img.convert("L").resize(new_size, Image.Resampling.LANCZOS)
        return gray.point(lambda v: 255 if v >= 128 else 0).convert("1", dither=Image.Dither.NONE)
    if img.mode == "P":
        img = img.convert("RGB")
    return img.resize(new_size, Image.Resampling.LANCZOS)


def encode_image(decoded: DecodedImage, comp: Compression) -> EncodedImage:
    img = _scale(decoded.pixels, comp.scale)
    alpha = _scale(decoded.alpha, comp.scale) if decoded.alpha is not None else None
    if decoded.kind == "stencil":
        main = encode_lossless(img if img.mode == "1" else img.convert("1"))
        main.params.pop("ColorSpace", None)
        main.params["ImageMask"] = True
        return EncodedImage(main)
    if img.mode == "1":
        main = encode_lossless(img)
    elif comp.quality is None:
        if decoded.jpeg_tables and img.mode in ("L", "RGB") and img.size == decoded.pixels.size:
            try:
                main = encode_jpeg(img, None, decoded.jpeg_tables, decoded.jpeg_sampling)
            except (ValueError, OSError):
                main = encode_jpeg(img, 90)
        else:
            main = encode_lossless(img)
    else:
        lossy = img.convert("RGB") if img.mode in ("P", "CMYK") else img
        main = encode_jpeg(lossy, comp.quality)
    smask = encode_lossless(alpha) if alpha is not None else None
    return EncodedImage(main, smask)


# ---------------------------------------------------------------------------
# Invisible text font. A TrueType font with one empty glyph, like the
# "GlyphLessFont" of Tesseract. Every code maps to that glyph, and the
# ToUnicode map gives back the original characters.
# ---------------------------------------------------------------------------

def _table_checksum(data: bytes) -> int:
    data += b"\0" * (-len(data) % 4)
    return sum(struct.unpack(f">{len(data) // 4}I", data)) & 0xFFFFFFFF


def glyphless_font_program() -> bytes:
    """Build a minimal TrueType font with two empty glyphs, 500 units wide."""
    head = struct.pack(">IIIIHHqqhhhhHHhhh", 0x00010000, 0x00010000, 0, 0x5F0F3CF5,
                       0x000B, 1000, 0, 0, 0, 0, 0, 0, 0, 8, 2, 0, 0)
    hhea = struct.pack(">IhhhHhhhhhhhhhhhH", 0x00010000, 800, -200, 0, 500, 0, 0, 0,
                       1, 0, 0, 0, 0, 0, 0, 0, 2)
    maxp = struct.pack(">IHHHHHHHHHHHHHH", 0x00010000, 2, 0, 0, 0, 0, 2,
                       0, 0, 0, 0, 0, 0, 0, 0)
    hmtx = struct.pack(">HhHh", 500, 0, 500, 0)
    loca = struct.pack(">HHH", 0, 0, 0)
    glyf = b""
    # cmap: format 4, U+0020 maps to glyph 1.
    subtable = struct.pack(">HHHHHHH", 4, 32, 0, 4, 4, 1, 0)
    subtable += struct.pack(">HHH", 0x0020, 0xFFFF, 0)
    subtable += struct.pack(">HH", 0x0020, 0xFFFF)
    subtable += struct.pack(">hh", 1 - 0x20, 1)
    subtable += struct.pack(">HH", 0, 0)
    cmap = struct.pack(">HHHHI", 0, 1, 3, 1, 12) + subtable
    names = {1: "GlyphLessFont", 2: "Regular", 3: "GlyphLessFont", 4: "GlyphLessFont",
             5: "Version 1.0", 6: "GlyphLessFont"}
    records, strings = b"", b""
    for name_id, text in sorted(names.items()):
        encoded = text.encode("utf-16-be")
        records += struct.pack(">HHHHHH", 3, 1, 0x409, name_id, len(encoded), len(strings))
        strings += encoded
    name = struct.pack(">HHH", 0, len(names), 6 + 12 * len(names)) + records + strings
    os2 = struct.pack(">HhHHHhhhhhhhhhhh10sIIII4sHHHhhhHHIIhhHHH",
                      4, 500, 400, 5, 0, 650, 600, 0, 75, 650, 600, 0, 350, 50, 250, 0,
                      b"\0" * 10, 0, 0, 0, 0, b"NONE", 0x40, 0x20, 0x20,
                      800, -200, 0, 800, 200, 1, 0, 500, 700, 0, 0x20, 0)
    post = struct.pack(">IihhIIIII", 0x00030000, 0, -100, 50, 1, 0, 0, 0, 0)
    tables = {b"OS/2": os2, b"cmap": cmap, b"glyf": glyf, b"head": head, b"hhea": hhea,
              b"hmtx": hmtx, b"loca": loca, b"maxp": maxp, b"name": name, b"post": post}
    tags = sorted(tables)
    selector = int(math.log2(len(tags)))
    search_range = (2 ** selector) * 16
    directory = struct.pack(">IHHHH", 0x00010000, len(tags), search_range, selector,
                            len(tags) * 16 - search_range)
    offset = 12 + 16 * len(tags)
    body = b""
    head_offset = 0
    for tag in tags:
        data = tables[tag]
        if tag == b"head":
            head_offset = offset + len(body)
        directory += struct.pack(">4sIII", tag, _table_checksum(data), offset + len(body), len(data))
        body += data + b"\0" * (-len(data) % 4)
    font = bytearray(directory + body)
    adjustment = (0xB1B0AFBA - _table_checksum(bytes(font))) & 0xFFFFFFFF
    font[head_offset + 8:head_offset + 12] = struct.pack(">I", adjustment)
    return bytes(font)


def _to_unicode_cmap() -> bytes:
    lines = [
        "/CIDInit /ProcSet findresource begin",
        "12 dict begin",
        "begincmap",
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
        "/CMapName /Adobe-Identity-UCS def",
        "/CMapType 2 def",
        "1 begincodespacerange",
        "<0000> <FFFF>",
        "endcodespacerange",
    ]
    ranges = [f"<{hi:02X}00> <{hi:02X}FF> <{hi:02X}00>"
              for hi in range(256) if not 0xD8 <= hi <= 0xDF]
    for start in range(0, len(ranges), 100):
        chunk = ranges[start:start + 100]
        lines.append(f"{len(chunk)} beginbfrange")
        lines.extend(chunk)
        lines.append("endbfrange")
    lines += ["endcmap", "CMapName currentdict /CMap defineresource pop", "end", "end"]
    return ("\n".join(lines) + "\n").encode("ascii")


def add_glyphless_font(pdf: pikepdf.Pdf) -> Dictionary:
    program = glyphless_font_program()
    font_file = pdf.make_stream(zlib.compress(program, 9), Length1=len(program),
                                Filter=Name.FlateDecode)
    cid_to_gid = pdf.make_stream(zlib.compress(b"\x00\x01" * 65536, 9), Filter=Name.FlateDecode)
    descriptor = pdf.make_indirect(Dictionary(
        Type=Name.FontDescriptor, FontName=Name("/GlyphLessFont"), Flags=5,
        FontBBox=Array([0, -200, 500, 800]), ItalicAngle=0, Ascent=800, Descent=-200,
        CapHeight=700, StemV=80, FontFile2=font_file))
    cid_font = pdf.make_indirect(Dictionary(
        Type=Name.Font, Subtype=Name.CIDFontType2, BaseFont=Name("/GlyphLessFont"),
        CIDSystemInfo=Dictionary(Registry=pikepdf.String("Adobe"),
                                 Ordering=pikepdf.String("Identity"), Supplement=0),
        FontDescriptor=descriptor, DW=500, CIDToGIDMap=cid_to_gid))
    return pdf.make_indirect(Dictionary(
        Type=Name.Font, Subtype=Name.Type0, BaseFont=Name("/GlyphLessFont"),
        Encoding=Name("/Identity-H"), DescendantFonts=Array([cid_font]),
        ToUnicode=pdf.make_stream(_to_unicode_cmap())))


def text_operations(words: list[Word]) -> list[str]:
    """Content stream operators that draw the words as invisible text."""
    ops = ["BT", "3 Tr", "/F0 1 Tf"]

    def show(text: str, x: float, y: float, length: float, word: Word) -> None:
        encoded = text.encode("utf-16-be")
        units = len(encoded) // 2
        if units == 0 or length <= 0:
            return
        sx = length / (0.5 * units)
        tm = (word.ux * sx, word.uy * sx, word.hx, word.hy, x, y)
        if all(math.isfinite(v) for v in tm):
            ops.append(" ".join(_num(v) for v in tm) + f" Tm <{encoded.hex().upper()}> Tj")

    for word in words:
        show(word.text, word.ox, word.oy, word.length, word)
        if word.space > 0:
            show(" ", word.ox + word.ux * word.length, word.oy + word.uy * word.length,
                 word.space, word)
    ops.append("ET")
    return ops


# ---------------------------------------------------------------------------
# Risk report and output check
# ---------------------------------------------------------------------------

def scan_risks(pdf: pikepdf.Pdf) -> Counter:
    """Count the risky or removed elements in a PDF."""
    found: Counter = Counter()

    def visit(obj, depth: int) -> None:
        if depth > 32:
            return
        if isinstance(obj, Array):
            for item in obj:
                if isinstance(item, (Array, Dictionary, Stream)) and not item.is_indirect:
                    visit(item, depth + 1)
            return
        if not isinstance(obj, (Dictionary, Stream)):
            return
        keys = set(obj.keys())
        action = obj.get("/S")
        if "/JS" in keys or action == Name.JavaScript:
            found["JavaScript"] += 1
        elif isinstance(action, Name) and str(action)[1:] in ACTION_TYPES:
            found[f"{str(action)[1:]} action"] += 1
        for key, label in (("/OpenAction", "Open action"), ("/AA", "Additional actions"),
                           ("/AcroForm", "Form (AcroForm)"), ("/XFA", "XFA form"),
                           ("/EmbeddedFiles", "Embedded file list"),
                           ("/RichMediaContent", "Rich media"), ("/Outlines", "Bookmarks")):
            if key in keys:
                found[label] += 1
        kind = obj.get("/Type")
        subtype = obj.get("/Subtype")
        if kind == Name.EmbeddedFile:
            found["Embedded file"] += 1
        elif kind == Name.Font:
            found["Font"] += 1
        elif kind == Name.Metadata or subtype == Name.XML:
            found["XMP metadata"] += 1
        elif kind == Name.XObject and subtype == Name.Form:
            found["Form XObject"] += 1
        for value in obj.values():
            if isinstance(value, (Array, Dictionary, Stream)) and not value.is_indirect:
                visit(value, depth + 1)

    for obj in pdf.objects:
        visit(obj, 0)
    for page in pdf.pages:
        annots = page.obj.get("/Annots")
        if isinstance(annots, Array) and len(annots):
            found["Annotation"] += len(annots)
    if "/Info" in pdf.trailer:
        found["Document info"] += 1
    return found


ALLOWED_TYPES = {"/Catalog", "/Pages", "/Page", "/XObject", "/Font", "/FontDescriptor",
                 "/ObjStm", "/XRef"}
ALLOWED_TRAILER_KEYS = {"/Size", "/Root", "/ID", "/Type", "/W", "/Index", "/Filter",
                        "/DecodeParms", "/Length", "/Prev"}
ALLOWED_FILTERS = {"/FlateDecode", "/DCTDecode"}


def verify_clean(data: bytes) -> list[str]:
    """Check a built file against an allow-list. Return the problems."""
    problems: list[str] = []
    with pikepdf.open(io.BytesIO(data)) as pdf:
        if pdf.is_encrypted:
            problems.append("output is encrypted")
        extra = set(pdf.trailer.keys()) - ALLOWED_TRAILER_KEYS
        if extra:
            problems.append(f"unexpected trailer keys {sorted(extra)}")
        extra = set(pdf.Root.keys()) - {"/Type", "/Pages"}
        if extra:
            problems.append(f"unexpected catalog keys {sorted(extra)}")
        risks = scan_risks(pdf)
        risks.pop("Font", None)
        if risks:
            problems.append(f"risky elements found: {dict(risks)}")
        for obj in pdf.objects:
            if not isinstance(obj, (Dictionary, Stream)):
                continue
            kind = obj.get("/Type")
            if kind is not None and str(kind) not in ALLOWED_TYPES:
                problems.append(f"object type {kind} is not allowed")
            if kind == Name.XObject and obj.get("/Subtype") != Name.Image:
                problems.append("only image XObjects are allowed")
            if kind == Name.Font and obj.get("/BaseFont") != Name("/GlyphLessFont"):
                problems.append("unexpected font")
            if isinstance(obj, Stream) and "/Filter" in obj:
                filters = obj.Filter if isinstance(obj.Filter, Array) else [obj.Filter]
                if any(str(f) not in ALLOWED_FILTERS for f in filters):
                    problems.append(f"filter {list(filters)} is not allowed")
        for page in pdf.pages:
            extra = set(page.obj.keys()) - {"/Type", "/Parent", "/MediaBox", "/Resources", "/Contents"}
            if extra:
                problems.append(f"unexpected page keys {sorted(extra)}")
            extra = set(page.obj.Resources.keys()) - {"/XObject", "/Font"}
            if extra:
                problems.append(f"unexpected resource keys {sorted(extra)}")
    return problems


# ---------------------------------------------------------------------------
# Document model and builder
# ---------------------------------------------------------------------------

@dataclass
class PageModel:
    geometry: PageGeometry
    placements: list[Placement]
    text: PageText
    vector_ops: int = 0
    hidden_images: int = 0


@dataclass
class BuildResult:
    data: bytes
    compression: Compression
    images: int = 0
    unique_images: int = 0
    words: int = 0
    skipped: list[str] = field(default_factory=list)


class Builder:
    """Build the new PDF from the page models."""

    def __init__(self, pages: list[PageModel], max_pixels: int, skip_broken: bool):
        self.pages = pages
        self.max_pixels = max_pixels
        self.skip_broken = skip_broken
        self._decoded: dict[tuple, DecodedImage] = {}
        self._decoded_bytes = 0
        self._broken: dict[tuple, str] = {}
        self._baseline_size: dict[tuple, int] = {}

    def _decode(self, placement: Placement) -> DecodedImage:
        if placement.key in self._broken:
            raise ImageError(self._broken[placement.key])
        cached = self._decoded.get(placement.key)
        if cached is not None:
            return cached
        try:
            if placement.error or placement.xobject is None:
                raise ImageError(placement.error or "image is missing")
            decoded = decode_image(placement.xobject, self.max_pixels)
        except ImageError as exc:
            self._broken[placement.key] = str(exc)
            raise
        if self._decoded_bytes + decoded.nbytes <= DECODED_CACHE_BYTES:
            self._decoded[placement.key] = decoded
            self._decoded_bytes += decoded.nbytes
        return decoded

    def _encode(self, placement: Placement, comp: Compression) -> tuple[EncodedImage, str]:
        decoded = self._decode(placement)
        encoded = encode_image(decoded, comp)
        if comp == BASELINE:
            self._baseline_size[placement.key] = encoded.size
        else:
            baseline = self._baseline_size.get(placement.key)
            if baseline is not None and encoded.size >= baseline:
                encoded = encode_image(decoded, BASELINE)
        return encoded, decoded.kind

    def build(self, comp: Compression) -> BuildResult:
        out = pikepdf.Pdf.new()
        result = BuildResult(b"", comp)
        font = None
        refs: dict[tuple, tuple[Stream, str]] = {}
        for page_no, page in enumerate(self.pages, start=1):
            xobjects = Dictionary()
            names: dict[tuple, Name] = {}
            ops: list[str] = []
            for placement in page.placements:
                if placement.key not in refs:
                    try:
                        encoded, kind = self._encode(placement, comp)
                    except ImageError as exc:
                        message = f"Page {page_no}: image skipped ({exc})"
                        if not self.skip_broken:
                            raise SanitizeError(
                                f"Page {page_no}: cannot read an image ({exc}). "
                                "Use --skip-broken-images to continue without it.") from exc
                        if message not in result.skipped:
                            result.skipped.append(message)
                        continue
                    refs[placement.key] = (encoded.add_to(out), kind)
                stream, kind = refs[placement.key]
                if placement.key not in names:
                    names[placement.key] = Name(f"/Im{len(names)}")
                    xobjects[names[placement.key]] = stream
                ops.append("q")
                if kind == "stencil":
                    op, values = placement.fill
                    ops.append(" ".join(_num(v) for v in values) + f" {op}")
                ops.append(" ".join(_num(v) for v in placement.matrix)
                           + f" cm {names[placement.key]} Do Q")
                result.images += 1
            resources = Dictionary()
            if len(xobjects):
                resources.XObject = xobjects
            if page.text.words:
                if font is None:
                    font = add_glyphless_font(out)
                resources.Font = Dictionary(F0=font)
                ops.extend(text_operations(page.text.words))
                result.words += len(page.text.words)
            page_dict = Dictionary(
                Type=Name.Page,
                MediaBox=Array([0, 0, round(page.geometry.width, 4), round(page.geometry.height, 4)]),
                Resources=resources,
                Contents=out.make_stream(("\n".join(ops) + "\n").encode("ascii")))
            out.pages.append(pikepdf.Page(out.make_indirect(page_dict)))
        result.unique_images = len(refs)
        buf = io.BytesIO()
        out.save(buf, compress_streams=True,
                 stream_decode_level=pikepdf.StreamDecodeLevel.none,
                 object_stream_mode=pikepdf.ObjectStreamMode.generate,
                 deterministic_id=True)
        result.data = buf.getvalue()
        return result


# ---------------------------------------------------------------------------
# Main steps
# ---------------------------------------------------------------------------

def open_pdf(path: Path, password: str | None) -> pikepdf.Pdf:
    try:
        return pikepdf.open(path, password=password or "")
    except pikepdf.PasswordError as exc:
        if password:
            raise WrongPasswordError("the password is not correct") from exc
        raise WrongPasswordError("the file needs a password (use -p PASSWORD)") from exc
    except pikepdf.PdfError as exc:
        raise SanitizeError(f"cannot open the PDF ({exc})") from exc


def analyze(pdf: pikepdf.Pdf) -> list[PageModel]:
    """Find the images and the words of every page."""
    geometries = [page_geometry(page.obj) for page in pdf.pages]
    buf = io.BytesIO()
    pdf.save(buf, encryption=False)
    texts = extract_text(buf.getvalue(), geometries)
    models = []
    for index, page in enumerate(pdf.pages):
        collector = ImageCollector(index)
        collector.run(page, geometries[index])
        models.append(PageModel(geometries[index], collector.placements, texts[index],
                                collector.vector_ops, collector.hidden))
    return models


def choose_output(builder: Builder, input_size: int, reduce_percent: float | None) -> tuple[BuildResult, bool]:
    """Build the output. With reduce_percent, find the lightest compression
    that makes the file small enough. Return (result, target reached)."""
    result = builder.build(BASELINE)
    if reduce_percent is None:
        return result, True
    target = int(input_size * (100 - reduce_percent) / 100)
    log.info("Target size: %s or less", human_size(target))
    log.info("Try: images %s -> %s", BASELINE.describe(), human_size(len(result.data)))
    if len(result.data) <= target or result.unique_images == 0:
        return result, len(result.data) <= target
    best = builder.build(LEVELS[-1])
    log.info("Try: images %s -> %s", LEVELS[-1].describe(), human_size(len(best.data)))
    if len(best.data) > target:
        return best, False
    low, high = 1, len(LEVELS) - 1
    while low < high:
        middle = (low + high) // 2
        probe = builder.build(LEVELS[middle])
        log.info("Try: images %s -> %s", LEVELS[middle].describe(), human_size(len(probe.data)))
        if len(probe.data) <= target:
            high, best = middle, probe
        else:
            low = middle + 1
    return best, True


def human_size(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


@dataclass
class Report:
    input_path: Path
    output_path: Path
    input_size: int
    output_size: int
    encrypted: bool
    pages: int
    build: BuildResult
    removed: Counter
    target_reached: bool
    reduce_percent: float | None
    warnings: list[str] = field(default_factory=list)

    def text(self) -> str:
        change = (self.output_size - self.input_size) / self.input_size * 100 if self.input_size else 0
        lines = [
            f"Input:   {self.input_path} ({human_size(self.input_size)}"
            f"{', encrypted' if self.encrypted else ''})",
            f"Output:  {self.output_path} ({human_size(self.output_size)}, {change:+.1f}%)",
            f"Kept:    {_plural(self.pages, 'page')}, {_plural(self.build.images, 'image')} "
            f"({self.build.unique_images} unique), {_plural(self.build.words, 'word')} of text",
            f"Images:  {self.build.compression.describe()}",
        ]
        if self.removed:
            items = ", ".join(f"{name} ({count})" for name, count in sorted(self.removed.items()))
            lines.append(f"Removed: {items}")
        else:
            lines.append("Removed: no risky elements found")
        if self.reduce_percent is not None and not self.target_reached:
            lines.append(f"Note:    the output is not {self.reduce_percent:g}% smaller. "
                         "This is the smallest file the script can make.")
        return "\n".join(lines)


def sanitize(input_path: Path, output_path: Path, password: str | None = None,
             reduce_percent: float | None = None, skip_broken: bool = False,
             max_pixels: int = DEFAULT_MAX_IMAGE_PIXELS) -> Report:
    """Make a clean copy of input_path at output_path."""
    if input_path.resolve() == output_path.resolve():
        raise SanitizeError("the output file must not be the input file")
    input_size = input_path.stat().st_size
    with open_pdf(input_path, password) as pdf:
        encrypted = pdf.is_encrypted
        removed = scan_risks(pdf)
        pages = analyze(pdf)
        warnings: list[str] = []
        vector_ops = sum(p.vector_ops for p in pages)
        if vector_ops:
            removed["Vector drawing operation"] += vector_ops
        for number, page in enumerate(pages, start=1):
            if page.text.error:
                warnings.append(f"Page {number}: text not kept ({page.text.error})")
            if page.text.visible_chars:
                warnings.append(f"Page {number}: {page.text.visible_chars} characters of visible "
                                "text are kept only as invisible text")
            if page.hidden_images:
                removed["Image outside the page"] += page.hidden_images
        builder = Builder(pages, max_pixels, skip_broken)
        result, reached = choose_output(builder, input_size, reduce_percent)
    warnings.extend(result.skipped)
    problems = verify_clean(result.data)
    if problems:
        raise SanitizeError("output check failed: " + "; ".join(problems))
    _write_private(output_path, result.data)
    return Report(input_path, output_path, input_size, len(result.data), encrypted,
                  len(pages), result, removed, reached, reduce_percent, warnings)


def _write_private(path: Path, data: bytes) -> None:
    """Write the file atomically, readable only by the owner."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(prefix=".pdf_sanitize_", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as tmp:
            tmp.write(data)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _percent(value: str) -> float:
    try:
        number = float(value.rstrip("%"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("use a number, for example 40") from exc
    if not 0 < number < 100:
        raise argparse.ArgumentTypeError("use a number between 0 and 100 (not included)")
    return number


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="pdf_sanitize.py",
        description="Remove the password from a PDF and rebuild it with only images and "
                    "invisible OCR text. All other content (JavaScript, actions, links, "
                    "forms, annotations, attached files, fonts, metadata) is removed.")
    parser.add_argument("input", type=Path, help="PDF file to clean")
    parser.add_argument("output", type=Path, nargs="?",
                        help="output file (default: INPUT_clean.pdf next to the input)")
    parser.add_argument("-p", "--password",
                        help="password of the input file. You can also set PDF_PASSWORD. "
                             "If the file needs a password and you give none, the script asks for it.")
    parser.add_argument("-r", "--reduce", type=_percent, metavar="PERCENT",
                        help="make the output at least PERCENT smaller than the input file. "
                             "The script uses JPEG compression and, if necessary, lower image "
                             "resolution. It uses the lightest setting that is sufficient.")
    parser.add_argument("--skip-broken-images", action="store_true",
                        help="continue without images that the script cannot read")
    parser.add_argument("--max-image-pixels", type=int, default=DEFAULT_MAX_IMAGE_PIXELS,
                        metavar="N", help=f"refuse larger images (default {DEFAULT_MAX_IMAGE_PIXELS})")
    parser.add_argument("-q", "--quiet", action="store_true", help="show only errors")
    parser.add_argument("-v", "--verbose", action="store_true", help="show details for errors")
    args = parser.parse_args(argv)
    if args.output is None:
        args.output = args.input.with_name(f"{args.input.stem}_clean.pdf")
    if args.max_image_pixels <= 0:
        parser.error("--max-image-pixels must be more than 0")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.ERROR if args.quiet else logging.INFO,
                        format="%(levelname)s: %(message)s", stream=sys.stderr)
    logging.getLogger("pdfminer").setLevel(logging.ERROR)
    Image.MAX_IMAGE_PIXELS = args.max_image_pixels
    password = args.password if args.password is not None else os.environ.get("PDF_PASSWORD")
    if not args.input.is_file():
        log.error("Input file not found: %s", args.input)
        return EXIT_USAGE
    for attempt in range(2):
        try:
            report = sanitize(args.input, args.output, password, args.reduce,
                              args.skip_broken_images, args.max_image_pixels)
            break
        except WrongPasswordError as exc:
            if attempt == 0 and not password and sys.stdin.isatty():
                password = getpass.getpass(f"Password for {args.input}: ")
                continue
            log.error("Cannot open %s: %s", args.input, exc)
            return EXIT_PASSWORD
        except SanitizeError as exc:
            log.error("%s", exc)
            return EXIT_ERROR
        except Exception as exc:  # report every unexpected failure
            log.error("Unexpected error: %s: %s", type(exc).__name__, exc,
                      exc_info=args.verbose)
            return EXIT_ERROR
    else:
        return EXIT_PASSWORD
    for warning in report.warnings:
        log.warning("%s", warning)
    if not args.quiet:
        print(report.text())
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
