"""Recover quarter-em Japanese spacing from matching Photoshop point text."""

import math
import unicodedata

from psd_tools import PSDImage
from psd_tools.api.layers import TypeLayer
from psd_tools.psd.engine_data import Dict as EngineDict
from psd_tools.psd.engine_data import List as EngineList

from psd2svg.core.text_composition import saved_lines
from psd2svg.core.typesetting import (
    FontBaseline,
    Justification,
    Paragraph,
    ShapeType,
    TypeSetting,
)


def _japanese(char: str) -> bool:
    return unicodedata.east_asian_width(char) == "W" and char.isalpha()


def _western(char: str) -> bool:
    return (char.isascii() and char.isalnum()) or char in "“”×"


def _quarter_em_positions(text: str) -> list[int]:
    return [
        i
        for i, (left, right) in enumerate(zip(text, text[1:]), 1)
        if (_japanese(left) and _western(right))
        or (_western(left) and _japanese(right))
    ]


def _matches_spacing(
    line: EngineDict, start: int, text: str, positions: set[int], em: float
) -> bool:
    """Require the saved spacing to match at every boundary, including line end."""
    try:
        (segment,) = line["6"]
        (group,) = segment["6"]
        counts = segment["15"]
        ends = counts["7"]["7"]
        glyphs = group["21"]
        placed = glyphs["1"]
        origins = glyphs.get("4", placed)
        n = len(text)
        if (
            line["99"] != "L"
            or segment["99"] != "S"
            or group["99"] != "G"
            or int(segment.get("16", segment.get("20"))) != start
            or not (
                int(counts["0"])
                == int(counts["2"])
                == len(ends)
                == len(glyphs["0"])
                == n
            )
            or len(origins) != n + 1
            or not isinstance(placed, EngineList)
            or len(placed) != n + 1
            or not isinstance(origins, EngineList)
            or not isinstance(ends, EngineList)
            or not all(math.isfinite(float(x)) for x in placed)
            or float(origins[0]) != 0
        ):
            return False
        expected = 0.0
        previous = 0.0
        for i, char in enumerate(text):
            end = float(ends[i])
            if not math.isfinite(end) or end < previous:
                return False
            # A leading gap may first appear in the placed origin. Only the
            # unshifted origin may omit it, and only at this boundary.
            unshifted = float(origins[i])
            delayed = (
                i in positions
                and _japanese(char)
                and math.isclose(unshifted, previous + expected, abs_tol=0.001)
            )
            if i in positions:
                expected += em / 4
            target = previous + expected
            if not delayed and not math.isclose(unshifted, target, abs_tol=0.001):
                return False

            # Proportional placement can remove part of the left side bearing
            # of a wide glyph, at most the total reduction of its advance.
            reduction = 0.0
            if unicodedata.east_asian_width(char) in {"W", "F"}:
                reduction = max(0.0, em - (end - previous))
            shift = target - float(placed[i])
            if not -0.001 <= shift <= reduction + 0.001:
                return False
            if i in positions and shift >= em / 4:
                return False
            previous = end
        return all(
            math.isclose(float(xs[n]), previous + expected, abs_tol=0.001)
            for xs in (origins, placed)
        )
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        return False


def saved_quarter_em_spacing(
    psd: PSDImage,
    layer: TypeLayer,
    setting: TypeSetting,
    paragraphs: list[Paragraph],
    positioned: dict[int, list[float]],
) -> dict[int, str]:
    """Return relative SVG dx lists for lines without other spacing corrections."""
    if (
        setting.shape_type != ShapeType.POINT
        or not setting.transform.is_translation_only()
    ):
        return {}
    result = {}
    records = None
    for i, paragraph in enumerate(paragraphs):
        if (
            i in positioned
            or paragraph.justification != Justification.LEFT
            or not paragraph.spans
        ):
            continue
        first = paragraph.spans[0]
        text = "".join(span.text for span in paragraph)
        positions = _quarter_em_positions(text)
        if not positions or setting.text[first.start : first.start + len(text)] != text:
            continue
        style = first.style
        if (
            not setting.is_japanese_font(style.font)
            or not math.isfinite(style.font_size)
            or style.font_size <= 0
            or any(
                s.font != style.font
                or s.font_size != style.font_size
                or s.horizontal_scale != 1
                or s.vertical_scale != 1
                or s.font_baseline != FontBaseline.ROMAN
                or s.kerning
                or s.tracking
                or s.tsume
                for s in (span.style for span in paragraph)
            )
            or any(
                unicodedata.category(c)[0] in "CM"
                or unicodedata.bidirectional(c) in {"R", "AL", "AN"}
                for c in text.rstrip("\r")
            )
        ):
            continue
        if records is None:
            records = saved_lines(psd, layer, setting)
            if not isinstance(records, EngineList) or len(records) != len(paragraphs):
                return {}
        if _matches_spacing(
            records[i], first.start, text, set(positions), style.font_size
        ):
            dx = ["0"] * (positions[-1] + 1)
            for index in positions:
                dx[index] = "0.25em"
            result[i] = " ".join(dx)
    return result
