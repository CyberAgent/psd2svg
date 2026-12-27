"""SVG text conversion logic for PSD text layers.

This module contains the TextConverter mixin class that converts Photoshop text layers
(TypeLayer) to SVG text elements. It supports two rendering modes:

1. Native SVG <text> elements (default) - Uses SVG text/tspan for accurate
   text rendering
2. Foreign object mode - Uses <foreignObject> with XHTML for text wrapping support

The TextConverter works with TypeSetting and related data structures from the
typesetting module to extract PSD text data and generate corresponding SVG markup.

Key features:
- Point text and bounding box text
- Paragraph alignment and justification
- Text styling (font, color, size, decoration, etc.)
- Vertical and horizontal text direction
- Letter spacing, tracking, and kerning
- Font effects (superscript, subscript, small caps)
- Character alignment of mixed-size runs on a line

Note: This module re-exports TypeSetting and TextWrappingMode for backward
      compatibility. New code should import these directly from
      psd2svg.core.typesetting.
"""

import logging
import re
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import replace
from functools import lru_cache
from typing import Any, NamedTuple

from fontTools.ttLib import TTFont
from psd_tools.api import layers

from psd2svg import svg_utils
from psd2svg.core.base import ConverterProtocol
from psd2svg.core.font_utils import FontInfo
from psd2svg.core.text_composition import (
    apply_saved_palt,
    has_optical_kerning,
    manual_kerning_limits,
    saved_punctuation_offsets,
)
from psd2svg.core.text_spacing import saved_quarter_em_spacing
from psd2svg.core.text_wrapping import saved_wraps
from psd2svg.core.typesetting import (
    FontBaseline,
    FontCaps,
    Justification,
    Paragraph,
    Rectangle,
    ShapeType,
    Span,
    StyleRunAlignment,
    TextWrappingMode,
    Transform,
    TypeSetting,
    WritingDirection,
)
from psd2svg.diagnostics import Severity

logger = logging.getLogger(__name__)

# Photoshop stores Shift+Enter as ETX within a paragraph, not as a paragraph run.
SOFT_LINE_BREAK = "\x03"

# Threshold for negligible margin values (in pixels).
# Sub-pixel values below this threshold don't meaningfully affect rendering
# and are omitted to produce cleaner SVG output (avoiding "-0px" or "-0.005px").
NEGLIGIBLE_MARGIN_THRESHOLD = 0.01

# Tolerance for comparing scale factors.
# Consistent with Transform.is_translation_only().
SCALE_TOLERANCE = 1e-6

# Width of the faux-bold outline thickening, as a fraction of the em.
#
# Photoshop's faux bold thickens the outline of the specified face; it does not
# switch to a bolder face the way CSS font-weight does. A centred stroke of
# width w grows every stem by exactly w, and the stem growth measured on the
# style-faux-bold*.psd fixtures against their own unthickened line is 2.9-3.2%
# of the em, depending on which scanlines are sampled. See GitHub issue #337.
FAUX_BOLD_STROKE_RATIO = 0.03

# Distance from the Roman baseline down to the em box bottom, as a fraction of
# the em.
#
# Character alignment places runs by their em box, so it needs to know where the
# baseline sits inside that box. Photoshop reads this per font, from the
# ideographic baseline in the font's BASE table, but conversion never opens a
# font (see docs/technical-notes.rst), so a single constant stands in for it.
# 0.12 is the 88/12 em box that Japanese faces are drawn to, which is what
# character alignment exists for: it is exact for Noto Sans CJK JP, whose BASE
# table gives -120/1000, and approximate for faces built to other proportions,
# such as Arial, which has no BASE table and behaves as about 0.146.
#
# The size this is a fraction of is the em box across the writing direction,
# vertical scale included; see :meth:`TextConverter._cross_axis_em`. GitHub
# issue #439 records the measurements.
EM_BOX_DESCENT_RATIO = 0.12

# Attributes resvg only honors on a <tspan>: it ignores baseline-shift on
# <text>, so a shift that reaches the <text> element is dropped from the
# render. Two optimization passes can put it there. Hoisting reaches it when
# every run shares a value, which character alignment makes possible: a run
# offset by alignment and a run carrying the same authored BaselineShift end up
# with equal totals. Merging reaches it when a lone run is folded into its
# parent. See GitHub issue #445.
_TSPAN_PINNED_ATTRIBUTES = {"baseline-shift"}

# Keep positions and justification on their owning spans. A shared textLength
# on <text> would constrain all lines together.
_UNHOISTABLE_TEXT_ATTRIBUTES = {
    "x",
    "y",
    "dx",
    "dy",
    "transform",
    "textLength",
    "lengthAdjust",
} | _TSPAN_PINNED_ATTRIBUTES


class EmittedSpan(NamedTuple):
    """A rendered ``<tspan>`` and the metrics the rest of the paragraph needs.

    Attributes:
        node: The emitted span element.
        font_size: Effective font size of the span in the local SVG coordinate
            system.
        trailing_letter_spacing: Letter spacing that still applies after the
            span's final character once the tracking is taken out. Photoshop
            tracking separates glyphs without reserving space after the last
            one, unlike tsume and ``text_letter_spacing_offset``, which change
            the character's own advance.
    """

    node: ET.Element
    font_size: float
    trailing_letter_spacing: float


class TextScaling(NamedTuple):
    """Font-size decomposition of a PSD horizontal/vertical character scale.

    Attributes:
        font_size: Font size to emit on the span.
        baseline_size: Reference size for offsets perpendicular to the writing
            direction, such as superscript and subscript baseline shifts.
        transform_scale: Residual (sx, sy) scale that could not be expressed with
            the font size, or None when no transform is needed.
    """

    font_size: float
    baseline_size: float
    transform_scale: tuple[float, float] | None


def _alignment_em_fraction(
    alignment: StyleRunAlignment, writing_direction: WritingDirection
) -> float | None:
    """Return the point in the em box that an alignment mode aligns runs by.

    The fraction runs from 0 at the em box bottom to 1 at its top, and from 0 at
    the left edge to 1 at the right one in vertical writing.

    ``ROMAN`` and ``CENTER`` trade places between the two writing directions, so
    the fraction each maps to is not the one its name suggests in both. The ICF
    modes return None because the ideographic character face is measured per
    font, which conversion cannot do; see GitHub issue #440.
    """
    horizontal = writing_direction == WritingDirection.HORIZONTAL_TB
    if alignment == StyleRunAlignment.BOTTOM:
        return 0.0
    if alignment == StyleRunAlignment.TOP:
        return 1.0
    if alignment == StyleRunAlignment.ROMAN:
        return EM_BOX_DESCENT_RATIO if horizontal else 0.5
    if alignment == StyleRunAlignment.CENTER:
        return 0.5 if horizontal else EM_BOX_DESCENT_RATIO
    return None


def _default_em_fraction(writing_direction: WritingDirection) -> float:
    """Return the point in the em box that SVG itself aligns runs of a line by.

    Horizontal text rests on the alphabetic baseline, which sits
    ``EM_BOX_DESCENT_RATIO`` above the em box bottom. Vertical text is centred
    on the em box instead, the central baseline that SVG and CSS both make the
    default there. A mode asking for the point SVG already uses needs nothing
    emitted, so the Roman baseline is free in horizontal writing and the em box
    centre is free in vertical writing. Which stored value that is differs
    between the two; see :class:`~psd2svg.core.typesetting.StyleRunAlignment`.
    """
    if writing_direction == WritingDirection.HORIZONTAL_TB:
        return EM_BOX_DESCENT_RATIO
    return 0.5


def _common_span_scale(paragraphs: list[Paragraph]) -> tuple[float, float] | None:
    """Return the non-uniform scale shared by every span of a text layer.

    When all spans agree on the same horizontal/vertical scale, the scaling can be
    expressed as a transform on the ``<text>`` element, which every SVG renderer
    supports. See :meth:`TextConverter._calculate_text_scaling` for the per-span
    fallback used otherwise.

    Args:
        paragraphs: Paragraphs of the text layer.

    Returns:
        ``(horizontal_scale, vertical_scale)`` when all spans share the same valid
        non-uniform scale, or None when the spans disagree, the scale is uniform
        (handled by font-size alone), or the values are invalid.
    """
    # Paragraph breaks are separate runs carrying the default scale, and they draw
    # nothing, so they must not defeat the comparison.
    scales = {
        (span.style.horizontal_scale, span.style.vertical_scale)
        for paragraph in paragraphs
        for span in paragraph
        if span.text.strip("\r")
    }
    if len(scales) != 1:
        return None

    horizontal_scale, vertical_scale = scales.pop()
    if horizontal_scale <= 0 or vertical_scale <= 0:
        return None
    if abs(horizontal_scale - vertical_scale) < SCALE_TOLERANCE:
        return None
    return horizontal_scale, vertical_scale


def _scale_about(scale: tuple[float, float], origin: tuple[float, float]) -> str:
    """Build an SVG transform that scales about the given origin point.

    ``transform-origin`` is a CSS property rather than a presentation attribute, so
    the origin is baked into an explicit translation for portability.

    Args:
        scale: (sx, sy) scale factors.
        origin: (ox, oy) point that must stay in place.

    Returns:
        SVG transform string, e.g. ``translate(12.75,0) scale(0.5,1)``.
    """
    sx, sy = scale
    ox, oy = origin
    tx, ty = ox * (1.0 - sx), oy * (1.0 - sy)
    scale_str = f"scale({svg_utils.num2str(sx)},{svg_utils.num2str(sy)})"
    if abs(tx) < SCALE_TOLERANCE and abs(ty) < SCALE_TOLERANCE:
        return scale_str
    translate_str = f"translate({svg_utils.num2str(tx)},{svg_utils.num2str(ty)})"
    return f"{translate_str} {scale_str}"


_SCALED_SVG_LENGTHS = {
    "x",
    "y",
    "dx",
    "dy",
    "width",
    "height",
    "font-size",
    "letter-spacing",
    "baseline-shift",
    "stroke-width",
    "textLength",
}
_SCALED_CSS_LENGTHS = {
    "width",
    "height",
    "font-size",
    "line-height",
    "letter-spacing",
    "text-indent",
    "padding",
    "padding-inline-start",
    "padding-inline-end",
    "padding-top",
    "padding-bottom",
    "margin",
    "margin-block-start",
    "margin-inline",
    "margin-top",
    "margin-bottom",
    "inset-block-start",
    "word-spacing",
    "text-underline-offset",
    "-webkit-text-stroke",
}
_CSS_LENGTH = re.compile(r"(?<![\w.-])(-?(?:\d+(?:\.\d*)?|\.\d+))px\b")
_CSS_ANY_LENGTH = re.compile(r"(?<![\w.#-])-?(?:\d+(?:\.\d*)?|\.\d+)([a-zA-Z]+)\b")
_SVG_NUMBER = re.compile(r"-?(?:\d+(?:\.\d*)?|\.\d+)(?:px)?")
_SVG_TRANSLATE = re.compile(r"translate\((-?[\d.]+),(-?[\d.]+)\)")
_NON_LENGTH_SVG_NUMBERS = {"opacity", "fill-opacity", "stroke-opacity", "font-weight"}


def _uniform_layer_scale(transform: Transform) -> float | None:
    """Return the scale emitted by to_svg_matrix for a positive uniform scale."""
    x_scale = svg_utils.num2str(transform.xx)
    y_scale = svg_utils.num2str(transform.yy)
    if (
        transform.xx > 0
        and abs(transform.xx - transform.yy) < SCALE_TOLERANCE
        and x_scale == y_scale
        and abs(transform.xy) < SCALE_TOLERANCE
        and abs(transform.yx) < SCALE_TOLERANCE
        and not transform.is_translation_only()
    ):
        # Text lengths must use the same rounded scale as the SVG matrix.
        rounded_scale = float(x_scale)
        return rounded_scale if rounded_scale > 0 else None
    return None


def _scale_svg_length(value: str, scale: float) -> str:
    """Scale an SVG numeric length, leaving percentages and keywords alone."""
    if value.endswith("px"):
        return svg_utils.num2str(float(value[:-2]) * scale) + "px"
    try:
        return svg_utils.num2str(float(value) * scale)
    except ValueError:
        return value


def _unsupported_text_length(node: ET.Element) -> str | None:
    """Find a length that cannot be folded into text metrics."""
    for child in node.iter():
        for name, value in child.attrib.items():
            if name == "style":
                for declaration in value.split(";"):
                    property_name, separator, css_value = declaration.partition(":")
                    if not separator:
                        continue
                    property_name = property_name.strip()
                    if property_name in _SCALED_CSS_LENGTHS:
                        if any(
                            match[1] != "px"
                            for match in _CSS_ANY_LENGTH.finditer(css_value)
                        ):
                            return property_name
                    elif _CSS_ANY_LENGTH.search(css_value):
                        return property_name
            elif name in _SCALED_SVG_LENGTHS:
                if not _SVG_NUMBER.fullmatch(value) and not value.endswith("%"):
                    return name
            elif name != "transform" and name not in _NON_LENGTH_SVG_NUMBERS:
                if _SVG_NUMBER.fullmatch(value) or _CSS_ANY_LENGTH.search(value):
                    return name
    return None


def _scale_translates(transform: str, scale: float, skip_first: bool = False) -> str:
    """Scale translation distances, optionally retaining the layer offset."""
    first = True

    def replace(match: re.Match[str]) -> str:
        nonlocal first
        if first and skip_first:
            first = False
            return match[0]
        first = False
        return "translate({},{})".format(
            _scale_svg_length(match[1], scale),
            _scale_svg_length(match[2], scale),
        )

    return _SVG_TRANSLATE.sub(replace, transform)


def _scale_text_tree(node: ET.Element, scale: float) -> None:
    """Move a uniform parent scale into text geometry and CSS pixel lengths."""
    for child in node.iter():
        for name in _SCALED_SVG_LENGTHS & child.attrib.keys():
            child.set(name, _scale_svg_length(child.attrib[name], scale))
        if "style" in child.attrib:
            declarations = []
            for declaration in child.attrib["style"].split(";"):
                property_name, separator, value = declaration.partition(":")
                if separator and property_name.strip() in _SCALED_CSS_LENGTHS:
                    value = _CSS_LENGTH.sub(
                        lambda match: svg_utils.num2str(float(match[1]) * scale) + "px",
                        value,
                    )
                declarations.append(property_name + separator + value)
            child.set("style", ";".join(declarations))
        # The first root translation is the layer's output-space position.
        if "transform" in child.attrib:
            child.set(
                "transform",
                _scale_translates(child.attrib["transform"], scale, child is node),
            )


def _fold_uniform_text_scale(
    node: ET.Element, transform: Transform, scale: float
) -> bool:
    """Fold a layer scale only when every emitted text length is supported."""
    unsupported = _unsupported_text_length(node)
    if unsupported is not None:
        logger.debug("Keeping text matrix for unsupported length: %s", unsupported)
        return False
    matrix = transform.to_svg_matrix()
    assert matrix is not None
    current = node.get("transform", "")
    if not current.startswith(matrix):
        logger.debug(
            "Skipping text scale folding: emitted transform %r does not start with %r",
            current,
            matrix,
        )
        return False
    translation = "translate({})".format(
        svg_utils.seq2str((transform.tx, transform.ty))
    )
    node.set("transform", translation + current[len(matrix) :])
    _scale_text_tree(node, scale)
    return True


def _paragraph_spacing(previous: Paragraph, paragraph: Paragraph) -> float:
    """Return the extra block-axis gap Photoshop draws between two paragraphs.

    Photoshop adds the two properties rather than collapsing them the way CSS
    collapses adjacent margins. The gap belongs to the break before a
    paragraph, and Photoshop draws no gap before the first one, so this is only
    ever called for a paragraph that has a predecessor.
    """
    return previous.style.space_after + paragraph.style.space_before


def _visible_font_size(paragraph: Paragraph) -> float | None:
    """Return the largest authored size on a line, excluding break characters."""
    # Spaces count: Photoshop uses even a trailing space's size to place the next line.
    sizes = [span.style.font_size for span in paragraph.spans if span.text.strip("\r")]
    return max(sizes) if sizes else None


def _horizontal_advance(previous: Paragraph, current: Paragraph) -> float:
    """Use the incoming paragraph's leading convention for this break."""
    if current.style.leading_type != 1:
        return current.compute_leading()

    # Only a blank line takes its metrics from the carriage return.
    def measured_spans(line: Paragraph) -> list[Span]:
        return [span for span in line if span.text.strip("\r")] or line.spans

    spans = measured_spans(previous)
    leading = max(
        span.style.compute_leading(previous.style.auto_leading) for span in spans
    )
    # Japanese leading measures top to top. The baseline offset is about
    # 0.85 em of the authored size, independent of character scaling.
    previous_size = max(span.style.font_size for span in spans)
    current_size = max(span.style.font_size for span in measured_spans(current))
    return leading + 0.85 * (current_size - previous_size)


def _has_manual_leading(paragraph: Paragraph) -> bool:
    """Whether every visible run uses an authored leading value."""
    return all(
        not span.style.auto_leading for span in paragraph.spans if span.text.strip("\r")
    )


def _logical_paragraphs(paragraphs: list[Paragraph]) -> list[Paragraph]:
    """Join Photoshop paragraph runs connected by a Shift+Enter break."""
    joined: list[Paragraph] = []
    for paragraph in paragraphs:
        if (
            joined
            and joined[-1].spans
            and joined[-1].spans[-1].text.endswith(SOFT_LINE_BREAK)
        ):
            previous = joined[-1]
            joined[-1] = Paragraph(
                style=previous.style, spans=[*previous.spans, *paragraph.spans]
            )
        else:
            joined.append(paragraph)
    return joined


def _split_soft_lines(paragraph: Paragraph) -> list[Paragraph]:
    """Split a Photoshop paragraph into its explicitly broken visual lines."""
    if not any(SOFT_LINE_BREAK in span.text for span in paragraph.spans):
        return [paragraph]

    lines: list[list[Span]] = [[]]
    empty_line_styles = [paragraph.spans[0].style]
    for span in paragraph.spans:
        offset = span.start
        parts = span.text.split(SOFT_LINE_BREAK)
        for index, part in enumerate(parts):
            if part:
                lines[-1].append(
                    replace(span, start=offset, end=offset + len(part), text=part)
                )
            offset += len(part)
            if index < len(parts) - 1:
                lines.append([])
                empty_line_styles.append(span.style)
                offset += 1

    return [
        Paragraph(
            style=paragraph.style,
            spans=spans or [Span(0, 0, "", empty_line_styles[index])],
        )
        for index, spans in enumerate(lines)
    ]


def _renders_content(paragraph: Paragraph) -> bool:
    """Whether a paragraph puts a line box on the page.

    A paragraph whose spans all strip to empty - a lone carriage return is the
    common case - emits a self-closing span and measures zero, so it occupies
    none of the block axis. The strip matches the one the span emitter applies.
    """
    return any(span.text.strip("\r") for span in paragraph.spans)


def _is_justified(paragraph: Paragraph) -> bool:
    return paragraph.justification in (
        Justification.JUSTIFY_LAST_LEFT,
        Justification.JUSTIFY_LAST_RIGHT,
        Justification.JUSTIFY_LAST_CENTER,
        Justification.JUSTIFY_ALL,
    )


def _needs_paragraph_alignment(paragraphs: list[Paragraph]) -> bool:
    """Only change line boxes for size changes between uniform paragraphs."""
    if len(paragraphs) < 2:
        return False
    sizes = set()
    for paragraph in paragraphs:
        # A missing LeadingType does not identify a baseline convention.
        if (
            paragraph.style.get("LeadingType") is None
            or paragraph.style.leading_type not in (0, 1)
            or paragraph.compute_leading() <= 0
        ):
            return False
        for span in paragraph:
            if (
                SOFT_LINE_BREAK in span.text
                or span.style.horizontal_scale != 1
                or span.style.vertical_scale != 1
            ):
                return False
        paragraph_sizes = {
            span.style.font_size for span in paragraph if span.text.strip("\r")
        }
        if len(paragraph_sizes) > 1:
            return False
        sizes.update(paragraph_sizes)
    return len(sizes) > 1


def _align_paragraph(
    styles: dict[str, str], paragraph: Paragraph, first: bool, spacing: float
) -> None:
    """Align paragraph starts using the browser's own line and font metrics."""
    styles["flex"] = "none"
    styles.pop("margin-block-start", None)
    if spacing > 0:
        styles["padding-block-start"] = svg_utils.num2str_with_unit(spacing)
    if _renders_content(paragraph):
        if paragraph.style.leading_type == 1:
            # Move half the extra line height from the start to the end.
            # The two margins cancel, so a wrapped paragraph keeps its height.
            styles["margin-block-start"] = "calc((1em - 1lh) / 2)"
            styles["margin-block-end"] = "calc((1lh - 1em) / 2)"
        else:
            # Trim to cap and baseline, restoring one leading across the break.
            styles["text-box"] = "var(--psd2svg-trim, normal)"
            if not first:
                styles["margin-block-start"] = "var(--psd2svg-gap, 0px)"

    # CSS rejects negative padding. Keep the gap even on empty paragraphs.
    if spacing < 0:
        correction = styles.get("margin-block-start")
        gap = svg_utils.num2str_with_unit(-spacing)
        styles["margin-block-start"] = (
            f"calc({correction} - {gap})" if correction else f"-{gap}"
        )


def _half_leading_compensation(paragraph: Paragraph, leading: float) -> float:
    """Return the negative start margin that pulls the first line up.

    CSS centres text in the line box, so half the leading sits above the first
    line, pushing the block off the top of its box. Only the paragraph that
    starts the layer carries this: later ones already sit exactly one
    line-height apart, and repeating it would pull every break closer.
    """
    if leading <= 0 or not paragraph.spans:
        return 0.0
    font_size = max(span.style.font_size for span in paragraph.spans)
    if leading <= font_size:
        return 0.0
    return -(leading - font_size) / 2


def _minimum_block_extent(paragraphs: list[Paragraph]) -> float | None:
    """Return the least block-axis extent the paragraphs can occupy.

    Every explicit line is counted at its own leading. Wrapping only ever adds
    lines, so the laid-out extent is never smaller than this. Returns ``None``
    when a rendering line has no positive leading:
    the <p> then falls back to the renderer's own line-height, which this
    cannot predict.

    Adjacent margins collapse to the largest positive plus the smallest
    negative, while this sums the gaps. That over-counts only where a gap is
    positive, which raises the floor toward the real extent; a negative gap on
    a paragraph that renders nothing is subtracted here so it cannot push the
    floor above what the browser lays out.
    """
    extent = 0.0
    previous: Paragraph | None = None
    for index, paragraph in enumerate(paragraphs):
        spacing = (
            _paragraph_spacing(previous, paragraph) if previous is not None else 0.0
        )
        if not _renders_content(paragraph):
            # Keep this a conservative lower bound. A trailing CR can be
            # the story terminator. Negative margins still reduce the extent.
            extent += min(spacing, 0.0)
            previous = paragraph
            continue
        leadings = [line.compute_leading() for line in _split_soft_lines(paragraph)]
        if any(leading <= 0 for leading in leadings):
            return None
        extent += spacing + sum(leadings)
        previous = paragraph

    # The compensation rides on the first paragraph whether or not it renders,
    # exactly as the paragraph styles emit it.
    if paragraphs and paragraphs[0].spans:
        extent += _half_leading_compensation(
            paragraphs[0], paragraphs[0].compute_leading()
        )
    return extent


def _paragraph_advance(
    writing_direction: WritingDirection, block_advance: float
) -> tuple[float | None, float | None]:
    """Return the relative block-axis advance for a paragraph break.

    Horizontal text advances down the page, while ``vertical-rl`` text advances
    to the left. ``None`` marks the inline axis, which must be reset to the
    paragraph origin instead of moved relatively.
    """
    if writing_direction == WritingDirection.VERTICAL_RL:
        return -block_advance, None
    return None, block_advance


# Characters that render as part of the character before them instead of on
# their own.
_EXTENDING_CATEGORIES = ("Mn", "Mc", "Me")
_EMOJI_MODIFIERS = frozenset(chr(code) for code in range(0x1F3FB, 0x1F400))
_REGIONAL_INDICATORS = frozenset(chr(code) for code in range(0x1F1E6, 0x1F200))
# Tag characters spell out the subdivision of a flag and end it with a
# cancel tag.
_TAG_CHARACTERS = frozenset(chr(code) for code in range(0xE0020, 0xE0080))
# Hangul vowel and trailing-consonant jamo complete the syllable they follow.
_CONJOINING_JAMO = frozenset(
    chr(code)
    for start, end in ((0x1160, 0x11FF), (0xD7B0, 0xD7C6), (0xD7CB, 0xD7FB))
    for code in range(start, end + 1)
)
# Thai and Lao SARA AM carry a mark over the character they follow.
_COMPOSING_VOWEL_SIGNS = frozenset("\u0e33\u0eb3")
_ZERO_WIDTH_JOINER = "\u200d"
# A virama asks the renderer to conjoin the letters on either side of it.
_VIRAMA_COMBINING_CLASS = 9
# Letters of these scripts join up with their neighbours. Arabic, Syriac and
# Thaana are covered by the Arabic Letter bidirectional class instead; these
# are N'Ko, Mongolian and Adlam, which are not.
_CURSIVE_RANGES = ((0x07C0, 0x07FF), (0x1800, 0x18AF), (0x1E900, 0x1E95F))


def _extends_previous_character(char: str) -> bool:
    """Check whether a character renders as part of the one before it."""
    return (
        unicodedata.category(char) in _EXTENDING_CATEGORIES
        or char in _EMOJI_MODIFIERS
        or char in _TAG_CHARACTERS
        or char in _CONJOINING_JAMO
        or char in _COMPOSING_VOWEL_SIGNS
    )


def _trailing_grapheme_length(text: str) -> int:
    """Return the number of characters in the final grapheme cluster of text.

    Combining marks (variation selectors among them), emoji modifiers,
    regional indicator pairs and zero-width-joiner sequences render as a single
    glyph together with their base character, so a run must never be cut
    between them.
    """
    index = len(text)
    while True:
        while index > 0 and _extends_previous_character(text[index - 1]):
            index -= 1
        if index > 0:
            index -= 1  # The base character the marks attach to.
        if index > 0 and text[index] in _REGIONAL_INDICATORS:
            # A flag is a pair of regional indicators, and a run of them pairs
            # up from its start, so the last pair is only complete when an odd
            # number of indicators comes before this one.
            preceding = 0
            while (
                index - preceding > 0
                and text[index - preceding - 1] in _REGIONAL_INDICATORS
            ):
                preceding += 1
            if preceding % 2 == 1:
                index -= 1
        if index > 0 and text[index - 1] == _ZERO_WIDTH_JOINER:
            index -= 1  # The joiner binds the cluster to what precedes it.
            continue
        return len(text) - index


def _joins_cursively(char: str) -> bool:
    """Check whether a character belongs to a script that joins up its letters."""
    if unicodedata.bidirectional(char) == "AL":
        return True
    code = ord(char)
    return any(start <= code <= end for start, end in _CURSIVE_RANGES)


def _shapes_with_next(char: str, following: str) -> bool:
    """Check whether a character and the text after it shape as one unit.

    Renderers shape each styled run on its own, so a run boundary inside a
    cursive join or an Indic conjunct renders the sequence as separate glyphs.
    """
    if not char or not following:
        return False
    return (
        unicodedata.combining(char) == _VIRAMA_COMBINING_CLASS
        or _joins_cursively(char)
        or _joins_cursively(following[0])
    )


@lru_cache(maxsize=512)
def _has_font_kerning_pair(font_family: str, left: str, right: str) -> bool:
    """Whether the resolved font adjusts an ASCII pair across a run boundary.

    A different letter-spacing value makes Chromium shape adjacent tspans as
    separate runs. Its pair kerning is then lost, so retaining the original run
    is preferable to correcting only its invisible trailing advance.
    """
    if not (len(left) == len(right) == 1 and left.isascii() and right.isascii()):
        return False
    if not (left.isalpha() and right.isalpha()):
        return False
    if not font_family:
        return False
    try:
        info = FontInfo.resolve(font_family)
        if info is None or not info.is_resolved():
            return False
        with TTFont(info.file, fontNumber=info.face_index, lazy=True) as font:
            cmap = font.getBestCmap() or {}
            first = cmap.get(ord(left))
            second = cmap.get(ord(right))
            if first is None or second is None:
                return False
            if "kern" in font and any(
                table.kernTable.get((first, second), 0)
                for table in font["kern"].kernTables
                if hasattr(table, "kernTable")
            ):
                return True
            if "GPOS" not in font:
                return False
            gpos = font["GPOS"].table
            if gpos.FeatureList is None or gpos.LookupList is None:
                return False
            indices = {
                index
                for feature in gpos.FeatureList.FeatureRecord
                if feature.FeatureTag == "kern"
                for index in feature.Feature.LookupListIndex
            }
            for index in indices:
                lookup = gpos.LookupList.Lookup[index]
                if lookup.LookupType not in (2, 9):
                    continue
                for subtable in lookup.SubTable:
                    if lookup.LookupType == 9:
                        if subtable.ExtensionLookupType != 2:
                            continue
                        pair = subtable.ExtSubTable
                    else:
                        pair = subtable
                    if _gpos_pair_adjusts(pair, first, second):
                        return True
    except (OSError, KeyError, IndexError, AttributeError, ValueError):
        # Font lookup is advisory; conversion still works without a local face.
        return False
    return False


def _gpos_pair_adjusts(subtable: Any, first: str, second: str) -> bool:
    """Check a GPOS PairPos subtable for a nonzero adjustment to a pair."""
    coverage = getattr(subtable, "Coverage", None)
    if coverage is None or first not in coverage.glyphs:
        return False
    if subtable.Format == 1:
        pair_set = subtable.PairSet[coverage.glyphs.index(first)]
        records = [
            record
            for record in pair_set.PairValueRecord
            if record.SecondGlyph == second
        ]
    elif subtable.Format == 2:
        first_class = subtable.ClassDef1.classDefs.get(first, 0)
        second_class = subtable.ClassDef2.classDefs.get(second, 0)
        records = [subtable.Class1Record[first_class].Class2Record[second_class]]
    else:
        return False
    return any(
        any(
            getattr(value, field, 0)
            for field in ("XAdvance", "XPlacement", "YAdvance", "YPlacement")
        )
        for record in records
        for value in (record.Value1, record.Value2)
        if value is not None
    )


def _isolate_trailing_letter_spacing(
    paragraph_node: ET.Element, trailing_spacing: float
) -> None:
    """Take the tracking out of the letter spacing after the final character.

    Letter spacing is added after every character, the last one included, and
    the line's advance width includes that extra spacing. ``text-anchor`` also
    counts it when placing centered and right-aligned lines. Photoshop tracking
    only separates glyphs, so the SVG line would be too wide. Emitting the final
    character in its own run without tracking removes the trailing advance,
    which also settles the disagreement between renderers over its placement.

    Args:
        paragraph_node: Paragraph tspan whose spans have already been added.
        trailing_spacing: Letter spacing the final character keeps, that is
            everything the tracking did not contribute.
    """
    rendered = [node for node in paragraph_node if node.text]
    if not rendered:
        return  # Empty and carriage-return-only runs render nothing.
    span_node = rendered[-1]
    # Compare the serialized values: the attribute is rounded, so comparing
    # floats would split a run whose two halves then read the same.
    if span_node.get("letter-spacing", "0") == svg_utils.num2str(trailing_spacing):
        return

    text = span_node.text or ""
    length = _trailing_grapheme_length(text)
    if length == len(text):
        preceding = (rendered[-2].text or "")[-1:] if len(rendered) > 1 else ""
    else:
        preceding = text[-length - 1]
    if _shapes_with_next(preceding, text[-length:]):
        return
    families = svg_utils.parse_font_family_list(span_node.get("font-family", ""))
    if length < len(text) and _has_font_kerning_pair(
        families[0] if families else "", preceding, text[-length:]
    ):
        return

    if length == len(text):
        # The run is the final character, so all of its spacing is trailing.
        svg_utils.set_attribute(span_node, "letter-spacing", trailing_spacing)
        return

    # The final character becomes a sibling run rather than a nested one:
    # merge_common_child_attributes hoists a lone child's spacing onto the
    # parent, which would wipe out the spacing of the rest of the run.
    final_node = ET.Element(span_node.tag, dict(span_node.attrib))
    for key in ("x", "y", "dx", "dy"):
        # Manual kerning applies before a run's first character.
        final_node.attrib.pop(key, None)
    svg_utils.set_attribute(final_node, "letter-spacing", trailing_spacing)
    final_node.text = text[-length:]
    final_node.tail = span_node.tail
    span_node.text = text[:-length]
    span_node.tail = None
    paragraph_node.insert(list(paragraph_node).index(span_node) + 1, final_node)


_LATIN_PAIRS = re.compile(r"([ -~‘’“”]{2,})")


def _apply_saved_spacing(tspan: ET.Element) -> None:
    """Keep Latin pair kerning while preserving the line's Japanese offsets."""
    # Chromium can trim adjacent punctuation even with chws disabled.
    svg_utils.add_style(tspan, "text-spacing-trim", "space-all")
    text = tspan.text or ""
    parts = _LATIN_PAIRS.split(text)
    # Keep the dx list on the line so indices span all runs.
    tspan.text = None
    for index, part in enumerate(parts):
        if not part:
            continue
        node = tspan if part == text else ET.SubElement(tspan, "tspan")
        node.text = part
        kern = index % 2 == 1 and not part.isspace()
        svg_utils.add_style(
            node, "font-feature-settings", f"'palt' 0, 'chws' 0, 'kern' {int(kern)}"
        )


def _needs_whitespace_preservation(text: str) -> bool:
    """Check if text needs whitespace preservation.

    Returns True if the text contains:
    - Leading or trailing spaces
    - Multiple consecutive spaces (2 or more)
    - Tabs or other whitespace characters

    When whitespace needs preservation, the SVG <text> element gets
    xml:space="preserve", which resvg-py honors where it ignores the CSS
    white-space property. The XHTML <p> of the foreignObject output gets
    "white-space: pre-wrap" instead, since XHTML layout ignores xml:space.

    Note: Carriage returns (\r) are ignored since they are stripped
    during text processing.

    Args:
        text: Text content to check.

    Returns:
        True if whitespace must be preserved, False otherwise.
    """
    if not text:
        return False

    # Strip carriage returns as they're removed during text processing
    text = text.replace("\r", "")

    if not text:
        return False

    # Check for leading or trailing spaces
    if text != text.strip():
        return True

    # Check for multiple consecutive spaces
    if "  " in text:
        return True

    # Check for tabs or other special whitespace
    if "\t" in text or "\n" in text or "\f" in text:
        return True

    return False


class TextConverter(ConverterProtocol):
    """Mixin for text layers."""

    def _report_faux_bold_skipped(self) -> None:
        self.report(
            "text-faux-bold-skipped",
            "Faux bold is not applied to a span that also has a character stroke; "
            "the stroke is emitted alone.",
        )

    def create_text_node(self, layer: layers.TypeLayer) -> ET.Element:
        """Create SVG text node from a TypeLayer."""
        text_setting = TypeSetting(layer._data)
        if has_optical_kerning(self.psd, layer, text_setting):
            self.report(
                "text-kerning-approximated",
                "Optical kerning is Photoshop's shape-based spacing; output uses "
                "font metrics kerning instead.",
            )

        warp_style = text_setting.warp_style
        if warp_style not in (None, "warpNone") and not text_setting.has_warp():
            self.report(
                "text-warp-unsupported",
                "Only arc text warp is supported; the text is rendered unwarped.",
                severity=Severity.WARNING,
                warp_style=warp_style,
            )

        # Determine if we should use foreignObject
        # Only use for bounding box text when explicitly enabled
        use_foreign_object = (
            self.text_wrapping_mode == TextWrappingMode.FOREIGN_OBJECT
            and text_setting.shape_type == ShapeType.BOUNDING_BOX
        )

        if use_foreign_object:
            return self._create_foreign_object_text(text_setting, layer)
        return self._create_native_svg_text(text_setting, layer)

    def _create_text_path_node(
        self,
        text_setting: TypeSetting,
        text_node: ET.Element,
        start_offset: str,
        single_paragraph: bool,
    ) -> tuple[ET.Element, ET.Element]:
        """Create a textPath for a warped text layer."""
        defs = self.create_node("defs")
        warp_path = self.create_node(
            "path",
            parent=defs,
            d=text_setting.get_warp_path(),
            id=self.auto_id("warp-path"),
        )
        # Chromium resolves a percentage against the SVG viewport, not the
        # curved path. At either endpoint that extends text past the path and
        # clips glyphs. Use the actual path length for supported single lines.
        text_length = None
        if abs(text_setting.warp_value) > 50:
            text_length = (
                svg_utils.num2str(text_setting.get_warp_path_length())
                if single_paragraph
                else "100%"
            )
        text_path_node = self.create_node(
            "textPath",
            parent=text_node,
            startOffset=start_offset,
            href=svg_utils.get_uri(warp_path),
            lengthAdjust="spacingAndGlyphs",
            method="stretch",
            textLength=text_length,
        )
        return text_path_node, warp_path

    def _create_native_svg_text(
        self, text_setting: TypeSetting, layer: layers.TypeLayer
    ) -> ET.Element:
        """Create native SVG <text> element (current implementation).

        Args:
            text_setting: TypeSetting object with text data.
            layer: Source layer for matching the saved Photoshop composition.

        Returns:
            text element with nested tspan elements.
        """
        # Use native x, y attributes for translation-only transforms
        transform = text_setting.transform
        layer_scale = _uniform_layer_scale(transform)
        uses_native_positioning = (
            transform.is_translation_only() and not text_setting.has_warp()
        )

        source = _logical_paragraphs(list(text_setting))
        apply_saved_palt(self.psd, layer, text_setting, source)
        wraps = saved_wraps(self.psd, layer, text_setting, source)
        if not wraps and text_setting.shape_type == ShapeType.BOUNDING_BOX:
            self.report(
                "text-wrapping-not-applied",
                "Bounding box text keeps explicit paragraph and Shift+Enter "
                "breaks but does not wrap automatically, so lines Photoshop "
                "wrapped to fit the box run on.",
            )
        groups = wraps or [_split_soft_lines(paragraph) for paragraph in source]
        native_lines = [
            (line, line_index == 0)
            for group in groups
            for line_index, line in enumerate(group)
        ]
        paragraphs = [line for line, _ in native_lines]
        if not paragraphs:
            return self.create_node("text")
        kerning_limits = manual_kerning_limits(
            self.psd, layer, text_setting, paragraphs
        )
        saved_offsets = (
            saved_punctuation_offsets(self.psd, layer, text_setting, paragraphs)
            if not self.text_letter_spacing_offset
            else {}
        )
        quarter_em = (
            saved_quarter_em_spacing(
                self.psd, layer, text_setting, paragraphs, saved_offsets
            )
            if not self.text_letter_spacing_offset
            else {}
        )
        first_spans = [
            next((span for span in paragraph if span.text.strip("\r")), None)
            for paragraph in paragraphs
        ]
        use_point_bounds_midpoint = (
            text_setting.shape_type == ShapeType.POINT
            and text_setting.writing_direction == WritingDirection.HORIZONTAL_TB
            and not text_setting.has_warp()
            and all(paragraph.get_text_anchor() == "middle" for paragraph in paragraphs)
            and all(span is None or span.style.kerning == 0 for span in first_spans)
        )
        baseline_reference_em = self._alignment_reference_size(
            paragraphs[0], text_setting
        )
        if baseline_reference_em == 0.0 and paragraphs[0].spans:
            # A blank first paragraph has no glyph to align, but its styled
            # em box still places the baseline of the whole text element.
            baseline_reference_em = max(
                self._cross_axis_em(span, text_setting) for span in paragraphs[0].spans
            )

        # Check if any span needs whitespace preservation
        needs_preserve = any(
            _needs_whitespace_preservation(span.text)
            for paragraph in paragraphs
            for span in paragraph
        )

        if uses_native_positioning:
            # Don't set x/y on parent - each tspan will have its own position
            text_node = self.create_node(
                "text", xml_space="preserve" if needs_preserve else None
            )
        else:
            # Use transform for non-translation transforms
            text_node = self.create_node(
                "text",
                transform=transform.to_svg_matrix(),
                xml_space="preserve" if needs_preserve else None,
            )

        is_vertical = text_setting.writing_direction == WritingDirection.VERTICAL_RL
        if is_vertical:
            svg_utils.set_attribute(text_node, "writing-mode", "vertical-rl")

        # Non-uniform scaling shared by every span is applied to the <text> element,
        # where transforms are honored by all renderers.
        origins = [
            self._compute_paragraph_position(
                text_setting,
                line,
                baseline_reference_em,
                use_point_bounds_midpoint,
                saved_wrap=bool(wraps),
                starts_paragraph=starts_paragraph,
            )
            for line, starts_paragraph in native_lines
        ]
        text_element_scale = self._apply_text_element_scaling(
            text_setting, text_node, paragraphs, uses_native_positioning, origins
        )

        container_node = text_node
        warp_path = None
        if text_setting.has_warp():
            # Keep the existing placement for unsupported multi-paragraph warp
            # and Justify All until those modes have their own rendering rules.
            single_paragraph = (
                len(paragraphs) == 1
                and paragraphs[0].justification != Justification.JUSTIFY_ALL
            )
            start_offset = "50%"
            if single_paragraph:
                start_offset = {
                    None: "0%",
                    "middle": "50%",
                    "end": "100%",
                }[paragraphs[0].get_text_anchor()]
            container_node, warp_path = self._create_text_path_node(
                text_setting, text_node, start_offset, single_paragraph
            )

        # Paragraph baselines advance along the block axis. Keep the absolute offset
        # so per-span transforms can be anchored at the rendered paragraph origin.
        paragraph_offset_x = 0.0
        paragraph_offset_y = 0.0
        previous_visible_size: float | None = None
        previous_uses_manual_leading = False
        pending_advance = 0.0

        with self.set_current(container_node):
            for i, (paragraph, starts_paragraph) in enumerate(native_lines):
                visible_size = _visible_font_size(paragraph)
                uses_manual_leading = is_vertical and _has_manual_leading(paragraph)
                first_position = i == 0 or (
                    previous_visible_size is None
                    and (not is_vertical or visible_size is not None)
                )
                advance: tuple[float | None, float | None] = (None, None)
                if paragraph.saved_baseline is not None:
                    pending_advance = 0.0
                elif i > 0:
                    previous = paragraphs[i - 1]
                    block_advance = (
                        paragraph.compute_leading()
                        if is_vertical
                        else _horizontal_advance(previous, paragraph)
                    )
                    if (
                        is_vertical
                        and previous_visible_size is not None
                        and visible_size is not None
                        and previous_uses_manual_leading
                        and uses_manual_leading
                    ):
                        # Vertical columns advance between em centers.
                        block_advance += (visible_size - previous_visible_size) / 2
                    if starts_paragraph:
                        block_advance += _paragraph_spacing(previous, paragraph)
                    # Empty tspans have no glyph to receive dx or dy.
                    pending_advance += block_advance
                    if visible_size is not None:
                        advance = _paragraph_advance(
                            text_setting.writing_direction, pending_advance
                        )
                        pending_advance = 0.0
                if visible_size is not None:
                    previous_visible_size = visible_size
                    previous_uses_manual_leading = uses_manual_leading
                line_offset = self._line_start_kerning_offset(
                    text_setting, paragraph, text_element_scale
                )
                origin_x, origin_y = origins[i]
                if text_setting.writing_direction == WritingDirection.HORIZONTAL_TB:
                    origin_x += line_offset
                else:
                    origin_y += line_offset
                paragraph_node = self._create_paragraph_node(
                    text_setting,
                    origin_x,
                    origin_y,
                    advance,
                    paragraph.get_text_anchor(),
                    first_paragraph=first_position,
                    uses_native_positioning=uses_native_positioning,
                    saved_position=paragraph.saved_baseline is not None,
                )
                self._apply_justification(paragraph, paragraph_node, text_setting)
                if uses_native_positioning:
                    origin_x += transform.tx
                    origin_y += transform.ty
                paragraph_offset_x += advance[0] or 0.0
                paragraph_offset_y += advance[1] or 0.0
                origin_x += paragraph_offset_x
                origin_y += paragraph_offset_y
                if i in saved_offsets:
                    dx = []
                    for value in saved_offsets[i]:
                        rounded = svg_utils.num2str(value)
                        dx.append("0" if rounded == "-0" else rounded)
                    while dx and dx[-1] == "0":
                        dx.pop()
                    if dx:
                        paragraph_node.set("dx", " ".join(dx))
                elif i in quarter_em:
                    paragraph_node.set("dx", quarter_em[i])
                previous_font_size: float | None = None
                final_span: EmittedSpan | None = None
                alignment_reference_size = self._alignment_reference_size(
                    paragraph, text_setting
                )
                for span in paragraph:
                    emitted = self._add_text_span(
                        text_setting,
                        paragraph_node,
                        span,
                        paragraph_origin=(origin_x, origin_y),
                        text_element_scale=text_element_scale,
                        kerning_reference_size=previous_font_size,
                        kerning_limit=kerning_limits.get(span.start),
                        positioned=i in saved_offsets,
                        alignment_reference_size=alignment_reference_size,
                    )
                    # Manual kerning belongs to the boundary before the current
                    # character. Empty and carriage-return-only runs do not create
                    # such a boundary and must not replace the preceding size.
                    if span.text.strip("\r"):
                        previous_font_size = emitted.font_size
                        final_span = emitted
                # SVG counts tracking after the last character in the line's
                # advance width, even though Photoshop applies tracking only
                # between characters. Remove it for every alignment so the
                # emitted line has the same width as the Photoshop line.
                if final_span is not None:
                    _isolate_trailing_letter_spacing(
                        paragraph_node, final_span.trailing_letter_spacing
                    )

        if text_setting.has_warp():
            # When there is <textPath>, we can only optimize at the paragraph level.
            for child in container_node:
                svg_utils.merge_common_child_attributes(
                    child,
                    excludes=_UNHOISTABLE_TEXT_ATTRIBUTES,
                )
                svg_utils.merge_consecutive_siblings(child)
                svg_utils.merge_offset_siblings(child)
                svg_utils.merge_singleton_children(child)
                svg_utils.merge_attribute_less_children(child)
        else:
            svg_utils.merge_common_child_attributes(
                text_node,
                excludes=_UNHOISTABLE_TEXT_ATTRIBUTES,
            )
            svg_utils.merge_consecutive_siblings(text_node)
            svg_utils.merge_offset_siblings(text_node)
            svg_utils.merge_singleton_children(
                text_node, pinned_attributes=_TSPAN_PINNED_ATTRIBUTES
            )
            svg_utils.merge_attribute_less_children(text_node)
        if layer_scale is not None:
            if _fold_uniform_text_scale(text_node, transform, layer_scale):
                if warp_path is not None:
                    warp_path.set("d", text_setting.get_warp_path(layer_scale))
        return text_node

    def _line_start_kerning_offset(
        self,
        text_setting: TypeSetting,
        paragraph: Paragraph,
        text_element_scale: float | None,
    ) -> float:
        """Normalize the first drawn character's kerning to a line offset.

        At a line start there is no preceding character to kern against. Its
        recorded value instead moves the line origin along the inline axis.
        Use that character's emitted em so the text and layer transforms apply
        to the offset in the same way as they apply to its glyphs.
        """
        first = next((span for span in paragraph if span.text.strip("\r")), None)
        if first is None or first.style.kerning == 0:
            return 0.0
        style = first.style
        scaling = self._calculate_text_scaling(
            style.font_size,
            style.horizontal_scale,
            style.vertical_scale,
            text_setting.writing_direction,
            text_scale_applied=text_element_scale is not None,
        )
        emitted_size = self._script_font_size(
            text_setting, style.font_baseline, scaling.font_size
        )
        return style.kerning / 1000 * emitted_size

    @staticmethod
    def _script_font_size(
        text_setting: TypeSetting, font_baseline: FontBaseline, font_size: float
    ) -> float:
        """Return the font size after Photoshop's script reduction."""
        if font_baseline == FontBaseline.SUPERSCRIPT:
            return font_size * text_setting.superscript_size
        if font_baseline == FontBaseline.SUBSCRIPT:
            return font_size * text_setting.subscript_size
        return font_size

    def _apply_text_element_scaling(
        self,
        text_setting: TypeSetting,
        text_node: ET.Element,
        paragraphs: list[Paragraph],
        uses_native_positioning: bool,
        origins: list[tuple[float, float]],
    ) -> float | None:
        """Apply layer-wide non-uniform text scaling to the <text> element.

        When every span shares the same non-uniform scale, the scaling can be
        expressed as a transform on the ``<text>`` element instead of the spans.
        Unlike ``transform`` on ``<tspan>`` (SVG 2.0 only, ignored by browsers and
        resvg), this renders everywhere, so glyph proportions, advance widths and
        text alignment all match Photoshop.

        Only the inline (advance) axis is scaled here; the cross axis is carried by
        ``font-size`` so that explicit paragraph offsets keep their leading.
        The transform is anchored at the paragraph origin so that text alignment is
        preserved.

        Args:
            text_setting: Type setting object with writing direction and transform.
            text_node: The ``<text>`` element to scale.
            paragraphs: Paragraphs of the text layer.
            uses_native_positioning: Whether native x/y positioning is used.
            origins: Local line origins before kerning and translation.

        Returns:
            The inline-axis scale factor applied to the ``<text>`` element, meaning
            spans must only carry the cross-axis scale in their font-size, or None
            when the scaling has to stay on the spans.
        """
        # Warped text is laid out along a <textPath>; scaling the <text> element
        # would distort the warp path itself.
        if text_setting.has_warp():
            return None

        scale = _common_span_scale(paragraphs)
        if scale is None:
            return None

        # Justify All sets textLength on the paragraph, which the scale would stretch.
        if any(
            paragraph.justification == Justification.JUSTIFY_ALL
            for paragraph in paragraphs
        ):
            return None

        is_horizontal = text_setting.writing_direction == WritingDirection.HORIZONTAL_TB

        # The transform is anchored at a single point, so every paragraph must share
        # the same anchor position on the inline axis. Comparing positions rather
        # than justification is deliberate: scaling about a shared anchor is exact
        # for "start", "middle" and "end" alike, so point text keeps the exact path
        # even when its paragraphs are justified differently.
        anchors = {origin[0 if is_horizontal else 1] for origin in origins}
        if len(anchors) != 1:
            return None

        horizontal_scale, vertical_scale = scale
        x, y = origins[0]
        if uses_native_positioning:
            x += text_setting.transform.tx
            y += text_setting.transform.ty

        # font-size carries the cross-axis scale, the transform the inline axis.
        if is_horizontal:
            inline_scale = (horizontal_scale / vertical_scale, 1.0)
        else:
            inline_scale = (1.0, vertical_scale / horizontal_scale)

        svg_utils.append_attribute(
            text_node, "transform", _scale_about(inline_scale, (x, y))
        )
        return inline_scale[0] if is_horizontal else inline_scale[1]

    def _create_foreign_object_text(
        self, text_setting: TypeSetting, layer: layers.TypeLayer
    ) -> ET.Element:
        """Create <foreignObject> with XHTML content for text wrapping.

        This method creates a foreignObject element containing XHTML div/p/span
        elements with CSS styling. This enables proper text wrapping for bounding
        box text, which is not natively supported by SVG.

        Args:
            text_setting: TypeSetting object with text data.
            layer: Source layer whose TextIndex identifies its saved story.

        Returns:
            foreignObject element containing XHTML content.

        Note:
            - Requires XHTML namespace for proper rendering
            - Supported by modern browsers (Chrome, Firefox, Safari, Edge)
            - Not supported by resvg/resvg-py or many other SVG renderers
              (PDF converters, design tools)
        """
        bounds = text_setting.box_bounds
        transform = text_setting.transform
        layer_scale = _uniform_layer_scale(transform)

        # Create foreignObject element with bounding box dimensions
        foreign_obj = self.create_node(
            "foreignObject",
            x=transform.tx + bounds.left,
            y=transform.ty + bounds.top,
            width=bounds.width,
            height=bounds.height,
            # A foreignObject establishes its own viewport and clips to it,
            # independently of the container's CSS overflow. Both have to allow
            # the overflow through for either to have any effect.
            overflow="visible",
        )

        # Apply non-translation transform if needed
        if not transform.is_translation_only():
            svg_utils.set_attribute(foreign_obj, "transform", transform.to_svg_matrix())

        paragraphs = _logical_paragraphs(list(text_setting))
        apply_saved_palt(self.psd, layer, text_setting, paragraphs)
        wraps = saved_wraps(self.psd, layer, text_setting, paragraphs)
        if wraps:
            paragraphs = paragraphs[: len(wraps)]
            # Clip the source too: a justified final paragraph still reflows
            # from its original spans, including spaces between saved lines.
            end = wraps[-1][-1].spans[-1].end
            last = paragraphs[-1]
            if _is_justified(last) and end < last.spans[-1].end:
                paragraphs[-1] = replace(
                    last,
                    spans=[
                        replace(span, end=end, text=span.text[: end - span.start])
                        if span.end > end
                        else span
                        for span in last
                        if span.start < end
                    ],
                )
        if not wraps or any(_is_justified(p) for p in paragraphs):
            self.report(
                "text-wrapping-renderer-dependent",
                "Bounding box text is wrapped by the renderer, so line breaks "
                "can differ from Photoshop.",
            )
        has_hyphenation = any(p.style.auto_hyphenate for p in paragraphs)

        self._report_certain_overflow(paragraphs, text_setting, bounds)

        # Create XHTML div container with proper namespace
        container_styles = self._get_foreign_object_container_styles(
            text_setting, bounds
        )
        adjust_leading = _needs_paragraph_alignment(paragraphs)
        if adjust_leading:
            # Keep signed margins from collapsing between adjacent paragraphs.
            container_styles.update({"display": "flex", "flex-direction": "column"})
        div = svg_utils.create_xhtml_node(
            "div",
            parent=foreign_obj,
            style=svg_utils.styles_to_string(container_styles),
            lang="en" if has_hyphenation else None,
        )

        # Add paragraphs. The gap belongs to the break before a paragraph, so each
        # one needs its predecessor to know how far it sits from it.
        for index, paragraph in enumerate(paragraphs):
            spacing = (
                _paragraph_spacing(paragraphs[index - 1], paragraph) if index else 0.0
            )
            self._add_foreign_object_paragraph(
                div,
                paragraph,
                text_setting,
                first_paragraph=index == 0,
                spacing=spacing,
                # A forced break makes the preceding line a CSS last line.
                lines=wraps[index] if wraps and not _is_justified(paragraph) else None,
                adjust_leading=adjust_leading,
            )

        if adjust_leading and any(p.style.leading_type == 0 for p in paragraphs):
            # Keep trimming and its compensating margin together. Firefox can
            # resolve the margin even when it cannot trim the line box.
            div.set("data-psd2svg-baseline", "")
            svg_utils.create_xhtml_node(
                "style",
                parent=div,
                text=(
                    "@supports (text-box: trim-both cap alphabetic) and "
                    "(margin-block-start: calc(1lh - 1cap)) { "
                    "[data-psd2svg-baseline] { "
                    "--psd2svg-trim: trim-both cap alphabetic; "
                    "--psd2svg-gap: calc(1lh - 1cap); } }"
                ),
            )

        if layer_scale is not None:
            _fold_uniform_text_scale(foreign_obj, transform, layer_scale)
        return foreign_obj

    def _compute_paragraph_position(
        self,
        text_setting: TypeSetting,
        paragraph: Paragraph,
        baseline_reference_em: float,
        use_point_bounds_midpoint: bool,
        *,
        saved_wrap: bool,
        starts_paragraph: bool,
    ) -> tuple[float, float]:
        """Return the local line anchor before kerning and layer translation."""
        text_anchor = paragraph.get_text_anchor()
        x = 0.0
        y = 0.0
        if text_setting.shape_type == ShapeType.BOUNDING_BOX:
            if text_setting.writing_direction == WritingDirection.HORIZONTAL_TB:
                # Place the alphabetic baseline explicitly. Photoshop's box top
                # is relative to the em box, whose lower 12% is below that baseline.
                y = text_setting.bounds.top + baseline_reference_em * (
                    1.0 - EM_BOX_DESCENT_RATIO
                )
                if saved_wrap:
                    # Saved horizontal lines use the text frame, not the ink bounds.
                    style = paragraph.style
                    frame = text_setting.box_bounds
                    left = frame.left + style.start_indent
                    if starts_paragraph:
                        left += style.first_line_indent
                    right = frame.right - style.end_indent
                    if paragraph.saved_baseline is not None:
                        y = paragraph.saved_baseline
                    if text_anchor == "end":
                        return right, y
                    if text_anchor == "middle":
                        return (left + right) / 2, y
                    return left, y
                if text_anchor == "end":
                    x = text_setting.bounds.right
                elif text_anchor == "middle":
                    x = (text_setting.bounds.left + text_setting.bounds.right) / 2
            elif text_setting.writing_direction == WritingDirection.VERTICAL_RL:
                # SVG centres vertical glyphs on the default baseline. Shift by
                # half the em so the first column starts at the box's right edge.
                x = text_setting.bounds.right - baseline_reference_em / 2.0
                if text_anchor == "end":
                    y = text_setting.bounds.bottom
                elif text_anchor == "middle":
                    y = (text_setting.bounds.top + text_setting.bounds.bottom) / 2
        elif use_point_bounds_midpoint and text_anchor == "middle":
            # Photoshop's point-text transform places the local origin, while
            # its recorded text bounds can be asymmetric about that origin.
            # Center the SVG run at the recorded bounds midpoint in local
            # coordinates so the layer transform also scales this offset.
            x = (text_setting.bounds.left + text_setting.bounds.right) / 2

        return x, y

    def _create_paragraph_node(
        self,
        text_setting: TypeSetting,
        x: float,
        y: float,
        advance: tuple[float | None, float | None],
        text_anchor: str | None,
        first_paragraph: bool,
        uses_native_positioning: bool,
        saved_position: bool,
    ) -> ET.Element:
        """Create paragraph node with positioning attributes.

        Paragraphs reset their inline-axis position and advance relatively along
        the block axis: ``x``/``dy`` for horizontal text and ``y``/``dx`` for
        ``vertical-rl`` text.

        Args:
            text_setting: Type setting object containing transform information.
            saved_position: Emit both coordinates for a composed line.
            x: Base x position.
            y: Base y position.
            advance: Block-axis (dx, dy) move from the previous paragraph.
            text_anchor: SVG text-anchor value.
            first_paragraph: Whether this is the first paragraph.
            uses_native_positioning: Whether native x/y positioning is used.

        Returns:
            New tspan element with appropriate position attributes.
        """
        # Add transform offset if using native positioning
        if uses_native_positioning:
            transform = text_setting.transform
            x += transform.tx
            y += transform.ty

        is_vertical = text_setting.writing_direction == WritingDirection.VERTICAL_RL

        # Saved lines have absolute positions. Otherwise only the first line
        # sets the block-axis origin and subsequent lines advance by dx or dy.
        if saved_position:
            should_set_x = should_set_y = True
        elif is_vertical:
            should_set_x = first_paragraph and (uses_native_positioning or x != 0.0)
            should_set_y = uses_native_positioning or y != 0.0 or not first_paragraph
        elif uses_native_positioning:
            should_set_x = True
            should_set_y = first_paragraph
        else:
            should_set_x = x != 0.0 or not first_paragraph
            should_set_y = y != 0.0 and first_paragraph

        advance_x, advance_y = advance

        # Create paragraph node with explicit positioning.
        return self.create_node(
            "tspan",
            text_anchor=text_anchor,
            x=x if should_set_x else None,
            y=y if should_set_y else None,
            dx=advance_x,
            dy=advance_y,
        )

    def _apply_justification(
        self,
        paragraph: Paragraph,
        paragraph_node: ET.Element,
        text_setting: TypeSetting,
    ) -> None:
        """Apply justification settings to paragraph node.

        Args:
            paragraph: Paragraph object containing justification settings.
            paragraph_node: SVG tspan element to apply justification to.
            text_setting: Type setting object containing bounds information.
        """
        if paragraph.justification == Justification.JUSTIFY_ALL:
            self.report(
                "text-justify-all-approximated",
                "Justify All is approximated with textLength on the paragraph.",
            )
            svg_utils.set_attribute(
                paragraph_node,
                "textLength",
                text_setting.bounds.width,
            )
            svg_utils.set_attribute(paragraph_node, "lengthAdjust", "spacingAndGlyphs")

    @staticmethod
    def _get_proportional_metrics_feature(
        text_setting: TypeSetting, span: Span
    ) -> str | None:
        """Get the OpenType proportional-metrics feature for a text span."""
        if span.style.saved_palt is not None:
            return "palt" if span.style.saved_palt else None
        if not span.style.auto_kerning or not text_setting.is_japanese_font(
            span.style.font
        ):
            return None
        if text_setting.writing_direction == WritingDirection.VERTICAL_RL:
            return "vpal"
        return "palt"

    def _add_text_span(
        self,
        text_setting: TypeSetting,
        paragraph_node: ET.Element,
        span: Span,
        paragraph_origin: tuple[float, float] = (0.0, 0.0),
        text_element_scale: float | None = None,
        kerning_reference_size: float | None = None,
        alignment_reference_size: float | None = None,
        kerning_limit: float | None = None,
        positioned: bool = False,
    ) -> EmittedSpan:
        """Add a text span to the paragraph node.

        Args:
            text_setting: Type setting object with writing direction and metrics.
            paragraph_node: Parent paragraph tspan.
            span: Style span to render.
            paragraph_origin: Absolute position of the paragraph, used to anchor
                per-span transforms.
            text_element_scale: Inline-axis scale already applied to the parent
                ``<text>`` element by :meth:`_apply_text_element_scaling`, if any.
            kerning_reference_size: Emitted font size of the preceding drawable
                character, or None at a paragraph boundary.
            alignment_reference_size: Largest em box in the paragraph, which
                character alignment aligns this span to, or None to leave the
                span where SVG puts it.
            positioned: Whether the line uses saved glyph spacing.
            kerning_limit: Maximum tightening in thousandths of the preceding
                character's em, if known.

        Returns:
            The emitted ``<tspan>`` with the metrics later spans and the
            paragraph need.
        """
        style = span.style
        # Get PostScript name from font index - no font resolution needed
        postscript_name = text_setting.get_postscript_name(style.font)

        # Handle horizontal and vertical scaling
        scaling = self._calculate_text_scaling(
            style.font_size,
            style.horizontal_scale,
            style.vertical_scale,
            text_setting.writing_direction,
            text_scale_applied=text_element_scale is not None,
        )
        scaled_font_size = scaling.font_size
        emitted_font_size = self._script_font_size(
            text_setting, style.font_baseline, scaled_font_size
        )

        # Faux bold thickens the outline of the specified face rather than
        # selecting a bolder one, so emit it as a stroke on the glyph and leave
        # font-weight to the face itself. paint-order="stroke" keeps the
        # thickening outside the fill instead of eating into it.
        stroke = style.get_stroke_color()
        stroke_width: float | None = None
        stroke_linejoin: str | None = None
        paint_order: str | None = None
        if style.faux_bold:
            fill_color = style.get_fill_color()
            if style.stroke_flag and stroke != "none":
                # stroke/stroke-width are already taken by the PSD character
                # stroke, whose own width psd2svg does not read yet.
                self._report_faux_bold_skipped()
            elif fill_color != "none":
                # Thicken the glyph in the colour it is painted in.
                # get_fill_color() returns None both for SVG's default black and
                # for a disabled fill, which psd2svg also renders black today.
                stroke = fill_color if fill_color else "#000000"
                stroke_width = FAUX_BOLD_STROKE_RATIO * emitted_font_size
                # Photoshop offsets the contour, which is round at a convex
                # corner; the default miter join would spike there instead.
                stroke_linejoin = "round"
                paint_order = "stroke"

        # Character alignment and the authored baseline shift both move the run
        # across the writing direction, and a script replaces the authored shift
        # rather than adding to it. Summing them into one attribute keeps the
        # <tspan>s independent of each other, so no offset can accumulate.
        baseline_shift = self._character_alignment_shift(
            span, text_setting, alignment_reference_size
        )
        if style.font_baseline == FontBaseline.SUPERSCRIPT:
            baseline_shift += scaling.baseline_size * text_setting.superscript_position
        elif style.font_baseline == FontBaseline.SUBSCRIPT:
            baseline_shift -= scaling.baseline_size * text_setting.subscript_position
        else:
            baseline_shift += style.baseline_shift

        with self.set_current(paragraph_node):
            tspan = self.create_node(
                "tspan",
                text=span.text.strip("\r"),  # Remove carriage return characters
                font_size=scaled_font_size,
                font_family=svg_utils.quote_font_family(postscript_name)
                if postscript_name
                else None,
                font_style="italic"
                if style.faux_italic
                else None,  # Only for faux italic
                fill=style.get_fill_color(),
                stroke=stroke,
                stroke_width=stroke_width,
                stroke_linejoin=stroke_linejoin,
                paint_order=paint_order,
                baseline_shift=baseline_shift
                if abs(baseline_shift) >= NEGLIGIBLE_MARGIN_THRESHOLD
                else None,
            )
        if style.font_caps == FontCaps.ALL_CAPS:
            svg_utils.add_style(tspan, "text-transform", "uppercase")
        elif style.font_caps == FontCaps.SMALL_CAPS:
            # NOTE: Using text_settings.small_caps_size with text-transform
            # may be more accurate.
            svg_utils.set_attribute(tspan, "font-variant", "small-caps")

        if style.underline:
            svg_utils.append_attribute(tspan, "text-decoration", "underline")
        if style.strikethrough:
            svg_utils.append_attribute(tspan, "text-decoration", "line-through")

        if positioned:
            _apply_saved_spacing(tspan)
        else:
            feature = self._get_proportional_metrics_feature(text_setting, span)
            if feature is not None:
                svg_utils.add_style(tspan, "font-feature-settings", f"'{feature}'")

        # Apply ligature settings using font-variant-ligatures
        # Photoshop defaults to ligatures=True (common ligatures enabled)
        # CSS default behavior is 'normal' which enables common ligatures
        # Only set font-variant-ligatures when it differs from the default
        if not style.ligatures and not style.discretionary_ligatures:
            # Both disabled -> none
            svg_utils.add_style(tspan, "font-variant-ligatures", "none")
        elif style.ligatures and not style.discretionary_ligatures:
            # Only common ligatures enabled (Photoshop default, CSS default)
            # Skip setting attribute - this is the default CSS behavior
            pass
        elif not style.ligatures and style.discretionary_ligatures:
            # Only discretionary ligatures enabled (uncommon case)
            svg_utils.add_style(
                tspan, "font-variant-ligatures", "discretionary-ligatures"
            )
        else:
            # Both enabled
            svg_utils.add_style(
                tspan,
                "font-variant-ligatures",
                "common-ligatures discretionary-ligatures",
            )

        # NOTE: Photoshop uses different values for subscript position/size.
        # Using baseline-shift with sub or super will result in inaccurate rendering.
        # The shift itself is summed into baseline-shift above; only the reduced
        # size is left to set here.
        if style.font_baseline in (FontBaseline.SUPERSCRIPT, FontBaseline.SUBSCRIPT):
            svg_utils.set_attribute(tspan, "font-size", emitted_font_size)

        # Apply letter spacing from tracking, tsume, and optional global offset
        # NOTE: Tracking is in 1/1000 em units.
        # NOTE: Tsume is a percentage (0-1) that reduces spacing
        # by that amount of font size.
        # NOTE: It seems Photoshop applies 1/10 of the tsume value
        # to letter spacing.
        # NOTE: There is a slight offset difference for the first charactor because
        # letter-spacing applies after the character.
        tracking_spacing = style.tracking / 1000 * scaled_font_size
        letter_spacing = tracking_spacing
        letter_spacing -= style.tsume / 10 * scaled_font_size  # Tsume tightens spacing
        # NOTE: Unlike tracking and tsume, the offset is an absolute value in pixels,
        # so it is divided by the scale of the <text> element to keep it absolute.
        if text_element_scale is not None:
            letter_spacing += self.text_letter_spacing_offset / text_element_scale
        else:
            letter_spacing += self.text_letter_spacing_offset

        # Only set letter-spacing if non-zero (or if offset makes it non-zero)
        if letter_spacing != 0:
            svg_utils.set_attribute(
                tspan,
                "letter-spacing",
                letter_spacing,
            )

        # Apply kerning adjustment (manual kerning in 1/1000 em units)
        # Kerning adjusts the spacing BEFORE the current character
        # (between previous and current).
        # We use dx/dy to shift the character position, which effectively
        # adjusts the space before it.
        # NOTE: letter-spacing adds space AFTER characters,
        # so we can't use it for kerning.
        if (
            style.kerning != 0
            and kerning_reference_size is not None
            and span.text.strip("\r")
        ):
            kerning: float = style.kerning
            if text_setting.writing_direction == WritingDirection.HORIZONTAL_TB:
                if kerning < 0 and kerning_limit is not None:
                    kerning = max(kerning, -kerning_limit)
                svg_utils.set_attribute(
                    tspan, "dx", kerning / 1000 * kerning_reference_size
                )
            elif text_setting.writing_direction == WritingDirection.VERTICAL_RL:
                svg_utils.set_attribute(
                    tspan, "dy", kerning / 1000 * kerning_reference_size
                )

        # Apply the residual cross-axis scale when spans disagree on their scaling
        # and it could not be applied to the <text> element.
        # (Uniform scaling is already handled via scaled_font_size above.)
        if scaling.transform_scale is not None:
            self.report(
                "text-span-scale-unsupported",
                "Non-uniform text scaling on individual spans is not supported by "
                "SVG renderers, which ignore transform on <tspan>. Advance widths "
                "and text positions are preserved, but the glyphs will not be "
                "scaled across the writing direction. Consider using "
                "enable_text=False to rasterize text layers.",
            )

            # Anchor the scale at the paragraph position so that it does not shift
            # the text. The optimizer may move this transform up to the <text>
            # element when the paragraph holds a single span, where renderers do
            # honor it; the anchor keeps that promotion correct.
            #
            # Text on a <textPath> follows the path instead of a paragraph baseline,
            # so there is no origin to anchor at. Emitting the scale anyway would
            # displace the run in a renderer that honors it, which is worse than
            # leaving the cross axis unscaled.
            if not text_setting.has_warp():
                svg_utils.append_attribute(
                    tspan,
                    "transform",
                    _scale_about(scaling.transform_scale, paragraph_origin),
                )

        if (
            text_setting.writing_direction == WritingDirection.VERTICAL_RL
            and style.baseline_direction == 1
        ):
            # NOTE: Only Chromium-based browsers support
            # 'text-orientation: upright' for SVG.
            self.report(
                "text-upright-renderer-dependent",
                "Upright glyphs use text-orientation, which only Chromium-based "
                "browsers support in SVG.",
            )
            svg_utils.add_style(tspan, "text-orientation", "upright")
            # NOTE: glyph-orientation-vertical is deprecated but may help
            # with compatibility.
            # svg_utils.set_attribute(tspan, "glyph-orientation-vertical", "90")
        return EmittedSpan(tspan, emitted_font_size, letter_spacing - tracking_spacing)

    def _calculate_text_scaling(
        self,
        font_size: float,
        horizontal_scale: float,
        vertical_scale: float,
        writing_direction: WritingDirection,
        text_scale_applied: bool = False,
    ) -> TextScaling:
        """Calculate font-size scaling for text spans.

        Non-uniform scaling cannot be expressed on a ``<tspan>``: ``transform`` is
        SVG 2.0 only and is ignored by browsers and resvg alike. The font-size
        therefore carries the scale of the inline (advance) axis - horizontal for
        horizontal text, vertical for vertical text - so that glyph advance widths,
        the position of following characters and center/right alignment match
        Photoshop even when the transform is dropped. The remaining cross-axis
        scale is emitted as a transform for SVG 2.0 renderers.

        When the whole layer shares the same scale, the inline axis is instead
        applied to the ``<text>`` element by :meth:`_apply_text_element_scaling`
        and the font-size only carries the cross axis.

        Args:
            font_size: Base font size in pixels.
            horizontal_scale: Horizontal scale factor (default 1.0).
            vertical_scale: Vertical scale factor (default 1.0).
            writing_direction: Writing direction of the text layer.
            text_scale_applied: Whether the inline-axis scale is already applied to
                the parent ``<text>`` element.

        Returns:
            The font size to emit, the reference size for baseline offsets, and the
            residual (sx, sy) transform, if any.
        """
        has_scaling = vertical_scale != 1.0 or horizontal_scale != 1.0
        is_uniform_scale = abs(vertical_scale - horizontal_scale) < SCALE_TOLERANCE

        if not has_scaling:
            return TextScaling(font_size, font_size, None)

        # Validate scale values and determine approach
        if vertical_scale <= 0 or horizontal_scale <= 0:
            logger.debug(
                f"Invalid scale values: horizontal={horizontal_scale}, "
                f"vertical={vertical_scale}. Using original font-size."
            )
            return TextScaling(font_size, font_size, None)

        if is_uniform_scale:
            # Uniform scaling: scale font-size directly (renderer-compatible)
            scaled_font_size = font_size * horizontal_scale
            return TextScaling(scaled_font_size, scaled_font_size, None)

        # Non-uniform scaling: split the scale between the inline and cross axes.
        # NOTE: For vertical text this assumes upright glyphs, whose advance follows
        # the vertical scale. That holds for every glyph in upright orientation
        # (baseline_direction 1) and for CJK glyphs in the default mixed
        # orientation; Latin runs in mixed orientation are rotated and advance by
        # their horizontal scale instead. Orientation is a per-character property
        # there, so it cannot be decided per span. See docs/limitations.rst.
        if writing_direction == WritingDirection.HORIZONTAL_TB:
            inline_scale, cross_scale = horizontal_scale, vertical_scale
        else:
            inline_scale, cross_scale = vertical_scale, horizontal_scale
        # NOTE: This is the size seen by a renderer that drops the residual
        # transform. A renderer that honors it scales the baseline shift as well.
        baseline_size = font_size * cross_scale

        if text_scale_applied:
            # The <text> element carries the inline axis.
            return TextScaling(baseline_size, baseline_size, None)

        residual = cross_scale / inline_scale
        transform_scale = (
            (1.0, residual)
            if writing_direction == WritingDirection.HORIZONTAL_TB
            else (residual, 1.0)
        )
        return TextScaling(font_size * inline_scale, baseline_size, transform_scale)

    def _cross_axis_em(self, span: Span, text_setting: TypeSetting) -> float:
        """Return the size of a span's drawn em box across the writing direction.

        Character alignment measures the em box a run is actually drawn at, so
        this follows the cross-axis scale and the superscript and subscript
        reductions alike. A script run is never itself aligned
        (:meth:`_character_alignment_shift`), but its smaller em box can still
        be the largest on the line and so become what the others align to.
        """
        style = span.style
        em = self._calculate_text_scaling(
            style.font_size,
            style.horizontal_scale,
            style.vertical_scale,
            text_setting.writing_direction,
        ).baseline_size
        if style.font_baseline == FontBaseline.SUPERSCRIPT:
            em *= text_setting.superscript_size
        elif style.font_baseline == FontBaseline.SUBSCRIPT:
            em *= text_setting.subscript_size
        return em

    def _alignment_reference_size(
        self, paragraph: Paragraph, text_setting: TypeSetting
    ) -> float:
        """Return the em box size that character alignment aligns a paragraph to.

        Photoshop aligns every run on a line to the largest em box drawn on it,
        a superscript's reduced one included. Which
        runs share a line is not known without laying the paragraph out, so the
        largest in the whole paragraph stands in for it, the same approximation
        :meth:`_line_box_span` makes. Relative offsets between runs of one line
        are unaffected by the choice; only a line whose largest run sits on
        another line is placed as if that run were present.

        A paragraph break draws nothing and carries the default size, so it must
        not be the run that is measured. A paragraph with nothing else in it
        aligns nothing, unlike :meth:`_line_box_span`, which still has to name a
        font for it.
        """
        spans = [span for span in paragraph.spans if span.text.strip("\r")]
        if not spans:
            return 0.0
        return max(self._cross_axis_em(span, text_setting) for span in spans)

    def _character_alignment_shift(
        self, span: Span, text_setting: TypeSetting, reference_size: float | None
    ) -> float:
        """Return the cross-axis offset that character alignment gives a span.

        The result is a baseline shift: positive raises the run in horizontal
        writing and moves it towards the right in vertical writing, which is
        what both ``baseline-shift`` and the logical CSS inset do.

        Aligning two em boxes by the same fraction of their size moves the
        smaller run by that fraction of the size difference, less whatever SVG
        already aligns it by.
        """
        # A paragraph break is a run of its own carrying the default size, and
        # it draws nothing. It is left out of the reference size, so offsetting
        # it would put an attribute on an invisible <tspan> and keep the
        # optimizer from merging it away.
        if reference_size is None or not span.text.strip("\r"):
            return 0.0
        # Photoshop does not align a superscript or subscript run, whatever its
        # size: measured against a run of the same size that is not one, em box
        # bottom alignment moves it by 3.94px and leaves the script where the
        # Roman baseline mode puts it.
        if span.style.font_baseline != FontBaseline.ROMAN:
            return 0.0
        fraction = _alignment_em_fraction(
            span.style.style_run_alignment, text_setting.writing_direction
        )
        if fraction is None:
            return 0.0
        # A run with no em box has nothing to align, and draws nothing either,
        # so it must not take the whole reference size as its offset.
        em = self._cross_axis_em(span, text_setting)
        if em <= 0.0:
            return 0.0
        default = _default_em_fraction(text_setting.writing_direction)
        return (fraction - default) * (reference_size - em)

    def _report_certain_overflow(
        self,
        paragraphs: list[Paragraph],
        text_setting: TypeSetting,
        bounds: Rectangle,
    ) -> None:
        """Report when the text cannot fit its box whatever the browser does.

        Photoshop's line breaking and the browser's do not agree, so text can
        need more of the block axis than the box holds. Counting every
        paragraph at a single line gives the least it can occupy: exceeding the
        box there means the overflow is certain rather than merely possible.
        The converse - text that only overflows once the browser wraps it -
        needs the layout this converter does not have, and goes unwarned.

        Args:
            paragraphs: Paragraphs of the layer, in order.
            text_setting: TypeSetting object, for the writing direction.
            bounds: Bounding box the paragraphs are laid out in.
        """
        minimum_extent = _minimum_block_extent(paragraphs)
        if minimum_extent is None:
            return

        # vertical-rl advances along x, so the box's block axis is its width.
        # Paragraph indents follow the inline axis, so they do not increase
        # the block extent needed by vertical paragraphs.
        if text_setting.writing_direction == WritingDirection.VERTICAL_RL:
            box_extent = bounds.width
        else:
            box_extent = bounds.height

        if minimum_extent > box_extent:
            self.report(
                "text-overflow",
                "Text needs more room than its box and overflows it; the overflow "
                "renders outside the box instead of being clipped.",
                severity=Severity.WARNING,
                required=round(minimum_extent, 2),
                available=round(box_extent, 2),
            )

    def _get_foreign_object_container_styles(
        self, text_setting: TypeSetting, bounds: Rectangle
    ) -> dict[str, str]:
        """Get CSS styles for foreignObject container div.

        Args:
            text_setting: TypeSetting object with writing direction.
            bounds: Bounding box dimensions.

        Returns:
            Dictionary of CSS property names to values.
        """
        styles = {
            "width": svg_utils.num2str_with_unit(bounds.width),
            "height": svg_utils.num2str_with_unit(bounds.height),
            "margin": "0",
            "padding": "0",
            # The browser breaks lines where Photoshop does not, so clipping
            # would drop text that Photoshop draws.
            #
            # Visible overflow costs the div its block formatting context, so
            # the first paragraph's negative start margin now collapses out and
            # moves the div rather than its contents. Every glyph keeps its
            # place, since the margin shifts the box and the text with it; only
            # a background or a border on the container would show the move.
            # A vertical-rl div keeps a formatting context of its own, its
            # writing mode differing from the parent's, so nothing collapses
            # through it there.
            "overflow": "visible",
            # Ensure padding (from paragraph indents) is included in width/height,
            # not added to it, matching Photoshop's bounding box behavior
            "box-sizing": "border-box",
        }

        if text_setting.writing_direction == WritingDirection.VERTICAL_RL:
            styles["writing-mode"] = "vertical-rl"

        return styles

    def _add_foreign_object_paragraph(
        self,
        container: ET.Element,
        paragraph: Paragraph,
        text_setting: TypeSetting,
        first_paragraph: bool,
        spacing: float,
        lines: list[Paragraph] | None = None,
        adjust_leading: bool = False,
    ) -> None:
        """Add a paragraph as XHTML <p> element.

        Args:
            container: Parent XHTML div element.
            paragraph: Paragraph object containing style and spans.
            text_setting: TypeSetting object for font info lookup.
            first_paragraph: Whether this is the first paragraph of the layer.
            spacing: Block-axis gap from the previous paragraph.
            lines: Saved visible lines, or None for browser wrapping.
            adjust_leading: Apply font-relative spacing across size changes.
        """
        # Get paragraph CSS styles
        p_styles = self._get_foreign_object_paragraph_styles(
            paragraph, text_setting, first_paragraph, spacing
        )

        if adjust_leading:
            _align_paragraph(p_styles, paragraph, first_paragraph, spacing)
        if not _renders_content(paragraph):
            # An empty span contributes no line box, even at the same font size.
            p_styles["block-size"] = "1lh"
        if lines:
            p_styles["white-space"] = "pre"
        elif any(_needs_whitespace_preservation(span.text) for span in paragraph):
            p_styles["white-space"] = "pre-wrap"

        # Create <p> element
        p_elem = svg_utils.create_xhtml_node(
            "p",
            parent=container,
            style=svg_utils.styles_to_string(p_styles),
        )

        if any(SOFT_LINE_BREAK in span.text for span in paragraph):
            for line in _split_soft_lines(paragraph):
                line_elem = svg_utils.create_xhtml_node(
                    "span",
                    parent=p_elem,
                    style=svg_utils.styles_to_string(
                        {
                            "display": "block",
                            "min-height": svg_utils.num2str_with_unit(
                                line.compute_leading()
                            ),
                        }
                    ),
                )
                reference_size = self._alignment_reference_size(line, text_setting)
                for span in line:
                    self._add_foreign_object_span(
                        line_elem, span, text_setting, line, reference_size
                    )
            return

        for index, line in enumerate(lines or [paragraph]):
            if index:
                svg_utils.create_xhtml_node("br", parent=p_elem)
            reference = self._alignment_reference_size(line, text_setting)
            for span in line:
                self._add_foreign_object_span(
                    p_elem, span, text_setting, line, reference, inline=adjust_leading
                )

    def _foreign_object_font_size(self, span: Span, text_setting: TypeSetting) -> float:
        """Return the font size a span renders at in the foreignObject output.

        This is the size that reaches CSS: the scale of the inline axis is in it
        already, and a superscript or subscript carries its own reduction.
        """
        style = span.style
        scaling = self._calculate_text_scaling(
            style.font_size,
            style.horizontal_scale,
            style.vertical_scale,
            text_setting.writing_direction,
        )
        if style.font_baseline == FontBaseline.SUPERSCRIPT:
            return scaling.font_size * text_setting.superscript_size
        if style.font_baseline == FontBaseline.SUBSCRIPT:
            return scaling.font_size * text_setting.subscript_size
        return scaling.font_size

    def _line_box_span(
        self, paragraph: Paragraph, text_setting: TypeSetting
    ) -> Span | None:
        """Return the span whose inline box sets the paragraph's line boxes.

        The tallest span is the one a line box has to make room for. Which one
        that is on any given line is not known without laying the paragraph out,
        so the tallest in the whole paragraph stands in for it: every line of a
        paragraph whose spans share a size, and too tall for the lines a larger
        span wraps away from, which then carry a strut taller than their own
        content.

        A paragraph break is a run of its own carrying the default size, and it
        draws nothing, so it must not be the one that is measured. A paragraph
        that is nothing but its break has no other run to measure and still has
        to name a font.
        """
        spans = [span for span in paragraph.spans if span.text.strip("\r")]
        if not spans:
            spans = paragraph.spans
        if not spans:
            return None
        return max(
            spans,
            key=lambda span: self._foreign_object_font_size(span, text_setting),
        )

    def _get_foreign_object_paragraph_styles(
        self,
        paragraph: Paragraph,
        text_setting: TypeSetting,
        first_paragraph: bool = False,
        spacing: float = 0.0,
    ) -> dict[str, str]:
        """Convert paragraph settings to CSS styles.

        Supports paragraph formatting properties:
        - Text alignment (justification)
        - Line height (leading)
        - First line indent
        - Start/end indent (inline-axis padding)
        - Space before/after (a single block-axis start margin)
        - Hanging punctuation (limited browser support)

        Args:
            paragraph: Paragraph object containing style and formatting.
            text_setting: TypeSetting object for font info lookup.
            first_paragraph: Whether this is the first paragraph of the layer,
                which alone carries the half-leading compensation.
            spacing: Block-axis gap from the previous paragraph.

        Returns:
            Dictionary of CSS property names to values.
        """
        styles = {
            "margin": "0",
            "padding": "0",
        }

        # Text alignment mapping
        # Note: CSS text-align: justify works correctly with display: inline-block
        # spans because the text content inside spans can still wrap and justify.
        # However, CSS lacks direct support for Photoshop's justify variants:
        # - JUSTIFY_LAST_LEFT/RIGHT/CENTER: justify all lines except last
        # - JUSTIFY_ALL: justify all lines including last
        # CSS text-align-last could provide this, but browser support varies.
        # For now, all justify modes map to 'justify' (equivalent to JUSTIFY_LAST_LEFT).
        justification_map = {
            Justification.LEFT: "left",
            Justification.RIGHT: "right",
            Justification.CENTER: "center",
            Justification.JUSTIFY_LAST_LEFT: "justify",
            Justification.JUSTIFY_LAST_RIGHT: "justify",  # Approximation
            Justification.JUSTIFY_LAST_CENTER: "justify",  # Approximation
            Justification.JUSTIFY_ALL: "justify",  # Approximation
        }
        if paragraph.justification == Justification.JUSTIFY_ALL:
            self.report(
                "text-justify-all-approximated",
                "Justify All is approximated with text-align: justify, which "
                "leaves the last line of a paragraph unjustified.",
            )
        text_align = justification_map.get(paragraph.justification, "left")
        if text_align != "left":  # Skip default
            styles["text-align"] = text_align

        # The strut - the <p>'s own font - is the box every line in it is at
        # least as tall as. Left to inherit, it is the renderer's default family
        # at its default size: its ascent falls short of the spans' while its
        # descent runs past theirs, and the line box grows to cover both, so
        # each paragraph takes more than its line-height and they drift apart
        # (issue #421). Matched to the span that sets the line box, the strut
        # covers that span's inline box and the line box comes out at the
        # leading. Empty paragraphs reserve one line explicitly.
        strut = self._line_box_span(paragraph, text_setting)
        if strut is not None:
            postscript_name = text_setting.get_postscript_name(strut.style.font)
            if postscript_name:
                styles["font-family"] = svg_utils.quote_font_family(postscript_name)
            strut_font_size = self._foreign_object_font_size(strut, text_setting)
            if strut_font_size > 0:
                styles["font-size"] = svg_utils.num2str_with_unit(strut_font_size)

        # Line height, and the half-leading compensation that goes with it
        leading = paragraph.compute_leading()
        half_leading_compensation = 0.0

        if leading > 0:
            styles["line-height"] = svg_utils.num2str_with_unit(leading)

            # Half-leading compensation, first paragraph only. CSS centers the
            # text within the line box, so half the leading sits before the
            # first line and pushes the block off the top of its box; a negative
            # margin takes it back. Later paragraphs must not repeat it:
            # adjacent line boxes already sit exactly one line-height apart, and
            # a second negative margin would pull every paragraph break closer
            # by half the leading.
            # Only the first line's own content sets its line box, and where
            # the paragraph breaks is not known without laying it out, so the
            # largest span stands in for it. That is exact for a paragraph that
            # fits on one line, and too small by half the size difference when
            # the largest span wraps away from the first line.
            if first_paragraph:
                half_leading_compensation = _half_leading_compensation(
                    paragraph, leading
                )

        # First line indent
        if paragraph.style.first_line_indent != 0:
            styles["text-indent"] = svg_utils.num2str_with_unit(
                paragraph.style.first_line_indent
            )

        # Start/end indents follow the text's inline axis in either writing mode.
        if paragraph.style.start_indent != 0:
            styles["padding-inline-start"] = svg_utils.num2str_with_unit(
                paragraph.style.start_indent
            )

        if paragraph.style.end_indent != 0:
            styles["padding-inline-end"] = svg_utils.num2str_with_unit(
                paragraph.style.end_indent
            )

        # The whole paragraph gap, plus the line-height compensation. Both belong
        # to the block axis, which runs right to left in vertical-rl, so they are
        # emitted as logical margins rather than physical ones.
        #
        # The gap goes entirely into the start margin and no end margin is ever
        # emitted: adjacent block siblings collapse their touching margins to the
        # larger of the two, so space_after and space_before on either side of a
        # break would render as max() where Photoshop renders their sum. Leaving
        # one side unset makes the collapse a no-op. The consequence is that a
        # paragraph's own space_after shows up in the *next* paragraph's style,
        # and that the last paragraph's space_after is dropped - inert, since
        # nothing follows it in the container.
        total_margin_before = spacing + half_leading_compensation
        if abs(total_margin_before) > NEGLIGIBLE_MARGIN_THRESHOLD:
            styles["margin-block-start"] = svg_utils.num2str_with_unit(
                total_margin_before
            )

        # Hanging punctuation (limited browser support - Safari only as of 2025)
        # Note: Chrome, Firefox, and Edge do not support this CSS property.
        # We include it for future compatibility and Safari users.
        if paragraph.style.hanging:
            styles["hanging-punctuation"] = "first last"

        # Hyphenation
        # Map PSD AutoHyphenate property to CSS hyphens property.
        # CSS hyphens: auto requires the lang attribute to work properly.
        if paragraph.style.auto_hyphenate:
            styles["hyphens"] = "auto"

            # Map hyphenation parameters to CSS hyphenate-limit-chars
            # Format: hyphenate-limit-chars: <word-min> <char-before> <char-after>
            # Browser support: Firefox 43+, Safari 17+, not supported in Chrome
            word_min = paragraph.style.hyphenation_word_size
            char_before = paragraph.style.pre_hyphen
            char_after = paragraph.style.post_hyphen
            styles["hyphenate-limit-chars"] = (
                f"{svg_utils.num2str(word_min)} "
                f"{svg_utils.num2str(char_before)} "
                f"{svg_utils.num2str(char_after)}"
            )

        return styles

    def _add_foreign_object_span(
        self,
        p_elem: ET.Element,
        span: Span,
        text_setting: TypeSetting,
        paragraph: Paragraph,
        alignment_reference_size: float | None = None,
        *,
        inline: bool = False,
    ) -> None:
        """Add a text span as XHTML <span> element.

        Args:
            p_elem: Parent XHTML <p> element.
            span: Span object containing text and style.
            text_setting: TypeSetting object for font info lookup.
            paragraph: Parent paragraph object for accessing line-height.
            alignment_reference_size: Largest em box in the paragraph, which
                character alignment aligns this span to, or None to leave the
                span where CSS puts it.
        """
        # Get span CSS styles
        span_styles = self._get_foreign_object_span_styles(
            span, text_setting, paragraph, alignment_reference_size
        )

        if inline:
            span_styles["display"] = "inline"

        # Create <span> element
        # If no styles needed, add text directly to paragraph
        if not span_styles:
            # Append text to parent
            if len(p_elem) > 0:
                # Has children, append to last child's tail
                if p_elem[-1].tail:
                    p_elem[-1].tail += span.text.strip("\r")
                else:
                    p_elem[-1].tail = span.text.strip("\r")
            else:
                # No children, append to parent text
                if p_elem.text:
                    p_elem.text += span.text.strip("\r")
                else:
                    p_elem.text = span.text.strip("\r")
        else:
            svg_utils.create_xhtml_node(
                "span",
                parent=p_elem,
                text=span.text.strip("\r"),
                style=svg_utils.styles_to_string(span_styles),
            )

    def _get_foreign_object_span_styles(
        self,
        span: Span,
        text_setting: TypeSetting,
        paragraph: Paragraph,
        alignment_reference_size: float | None = None,
    ) -> dict[str, str]:
        """Convert span style settings to CSS styles.

        Args:
            span: Span object containing text style information.
            text_setting: TypeSetting object for font info and calculations.
            paragraph: Parent paragraph object for accessing line-height.
            alignment_reference_size: Largest em box in the paragraph, which
                character alignment aligns this span to, or None to leave the
                span where CSS puts it.

        Returns:
            Dictionary of CSS property names to values.
        """
        style = span.style
        # Get PostScript name from font index - no font resolution needed
        postscript_name = text_setting.get_postscript_name(style.font)

        # CSS transforms do not affect layout either, so the font size carries the
        # scale of the inline axis, exactly like the native <text> output.
        scaling = self._calculate_text_scaling(
            style.font_size,
            style.horizontal_scale,
            style.vertical_scale,
            text_setting.writing_direction,
        )

        styles = {}

        # Set display: inline-block and line-height to prevent inline box from
        # expanding parent line height (CSS inline formatting issue).
        # This ensures the paragraph's line-height is respected even when
        # span font-size > line-height. See GitHub issue #273.
        styles["display"] = "inline-block"
        leading = paragraph.compute_leading()
        if leading > 0:
            styles["line-height"] = svg_utils.num2str_with_unit(leading)

        # Font family - use PostScript name directly
        if postscript_name:
            styles["font-family"] = svg_utils.quote_font_family(postscript_name)

        # Font size, superscript and subscript reduction included. A size of
        # zero is stated rather than left out: the span draws nothing in
        # Photoshop, and an absent font-size would inherit the paragraph's.
        styles["font-size"] = svg_utils.num2str_with_unit(
            self._foreign_object_font_size(span, text_setting)
        )

        # Font weight is left to the face: the PostScript name encodes it, and
        # faux bold is emitted as an outline thickening below rather than as a
        # heavier weight.

        # Font style - only set for faux italic (PostScript name encodes actual style)
        if style.faux_italic:
            styles["font-style"] = "italic"

        feature = self._get_proportional_metrics_feature(text_setting, span)
        if feature is not None:
            styles["font-feature-settings"] = f"'{feature}'"

        # Color
        fill_color = style.get_fill_color()
        if fill_color and fill_color != "none":
            styles["color"] = fill_color

        # Text decoration
        decorations = []
        if style.underline:
            decorations.append("underline")
        if style.strikethrough:
            decorations.append("line-through")
        if decorations:
            styles["text-decoration"] = " ".join(decorations)

        # Text transform
        if style.font_caps == FontCaps.ALL_CAPS:
            styles["text-transform"] = "uppercase"
        elif style.font_caps == FontCaps.SMALL_CAPS:
            styles["font-variant"] = "small-caps"

        # Letter spacing
        letter_spacing = style.tracking / 1000 * scaling.font_size
        letter_spacing += self.text_letter_spacing_offset
        if letter_spacing != 0:
            styles["letter-spacing"] = svg_utils.num2str_with_unit(letter_spacing)

        # Superscripts and subscripts sit at Photoshop's own offsets, which are
        # not the ones the "super" and "sub" keywords stand for, so they take
        # the length the native <text> path shifts the baseline by. It is
        # perpendicular to the writing direction, so it follows the cross-axis
        # size rather than the emitted font-size.
        # Character alignment moves the run across the writing direction too, so
        # it is summed in rather than emitted as a second offset.
        baseline_shift = self._character_alignment_shift(
            span, text_setting, alignment_reference_size
        )
        if style.font_baseline == FontBaseline.SUPERSCRIPT:
            baseline_shift += scaling.baseline_size * text_setting.superscript_position
        elif style.font_baseline == FontBaseline.SUBSCRIPT:
            baseline_shift -= scaling.baseline_size * text_setting.subscript_position
        else:
            baseline_shift += style.baseline_shift

        # A shifted span is offset from where it sits rather than aligned
        # somewhere else: vertical-align grows the line box around the moved
        # glyphs, which makes the paragraph taller than its leading (issue
        # #421), while Photoshop keeps the leading and moves the glyphs alone.
        # The offset runs along the block axis, so it is emitted as a logical
        # inset, which points towards the start of that axis and therefore
        # against the shift.
        if abs(baseline_shift) >= NEGLIGIBLE_MARGIN_THRESHOLD:
            styles["position"] = "relative"
            styles["inset-block-start"] = svg_utils.num2str_with_unit(-baseline_shift)

        # Horizontal/vertical scale: the inline axis is already in the font size,
        # only the cross axis is left for the (layout-neutral) CSS transform.
        if scaling.transform_scale is not None:
            scale_x, scale_y = scaling.transform_scale
            styles["transform"] = (
                f"scale({svg_utils.num2str(scale_x)}, {svg_utils.num2str(scale_y)})"
            )
            # Note: display: inline-block already set above for all spans
            styles["transform-origin"] = "center"

        # Stroke (text outline) - CSS supports this with -webkit-text-stroke
        stroke_color = style.get_stroke_color()
        if stroke_color and stroke_color != "none":
            # Note: This is a webkit-specific property but widely supported
            styles["-webkit-text-stroke"] = f"1px {stroke_color}"

        # Faux bold is an outline thickening, like in the native <text> path.
        if style.faux_bold:
            fill_color = style.get_fill_color()
            if style.stroke_flag and stroke_color != "none":
                self._report_faux_bold_skipped()
            elif fill_color != "none":
                em = self._foreign_object_font_size(span, text_setting)
                width = svg_utils.num2str_with_unit(FAUX_BOLD_STROKE_RATIO * em)
                # Thicken the glyph in its own colour, whether the span sets it
                # ("color" above) or inherits it.
                styles["-webkit-text-stroke"] = f"{width} currentColor"
                styles["paint-order"] = "stroke"

        return styles


# Backward compatibility re-exports
__all__ = [
    "TextConverter",
    "TextWrappingMode",  # Re-exported from typesetting
    "TypeSetting",  # Re-exported from typesetting
]
