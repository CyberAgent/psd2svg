"""Read optional Photoshop composition records from document-level Txt2."""

import math
import unicodedata
from dataclasses import replace

from psd_tools import PSDImage
from psd_tools.api.layers import TypeLayer
from psd_tools.constants import Tag
from psd_tools.psd.engine_data import List as EngineList

from psd2svg.core.glyph_metrics import GLYPH_ADVANCES
from psd2svg.core.typesetting import (
    FontBaseline,
    FontCaps,
    Justification,
    Paragraph,
    ShapeType,
    Span,
    StyleSheet,
    TypeSetting,
    WritingDirection,
)


def saved_lines(
    psd: PSDImage, layer: TypeLayer, setting: TypeSetting
) -> EngineList | None:
    """Find a single matching horizontal frame. Numeric keys are inferred."""
    if (
        psd.tagged_blocks is None
        or setting.writing_direction != WritingDirection.HORIZONTAL_TB
        or setting.has_warp()
    ):
        return None
    try:
        data = psd.tagged_blocks.get_data(Tag.TEXT_ENGINE_DATA)
        if data is None:
            return None
        index = int(layer._data.text_data[b"TextIndex"])
        if index < 0:
            return None
        story = data["1"]["1"][index]
        text = setting.text
        if story["0"]["0"].value != text or "\x03" in text:
            return None
        # Txt2 offsets count UTF-16 units. Require Python indices to agree.
        if not text or max(text) > "\uffff":
            return None
        (frame,) = story["1"]["2"]
        for kind in ("PC", "F", "R"):
            if frame["99"] != kind:
                return None
            (frame,) = frame["6"]
        if frame["99"] != "R":
            return None
        if setting.shape_type == ShapeType.BOUNDING_BOX:
            left, top, right, bottom = map(float, frame["1"])
            bounds = setting.box_bounds
            if not (
                math.isclose(right - left, bounds.width, abs_tol=0.01)
                and math.isclose(bottom - top, bounds.height, abs_tol=0.01)
            ):
                return None
        return frame["6"]
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        return None


_OPTICAL_KERNING = 2
_OPENING_BRACKETS = frozenset("「『（【〈《〔［｛")
_FIXED_PUNCTUATION = _OPENING_BRACKETS | frozenset("」』）】〉》〕］｝。、・：；，．")
_JAPANESE_PUNCTUATION = _FIXED_PUNCTUATION | frozenset("！？“”‘’")


def _style_runs(
    psd: PSDImage, layer: TypeLayer, setting: TypeSetting
) -> EngineList | None:
    """Only use Txt2 style runs from a story matching the layer text."""
    if psd.tagged_blocks is None:
        return None
    try:
        data = psd.tagged_blocks.get_data(Tag.TEXT_ENGINE_DATA)
        index = int(layer._data.text_data[b"TextIndex"])
        if data is None or index < 0:
            return None
        story = data["1"]["1"][index]
        if story["0"]["0"].value != setting.text:
            return None
        runs = story["0"]["6"]["0"]
        return runs if isinstance(runs, EngineList) else None
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        return None


def has_optical_kerning(psd: PSDImage, layer: TypeLayer, setting: TypeSetting) -> bool:
    """Whether a style run uses optical kerning (Txt2 ``/11`` == 2)."""
    runs = _style_runs(psd, layer, setting)
    if runs is None:
        return False
    try:
        return any(run["0"]["0"]["6"].get("11") == _OPTICAL_KERNING for run in runs)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return False


def _saved_palt_flags(runs: EngineList, text: str) -> bytearray | None:
    """Map Txt2 manual (0) and metrics (1) runs to horizontal palt flags."""
    length = len(text)
    modes = bytearray()
    try:
        for run in runs:
            count = run["1"].value
            mode = run["0"]["0"]["6"]["11"].value
            if (
                not isinstance(count, int)
                or not 0 < count <= length - len(modes)
                or mode not in (0, 1)
            ):
                return None
            modes.extend(bytes([mode]) * count)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None
    if len(modes) != length:
        return None
    for index, char in enumerate(text):
        if char == "\r" and index:
            # The paragraph terminator should not introduce an empty tspan.
            modes[index] = modes[index - 1]
        elif char in _FIXED_PUNCTUATION:
            # Photoshop trims the leading space of a paragraph-initial opener.
            modes[index] = int(
                char in _OPENING_BRACKETS and (not index or text[index - 1] == "\r")
            )
    return modes


def apply_saved_palt(
    psd: PSDImage, layer: TypeLayer, setting: TypeSetting, paragraphs: list[Paragraph]
) -> None:
    """Intersect character kerning modes with EngineData's pair-based styles."""
    text = setting.text
    if (
        setting.writing_direction != WritingDirection.HORIZONTAL_TB
        or setting.has_warp()
    ):
        return
    modes = None
    for paragraph in paragraphs:
        flags = {
            span.style.auto_kerning
            for span in paragraph
            if span.text.strip("\r") and setting.is_japanese_font(span.style.font)
        }
        if len(flags) < 2:
            continue
        if modes is None:
            runs = _style_runs(psd, layer, setting)
            # Txt2 measures UTF-16 units, while spans use Python string indices.
            if runs is None or any(ord(c) > 0xFFFF for c in text):
                return
            modes = _saved_palt_flags(runs, text)
            if modes is None:
                return
        spans: list[Span] = []
        for span in paragraph:
            if (
                not setting.is_japanese_font(span.style.font)
                or not span.text
                or not 0 <= span.start < span.end <= len(modes)
                or text[span.start : span.end] != span.text
            ):
                spans.append(span)
                continue
            start = span.start
            while start < span.end:
                mode = modes[start]
                stop = modes.find(1 - mode, start, span.end)
                if stop < 0:
                    stop = span.end
                # Manual spacing belongs only to the original run boundary.
                style = replace(span.style, saved_palt=bool(mode))
                if start != span.start and style.kerning:
                    style.style_sheet_data = {**style.style_sheet_data, "Kerning": 0}
                spans.append(Span(start, stop, text[start:stop], style))
                start = stop
        paragraph.spans = spans


def saved_punctuation_offsets(
    psd: PSDImage, layer: TypeLayer, setting: TypeSetting, paragraphs: list[Paragraph]
) -> dict[int, list[float]]:
    """Compute relative SVG offsets for simple Japanese point-text lines."""
    if (
        setting.shape_type != ShapeType.POINT
        or not setting.transform.is_translation_only()
        or _JAPANESE_PUNCTUATION.isdisjoint(setting.text)
    ):
        return {}
    records = saved_lines(psd, layer, setting)
    if not isinstance(records, EngineList) or len(records) != len(paragraphs):
        return {}

    offsets: dict[int, list[float]] = {}
    for index, paragraph in enumerate(paragraphs):
        if paragraph.justification != Justification.LEFT or len(paragraph.spans) != 1:
            continue
        span = paragraph.spans[0]
        style = span.style
        text = span.text.removesuffix("\r")
        if (
            _JAPANESE_PUNCTUATION.isdisjoint(text)
            or not style.auto_kerning
            or not setting.is_japanese_font(style.font)
            or style.horizontal_scale != 1
            or style.vertical_scale != 1
            or style.font_caps != FontCaps.NORMAL
            or style.font_baseline != FontBaseline.ROMAN
            or style.kerning
            or style.tracking
            or style.tsume
            or any(
                unicodedata.category(c)[0] in "CM"
                or unicodedata.bidirectional(c) in {"R", "AL", "AN"}
                for c in text
            )
        ):
            continue
        try:
            line = records[index]
            (segment,) = line["6"]
            (group,) = segment["6"]
            counts = segment["15"]
            # G/21/1 contains placed origins, G/21/4 optional unshifted origins.
            glyphs = group["21"]
            xs = glyphs["1"]
            unshifted = glyphs.get("4", xs)
            n = len(span.text)
            if (
                line["99"] != "L"
                or segment["99"] != "S"
                or group["99"] != "G"
                or int(segment.get("16", segment.get("20"))) != span.start
                or setting.text[span.start : span.end] != span.text
                or not (int(counts["0"]) == int(counts["2"]) == len(glyphs["0"]) == n)
                or not isinstance(xs, EngineList)
                or len(xs) != n + 1
                or not isinstance(unshifted, EngineList)
                or len(unshifted) != len(xs)
            ):
                continue
            # With palt off, a full-width Japanese character advances one em.
            # Curly quotes can have extra space on either side. Their saved
            # cumulative advances separate that spacing from the quote width.
            dx = [float(xs[0])]
            for j, previous in enumerate(text[:-1], 1):
                if unicodedata.east_asian_width(previous) in {"W", "F"}:
                    delta = float(xs[j]) - float(xs[j - 1]) - style.font_size
                elif previous in "‘’“”":
                    ends = counts["7"]["7"]
                    if not isinstance(ends, EngineList) or len(ends) != n:
                        break
                    width = float(ends[j - 1]) - (float(ends[j - 2]) if j > 1 else 0.0)
                    if not math.isfinite(width) or width <= 0:
                        break
                    delta = float(xs[j]) - float(xs[j - 1]) - width
                else:
                    delta = float(xs[j]) - float(unshifted[j])
                dx.append(delta)
            if len(dx) == len(text) and all(math.isfinite(value) for value in dx):
                offsets[index] = dx
        except (
            AttributeError,
            IndexError,
            KeyError,
            TypeError,
            ValueError,
            OverflowError,
        ):
            continue
    return offsets


def _kerning_advance(char: str, saved: float | None) -> float | None:
    """Prefer Photoshop's advance in thousandths of an em for the source font."""
    if saved is not None and math.isfinite(saved) and saved > 0:
        return saved
    return GLYPH_ADVANCES.get(char)


def manual_kerning_limits(
    psd: PSDImage, layer: TypeLayer, setting: TypeSetting, paragraphs: list[Paragraph]
) -> dict[int, float]:
    """Map negative kerning boundaries to maximum tightening in 1/1000 em."""
    if (
        setting.writing_direction != WritingDirection.HORIZONTAL_TB
        or setting.has_warp()
    ):
        return {}
    preceding: dict[int, StyleSheet] = {}
    for paragraph in paragraphs:
        previous = None
        for span in paragraph:
            if not span.text.strip("\r"):
                continue
            if (
                previous is not None
                and previous.end == span.start
                and span.style.kerning < 0
                and previous.style.font_baseline == FontBaseline.ROMAN
            ):
                preceding[span.start] = previous.style
            previous = span
    if not preceding:
        return {}
    records = saved_lines(psd, layer, setting)
    text = setting.text
    widths = _saved_widths(records, text) if records is not None else {}
    limits: dict[int, float] = {}
    for offset, style in preceding.items():
        if not 0 < offset < len(text):
            continue
        # A known wrap or ambiguous cluster is unsafe even for the table.
        if offset in widths and widths[offset] is None:
            continue
        width = widths.get(offset)
        # Txt2 uses the vertical em. The emitted horizontal em applies
        # HorizontalScale once when the limit becomes dx.
        em = style.font_size * style.vertical_scale
        saved = width / em * 1000 if width and math.isfinite(em) and em > 0 else None
        char = text[offset - 1]
        if style.font_caps == FontCaps.ALL_CAPS:
            char = char.upper()
        advance = _kerning_advance(char, saved)
        if advance is not None:
            limits[offset] = max(0.0, advance + min(0, style.tracking))
    return limits


def _saved_widths(records: EngineList, text: str) -> dict[int, float | None]:
    """Map source boundaries to raw preceding widths, or None for unsafe pairs."""
    widths: dict[int, float | None] = {}
    end = 0
    try:
        for line in records:
            if line["99"] != "L":
                return {}
            for segment in line["6"]:
                start = end
                if (
                    segment["99"] != "S"
                    or int(segment.get("16", segment.get("20"))) != start
                ):
                    return {}
                counts = segment["15"]
                length = int(counts["0"])
                end += length
                if length <= 0 or end > len(text):
                    return {}
                # Ligatures and inserted hyphens can break the source-to-glyph map.
                metrics = counts["7"]
                ends = metrics["7"]
                if not (length == int(counts["2"]) == int(metrics["1"]) == len(ends)):
                    continue
                if any(
                    unicodedata.bidirectional(c) in {"R", "AL", "AN"}
                    or unicodedata.category(c) in {"Mn", "Mc", "Me", "Cf"}
                    for c in text[start:end]
                ):
                    for offset in range(start + 1, end + 1):
                        widths[offset] = None
                    continue
                # The array stores cumulative widths before tracking and
                # manual kerning. Its origin resets for each segment.
                last = 0.0
                for offset, value in enumerate(ends, start + 1):
                    current = float(value)
                    if not math.isfinite(current) or current < last:
                        return {}
                    widths[offset] = current - last
                    last = current
            # A saved wrap is not a pair across the two lines.
            widths[end] = None
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        return {}
    return widths
