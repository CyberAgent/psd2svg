"""Read composed horizontal box lines from Photoshop's document-level Txt2."""

import math

from psd_tools import PSDImage
from psd_tools.api.layers import TypeLayer
from psd_tools.constants import Tag
from psd_tools.psd.engine_data import List as EngineList

from psd2svg.core.typesetting import (
    Paragraph,
    ShapeType,
    Span,
    TypeSetting,
    WritingDirection,
)


def saved_wraps(
    psd: PSDImage, layer: TypeLayer, setting: TypeSetting, paragraphs: list[Paragraph]
) -> list[list[Paragraph]]:
    """Group visible lines by paragraph for saved wraps or overset text.

    Txt2 is optional. Its numeric keys are inferred from Photoshop files, so
    reject an unfamiliar or inconsistent layout as a whole before rendering.
    """
    if (
        setting.shape_type != ShapeType.BOUNDING_BOX
        or setting.writing_direction != WritingDirection.HORIZONTAL_TB
        or setting.has_warp()
    ):
        return []
    if psd.tagged_blocks is None:
        return []
    try:
        data = psd.tagged_blocks.get_data(Tag.TEXT_ENGINE_DATA)
        if data is None:
            return []
        index = int(layer._data.text_data[b"TextIndex"])
        if index < 0:
            return []
        story = data["1"]["1"][index]
        text = setting.text
        if story["0"]["0"].value != text or "\x03" in text:
            return []
        # The offsets are UTF-16 units. TypeSetting currently slices style
        # ranges by Python index, so only use them when the units agree.
        if not text or max(text) > "\uffff":
            return []
        # One frame and one column. Do not concatenate unrelated regions.
        (frame,) = story["1"]["2"]
        for kind in ("PC", "F", "R"):
            if frame["99"] != kind:
                return []
            (frame,) = frame["6"]
        if frame["99"] != "R":
            return []
        left, top, right, bottom = map(float, frame["1"])
        bounds = setting.box_bounds
        if not (
            math.isclose(right - left, bounds.width, abs_tol=0.01)
            and math.isclose(bottom - top, bounds.height, abs_tol=0.01)
        ):
            return []
        return _split_lines(frame["6"], text, paragraphs)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        return []


def _split_lines(
    records: EngineList, text: str, paragraphs: list[Paragraph]
) -> list[list[Paragraph]]:
    """Intersect source ranges with style runs, keeping paragraph boundaries."""
    result: list[list[Paragraph]] = []
    start = para_index = span_index = 0
    wrapped = False
    for record in records:
        if record["99"] != "L":
            return []
        end = start
        for segment in record["6"]:
            # Older versions store the start at 20, newer ones at 16.
            if segment["99"] != "S" or int(segment.get("16", segment.get("20"))) != end:
                return []
            counts = segment["15"]
            length = int(counts["0"])
            # No next start can corroborate the final length. Check the
            # duplicate source count when present, never the glyph count.
            source_count = counts.get("7", {}).get("1")
            if length <= 0 or (
                source_count is not None and int(source_count) != length
            ):
                return []
            end += length
        paragraph = paragraphs[para_index]
        if end <= start or end > min(len(text), paragraph.spans[-1].end):
            return []
        if start == paragraph.spans[0].start:
            result.append([])
        else:
            wrapped = True
        # A trailing separator belongs to the source range but must not
        # participate in centering or right alignment of the displayed line.
        visible = start + len(text[start:end].rstrip(" \r"))
        spans = []
        while span_index < len(paragraph.spans):
            span = paragraph.spans[span_index]
            left, right = max(start, span.start), min(visible, span.end)
            if left < right:
                spans.append(Span(left, right, text[left:right], span.style))
            if span.end > end:
                break
            span_index += 1
        if not spans:
            spans.append(
                Span(start, end, "\r", paragraph.spans[max(0, span_index - 1)].style)
            )
        # A discretionary hyphen is a painted glyph outside the source text.
        last = record["6"][-1]
        if last.get("17") == 1 and int(last["15"]["2"]) == int(last["15"]["0"]) + 1:
            spans[-1].text += "-"
        result[-1].append(Paragraph(paragraph.style, spans))
        if end == paragraph.spans[-1].end:
            para_index += 1
            span_index = 0
        start = end
    # Uncomposed trailing text is overset and invisible in Photoshop.
    # A short box may not fit a second line. A final CR alone is normal.
    has_overset = bool(text[start:].rstrip("\r"))
    return result if wrapped or has_overset else []
