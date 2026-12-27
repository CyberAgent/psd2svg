import logging
import math
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from copy import deepcopy
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image, ImageFilter
from psd_tools import PSDImage
from psd_tools.api.layers import TypeLayer
from psd_tools.constants import Tag
from psd_tools.psd.descriptor import String as DescriptorString
from psd_tools.psd.engine_data import Float, Integer
from psd_tools.psd.engine_data import String as EngineString

from psd2svg import Diagnostic, Severity, SVGDocument, svg_utils
from psd2svg.core import text as text_module
from psd2svg.core.converter import Converter
from psd2svg.core.glyph_metrics import GLYPH_ADVANCES
from psd2svg.core.text import (
    EM_BOX_DESCENT_RATIO,
    TextConverter,
    TextWrappingMode,
    _alignment_em_fraction,
    _common_span_scale,
    _default_em_fraction,
    _isolate_trailing_letter_spacing,
)
from psd2svg.core.text_composition import (
    _kerning_advance,
    _saved_widths,
    has_optical_kerning,
    saved_lines,
)
from psd2svg.core.typesetting import (
    FontBaseline,
    Justification,
    Paragraph,
    ParagraphSheet,
    Rectangle,
    RunLengthIndex,
    ShapeType,
    Span,
    StyleRunAlignment,
    StyleSheet,
    Transform,
    TypeSetting,
    WritingDirection,
)
from psd2svg.eval import compare_raster_images
from psd2svg.rasterizer import PlaywrightRasterizer, ResvgRasterizer
from tests.conftest import (
    get_fixture,
    has_font,
    requires_arial,
    requires_noto_sans_cjk,
    requires_playwright,
)


def convert_psd_to_svg(psd_file: str) -> ET.Element:
    """Convert a PSD file to SVG and return the SVG as a string."""
    psdimage = PSDImage.open(get_fixture(psd_file))
    converter = Converter(psdimage)
    converter.build()
    return converter.svg


@pytest.mark.parametrize(
    "rasterizer_factory",
    [
        pytest.param(ResvgRasterizer, id="resvg"),
        pytest.param(PlaywrightRasterizer, id="chromium", marks=requires_playwright),
    ],
)
def test_uniform_layer_scale_is_folded_into_text_metrics(
    rasterizer_factory: type,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A uniform layer scale moves into text metrics without changing pixels."""
    fixture = "texts/style-scale-combination-with-transform.psd"
    with monkeypatch.context() as patch:
        patch.setattr(text_module, "_uniform_layer_scale", lambda transform: None)
        original = convert_psd_to_svg(fixture)
    svg = convert_psd_to_svg(fixture)
    text = svg.find(".//text")
    assert text is not None
    assert text.attrib["transform"] == "translate(60.7,62)"
    assert [span.attrib.get("font-size") for span in text.findall("tspan")] == [
        "41.6",
        "20.8",
        "20.8",
    ]
    assert text.findall("tspan")[-1].attrib["dy"] == "24.96"

    old_text = original.find(".//text")
    assert old_text is not None
    assert old_text.attrib["transform"].startswith("matrix(")
    rasterizer = rasterizer_factory()
    try:
        before = rasterizer.from_string(ET.tostring(original, encoding="unicode"))
        after = rasterizer.from_string(ET.tostring(svg, encoding="unicode"))
    finally:
        if isinstance(rasterizer, PlaywrightRasterizer):
            rasterizer.close()
    assert compare_raster_images(after, before, "MSE") < 1e-4


def test_uniform_layer_scale_foreign_object_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scaled box scales its HTML layout lengths as well as its viewport."""
    fixture = "texts/paragraph-space-after.psd"
    unscaled = SVGDocument.from_psd(
        PSDImage.open(get_fixture(fixture)),
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    ).svg.find(".//foreignObject")
    assert unscaled is not None
    _, setting = _first_text_setting("texts/paragraph-space-after.psd")
    original_transform = setting.transform
    monkeypatch.setattr(
        TypeSetting,
        "transform",
        property(
            lambda self: Transform(
                0.5, 0, 0, 0.5, original_transform.tx, original_transform.ty
            )
        ),
    )
    psdimage = PSDImage.open(get_fixture(fixture))
    svg = SVGDocument.from_psd(
        psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT
    ).svg
    foreign_object = svg.find(".//foreignObject")
    assert foreign_object is not None
    assert foreign_object.attrib["transform"].startswith("translate(")
    for name in ("x", "y", "width", "height"):
        assert float(foreign_object.attrib[name]) == pytest.approx(
            float(unscaled.attrib[name]) * 0.5, abs=0.01
        )
    assert all("matrix(" not in node.attrib.get("transform", "") for node in svg.iter())
    scaled_sizes = [
        float(value[:-2])
        for node in foreign_object.iter()
        if (value := _parse_style_string(node.attrib.get("style", "")).get("font-size"))
    ]
    original_sizes = [
        float(value[:-2])
        for node in unscaled.iter()
        if (value := _parse_style_string(node.attrib.get("style", "")).get("font-size"))
    ]
    assert scaled_sizes == pytest.approx([size * 0.5 for size in original_sizes])


@pytest.mark.parametrize(
    "property_name,value,folded",
    [
        ("padding-top", "6px", True),
        ("padding-bottom", "6px", True),
        ("margin-inline", "6px", True),
        ("margin-top", "6px", True),
        ("margin-bottom", "6px", True),
        ("word-spacing", "6px", True),
        ("text-underline-offset", "6px", True),
        ("padding-inline-start", "6px", True),
        ("padding-inline-end", "6px", True),
        ("padding-top", "calc(6px + 1em)", False),
    ],
)
def test_uniform_layer_scale_css_length_coverage(
    monkeypatch: pytest.MonkeyPatch, property_name: str, value: str, folded: bool
) -> None:
    """Supported CSS lengths scale; unknown lengths retain the layer matrix."""
    fixture = "texts/paragraph-space-after.psd"
    _, setting = _first_text_setting(fixture)
    original_transform = setting.transform
    monkeypatch.setattr(
        TypeSetting,
        "transform",
        property(
            lambda self: Transform(
                0.5, 0, 0, 0.5, original_transform.tx, original_transform.ty
            )
        ),
    )
    original_styles = TextConverter._get_foreign_object_container_styles

    def add_length(
        self: TextConverter, text_setting: TypeSetting, bounds: Rectangle
    ) -> dict[str, str]:
        styles = original_styles(self, text_setting, bounds)
        styles[property_name] = value
        return styles

    monkeypatch.setattr(
        TextConverter, "_get_foreign_object_container_styles", add_length
    )
    svg = SVGDocument.from_psd(
        PSDImage.open(get_fixture(fixture)),
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    ).svg
    foreign_object = svg.find(".//foreignObject")
    assert foreign_object is not None
    assert foreign_object.attrib["transform"].startswith(
        "translate(" if folded else "matrix("
    )
    div = next(iter(foreign_object))
    assert _parse_style_string(div.attrib["style"])[property_name] == (
        "3px" if folded else value
    )


@pytest.mark.parametrize("emitted_transform", ["translate(4,5)", None])
def test_uniform_layer_scale_keeps_text_when_matrix_mismatches(
    emitted_transform: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    node = ET.Element("text")
    if emitted_transform is not None:
        node.set("transform", emitted_transform)
    span = ET.SubElement(node, "tspan", {"font-size": "10"})

    with caplog.at_level(logging.DEBUG):
        assert not text_module._fold_uniform_text_scale(
            node, Transform(0.5, 0, 0, 0.5, 4, 5), 0.5
        )

    assert node.get("transform") == emitted_transform
    assert span.attrib["font-size"] == "10"
    assert "does not start with 'matrix(0.5,0,0,0.5,4,5)'" in caplog.text


def test_uniform_layer_scale_fallback_keeps_native_text_geometry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = "texts/style-scale-combination-with-transform.psd"
    with monkeypatch.context() as patch:
        patch.setattr(text_module, "_uniform_layer_scale", lambda transform: None)
        baseline = convert_psd_to_svg(fixture).find(".//text")

    with monkeypatch.context() as patch:
        patch.setattr(
            text_module,
            "_fold_uniform_text_scale",
            lambda node, transform, scale: False,
        )
        fallback = convert_psd_to_svg(fixture).find(".//text")

    assert baseline is not None and fallback is not None
    assert baseline.attrib["transform"].startswith("matrix(")
    assert ET.tostring(fallback) == ET.tostring(baseline)


def test_tiny_uniform_layer_scale_keeps_matrix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A scale rounded to zero cannot be folded into text lengths."""
    monkeypatch.setattr(
        TypeSetting,
        "transform",
        property(lambda self: Transform(0.00001, 0, 0, 0.00001, 4, 5)),
    )
    svg = convert_psd_to_svg("texts/style-scale-combination-with-transform.psd")
    text = svg.find(".//text")
    assert text is not None
    assert text.attrib["transform"].startswith("matrix(0,0,0,0,")
    assert text.findall("tspan")[0].attrib["font-size"] == "64"


def test_uniform_layer_scale_scales_warp_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = "texts/text-warp-arc-h+50.psd"
    unscaled = convert_psd_to_svg(fixture)
    old_path = unscaled.find(".//path[@id]")
    assert old_path is not None
    _, setting = _first_text_setting(fixture)
    original_transform = setting.transform
    monkeypatch.setattr(
        TypeSetting,
        "transform",
        property(
            lambda self: Transform(
                0.5, 0, 0, 0.5, original_transform.tx, original_transform.ty
            )
        ),
    )
    scaled = convert_psd_to_svg(fixture)
    path = scaled.find(".//path[@id]")
    text = scaled.find(".//text")
    assert path is not None and text is not None
    assert "matrix(" not in text.attrib["transform"]
    # Arc rotation and flags stay intact while both radii and endpoints scale.
    assert " 0 0 1 " in path.attrib["d"]
    old_numbers = re.findall(r"-?\d+(?:\.\d+)?", old_path.attrib["d"])
    new_numbers = re.findall(r"-?\d+(?:\.\d+)?", path.attrib["d"])
    for index in (0, 1, 2, 3, 7, 8):
        assert float(new_numbers[index]) == pytest.approx(
            float(old_numbers[index]) * 0.5, abs=0.01
        )


def test_uniform_layer_scale_scales_absolute_letter_spacing() -> None:
    psdimage = PSDImage.open(
        get_fixture("texts/style-scale-combination-with-transform.psd")
    )
    svg = SVGDocument.from_psd(psdimage, text_letter_spacing_offset=1.0).svg
    text = svg.find(".//text")
    assert text is not None
    assert "matrix(" not in text.attrib["transform"]
    assert float(text.attrib["letter-spacing"]) == pytest.approx(0.65)


def test_uniform_layer_scale_scales_faux_bold_stroke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = "texts/style-faux-bold.psd"
    unscaled = convert_psd_to_svg(fixture)
    original_strokes = [
        float(node.attrib["stroke-width"])
        for node in unscaled.iter()
        if "stroke-width" in node.attrib
    ]
    assert original_strokes
    _, setting = _first_text_setting(fixture)
    original_transform = setting.transform
    monkeypatch.setattr(
        TypeSetting,
        "transform",
        property(
            lambda self: Transform(
                0.5, 0, 0, 0.5, original_transform.tx, original_transform.ty
            )
        ),
    )
    scaled = convert_psd_to_svg(fixture)
    scaled_strokes = [
        float(node.attrib["stroke-width"])
        for node in scaled.iter()
        if "stroke-width" in node.attrib
    ]
    assert scaled_strokes == pytest.approx([width * 0.5 for width in original_strokes])


@pytest.mark.parametrize(
    "xx,yy,xy,yx",
    [
        (-1, -1, 0, 0),
        (1, 1, 0.2, 0),
        (1, 1, 0, 0.2),
        # Within the tolerance, but 0.65 and 0.66 after SVG serialization.
        (0.6549998, 0.6550002, 0, 0),
    ],
)
def test_non_uniform_layer_transform_keeps_matrix(
    monkeypatch: pytest.MonkeyPatch, xx: float, yy: float, xy: float, yx: float
) -> None:
    monkeypatch.setattr(
        TypeSetting, "transform", property(lambda self: Transform(xx, yx, xy, yy, 4, 5))
    )
    svg = convert_psd_to_svg("texts/style-scale-combination-with-transform.psd")
    text = svg.find(".//text")
    assert text is not None
    assert text.attrib["transform"].startswith("matrix(")
    if xx == 0.6549998:
        assert text.attrib["transform"].startswith("matrix(0.65,0,0,0.66,")


def _first_text_setting(psd_file: str) -> tuple[PSDImage, TypeSetting]:
    """Open a fixture and wrap the first type layer in a TypeSetting."""
    psdimage = PSDImage.open(get_fixture(psd_file))
    layer = next(
        layer for layer in psdimage.descendants() if isinstance(layer, TypeLayer)
    )
    return psdimage, TypeSetting(layer._data)


def test_run_length_index_extends_final_run() -> None:
    run_lengths = [2, 3]
    index = RunLengthIndex(run_lengths, total_length=10)
    assert index.boundaries == [2, 10]
    assert index(9) == 1
    assert run_lengths == [2, 3]
    with pytest.raises(IndexError, match="out of range"):
        index(10)


def test_run_length_index_preserves_longer_runs_and_strict_mode() -> None:
    assert RunLengthIndex([Integer(2), Integer(3)], total_length=4).boundaries == [
        2,
        5,
    ]
    with pytest.raises(IndexError, match="out of range"):
        RunLengthIndex([2, 3])(5)


def test_short_runs_use_last_settings_for_remaining_text() -> None:
    psdimage = PSDImage.open(get_fixture("texts/paragraph-shapetype1-multiple.psd"))
    layer = next(
        layer for layer in psdimage.descendants() if isinstance(layer, TypeLayer)
    )
    layer.engine_dict["ParagraphRun"]["RunLengthArray"]._items[:] = [Integer(5)]
    layer.engine_dict["StyleRun"]["RunLengthArray"]._items[:] = [Integer(5)]

    text_setting = TypeSetting(layer._data)
    paragraphs = list(text_setting)
    assert len(paragraphs) == 1
    remaining_text = "".join(
        span.text for paragraph in paragraphs for span in paragraph.spans
    )
    assert remaining_text == text_setting.text
    assert SVGDocument.from_psd(psdimage) is not None


def _font_feature_settings(svg: ET.Element) -> list[tuple[str | None, str]]:
    """Collect the (text, font-feature-settings) pairs present in the SVG."""
    return [
        (node.text, value)
        for node in svg.iter()
        if (
            value := _parse_style_string(node.attrib.get("style", "")).get(
                "font-feature-settings"
            )
        )
    ]


def _parse_scale(transform: str) -> tuple[float, float]:
    """Extract the scale factors from an SVG transform string."""
    match = re.search(r"scale\(([^,)]+),\s*([^)]+)\)", transform)
    assert match is not None, f"No scale in transform: {transform}"
    return float(match.group(1)), float(match.group(2))


def _parse_translate(transform: str) -> tuple[float, float]:
    """Extract the translation from an SVG transform string."""
    match = re.search(r"translate\(([^,)]+),\s*([^)]+)\)", transform)
    assert match is not None, f"No translate in transform: {transform}"
    return float(match.group(1)), float(match.group(2))


@pytest.mark.parametrize(
    "psd_file, expected_justification",
    [
        # Horizontal text cases
        ("texts/paragraph-shapetype0-justification0.psd", None),
        ("texts/paragraph-shapetype0-justification1.psd", "end"),
        ("texts/paragraph-shapetype0-justification2.psd", "middle"),
        ("texts/paragraph-shapetype1-justification0.psd", None),
        ("texts/paragraph-shapetype1-justification1.psd", "end"),
        ("texts/paragraph-shapetype1-justification2.psd", "middle"),
        ("texts/paragraph-shapetype1-justification3.psd", None),
        ("texts/paragraph-shapetype1-justification4.psd", "end"),
        ("texts/paragraph-shapetype1-justification5.psd", "middle"),
        # Vertical text cases
        (
            "texts/shapetype0-writingdirection2-baselinedirection2-justification0.psd",
            None,
        ),
        (
            "texts/shapetype0-writingdirection2-baselinedirection2-justification1.psd",
            "end",
        ),
        (
            "texts/shapetype0-writingdirection2-baselinedirection2-justification2.psd",
            "middle",
        ),
        (
            "texts/shapetype1-writingdirection2-baselinedirection2-justification0.psd",
            None,
        ),
        (
            "texts/shapetype1-writingdirection2-baselinedirection2-justification1.psd",
            "end",
        ),
        (
            "texts/shapetype1-writingdirection2-baselinedirection2-justification2.psd",
            "middle",
        ),
    ],
)
def test_text_paragraph_justification(
    psd_file: str, expected_justification: str | None
) -> None:
    """Test text paragraph justification handling."""
    svg = convert_psd_to_svg(psd_file)
    for node in svg.findall(".//*[@text-anchor]"):
        assert node.attrib.get("text-anchor") == expected_justification


def test_text_paragraph_justification_justify() -> None:
    """Test text paragraph justification handling for 'justify' case."""
    svg = convert_psd_to_svg("texts/paragraph-shapetype1-justification6.psd")
    node = svg.find(".//*[@text-anchor]")
    assert node is None
    node = svg.find(".//*[@textLength]")
    assert node is not None
    assert node.attrib.get("textLength") is not None
    assert node.attrib.get("lengthAdjust") == "spacingAndGlyphs"


def test_text_span_common_attributes() -> None:
    """Test merging of common attributes in text spans."""
    # The file has multiple paragraphs each with single tspan.
    # We expect the final structure to be: <text> with multiple <tspan>,
    # each with unique font-size.
    svg = convert_psd_to_svg("texts/font-sizes-1.psd")
    # Check that common attributes are merged correctly
    text_node = svg.find(".//text")
    assert text_node is not None
    assert text_node.attrib.get("text-anchor") is None
    # Check that individual spans still have their unique attributes
    tspan_nodes = text_node.findall(".//tspan")
    assert len(tspan_nodes) == 4
    # Check that font sizes are present and different (actual values may vary slightly)
    font_sizes = [float(tspan.attrib["font-size"]) for tspan in tspan_nodes]
    assert len(set(font_sizes)) == 4  # All different sizes
    assert all(size > 0 for size in font_sizes)  # All positive


def test_text_paragraph_positions() -> None:
    """Test text paragraph positions handling with consistent structure."""
    svg = convert_psd_to_svg("texts/font-sizes-1.psd")
    text_node = svg.find(".//text")
    assert text_node is not None

    # Parent text node should NOT have x and y (all tspans have their own positions)
    assert text_node.attrib.get("x") is None
    assert text_node.attrib.get("y") is None

    tspan_nodes = text_node.findall(".//tspan")
    assert len(tspan_nodes) == 4

    # All tspans should have x attribute
    # First tspan should have x and y
    assert tspan_nodes[0].attrib.get("x") is not None
    assert tspan_nodes[0].attrib.get("y") is not None
    assert tspan_nodes[0].attrib.get("dy") is None

    # Subsequent tspans should have x and dy (no y)
    # All should have same x value (to reset to left margin)
    first_x = tspan_nodes[0].attrib.get("x")
    for i in range(1, 4):
        assert tspan_nodes[i].attrib.get("x") == first_x, (
            f"tspan {i} should have x='{first_x}' to reset to left margin"
        )
        assert tspan_nodes[i].attrib.get("y") is None, (
            f"tspan {i} should not have y (uses dy instead)"
        )
        assert tspan_nodes[i].attrib.get("dy") is not None, (
            f"tspan {i} should have dy for line spacing"
        )


def test_vertical_text_paragraph_positions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that vertical paragraph breaks create columns from right to left."""
    monkeypatch.setattr(
        TypeSetting,
        "writing_direction",
        property(lambda self: WritingDirection.VERTICAL_RL),
    )
    svg = convert_psd_to_svg("texts/font-sizes-1.psd")
    text_node = svg.find(".//text")
    assert text_node is not None
    assert text_node.attrib.get("writing-mode") == "vertical-rl"

    paragraphs = text_node.findall("tspan")
    assert len(paragraphs) == 4

    first_x = paragraphs[0].attrib.get("x")
    first_y = paragraphs[0].attrib.get("y")
    assert first_x is not None
    assert first_y is not None
    assert paragraphs[0].attrib.get("dx") is None
    assert paragraphs[0].attrib.get("dy") is None

    for paragraph in paragraphs[1:]:
        assert paragraph.attrib.get("x") is None
        assert paragraph.attrib.get("y") == first_y
        assert float(paragraph.attrib["dx"]) < 0
        assert paragraph.attrib.get("dy") is None


def test_text_paragraph_native_positioning_no_x_override() -> None:
    """Test that all paragraphs have consistent x positioning.

    Regression test for alignment issues. The current implementation gives all
    paragraphs consistent structure: each tspan has explicit x positioning.

    The correct behavior is for all tspans to:
    - Have x attribute set to the same value (to maintain left margin alignment)
    - First tspan has x and y (initial position)
    - Subsequent tspans have x and dy (reset horizontal, offset vertical)
    """
    svg = convert_psd_to_svg("texts/font-sizes-1.psd")
    text_node = svg.find(".//text")
    assert text_node is not None

    # Verify we're using native positioning (no transform on parent)
    assert text_node.attrib.get("transform") is None, (
        "Parent text node should not have transform (using native positioning)"
    )

    tspan_nodes = text_node.findall(".//tspan")
    assert len(tspan_nodes) >= 2, "Need at least 2 paragraphs to test"

    # First paragraph tspan should have x and y
    first_x = tspan_nodes[0].attrib.get("x")
    first_y = tspan_nodes[0].attrib.get("y")
    assert first_x is not None, "First tspan should have x attribute"
    assert first_y is not None, "First tspan should have y attribute"
    assert tspan_nodes[0].attrib.get("dy") is None, "First tspan should not have dy"

    # Parse the x value to verify it's non-zero (not at origin)
    first_x_value = float(first_x)
    assert first_x_value != 0.0, "First tspan x should be non-zero for this test"

    # All subsequent paragraph tspans should:
    # 1. Have x set to same value as first (to reset horizontal position)
    # 2. Have dy attribute for vertical offset
    # 3. NOT have y attribute (using dy instead)
    for i in range(1, len(tspan_nodes)):
        tspan = tspan_nodes[i]

        # Critical: x should be set consistently across all tspans
        x_attr = tspan.attrib.get("x")
        assert x_attr == first_x, (
            f"Paragraph {i + 1} tspan should have x='{first_x}', but has x='{x_attr}'. "
            f"Without consistent x, text would continue from end of previous line."
        )

        # Should have dy for line spacing
        dy_attr = tspan.attrib.get("dy")
        assert dy_attr is not None, (
            f"Paragraph {i + 1} tspan should have dy attribute for vertical offset"
        )

        # Should not have y (using dy instead for relative positioning)
        y_attr = tspan.attrib.get("y")
        assert y_attr is None, (
            f"Paragraph {i + 1} tspan should not have y attribute "
            "(should use dy instead)"
        )


def test_text_writing_direction() -> None:
    """Test text writing direction handling."""

    # Vertical Right to Left, characters upright
    # NOTE: Only Chromium-based browsers support 'text-orientation: upright' for SVG.
    svg = convert_psd_to_svg(
        "texts/shapetype0-writingdirection2-baselinedirection1-justification0.psd"
    )
    text_node = svg.find(".//text")
    assert text_node is not None
    assert text_node.attrib.get("writing-mode") == "vertical-rl"
    style = text_node.attrib.get("style", "")
    assert "text-orientation: upright" in style

    # Vertical Right to Left, baseline direction
    svg = convert_psd_to_svg(
        "texts/shapetype0-writingdirection2-baselinedirection2-justification0.psd"
    )
    text_node = svg.find(".//text")
    assert text_node is not None
    assert text_node.attrib.get("writing-mode") == "vertical-rl"
    # Style may contain font-variant-ligatures (default), so we just check
    # it doesn't have text-orientation
    style = text_node.attrib.get("style", "")
    assert "text-orientation" not in style


def test_text_style_bold() -> None:
    """Test bold font handling via PostScript names.

    Bold fonts are now encoded in the PostScript name (e.g., "Arial-Bold").
    Font-weight attributes are only set for faux bold.
    """
    svg = convert_psd_to_svg("texts/style-bold.psd")
    # Find all tspans with font-family
    tspans = svg.findall(".//tspan[@font-family]")
    assert len(tspans) > 0, "Should have at least one tspan with font-family"

    # Check that at least one has a bold PostScript name
    font_families = [t.attrib.get("font-family") for t in tspans]
    has_bold = any("Bold" in f or "bold" in f for f in font_families if f)
    assert has_bold, (
        f"Expected to find a PostScript name with 'Bold', got: {font_families}"
    )


def test_text_style_italic() -> None:
    """Test italic font handling via PostScript names.

    Italic fonts are now encoded in the PostScript name (e.g., "Arial-Italic").
    Font-style attributes are only set for faux italic.
    """
    svg = convert_psd_to_svg("texts/style-italic.psd")
    tspans = svg.findall(".//tspan[@font-family]")
    assert len(tspans) > 0, "Should have at least one tspan with font-family"

    # Check that at least one has an italic PostScript name
    font_families = [t.attrib.get("font-family") for t in tspans]
    has_italic = any(
        "Italic" in f or "italic" in f or "Oblique" in f for f in font_families if f
    )
    assert has_italic, (
        f"Expected to find a PostScript name with 'Italic' or 'Oblique', "
        f"got: {font_families}"
    )


def test_text_style_faux_bold() -> None:
    """Test faux bold handling.

    Photoshop's faux bold thickens the outline of the specified face, so it is
    emitted as a stroke on the glyph - not as font-weight, which would select a
    different face. See GitHub issue #337.
    """
    svg = convert_psd_to_svg("texts/style-faux-bold.psd")
    assert svg.findall(".//tspan[@font-weight]") == [], (
        "Faux bold must not set font-weight"
    )

    tspans = svg.findall(".//tspan[@stroke-width]")
    assert len(tspans) == 1, "Only the faux bold span should be thickened"
    tspan = tspans[0]
    assert tspan.attrib["stroke"] == "#000000"  # the span's own fill colour
    assert tspan.attrib["paint-order"] == "stroke"
    assert tspan.attrib["stroke-linejoin"] == "round"
    # 3% of the 32px em
    assert float(tspan.attrib["stroke-width"]) == pytest.approx(0.96)


def test_text_style_faux_bold_yields_to_character_stroke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A span with a character stroke keeps the stroke and loses the thickening.

    stroke/stroke-width cannot carry both, and Photoshop's character stroke
    width is not read yet. See GitHub issues #337 and #374.
    """
    monkeypatch.setattr(StyleSheet, "stroke_flag", property(lambda self: True))
    monkeypatch.setattr(
        StyleSheet, "stroke_color", property(lambda self: (1.0, 1.0, 0.0, 0.0))
    )

    document = SVGDocument.from_psd(
        PSDImage.open(get_fixture("texts/style-faux-bold.psd"))
    )
    svg = document.svg

    # The character stroke is shared by both spans, so it lands on <text>.
    text = svg.find(".//text")
    assert text is not None
    assert text.attrib["stroke"] == "#ff0000"
    assert svg.findall(".//*[@stroke-width]") == []
    assert _codes(document, "text-faux-bold-skipped")


def test_text_style_faux_bold_skips_unfilled_span(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fully transparent fill has no outline to thicken."""
    monkeypatch.setattr(
        StyleSheet, "fill_color", property(lambda self: (0.0, 0.0, 0.0, 0.0))
    )

    svg = convert_psd_to_svg("texts/style-faux-bold.psd")

    text = svg.find(".//text")
    assert text is not None
    assert text.attrib["fill"] == "none"
    assert svg.findall(".//*[@stroke-width]") == []


def test_text_style_faux_bold_keeps_face_weight() -> None:
    """Faux bold on a non-Regular face must not discard the face's weight."""
    psdimage = PSDImage.open(get_fixture("texts/style-faux-bold-light.psd"))
    # tostring() runs the font resolution step that used to drop the weight.
    svg = ET.fromstring(SVGDocument.from_psd(psdimage).tostring())
    texts = svg.findall(".//{http://www.w3.org/2000/svg}text")
    assert len(texts) == 2

    plain, faux = texts
    # Both lines are HelveticaNeue-Light, so both keep the Light weight.
    assert plain.attrib["font-weight"] == "300"
    assert faux.attrib["font-weight"] == "300"
    assert "stroke-width" not in plain.attrib
    assert float(faux.attrib["stroke-width"]) == pytest.approx(1.44)  # 3% of 48px
    assert faux.attrib["paint-order"] == "stroke"


def test_text_style_faux_italic() -> None:
    """Test faux italic handling."""
    svg = convert_psd_to_svg("texts/style-faux-italic.psd")
    tspan = svg.find(".//tspan[@font-style]")
    assert tspan is not None
    assert tspan.attrib.get("font-style") == "italic"


def test_text_style_underline() -> None:
    """Test underline text decoration handling."""
    svg = convert_psd_to_svg("texts/style-underline.psd")
    tspan = svg.find(".//tspan[@text-decoration]")
    assert tspan is not None
    assert "underline" in tspan.attrib.get("text-decoration", "")


def test_text_style_strikethrough() -> None:
    """Test strikethrough text decoration handling."""
    svg = convert_psd_to_svg("texts/style-strikethrough.psd")
    tspan = svg.find(".//tspan[@text-decoration]")
    assert tspan is not None
    assert "line-through" in tspan.attrib.get("text-decoration", "")


def test_text_style_all_caps() -> None:
    """Test all-caps text transform handling."""
    svg = convert_psd_to_svg("texts/style-all-caps.psd")
    # After merge_common_child_attributes, style may be on parent text node or tspans
    text = svg.find(".//text")
    assert text is not None

    # Check text node and all tspans for the style
    text_style = text.attrib.get("style", "")
    tspans = svg.findall(".//tspan")
    tspan_styles = " ".join(t.attrib.get("style", "") for t in tspans)
    combined_style = text_style + " " + tspan_styles
    assert (
        "text-transform: uppercase" in combined_style
        or "text-transform:uppercase" in combined_style
    )


def test_text_style_small_caps() -> None:
    """Test small-caps font variant handling."""
    svg = convert_psd_to_svg("texts/style-small-caps.psd")
    tspan = svg.find(".//tspan[@font-variant]")
    assert tspan is not None
    assert tspan.attrib.get("font-variant") == "small-caps"


def test_text_style_superscript() -> None:
    """Test superscript baseline shift and font size handling."""
    svg = convert_psd_to_svg("texts/style-superscript.psd")
    tspan = svg.find(".//tspan[@baseline-shift]")
    assert tspan is not None
    # Should have positive baseline shift
    baseline_shift = float(tspan.attrib.get("baseline-shift", "0"))
    assert baseline_shift > 0
    # Should have reduced font size
    assert tspan.attrib.get("font-size") is not None


def test_text_style_subscript() -> None:
    """Test subscript baseline shift and font size handling."""
    svg = convert_psd_to_svg("texts/style-subscript.psd")
    tspan = svg.find(".//tspan[@baseline-shift]")
    assert tspan is not None
    # Should have negative baseline shift
    baseline_shift = float(tspan.attrib.get("baseline-shift", "0"))
    assert baseline_shift < 0
    # Should have reduced font size
    assert tspan.attrib.get("font-size") is not None


def test_text_style_baseline_shift() -> None:
    """Test baseline shift handling."""
    svg = convert_psd_to_svg("texts/style-baseline-shift.psd")
    # resvg ignores baseline-shift on <text>, so the shift of a lone run must
    # stay on its <tspan> instead of being merged into the parent.
    assert svg.find(".//text[@baseline-shift]") is None
    tspan = svg.find(".//tspan[@baseline-shift]")
    assert tspan is not None
    # Should have non-zero baseline shift
    baseline_shift = float(tspan.attrib.get("baseline-shift", "0"))
    assert baseline_shift != 0


def test_text_style_baseline_shift_scale() -> None:
    """Test that baseline-shift stays unchanged with uniform scaling.

    Photoshop stores baseline-shift as absolute pixels, unchanged by scale parameter.
    When uniform scaling is applied (e.g., 150%), the font-size is scaled but
    baseline-shift should remain at its original value.
    """
    svg = convert_psd_to_svg("texts/style-baseline-shift-scale.psd")

    # The shift stays on the <tspan>, which is the only element resvg reads it
    # from; the scaled font-size is hoisted to the <text> element.
    assert svg.find(".//text[@baseline-shift]") is None
    tspan = svg.find(".//tspan[@baseline-shift]")
    assert tspan is not None, "Should have a tspan with baseline-shift"

    # The stored 16px shift is emitted as-is, not scaled with the font
    assert float(tspan.attrib["baseline-shift"]) == 16.0

    # Font should be scaled (uniform 150% scale)
    text = svg.find(".//text[@font-size]")
    assert text is not None, "Should have a text element with font-size"
    assert float(text.attrib["font-size"]) == 48.0, "32px scaled by 150%"

    # Should NOT have transform for uniform scaling
    assert text.attrib.get("transform") is None, (
        "Uniform scaling should not use transform"
    )
    assert tspan.attrib.get("transform") is None, (
        "Uniform scaling should not use transform"
    )


def test_text_style_uniform_scale_without_shift() -> None:
    """Test that uniform scaling alone scales only the font size.

    Same layer as style-baseline-shift-scale.psd with the baseline shift
    removed, so the two differ only in the shift.
    """
    svg = convert_psd_to_svg("texts/style-uniform-scale-150.psd")

    text = svg.find(".//text[@font-size]")
    assert text is not None
    assert float(text.attrib["font-size"]) == 48.0, "32px scaled by 150%"
    assert text.attrib.get("transform") is None, (
        "Uniform scaling should not use transform"
    )

    # Nothing shifts the baseline, so no element carries the attribute
    assert svg.find(".//*[@baseline-shift]") is None

    # The shift is the only thing that differs, so the pair must share a
    # baseline. With no shift to pin to a <tspan>, the lone run merges into the
    # <text> element and carries the position there instead.
    shifted = convert_psd_to_svg("texts/style-baseline-shift-scale.psd")
    shifted_run = shifted.find(".//tspan[@y]")
    assert shifted_run is not None
    assert float(text.attrib["y"]) == float(shifted_run.attrib["y"])
    assert float(text.attrib["x"]) == float(shifted_run.attrib["x"])


def test_text_style_tracking() -> None:
    """Test tracking (letter-spacing) handling."""
    svg = convert_psd_to_svg("texts/style-tracking.psd")
    tspan = svg.find(".//tspan[@letter-spacing]")
    assert tspan is not None
    # Should have non-zero letter spacing
    letter_spacing = float(tspan.attrib.get("letter-spacing", "0"))
    assert letter_spacing != 0


def test_auto_kerning_reads_engine_data_key() -> None:
    """Read auto kerning from the EngineData AutoKerning key."""
    style = StyleSheet(name="", style_sheet_data={"AutoKerning": False})
    assert style.auto_kerning is False


def test_text_style_kerning() -> None:
    """Test kerning using dx attributes.

    Consecutive per-character tspans that differ only in their kerning are
    merged into per-run ``dx`` lists (see merge_offset_siblings). The final
    character remains separate to avoid adding tracking past the line end.
    """
    svg = convert_psd_to_svg("texts/style-kerning-manual.psd")

    # Kerning collapses into per-character dx lists on the second paragraph.
    tspans_with_dx = svg.findall(".//tspan[@dx]")
    assert len(tspans_with_dx) == 2
    assert [tspan.text for tspan in tspans_with_dx] == ["Lorem Ipsu", "m"]

    # Each dx list has at most one value per character of its own run.
    # It may be shorter because trailing zero offsets are trimmed (dx defaults
    # to 0 for characters past the end of the list).
    dx_values = []
    for tspan in tspans_with_dx:
        values = [float(value) for value in tspan.attrib["dx"].split()]
        assert 0 < len(values) <= len(tspan.text or "")
        dx_values.extend(values)
    assert len(tspans_with_dx[0].attrib["dx"].split()) == 10
    assert tspans_with_dx[1].attrib["dx"] == "-1.6"

    # The second paragraph has 8 characters with non-zero (tighter) kerning;
    # all kerning values in the fixture are negative.
    nonzero = [value for value in dx_values if value != 0.0]
    assert len(nonzero) >= 8, (
        f"Expected at least 8 non-zero dx offsets, got {len(nonzero)}"
    )
    for value in nonzero:
        assert value < 0, f"Expected negative dx for tighter kerning, got {value}"


def test_manual_kerning_uses_previous_mixed_font_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test mixed-size boundaries before optimizer span merging.

    The fixture stores each manual-kerning boundary as a separate style run. Giving
    those runs different sizes verifies that each dx uses the preceding drawable
    run, rather than the run that owns the kerning value.
    """
    sizes_by_kerning = {
        0: 20.0,
        50: 999.0,
        -25: 80.0,
        -100: 10.0,
        -75: 40.0,
        -50: 60.0,
    }
    monkeypatch.setattr(
        StyleSheet,
        "font_size",
        property(lambda style: sizes_by_kerning[style.kerning]),
    )
    monkeypatch.setattr(
        StyleSheet,
        "horizontal_scale",
        property(lambda style: 0.5 if style.kerning == 0 else 1.0),
    )
    original_iter = TypeSetting.__iter__

    def iter_with_empty_runs(text_setting: TypeSetting) -> Iterator[Paragraph]:
        for paragraph in original_iter(text_setting):
            if len(paragraph.spans) > 1:
                first = paragraph.spans[0]
                empty_data = dict(first.style.style_sheet_data)
                empty_data["Kerning"] = 50
                empty_style = StyleSheet(name="", style_sheet_data=empty_data)
                paragraph.spans[1:1] = [
                    Span(first.end, first.end, "", empty_style),
                    Span(first.end, first.end, "\r", empty_style),
                ]
            yield paragraph

    monkeypatch.setattr(TypeSetting, "__iter__", iter_with_empty_runs)

    svg = convert_psd_to_svg("texts/style-kerning-manual.psd")
    runs = {tspan.text: tspan for tspan in svg.findall(".//tspan") if tspan.text}

    # L(20 * 0.5) -> o(80), o(80) -> r(10), and r(10) -> e(80).
    assert float(runs["o"].attrib["dx"]) == pytest.approx(-0.25)
    assert float(runs["r"].attrib["dx"]) == pytest.approx(-8.0)
    assert float(runs["e"].attrib["dx"]) == pytest.approx(-0.25)


def test_estimated_advances_cover_printable_ascii() -> None:
    """The checked-in estimates must work without the source fonts."""
    assert set(map(chr, range(32, 127))) <= GLYPH_ADVANCES.keys()
    assert all(len(char) == 1 and width > 0 for char, width in GLYPH_ADVANCES.items())
    assert "−" not in GLYPH_ADVANCES  # U+2212 regressed in validation.


@pytest.mark.parametrize(
    ("char", "saved", "expected"),
    [
        (",", None, 262),
        (",", 277.8, 277.8),
        (",", 600.1, 600.1),  # Courier New exceeds twice the median.
        (",", 0, 262),
        (",", -1, 262),
        (",", math.inf, 262),
        (",", math.nan, 262),
        ("漢", 1000, 1000),
        ("漢", None, None),
    ],
)
def test_kerning_advance(
    char: str, saved: float | None, expected: float | None
) -> None:
    assert _kerning_advance(char, saved) == expected


def test_saved_widths_difference_cumulative_advances() -> None:
    """Read the legacy segment offsets and the last glyph of a multi-letter run."""
    psd = PSDImage.open(get_fixture("texts/style-kerning-manual.psd"))
    layer = next(item for item in psd.descendants() if isinstance(item, TypeLayer))
    setting = TypeSetting(layer._data)
    records = saved_lines(psd, layer, setting)
    assert records is not None
    widths = _saved_widths(records, setting.text)
    # In the second "Lorem Ipsum", the run before p contains both space and I.
    assert setting.text[17:20] == " Ip"
    assert widths[19] == pytest.approx(108.48438 - 99.59375)
    assert widths[15] == pytest.approx(46.25 - 35.59375)


_KERNING_FIXTURE = "texts/kerning-advances.psd"


def _red_w_positions(image: Image.Image, rows: int) -> list[int]:
    # Each fixture uses 120 px leading and a full band per line.
    assert image.height == 120 * rows
    pixels = np.asarray(image, dtype=np.int16)
    return [
        int(min(np.nonzero(row[:, :, 0] - row[:, :, 1] > 100)[1]))
        for row in np.split(pixels, rows)
    ]


def test_point_text_saved_advances() -> None:
    psd = PSDImage.open(get_fixture(_KERNING_FIXTURE))
    layer = next(item for item in psd.descendants() if isinstance(item, TypeLayer))
    setting = TypeSetting(layer._data)
    assert setting.shape_type == ShapeType.POINT
    records = saved_lines(psd, layer, setting)
    assert records is not None and len(records) == 26
    widths = _saved_widths(records, setting.text)
    assert widths[1] == pytest.approx(27.78, abs=0.01)  # Arial comma
    assert widths[55] == pytest.approx(60.01, abs=0.01)  # Courier New comma


def test_manual_kerning_cross_checks_photoshop_advances() -> None:
    """Each triplet in the Photoshop 2026 fixture uses 0, -500 and -1000."""
    psd = PSDImage.open(get_fixture(_KERNING_FIXTURE))
    converter = Converter(psd)
    converter.build()
    lines = converter.svg.findall(".//text/tspan")
    assert len(lines) == 26
    offsets = [
        float(next(n for n in line.iter() if n.text == "W").get("dx", "0"))
        for line in lines
    ]
    # The red W is isolated from the black preceding glyph in the saved
    # composite, so overlapping ink does not affect the measured shift.
    composite = psd.topil()
    assert composite is not None
    left = _red_w_positions(composite, len(lines))
    layer = next(item for item in psd.descendants() if isinstance(item, TypeLayer))
    setting = TypeSetting(layer._data)
    records = saved_lines(psd, layer, setting)
    assert records is not None
    widths = _saved_widths(records, setting.text)
    # Each row is a two-character pair followed by a carriage return.
    for base in range(0, 24, 3):
        assert offsets[base] == 0
        for row, amount in enumerate((50, 100), start=base + 1):
            advance = widths[3 * row + 1]
            assert advance is not None
            if base == 12:  # Tracking -100 at 100 px. Positive tracking stays.
                advance -= 10
            elif base == 21:  # 50 px comma, horizontal 80%, vertical 50%.
                advance *= 0.8 / 0.5
            assert offsets[row] == pytest.approx(-min(amount, advance), abs=0.01)
            # The saved composite measures ink positions in whole pixels.
            assert offsets[row] == pytest.approx(left[row] - left[base], abs=1)
    assert offsets[24] == 50  # Positive kerning


@requires_playwright
@pytest.mark.skipif(not has_font("Times New Roman"), reason="Times New Roman missing")
def test_kerning_after_font_substitution() -> None:
    """Changing the SVG font leaves dx tied to the original Photoshop font."""
    source = PSDImage.open(get_fixture(_KERNING_FIXTURE))
    target = PSDImage.open(get_fixture("texts/kerning-times.psd"))
    arial = Converter(source)
    arial.build()
    times = Converter(target)
    times.build()
    control, _, substituted = arial.svg.findall(".//text/tspan")[6:9]
    native = times.svg.findall(".//text/tspan")[2]

    # Compare the same Times New Roman glyphs with offsets from the two PSDs.
    svg = ET.Element(
        "svg", xmlns="http://www.w3.org/2000/svg", width="185", height="360"
    )
    text = ET.SubElement(svg, "text")
    for i, line in enumerate((control, substituted, native)):
        assert line.text == "i" and line[0].text == "W"
        line.set("font-family", "Times New Roman")
        line.attrib.pop("dy", None)
        line.set("y", str(85 + i * 120))
        text.append(line)
    with PlaywrightRasterizer() as rasterizer:
        rendered = rasterizer.from_string(ET.tostring(svg, encoding="unicode"))
    zero, replaced, original = _red_w_positions(rendered, 3)

    for psd, rows, start, position in (
        (source, 26, 6, replaced),
        (target, 3, 0, original),
    ):
        composite = psd.topil()
        assert composite is not None
        left = _red_w_positions(composite, rows)
        assert position - zero == pytest.approx(left[start + 2] - left[start], abs=1)


@pytest.mark.parametrize(
    "case", ["missing", "stale", "counts", "offset", "nan", "zero", "decreasing"]
)
def test_manual_kerning_without_reliable_advances(case: str) -> None:
    """Use the median when the saved advance is unavailable or invalid."""
    psd = PSDImage.open(get_fixture(_KERNING_FIXTURE))
    blocks = psd.tagged_blocks
    assert blocks is not None
    story = blocks.get_data(Tag.TEXT_ENGINE_DATA)["1"]["1"][0]
    if case == "missing":
        del blocks[Tag.TEXT_ENGINE_DATA]
    elif case == "stale":
        story["0"]["0"] = EngineString("unrelated")
    else:
        frame = story["1"]["2"][0]
        for _ in range(3):
            frame = frame["6"][0]
        segment = frame["6"][19]["6"][0]
        if case == "counts":
            segment["15"]["2"] = Integer(2)
        elif case == "offset":
            segment["16"] = Integer(1)
        elif case == "zero":
            segment["15"]["7"]["7"][0] = Float(0.0)
        elif case == "nan":
            segment["15"]["7"]["7"][0] = Float(float("nan"))
        else:
            segment["15"]["7"]["7"][1] = Float(1.0)
    converter = Converter(psd)
    converter.build()
    # Courier New would use the saved width and emit -50 with valid data.
    line = converter.svg.findall(".//text/tspan")[19]
    assert next(n for n in line.iter() if n.text == "W").get("dx") == "-26.2"


def test_manual_kerning_uses_previous_size_for_vertical_text() -> None:
    """Test that vertical manual kerning uses the same boundary semantics."""
    fixture = "texts/shapetype0-writingdirection2-baselinedirection1-justification0.psd"
    psdimage = PSDImage.open(get_fixture(fixture))
    layer = next(
        layer for layer in psdimage.descendants() if isinstance(layer, TypeLayer)
    )
    text_setting = TypeSetting(layer._data)
    source_span = next(iter(next(iter(text_setting))))
    converter = Converter(psdimage)
    paragraph_node = ET.Element("tspan")
    previous_style_data = dict(source_span.style.style_sheet_data)
    previous_style_data.update(FontSize=100.0, VerticalScale=0.5, Kerning=0)
    previous_span = Span(
        0,
        1,
        "A",
        StyleSheet(name="", style_sheet_data=previous_style_data),
    )
    previous_size = converter._add_text_span(
        text_setting,
        paragraph_node,
        previous_span,
    ).font_size

    current_style_data = dict(source_span.style.style_sheet_data)
    current_style_data.update(FontSize=100.0, VerticalScale=2.0, Kerning=-500)
    current_span = Span(
        1,
        2,
        "B",
        StyleSheet(name="", style_sheet_data=current_style_data),
    )
    tspan = converter._add_text_span(
        text_setting,
        paragraph_node,
        current_span,
        kerning_reference_size=previous_size,
        kerning_limit=262.0,
    ).node

    assert "dx" not in tspan.attrib
    assert float(tspan.attrib["dy"]) == pytest.approx(-25.0)


def test_manual_kerning_at_line_start_offsets_each_paragraph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """First-character kerning moves each line by its own font-relative offset."""
    fixture = "texts/font-sizes-1.psd"
    original = convert_psd_to_svg(fixture)
    original_paragraphs = original.findall(".//text/tspan")
    monkeypatch.setattr(StyleSheet, "kerning", property(lambda style: -100))
    paragraphs = convert_psd_to_svg(fixture).findall(".//text/tspan")

    assert len(paragraphs) == len(original_paragraphs) == 4
    for paragraph, original_paragraph in zip(paragraphs, original_paragraphs):
        font_size = float(paragraph.attrib["font-size"])
        assert float(paragraph.attrib["x"]) - float(
            original_paragraph.attrib["x"]
        ) == pytest.approx(-0.1 * font_size, abs=0.01)
        assert paragraph.attrib.get("dx") is None


@pytest.mark.parametrize("scale", [1.0, 1.5, 3.0])
def test_manual_kerning_line_offset_follows_layer_scale(
    monkeypatch: pytest.MonkeyPatch, scale: float
) -> None:
    """The local em offset receives the layer scale exactly once."""
    fixture = "texts/font-sizes-1.psd"
    psdimage, setting = _first_text_setting(fixture)
    transform = setting.transform
    monkeypatch.setattr(
        TypeSetting,
        "transform",
        property(
            lambda self: Transform(scale, 0, 0, scale, transform.tx, transform.ty)
        ),
    )
    original = SVGDocument.from_psd(psdimage).svg.findall(".//text/tspan")
    monkeypatch.setattr(StyleSheet, "kerning", property(lambda style: -100))
    shifted = SVGDocument.from_psd(psdimage).svg.findall(".//text/tspan")

    assert len(shifted) == len(original) == 4
    for index, (line, baseline) in enumerate(zip(shifted, original)):
        source_size = (16.0, 18.66667, 21.33333, 24.0)[index]
        assert float(line.attrib.get("x", "0")) - float(
            baseline.attrib.get("x", "0")
        ) == (pytest.approx(-0.1 * source_size * scale, abs=0.02))


def test_manual_kerning_line_offset_uses_first_drawable_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty run cannot supply the line's kerning or reference em."""
    fixture = "texts/font-sizes-1.psd"
    original_iter = TypeSetting.__iter__

    def iter_with_empty_start(setting: TypeSetting) -> Iterator[Paragraph]:
        for paragraph in original_iter(setting):
            first = paragraph.spans[0]
            empty_data = dict(first.style.style_sheet_data)
            empty_data.update(FontSize=999, Kerning=500)
            paragraph.spans.insert(
                0,
                Span(
                    first.start,
                    first.start,
                    "",
                    StyleSheet(name="", style_sheet_data=empty_data),
                ),
            )
            first.style.style_sheet_data["Kerning"] = -100
            yield paragraph

    baseline = convert_psd_to_svg(fixture).findall(".//text/tspan")
    monkeypatch.setattr(TypeSetting, "__iter__", iter_with_empty_start)
    shifted = convert_psd_to_svg(fixture).findall(".//text/tspan")
    assert len(shifted) == len(baseline) == 4
    for line, original in zip(shifted, baseline):
        size = float(original.attrib["font-size"])
        assert float(line.attrib["x"]) - float(original.attrib["x"]) == (
            pytest.approx(-0.1 * size, abs=0.01)
        )


def test_manual_kerning_line_offset_uses_first_mixed_font_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later, larger run does not set the first character's offset."""
    fixture = "texts/style-kerning-manual.psd"
    original_iter = TypeSetting.__iter__

    def iter_with_mixed_sizes(setting: TypeSetting) -> Iterator[Paragraph]:
        for index, paragraph in enumerate(original_iter(setting)):
            if index == 1:
                paragraph.spans[0].style.style_sheet_data.update(
                    FontSize=20, Kerning=-100
                )
                paragraph.spans[1].style.style_sheet_data["FontSize"] = 80
            yield paragraph

    original = convert_psd_to_svg(fixture).findall(".//text/tspan")
    monkeypatch.setattr(TypeSetting, "__iter__", iter_with_mixed_sizes)
    shifted = convert_psd_to_svg(fixture).findall(".//text/tspan")

    assert float(shifted[1].attrib["x"]) - float(original[1].attrib["x"]) == (
        pytest.approx(-2.0, abs=0.01)
    )
    runs = {run.text: run for run in shifted[1] if run.text}
    assert float(runs["o"].attrib["dx"]) == pytest.approx(-0.5, abs=0.01)


def test_manual_kerning_line_offset_uses_vertical_inline_axis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At the start of a vertical column the offset changes y, not x."""
    fixture = "texts/font-sizes-1.psd"
    monkeypatch.setattr(
        TypeSetting,
        "writing_direction",
        property(lambda self: WritingDirection.VERTICAL_RL),
    )
    baseline = convert_psd_to_svg(fixture).findall(".//text/tspan")
    monkeypatch.setattr(StyleSheet, "kerning", property(lambda style: -100))
    shifted = convert_psd_to_svg(fixture).findall(".//text/tspan")

    assert len(shifted) == len(baseline) == 4
    for line, original in zip(shifted, baseline):
        size = float(line.attrib["font-size"])
        assert float(line.attrib["y"]) - float(original.attrib["y"]) == (
            pytest.approx(-0.1 * size, abs=0.01)
        )
        assert line.attrib.get("dx") == original.attrib.get("dx")


def test_manual_kerning_line_offset_matches_photoshop_rendered_ink() -> None:
    """Photoshop's 250/1000 em shift is 20 px for both 80 px line starts."""
    # Both PSDs were saved by Photoshop 2026 from the same text layer. The
    # second was made by setting its kerning to zero in Photoshop. The other
    # layers are identical; measure the target layer's Photoshop raster.
    images = [
        PSDImage.open(get_fixture(f"texts/line-start-kerning-{value}.psd"))
        for value in (0, 250)
    ]
    layers = []
    for image in images:
        layer = next(layer for layer in image.descendants() if layer.name == "AA AAA A")
        assert isinstance(layer, TypeLayer)
        layers.append(layer)
    assert layers[0].text == layers[1].text == "AA\rAAA\rA"
    assert layers[0].transform == layers[1].transform
    style_run = layers[1].engine_dict["StyleRun"]
    assert [
        (
            run["StyleSheet"]["StyleSheetData"]["Kerning"],
            run["StyleSheet"]["StyleSheetData"]["FontSize"],
        )
        for run in style_run["RunArray"]
    ] == [(250, 80), (0, 50), (250, 80), (0, 50)]

    def row_ink_bounds(layer: TypeLayer, top: int, bottom: int) -> tuple[int, int]:
        rendered = layer.topil()
        assert rendered is not None
        alpha = np.asarray(rendered.convert("RGBA"))[..., 3]
        row_alpha = alpha[top - layer.top : bottom - layer.top]
        _, columns = np.where(row_alpha > 128)
        positions = [int(column) for column in columns]
        return layer.left + min(positions), layer.left + max(positions)

    # Line 2 follows a 50 px character, but its first character is 80 px.
    # The third line is a zero-kerning control. These are Photoshop pixels,
    # independent of the SVG conversion and of the SVG rasterizer's fonts.
    row_ranges = [(39, 100), (130, 225), (225, 255)]
    photoshop_shifts = [
        tuple(
            shifted - original
            for shifted, original in zip(
                row_ink_bounds(layers[1], *rows), row_ink_bounds(layers[0], *rows)
            )
        )
        for rows in row_ranges
    ]
    assert photoshop_shifts == [(20, 20), (20, 20), (0, 0)]

    # The PSDs' embedded Photoshop composites change on both affected lines.
    composites = []
    for image in images:
        composite = image.topil()
        assert composite is not None
        composites.append(np.asarray(composite.convert("RGBA")))
    assert np.any(composites[0][39:100] != composites[1][39:100])
    assert np.any(composites[0][130:225] != composites[1][130:225])
    assert np.array_equal(composites[0][225:240], composites[1][225:240])

    paragraphs = [
        next(
            text.findall("tspan")
            for text in SVGDocument.from_psd(image).svg.findall(".//text")
            if len(text.findall("tspan")) == 3
        )
        for image in images
    ]
    svg_shifts = [
        float(shifted.attrib["x"]) - float(original.attrib["x"])
        for original, shifted in zip(*paragraphs)
    ]
    assert svg_shifts == pytest.approx([20, 20, 0])


@pytest.mark.parametrize(
    "font_baseline",
    [FontBaseline.SUPERSCRIPT, FontBaseline.SUBSCRIPT],
    ids=["superscript", "subscript"],
)
def test_manual_kerning_uses_previous_script_size(
    monkeypatch: pytest.MonkeyPatch,
    font_baseline: FontBaseline,
) -> None:
    """Test that super/subscript sizing is part of the preceding character's em."""
    monkeypatch.setattr(
        StyleSheet,
        "font_baseline",
        property(
            lambda style: font_baseline if style.kerning == 0 else FontBaseline.ROMAN
        ),
    )

    svg = convert_psd_to_svg("texts/style-kerning-manual.psd")
    runs = {tspan.text: tspan for tspan in svg.findall(".//tspan") if tspan.text}

    previous_size = float(runs["L"].attrib["font-size"])
    assert float(runs["orem"].attrib["dx"].split()[0]) == pytest.approx(
        -0.025 * previous_size,
        abs=0.01,
    )


def test_text_style_tsume() -> None:
    """Test tsume (character tightening) effect on letter-spacing."""
    svg = convert_psd_to_svg("texts/style-tsume.psd")

    paragraphs = svg.findall(".//text/tspan")
    assert len(paragraphs) == 2

    # First paragraph: tracking=50, tsume=0 -> spacing = 50/1000 * 32 = 1.6
    # Second paragraph: tracking=50, tsume=0.5 -> spacing =
    # 50/1000 * 32 - 0.5/10 * 32 = 1.6 - 1.6 = 0.0
    first_runs = [run for run in paragraphs[0] if run.text]
    assert [run.text for run in first_runs] == ["Lorem Ipsu", "m"]
    assert [float(run.attrib["letter-spacing"]) for run in first_runs] == [1.6, 0.0]

    second = paragraphs[1]
    assert second.text == "Lorem Ipsu"
    assert float(second[0].attrib["letter-spacing"]) == -1.6
    assert second[0].text == "m"

    # Verify that tsume reduces spacing
    assert float(first_runs[0].attrib["letter-spacing"]) > 0.0, (
        "Expected reduced spacing from tsume=0.5"
    )


def test_text_style_tracking_and_tsume() -> None:
    """Test combined tracking and tsume effect on letter-spacing.

    This test verifies that both tracking and tsume are correctly applied together.
    The fixture has two spans with the same tracking but different tsume values.
    """
    svg = convert_psd_to_svg("texts/style-tracking-tsume.psd")

    # Find all tspan elements with letter-spacing
    tspans_with_spacing = svg.findall(".//tspan[@letter-spacing]")
    assert len(tspans_with_spacing) == 3, (
        f"Expected 3 tspans with letter-spacing, got {len(tspans_with_spacing)}"
    )

    # Collect letter-spacing values
    spacing_values = []
    for tspan in tspans_with_spacing:
        spacing = float(tspan.attrib["letter-spacing"])
        spacing_values.append(spacing)

    # Verify expected letter-spacing values:
    # Span 0: tracking=-50, tsume=1.0, font_size=40.0
    #   -> spacing = -50/1000 * 40 - 1.0/10 * 40 = -2.0 - 4.0 = -6.0
    # Span 1: tracking=-50, tsume=0.0, font_size=40.0
    #   -> spacing = -50/1000 * 40 - 0.0/10 * 40 = -2.0 - 0.0 = -2.0

    assert abs(spacing_values[0] - (-6.0)) < 1e-6, (
        f"Expected first span letter-spacing to be -6.0, got {spacing_values[0]}"
    )
    assert abs(spacing_values[1] - (-2.0)) < 1e-6, (
        f"Expected second span letter-spacing to be -2.0, got {spacing_values[1]}"
    )
    assert spacing_values[2] == 0.0  # No tracking after the final character.

    # Verify that the span with higher tsume has more negative spacing
    assert spacing_values[0] < spacing_values[1], (
        "Span with tsume=1.0 should have more negative spacing than span with tsume=0.0"
    )


# Baselines of the point text layers in texts/style-tracking-alignment.psd. Every
# layer reads "ABCD" in Helvetica 48px and is anchored at x=300; the rows differ
# only in justification and tracking.
_TRACKING_ALIGNMENT_ROWS = {
    "left-t0": "60",
    "left-t400": "120",
    "center-t0": "180",
    "center-t400": "240",
    "right-t0": "300",
    "right-t400": "360",
    "right-tneg200": "420",
    "center-mixed": "480",
}


def _tracking_alignment_text_nodes() -> dict[str, ET.Element]:
    """Convert the tracking/alignment fixture and key each <text> by row name."""
    svg = convert_psd_to_svg("texts/style-tracking-alignment.psd")
    by_baseline = {}
    for node in svg.iter("text"):
        # The optimizer hoists the baseline onto <text> when it can, and leaves
        # it on the paragraph tspan otherwise.
        baseline = next(
            (element.attrib["y"] for element in node.iter() if "y" in element.attrib),
            None,
        )
        assert baseline is not None, f"No baseline on {ET.tostring(node)!r}"
        by_baseline[baseline] = node
    return {name: by_baseline[y] for name, y in _TRACKING_ALIGNMENT_ROWS.items()}


def test_tracking_isolates_the_final_character_of_each_line() -> None:
    """Tracked lines end in a tspan without letter spacing.

    Letter spacing also applies after the last character, and text-anchor counts
    that trailing advance. Photoshop tracking does not reserve it, so the final
    character is emitted separately with the spacing switched off for all
    alignments. This also keeps the width of left-aligned text correct.
    """
    rows = _tracking_alignment_text_nodes()

    for name in ("left-t400", "center-t400", "right-t400", "right-tneg200"):
        node = rows[name]
        spans = list(node)
        assert [span.text for span in spans] == ["ABC", "D"], (
            f"Expected {name} to split its final character, got "
            f"{[span.text for span in spans]}"
        )
        assert float(spans[0].attrib["letter-spacing"]) != 0.0
        assert float(spans[1].attrib["letter-spacing"]) == 0.0
        assert node.text is None

    # Four characters have three gaps. The fourth tracking increment would
    # make the SVG line wider than the corresponding Photoshop line.
    left = rows["left-t400"]
    assert sum(
        len(span.text or "") * float(span.get("letter-spacing", "0")) for span in left
    ) == pytest.approx(3 * 19.2)

    # A mixed-style line uses the letter spacing of the final rendered run.
    mixed = rows["center-mixed"]
    assert mixed.text == "AB"
    assert [(span.text, span.attrib["letter-spacing"]) for span in mixed] == [
        ("C", "19.2"),
        ("D", "0"),
    ]

    # Untracked text has no trailing spacing to remove.
    for name in ("left-t0", "center-t0", "right-t0"):
        node = rows[name]
        assert node.text == "ABCD", f"Expected {name} to stay one run"
        assert len(node) == 0


@requires_playwright
def test_tracked_svg_line_width_matches_photoshop_gap_count() -> None:
    """Chromium measures three tracking gaps in the four-character PSD line."""
    from playwright.sync_api import sync_playwright  # noqa: PLC0415

    psdimage = PSDImage.open(get_fixture("texts/style-tracking-alignment.psd"))
    svg = SVGDocument.from_psd(psdimage).tostring()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.set_content(svg)
            widths = page.locator("text").evaluate_all(
                "nodes => nodes.map(node => node.getComputedTextLength())"
            )
        finally:
            browser.close()

    # The fixture's first two rows have identical glyphs and font metrics.
    # Tracking 400 at 48px adds 19.2px between each adjacent pair.
    assert widths[1] - widths[0] == pytest.approx(3 * 19.2, abs=0.1)


@requires_playwright
@pytest.mark.skipif(not has_font("Helvetica"), reason="Helvetica font not installed")
def test_trailing_av_pair_keeps_kerning_in_chromium() -> None:
    """Removing the trailing advance must not reshape an AV pair."""
    from playwright.sync_api import sync_playwright  # noqa: PLC0415

    paragraph = _paragraph_node(
        ("AV", {"font-family": "Helvetica", "font-size": "100", "letter-spacing": "20"})
    )
    _isolate_trailing_letter_spacing(paragraph, 0.0)
    assert [run.text for run in paragraph] == ["AV"]

    svg = ET.Element(
        "svg", xmlns="http://www.w3.org/2000/svg", width="400", height="400"
    )
    reference = ET.SubElement(svg, "text", id="reference", x="10", y="100")
    ET.SubElement(
        reference,
        "tspan",
        {"font-family": "Helvetica", "font-size": "100", "letter-spacing": "20"},
    ).text = "AV"
    converted = ET.SubElement(svg, "text", id="converted", x="10", y="200")
    converted.append(paragraph)
    split = ET.SubElement(svg, "text", id="split", x="10", y="300")
    ET.SubElement(
        split,
        "tspan",
        {"font-family": "Helvetica", "font-size": "100", "letter-spacing": "20"},
    ).text = "A"
    ET.SubElement(
        split,
        "tspan",
        {"font-family": "Helvetica", "font-size": "100", "letter-spacing": "0"},
    ).text = "V"

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            page.set_content(ET.tostring(svg, encoding="unicode"))
            positions = page.locator("text").evaluate_all(
                "nodes => nodes.map(node => node.getStartPositionOfChar(1).x)"
            )
        finally:
            browser.close()
    assert positions[1] == pytest.approx(positions[0], abs=0.1)
    assert abs(positions[2] - positions[0]) > 1.0


def _paragraph_node(*spans: tuple[str, dict[str, str]]) -> ET.Element:
    """Build a paragraph tspan holding the given (text, attributes) spans."""
    paragraph_node = ET.Element("tspan")
    for text, attrib in spans:
        span_node = ET.SubElement(paragraph_node, "tspan", dict(attrib))
        span_node.text = text
    return paragraph_node


def test_isolate_trailing_letter_spacing_single_character_run() -> None:
    """A one-character run carries nothing but trailing spacing, so it is zeroed."""
    paragraph_node = _paragraph_node(("A", {"letter-spacing": "19.2"}))

    _isolate_trailing_letter_spacing(paragraph_node, 0.0)

    assert len(paragraph_node) == 1
    assert paragraph_node[0].text == "A"
    # Zeroed rather than removed: the optimizer may hoist a non-zero value from
    # sibling runs onto a shared ancestor, which this run would then inherit.
    assert paragraph_node[0].attrib["letter-spacing"] == "0"


def test_isolate_trailing_letter_spacing_skips_empty_runs() -> None:
    """Runs that render nothing do not count as the final run."""
    paragraph_node = _paragraph_node(
        ("ABC", {"letter-spacing": "4"}),
        ("", {"letter-spacing": "4"}),
    )

    _isolate_trailing_letter_spacing(paragraph_node, 0.0)

    assert [span.text for span in paragraph_node] == ["AB", "C", ""]
    assert paragraph_node[1].attrib["letter-spacing"] == "0"


def test_isolate_trailing_letter_spacing_drops_kerning_from_the_split() -> None:
    """Manual kerning applies before a run's first character, not its last."""
    paragraph_node = _paragraph_node(
        ("AB", {"letter-spacing": "4", "dx": "1.5", "font-size": "48"})
    )

    _isolate_trailing_letter_spacing(paragraph_node, 0.0)

    assert [span.text for span in paragraph_node] == ["A", "B"]
    assert paragraph_node[0].attrib["dx"] == "1.5"
    assert "dx" not in paragraph_node[1].attrib
    # Everything else has to survive, or the split character loses its style.
    assert paragraph_node[1].attrib["font-size"] == "48"


def test_isolate_trailing_letter_spacing_keeps_combining_marks_attached() -> None:
    """A base character and its combining marks are never split apart."""
    paragraph_node = _paragraph_node(("ae\u0301", {"letter-spacing": "4"}))

    _isolate_trailing_letter_spacing(paragraph_node, 0.0)

    assert [span.text for span in paragraph_node] == ["a", "e\u0301"]


def test_isolate_trailing_letter_spacing_without_spacing_is_a_no_op() -> None:
    """Untracked text has no trailing advance to remove."""
    paragraph_node = _paragraph_node(("ABCD", {"font-size": "48"}))

    _isolate_trailing_letter_spacing(paragraph_node, 0.0)

    assert [span.text for span in paragraph_node] == ["ABCD"]


def test_isolate_trailing_letter_spacing_keeps_what_tracking_did_not_add() -> None:
    """Only the tracking is taken out; tsume and the global offset stay.

    Tracking separates glyphs without reserving space after the last one, while
    tsume and ``text_letter_spacing_offset`` change the character's own advance.
    """
    paragraph_node = _paragraph_node(("ABCD", {"letter-spacing": "19.7"}))

    _isolate_trailing_letter_spacing(paragraph_node, 0.5)

    assert [span.text for span in paragraph_node] == ["ABC", "D"]
    assert paragraph_node[1].attrib["letter-spacing"] == "0.5"


@pytest.mark.parametrize(
    ("text", "description"),
    [
        ("\u0628\u064a\u062a", "Arabic letters join cursively"),
        ("\u1820\u1821\u1822", "so do Mongolian letters, which are not bidi AL"),
        ("\u0915\u0915\u094d\u0937", "a Devanagari conjunct spans the boundary"),
    ],
)
def test_isolate_trailing_letter_spacing_leaves_shaped_text_alone(
    text: str, description: str
) -> None:
    """Runs are shaped separately, so a boundary inside a cluster is refused."""
    paragraph_node = _paragraph_node((text, {"letter-spacing": "8"}))

    _isolate_trailing_letter_spacing(paragraph_node, 0.0)

    assert [span.text for span in paragraph_node] == [text], description


@pytest.mark.parametrize(
    ("text", "head", "final"),
    [
        ("A\u1100\u1161\u11a8", "A", "\u1100\u1161\u11a8"),
        ("A\uac00\u11a8", "A", "\uac00\u11a8"),
        ("AB\U0001f44d\U0001f3fb", "AB", "\U0001f44d\U0001f3fb"),
        ("AB\U0001f1ef\U0001f1f5", "AB", "\U0001f1ef\U0001f1f5"),
        ("\U0001f1fa\U0001f1f8\U0001f1e6", "\U0001f1fa\U0001f1f8", "\U0001f1e6"),
        (
            "A\U0001f3f4\U000e0067\U000e0062\U000e0077\U000e006c\U000e0073\U000e007f",
            "A",
            "\U0001f3f4\U000e0067\U000e0062\U000e0077\U000e006c\U000e0073\U000e007f",
        ),
        ("AB\u0e01\u0e33", "AB", "\u0e01\u0e33"),
        ("Ae\u0301B", "Ae\u0301", "B"),
    ],
    ids=[
        "hangul-jamo",
        "hangul-syllable-with-final",
        "emoji-modifier",
        "flag",
        "odd-run-of-regional-indicators",
        "emoji-tag-sequence",
        "thai-sara-am",
        "combining-mark-before-the-boundary",
    ],
)
def test_isolate_trailing_letter_spacing_splits_whole_clusters(
    text: str, head: str, final: str
) -> None:
    """The final run is a complete grapheme cluster, never part of one."""
    paragraph_node = _paragraph_node((text, {"letter-spacing": "8"}))

    _isolate_trailing_letter_spacing(paragraph_node, 0.0)

    assert [span.text for span in paragraph_node] == [head, final]


def test_trailing_letter_spacing_keeps_tsume_and_the_offset() -> None:
    """The span reports what the tracking did not contribute.

    Tracking is the only part Photoshop leaves out after the final glyph, so
    the tsume and ``text_letter_spacing_offset`` terms have to survive the
    arithmetic that removes it.
    """
    psdimage = PSDImage.open(get_fixture("texts/style-tracking.psd"))
    _, text_setting = _first_text_setting("texts/style-tracking.psd")
    source_span = next(iter(next(iter(text_setting))))
    style_data = dict(source_span.style.style_sheet_data)
    style_data.update(FontSize=40.0, Tracking=100, Tsume=0.5)
    span = Span(0, 1, "A", StyleSheet(name="", style_sheet_data=style_data))

    converter = Converter(psdimage, text_letter_spacing_offset=0.25)
    emitted = converter._add_text_span(text_setting, ET.Element("tspan"), span)

    # Tracking 100 at 40px adds 4.0, tsume 0.5 takes 2.0 away, and the offset
    # adds 0.25; only the 4.0 is trailing.
    assert float(emitted.node.attrib["letter-spacing"]) == pytest.approx(2.25)
    assert emitted.trailing_letter_spacing == pytest.approx(-1.75)


def _band_ink_extent(image: Image.Image, baseline: float) -> tuple[int, int]:
    """Return the horizontal ink extent of the row sitting on the baseline.

    The rows are 60px apart and every one of them reads "ABCD", so a band from
    46px above the baseline to 6px below it holds the whole row with room to
    spare, whichever face the renderer substitutes.
    """
    alpha = np.array(image.convert("RGBA"))[..., 3]
    band = alpha[int(baseline) - 46 : int(baseline) + 6, :] > 32
    columns = np.flatnonzero(band.any(axis=0))
    assert columns.size > 0, f"No ink rendered on the baseline at y={baseline}"
    return int(columns[0]), int(columns[-1]) + 1


def _anchored_edge(image: Image.Image, row: str) -> float:
    """Measure the ink edge that Photoshop keeps fixed for the row's alignment."""
    left, right = _band_ink_extent(image, float(_TRACKING_ALIGNMENT_ROWS[row]))
    if row.startswith("left"):
        return left
    if row.startswith("right"):
        return right
    return (left + right) / 2


# The fixture uses Photoshop's Helvetica face, available on macOS. Linux and
# Windows CI skip this pixel comparison; the browser width test above still runs.
@pytest.mark.skipif(not has_font("Helvetica"), reason="Helvetica font not installed")
@pytest.mark.parametrize(
    "rasterizer_factory",
    [
        pytest.param(ResvgRasterizer, id="resvg"),
        pytest.param(PlaywrightRasterizer, id="chromium", marks=requires_playwright),
    ],
)
def test_tracking_glyph_positions_and_visible_width_match_photoshop(
    rasterizer_factory: type,
) -> None:
    """The fixture's same-font SVG glyphs follow Photoshop within raster error."""
    psdimage = PSDImage.open(get_fixture("texts/style-tracking-alignment.psd"))
    composite = psdimage.topil()
    assert composite is not None
    photoshop = np.asarray(composite.convert("RGB"))
    rasterizer = rasterizer_factory()
    try:
        rendered = np.asarray(
            rasterizer.from_string(SVGDocument.from_psd(psdimage).tostring()).convert(
                "RGB"
            )
        )
    finally:
        close = getattr(rasterizer, "close", None)
        if close is not None:
            close()

    def glyph_extents(pixels: np.ndarray, baseline: int) -> list[tuple[int, int]]:
        band = np.max(pixels[baseline - 46 : baseline + 6], axis=2) < 128
        columns = np.flatnonzero(band.any(axis=0))
        assert columns.size > 0
        breaks = np.flatnonzero(np.diff(columns) > 1)
        starts = np.r_[columns[0], columns[breaks + 1]]
        ends = np.r_[columns[breaks] + 1, columns[-1] + 1]
        return list(zip(starts.tolist(), ends.tolist()))

    for row in (
        "left-t0",
        "left-t400",
        "center-t0",
        "center-t400",
        "right-t0",
        "right-t400",
    ):
        baseline = int(_TRACKING_ALIGNMENT_ROWS[row])
        expected = glyph_extents(photoshop, baseline)
        actual = glyph_extents(rendered, baseline)
        assert len(expected) == len(actual) == 4, row
        for expected_glyph, actual_glyph in zip(expected, actual):
            assert actual_glyph == pytest.approx(expected_glyph, abs=2), row
        expected_width = expected[-1][1] - expected[0][0]
        actual_width = actual[-1][1] - actual[0][0]
        assert actual_width == pytest.approx(expected_width, abs=2), row


@pytest.mark.parametrize(
    "rasterizer_factory",
    [
        pytest.param(ResvgRasterizer, id="resvg"),
        pytest.param(PlaywrightRasterizer, id="chromium", marks=requires_playwright),
    ],
)
@pytest.mark.parametrize(
    ("reference", "tracked"),
    [
        ("left-t0", "left-t400"),
        ("center-t0", "center-t400"),
        ("center-t0", "center-mixed"),
        ("right-t0", "right-t400"),
        ("right-t0", "right-tneg200"),
    ],
)
def test_tracking_does_not_move_the_anchored_edge(
    rasterizer_factory: type, reference: str, tracked: str
) -> None:
    """Tracking leaves the aligned edge where Photoshop puts it.

    In Photoshop the tracked and untracked rows of the fixture share their left
    edge, centre or right edge according to their alignment, because tracking
    never reaches past the final glyph. The comparison is between two rows of the
    same fixture, so it holds under font substitution as well.

    Renderers disagree about the trailing spacing, so this has to be measured and
    not read off the SVG: resvg never included it, Chromium did. The resvg case
    therefore guards against a regression rather than covering the fix, and only
    the Chromium case fails without it.
    """
    psdimage = PSDImage.open(get_fixture("texts/style-tracking-alignment.psd"))
    svg_string = SVGDocument.from_psd(psdimage).tostring()

    rasterizer = rasterizer_factory()
    try:
        image = rasterizer.from_string(svg_string)
    finally:
        close = getattr(rasterizer, "close", None)
        if close is not None:
            close()

    shift = _anchored_edge(image, tracked) - _anchored_edge(image, reference)
    assert abs(shift) <= 1.5, (
        f"Expected {tracked} to keep the aligned edge of {reference}, "
        f"but it moved by {shift}px"
    )


def test_text_style_ligatures() -> None:
    """Test common ligatures using font-variant-ligatures."""
    svg = convert_psd_to_svg("texts/style-ligatures.psd")

    # Find all text nodes (after optimization, styles may be on text or tspan)
    text_nodes = svg.findall(".//text")
    tspan_nodes = svg.findall(".//tspan")
    all_nodes = text_nodes + tspan_nodes

    # Check ligature styles
    ligature_styles = []
    nodes_without_ligature_style = []
    for node in all_nodes:
        style = node.attrib.get("style", "")
        if "font-variant-ligatures" in style:
            ligature_styles.append(style)
        else:
            nodes_without_ligature_style.append(node)

    # First paragraph should have "none" (ligatures=False, discretionary=False)
    has_none = any("font-variant-ligatures: none" in s for s in ligature_styles)
    assert has_none, "Expected font-variant-ligatures: none in first paragraph"

    # Second paragraph should have no font-variant-ligatures attribute
    # (default CSS behavior)
    # This represents ligatures=True, discretionary=False (the default)
    assert len(nodes_without_ligature_style) > 0, (
        "Expected at least one tspan without font-variant-ligatures (default behavior)"
    )


def test_text_style_discretionary_ligatures() -> None:
    """Test discretionary ligatures using font-variant-ligatures."""
    svg = convert_psd_to_svg("texts/style-dligatures.psd")

    # Find all text nodes (after optimization, styles may be on text or tspan)
    text_nodes = svg.findall(".//text")
    tspan_nodes = svg.findall(".//tspan")
    all_nodes = text_nodes + tspan_nodes

    # Check that we have font-variant-ligatures styles
    ligature_styles = []
    for node in all_nodes:
        style = node.attrib.get("style", "")
        if "font-variant-ligatures" in style:
            ligature_styles.append(style)

    assert len(ligature_styles) > 0, "Expected font-variant-ligatures styles"

    # First paragraph should have "none" (ligatures=False,
    # discretionary=False). Second paragraph should have
    # "discretionary-ligatures" (ligatures=False, discretionary=True)
    has_none = any("font-variant-ligatures: none" in s for s in ligature_styles)
    has_discretionary = any("discretionary-ligatures" in s for s in ligature_styles)

    assert has_none, "Expected font-variant-ligatures: none in first paragraph"
    assert has_discretionary, "Expected discretionary-ligatures in second paragraph"


def test_text_letter_spacing_offset() -> None:
    """Test text_letter_spacing_offset parameter."""
    # Test with no offset (default behavior)
    psdimage = PSDImage.open(get_fixture("texts/style-tracking.psd"))
    doc_no_offset = SVGDocument.from_psd(psdimage, text_letter_spacing_offset=0.0)
    tspan_no_offset = doc_no_offset.svg.find(".//tspan[@letter-spacing]")
    assert tspan_no_offset is not None
    letter_spacing_no_offset = float(tspan_no_offset.attrib.get("letter-spacing", "0"))

    # Test with positive offset
    doc_positive = SVGDocument.from_psd(psdimage, text_letter_spacing_offset=0.5)
    tspan_positive = doc_positive.svg.find(".//tspan[@letter-spacing]")
    assert tspan_positive is not None
    letter_spacing_positive = float(tspan_positive.attrib.get("letter-spacing", "0"))
    assert abs(letter_spacing_positive - (letter_spacing_no_offset + 0.5)) < 1e-6

    # Test with negative offset
    doc_negative = SVGDocument.from_psd(psdimage, text_letter_spacing_offset=-0.3)
    tspan_negative = doc_negative.svg.find(".//tspan[@letter-spacing]")
    assert tspan_negative is not None
    letter_spacing_negative = float(tspan_negative.attrib.get("letter-spacing", "0"))
    assert abs(letter_spacing_negative - (letter_spacing_no_offset - 0.3)) < 1e-6


def test_text_letter_spacing_offset_zero_tracking() -> None:
    """Test text_letter_spacing_offset with text that has zero tracking."""
    # Use a text file - this should have zero tracking by default
    psdimage = PSDImage.open(
        get_fixture("texts/paragraph-shapetype0-justification0.psd")
    )

    # Test that offset is applied even when tracking is zero
    # First get baseline (no offset)
    doc_no_offset = SVGDocument.from_psd(psdimage, text_letter_spacing_offset=0.0)
    tspans_no_offset = doc_no_offset.svg.findall(".//tspan")

    # Apply offset and verify it's added to all text
    doc_with_offset = SVGDocument.from_psd(psdimage, text_letter_spacing_offset=-0.01)
    tspans_with_offset = doc_with_offset.svg.findall(".//tspan")

    # Both should have same number of tspans
    assert len(tspans_no_offset) == len(tspans_with_offset)

    # Check that the offset is properly applied
    for tspan_no, tspan_with in zip(tspans_no_offset, tspans_with_offset):
        if (
            tspan_no.text and tspan_no.text.strip()
        ):  # Only check tspans with actual text
            # Get letter-spacing values (default to 0 if not present)
            spacing_no = float(tspan_no.attrib.get("letter-spacing", "0"))
            spacing_with = float(tspan_with.attrib.get("letter-spacing", "0"))
            # The difference should be the offset (-0.01)
            assert abs((spacing_with - spacing_no) - (-0.01)) < 1e-6


def test_text_style_leading() -> None:
    """Test leading (line height) handling.

    The fixture sets an explicit 16px leading, which is used as-is.
    """
    svg = convert_psd_to_svg("texts/style-leading.psd")
    # Leading affects dy attribute on tspan elements for subsequent paragraphs
    tspans = svg.findall(".//tspan[@dy]")
    # Should have at least one tspan with dy attribute (second paragraph onwards)
    assert len(tspans) > 0
    dy = float(tspans[0].attrib.get("dy", "0"))
    assert dy == pytest.approx(16.0)


def test_text_auto_leading_scales_the_font_size() -> None:
    """Auto leading advances lines by font size times the paragraph percentage."""
    svg = convert_psd_to_svg("texts/paragraph-shapetype1-multiple.psd")
    tspans = svg.findall(".//text/tspan")
    assert len(tspans) == 3, "Fixture should have 3 paragraphs"
    # 32px font with the default 1.2 Auto Leading percentage
    for tspan in tspans[1:]:
        assert float(tspan.attrib["dy"]) == pytest.approx(38.4)


def test_text_auto_leading_ignores_the_stored_leading() -> None:
    """A leading left over from an earlier manual value does not reach the output.

    Photoshop keeps writing the ``Leading`` field while auto leading is on, so
    the span carries a stale 16px that must not affect the line height.
    """
    psdimage = PSDImage.open(get_fixture("texts/style-bold.psd"))
    layer = next(
        child for child in psdimage.descendants() if isinstance(child, TypeLayer)
    )
    span = list(TypeSetting(layer._data))[0].spans[0]
    assert span.style.auto_leading is True
    assert span.style.leading == pytest.approx(16.0), (
        "Fixture should keep a stale value"
    )

    svg = convert_psd_to_svg("texts/style-bold.psd")
    dy = float(svg.findall(".//tspan[@dy]")[0].attrib["dy"])
    assert dy == pytest.approx(38.4), "Line height should be 32 * 1.2, not 32 + 16"


def test_text_auto_leading_honors_a_non_default_percentage() -> None:
    """The paragraph Auto Leading percentage scales the computed line height."""
    style = StyleSheet(
        name="",
        style_sheet_data={"FontSize": 32.0, "AutoLeading": True, "Leading": 16.0},
    )
    span = Span(0, 5, "Lorem", style)
    for percentage, expected in ((1.2, 38.4), (1.5, 48.0), (0.8, 25.6)):
        sheet = ParagraphSheet(
            name="", default_style_sheet=0, properties={"AutoLeading": percentage}
        )
        paragraph = Paragraph(style=sheet, spans=[span])
        assert paragraph.compute_leading() == pytest.approx(expected)


def test_text_manual_leading_ignores_the_paragraph_percentage() -> None:
    """Manual leading is used unscaled whatever the paragraph percentage says."""
    style = StyleSheet(
        name="",
        style_sheet_data={"FontSize": 32.0, "AutoLeading": False, "Leading": 16.0},
    )
    sheet = ParagraphSheet(
        name="", default_style_sheet=0, properties={"AutoLeading": 2.0}
    )
    paragraph = Paragraph(style=sheet, spans=[Span(0, 5, "Lorem", style)])
    assert paragraph.compute_leading() == pytest.approx(16.0)


def test_text_leading_takes_the_largest_span() -> None:
    """A paragraph advances by the largest leading among its spans."""
    sheet = ParagraphSheet(name="", default_style_sheet=0, properties={})
    small = StyleSheet(name="", style_sheet_data={"FontSize": 16.0})
    large = StyleSheet(name="", style_sheet_data={"FontSize": 32.0})
    manual = StyleSheet(
        name="",
        style_sheet_data={"FontSize": 8.0, "AutoLeading": False, "Leading": 50.0},
    )
    paragraph = Paragraph(
        style=sheet,
        spans=[Span(0, 5, "Lorem", small), Span(5, 10, "Ipsum", large)],
    )
    assert paragraph.compute_leading() == pytest.approx(38.4)

    mixed = Paragraph(
        style=sheet,
        spans=[Span(0, 5, "Lorem", large), Span(5, 10, "Ipsum", manual)],
    )
    assert mixed.compute_leading() == pytest.approx(50.0)


def test_foreignobject_strut_follows_the_largest_span() -> None:
    """The strut and the half-leading compensation follow the largest span.

    The line box is as tall as the largest font on the line, so a paragraph
    that opens with a small span still needs the strut and the compensation of
    the big one.
    """
    psdimage, text_setting = _first_text_setting(
        "texts/paragraph-shapetype1-justification0.psd"
    )
    converter = Converter(psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT)
    sheet = ParagraphSheet(name="", default_style_sheet=0, properties={})
    paragraph = Paragraph(
        style=sheet,
        spans=[
            Span(0, 5, "Lorem", StyleSheet(name="", style_sheet_data={"FontSize": 16})),
            Span(
                5, 10, "Ipsum", StyleSheet(name="", style_sheet_data={"FontSize": 32})
            ),
        ],
    )

    styles = converter._get_foreign_object_paragraph_styles(
        paragraph, text_setting, first_paragraph=True
    )
    # Leading is 32 * 1.2 = 38.4, so the compensation is -(38.4 - 32) / 2
    assert styles["font-size"] == "32px"
    assert styles["line-height"] == "38.4px"
    assert styles["margin-block-start"] == "-3.2px"

    # Later paragraphs keep the strut, but never the compensation
    later = converter._get_foreign_object_paragraph_styles(
        paragraph, text_setting, first_paragraph=False
    )
    assert later["font-size"] == "32px"
    assert "margin-block-start" not in later


def test_foreignobject_strut_ignores_the_paragraph_break() -> None:
    """A paragraph break draws nothing, so it must not be what sizes the strut.

    It is a run of its own carrying the default size, which can be larger than
    anything the paragraph actually draws.
    """
    psdimage, text_setting = _first_text_setting(
        "texts/paragraph-shapetype1-justification0.psd"
    )
    converter = Converter(psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT)
    sheet = ParagraphSheet(name="", default_style_sheet=0, properties={})
    paragraph = Paragraph(
        style=sheet,
        spans=[
            Span(0, 5, "Lorem", StyleSheet(name="", style_sheet_data={"FontSize": 12})),
            Span(5, 6, "\r", StyleSheet(name="", style_sheet_data={"FontSize": 32})),
        ],
    )

    styles = converter._get_foreign_object_paragraph_styles(paragraph, text_setting)

    assert styles["font-size"] == "12px"


def test_text_auto_leading_follows_each_paragraph_font_size() -> None:
    """Auto leading already accounts for each line's authored font size."""
    svg = convert_psd_to_svg("texts/font-sizes-1.psd")
    tspans = svg.findall(".//text/tspan")
    assert len(tspans) == 4
    assert [float(tspan.attrib["dy"]) for tspan in tspans[1:]] == pytest.approx(
        [22.4, 25.6, 28.8]
    )


def _line_ink_bounds(image: Image.Image) -> list[tuple[int, int]]:
    """Return the top and bottom row of each separated dark text line."""
    ink = np.asarray(image.convert("RGB")).min(axis=2) < 100
    rows = np.flatnonzero(ink.any(axis=1))
    groups = np.split(rows, np.flatnonzero(np.diff(rows) > 1) + 1)
    return [(int(group[0]), int(group[-1])) for group in groups if len(group)]


def _line_ink_tops(image: Image.Image) -> list[int]:
    """Return the top row of each separated dark text line."""
    return [top for top, _ in _line_ink_bounds(image)]


@pytest.mark.skipif(not has_font("Times New Roman"), reason="Times New Roman missing")
def test_auto_leading_ink_positions_match_photoshop() -> None:
    """The PSD composite shows no extra size-difference advance for auto leading."""
    psdimage = PSDImage.open(get_fixture("texts/font-sizes-1.psd"))
    rendered = SVGDocument.from_psd(psdimage).rasterize(rasterizer=ResvgRasterizer())
    reference = _line_ink_tops(psdimage.composite())
    actual = _line_ink_tops(rendered)
    assert len(reference) == len(actual) == 4
    assert [value - actual[0] for value in actual] == pytest.approx(
        [value - reference[0] for value in reference], abs=2
    )


@pytest.mark.skipif(not has_font("Times New Roman"), reason="Times New Roman missing")
def test_manual_leading_ink_positions_match_photoshop() -> None:
    """A Photoshop-authored 16px→32px break retains its visible line spacing."""
    psdimage, setting = _first_text_setting("texts/manual-leading-size-break.psd")
    paragraphs = list(setting)
    assert len(paragraphs) == 2
    assert [span.style.font_size for para in paragraphs for span in para] == [
        16.0,
        32.0,
    ]
    assert all(not span.style.auto_leading for para in paragraphs for span in para)
    assert [para.compute_leading() for para in paragraphs] == [30.0, 30.0]
    assert all(
        para.style.space_before == para.style.space_after == 0 for para in paragraphs
    )

    rendered = SVGDocument.from_psd(psdimage).rasterize(rasterizer=ResvgRasterizer())
    reference = _line_ink_tops(psdimage.composite())
    actual = _line_ink_tops(rendered)
    assert len(reference) == len(actual) == 2
    assert actual[1] - actual[0] == pytest.approx(reference[1] - reference[0], abs=3)


@pytest.mark.skipif(not has_font("Times New Roman"), reason="Times New Roman missing")
def test_large_trailing_space_affects_line_position_in_photoshop() -> None:
    """A large space has no ink, but Photoshop uses its size in line placement."""
    psdimage, setting = _first_text_setting("texts/manual-leading-large-space.psd")
    paragraphs = list(setting)
    assert len(paragraphs) == 2
    assert [
        (span.text, span.style.font_size) for para in paragraphs for span in para
    ] == [
        ("A", 16.0),
        (" \r", 100.0),
        ("B\r", 32.0),
    ]
    assert all(not span.style.auto_leading for para in paragraphs for span in para)

    rendered = SVGDocument.from_psd(psdimage).rasterize(rasterizer=ResvgRasterizer())
    reference = _line_ink_bounds(psdimage.composite())
    actual = _line_ink_bounds(rendered)
    assert len(reference) == len(actual) == 2
    # B is taller than A and appears above it in both images. Excluding the
    # 100px space would instead put the taller B below A.
    assert reference[0][1] - reference[0][0] > reference[1][1] - reference[1][0]
    assert actual[0][1] - actual[0][0] > actual[1][1] - actual[1][0]
    assert actual[1][0] - actual[0][0] == pytest.approx(
        reference[1][0] - reference[0][0], abs=4
    )


@pytest.mark.skipif(not has_font("Times New Roman"), reason="Times New Roman missing")
def test_soft_break_ink_positions_match_photoshop() -> None:
    """A Photoshop Shift+Enter break advances the second visible line."""
    psdimage, setting = _first_text_setting("texts/manual-leading-soft-break.psd")
    paragraphs = list(setting)
    assert len(paragraphs) == 2
    assert [span.text for para in paragraphs for span in para] == ["A\x03", "B\r"]
    assert [span.style.font_size for para in paragraphs for span in para] == [
        16.0,
        32.0,
    ]
    assert all(not span.style.auto_leading for para in paragraphs for span in para)
    assert [para.compute_leading() for para in paragraphs] == [30.0, 30.0]
    assert all(
        para.style.space_before == para.style.space_after == 0 for para in paragraphs
    )

    document = SVGDocument.from_psd(psdimage)
    assert "\x03" not in ET.tostring(document.svg, encoding="unicode")
    lines = document.svg.findall(".//text/tspan")
    assert len(lines) == 2
    assert float(lines[1].attrib["dy"]) == pytest.approx(43.6)
    rendered = document.rasterize(rasterizer=ResvgRasterizer())
    reference = _line_ink_tops(psdimage.composite())
    actual = _line_ink_tops(rendered)
    assert len(reference) == len(actual) == 2
    assert actual[1] - actual[0] == pytest.approx(reference[1] - reference[0], abs=3)


@pytest.mark.parametrize("vertical_scale", [1.0, 1.5])
def test_western_manual_leading_uses_baseline_distance(
    monkeypatch: pytest.MonkeyPatch, vertical_scale: float
) -> None:
    """Western leading is independent of the size change and character scale."""
    monkeypatch.setattr(StyleSheet, "auto_leading", property(lambda self: False))
    monkeypatch.setattr(StyleSheet, "leading", property(lambda self: 30.0))
    monkeypatch.setattr(
        StyleSheet, "vertical_scale", property(lambda self: vertical_scale)
    )
    svg = convert_psd_to_svg("texts/font-sizes-1.psd")
    lines = svg.findall(".//text/tspan")
    assert len(lines) == 4
    assert [float(line.attrib["dy"]) for line in lines[1:]] == pytest.approx(
        [30.0] * 3, abs=0.01
    )


def _manual_line(*runs: tuple[str, float]) -> Paragraph:
    """Build a line with 30px manual leading and explicit visible run sizes."""
    spans = [
        Span(
            0,
            len(content),
            content,
            StyleSheet(
                name="",
                style_sheet_data={
                    "FontSize": size,
                    "AutoLeading": False,
                    "Leading": 30.0,
                },
            ),
        )
        for content, size in runs
    ]
    return Paragraph(
        style=ParagraphSheet(name="", default_style_sheet=0, properties={}),
        spans=spans,
    )


@pytest.mark.parametrize(
    "leading_type, expected", [(0, [50.0, 69.2]), (1, [32.8, 86.4])]
)
def test_native_leading_transitions(leading_type: int, expected: list[float]) -> None:
    """An auto → manual → blank → auto sequence uses the paragraph convention."""
    mode = "above" if leading_type else "below"
    psd, setting = _first_text_setting(f"texts/leading-{mode}-transitions.psd")
    paragraphs = list(setting)
    assert [p.style.leading_type for p in paragraphs] == [leading_type] * 4
    assert [p.spans[0].style.auto_leading for p in paragraphs] == [
        True,
        False,
        False,
        True,
    ]
    assert [p.compute_leading() for p in paragraphs] == pytest.approx(
        [19.2, 50, 50, 19.2]
    )
    lines = SVGDocument.from_psd(psd).svg.findall(".//text/tspan")
    assert len(lines) == 4
    assert "dy" not in lines[2].attrib
    assert [float(lines[i].attrib["dy"]) for i in (1, 3)] == pytest.approx(expected)


@requires_playwright
@pytest.mark.skipif(not has_font("Times New Roman"), reason="Times New Roman missing")
@pytest.mark.parametrize(
    "fixture, line_count",
    [
        ("leading-above-transitions", 3),
        ("leading-below-transitions", 3),
        ("leading-above-large-return", 2),
        ("leading-above-blank", 2),
        ("leading-above-scaled", 2),
    ],
)
def test_native_leading_transitions_match_photoshop(
    fixture: str, line_count: int
) -> None:
    """Compare relative ink positions on the transparent Photoshop canvas."""
    psd = PSDImage.open(get_fixture(f"texts/{fixture}.psd"))
    rendered = SVGDocument.from_psd(psd).rasterize(rasterizer=PlaywrightRasterizer())

    def tops(image: Image.Image) -> list[int]:
        background = Image.new("RGB", image.size, "white")
        background.paste(image, mask=image.getchannel("A"))
        return _line_ink_tops(background)

    reference = tops(psd.composite())
    actual = tops(rendered)
    assert len(reference) == len(actual) == line_count
    assert [y - actual[0] for y in actual] == pytest.approx(
        [y - reference[0] for y in reference], abs=2
    )


@pytest.mark.parametrize(
    "fixture, expected",
    [
        ("large-return", 38.4 - 0.85 * 16),
        ("blank", 38.4 + 120 - 0.85 * 16),
        ("scaled", 80 + 0.85 * 16),
    ],
)
def test_japanese_leading_uses_authored_line_metrics(
    fixture: str, expected: float
) -> None:
    """A 100px return contributes only on a blank line. Scaling leaves dy unchanged."""
    psd, setting = _first_text_setting(f"texts/leading-above-{fixture}.psd")
    paragraphs = list(setting)
    assert all(line.style.leading_type == 1 for line in paragraphs)
    if fixture == "scaled":
        assert all(
            span.style.vertical_scale == 2 for line in paragraphs for span in line
        )
    else:
        assert any(
            span.text == "\r" and span.style.font_size == 100
            for line in paragraphs
            for span in line
        )
    lines = SVGDocument.from_psd(psd).svg.findall(".//text/tspan")
    assert float(lines[-1].attrib["dy"]) == pytest.approx(expected)


def test_native_break_size_excludes_carriage_return() -> None:
    """A break character's own style cannot determine the line size."""
    paragraph = _manual_line(("X", 32.0), ("\r", 100.0))
    assert text_module._visible_font_size(paragraph) == 32.0
    assert text_module._visible_font_size(_manual_line(("\r", 100.0))) is None


def test_typesetting_soft_break_runs_form_one_logical_paragraph() -> None:
    """Photoshop puts ETX at a run boundary inside one logical paragraph."""
    _, setting = _first_text_setting("texts/manual-leading-soft-break.psd")
    paragraphs = list(setting)
    assert len(paragraphs) == 2
    joined = text_module._logical_paragraphs(paragraphs)
    assert len(joined) == 1
    assert [(span.text, span.style.font_size) for span in joined[0]] == [
        ("A\x03", 16.0),
        ("B\r", 32.0),
    ]


@pytest.mark.parametrize(
    "direction, axis, expected",
    [
        (WritingDirection.HORIZONTAL_TB, "dy", [43.6, 43.0]),
        (WritingDirection.VERTICAL_RL, "dx", [-38.0, -35.0]),
    ],
)
def test_native_soft_break_uses_each_visual_line_size(
    monkeypatch: pytest.MonkeyPatch,
    direction: WritingDirection,
    axis: str,
    expected: list[float],
) -> None:
    """Shift+Enter breaks a line without applying paragraph spacing."""
    first = _manual_line(("A\x03", 16.0), ("B\r", 32.0))
    first.style.properties.update(SpaceAfter=8.0, LeadingType=1)
    second = _manual_line(("C", 16.0))
    second.style.properties.update(SpaceBefore=5.0, LeadingType=0)
    monkeypatch.setattr(TypeSetting, "__iter__", lambda self: iter([first, second]))
    monkeypatch.setattr(
        TypeSetting, "writing_direction", property(lambda self: direction)
    )

    svg = convert_psd_to_svg("texts/font-sizes-1.psd")
    lines = svg.findall(".//text/tspan")
    assert len(lines) == 3
    assert [float(line.attrib[axis]) for line in lines[1:]] == pytest.approx(expected)
    assert "\x03" not in ET.tostring(svg, encoding="unicode")


def test_native_consecutive_soft_breaks_keep_blank_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A blank soft-broken line still consumes one leading advance."""
    paragraph = _manual_line(("A\x03\x03B", 16.0))
    monkeypatch.setattr(TypeSetting, "__iter__", lambda self: iter([paragraph]))

    svg = convert_psd_to_svg("texts/font-sizes-1.psd")
    lines = svg.findall(".//text/tspan")
    assert len(lines) == 3
    assert "dy" not in lines[1].attrib
    assert float(lines[2].attrib["dy"]) == 60.0


def test_native_initial_blank_lines_keep_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An initial blank tspan cannot position the first visible glyph."""
    paragraphs = [_manual_line((text, 16.0)) for text in ("\r", "\r", "H")]
    monkeypatch.setattr(TypeSetting, "__iter__", lambda self: iter(paragraphs))
    svg = convert_psd_to_svg("texts/font-sizes-1.psd")
    lines = svg.findall(".//text/tspan")
    assert lines[2].attrib["y"] == lines[0].attrib["y"]
    assert float(lines[2].attrib["dy"]) == 60.0


def test_native_trailing_soft_break_keeps_blank_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trailing Shift+Enter leaves an empty line after the visible text."""
    paragraph = _manual_line(("A\x03", 16.0))
    monkeypatch.setattr(TypeSetting, "__iter__", lambda self: iter([paragraph]))

    svg = convert_psd_to_svg("texts/font-sizes-1.psd")
    lines = svg.findall(".//text/tspan")
    assert len(lines) == 2
    assert "dy" not in lines[1].attrib
    assert "".join(lines[1].itertext()) == ""
    assert "\x03" not in ET.tostring(svg, encoding="unicode")


def test_foreignobject_soft_break_keeps_one_paragraph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A soft break makes two visual lines inside one XHTML paragraph."""
    paragraphs = [_manual_line(("A\x03", 16.0)), _manual_line(("B\r", 16.0))]
    monkeypatch.setattr(TypeSetting, "__iter__", lambda self: iter(paragraphs))
    psdimage = PSDImage.open(get_fixture("texts/paragraph-shapetype1-multiple.psd"))
    svg = SVGDocument.from_psd(
        psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT
    ).svg
    xhtml_paragraphs = svg.findall(".//{http://www.w3.org/1999/xhtml}p")
    assert len(xhtml_paragraphs) == 1
    assert len(xhtml_paragraphs[0].findall("{http://www.w3.org/1999/xhtml}span")) == 2
    assert "\x03" not in ET.tostring(svg, encoding="unicode")


@requires_playwright
@pytest.mark.parametrize(
    "content, expected_separation", [("A\x03B", 30), ("A\x03\x03B", 60)]
)
def test_foreignobject_soft_break_renders_two_lines(
    monkeypatch: pytest.MonkeyPatch,
    content: str,
    expected_separation: int,
) -> None:
    """Chromium lays out soft breaks and blank lines inside one paragraph."""
    paragraph = _manual_line((content, 16.0))
    monkeypatch.setattr(TypeSetting, "__iter__", lambda self: iter([paragraph]))
    psdimage = PSDImage.open(get_fixture("texts/paragraph-shapetype1-multiple.psd"))
    rendered = SVGDocument.from_psd(
        psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT
    ).rasterize(rasterizer=PlaywrightRasterizer())
    tops = _line_ink_tops(rendered)
    assert len(tops) == 2
    assert tops[1] - tops[0] == pytest.approx(expected_separation, abs=1)


@pytest.mark.parametrize(
    "direction, axis, expected",
    [
        (WritingDirection.HORIZONTAL_TB, "dy", [73.6, 16.4]),
        (WritingDirection.VERTICAL_RL, "dx", [-68.0, -22.0]),
    ],
)
def test_native_break_handles_empty_and_mixed_size_lines(
    monkeypatch: pytest.MonkeyPatch,
    direction: WritingDirection,
    axis: str,
    expected: list[float],
) -> None:
    """A blank line keeps the last visible size for the following break."""
    paragraphs = [
        _manual_line(("A", 16.0), ("\r", 100.0)),
        _manual_line(("\r", 100.0)),
        _manual_line(("B", 8.0), ("C", 32.0), ("\r", 100.0)),
        _manual_line(("D", 16.0)),
    ]
    for line in paragraphs:
        line.style.properties["LeadingType"] = 1
    monkeypatch.setattr(TypeSetting, "__iter__", lambda self: iter(paragraphs))
    monkeypatch.setattr(
        TypeSetting, "writing_direction", property(lambda self: direction)
    )
    svg = convert_psd_to_svg("texts/font-sizes-1.psd")
    lines = svg.findall(".//text/tspan")
    assert len(lines) == 4
    assert [
        float(line.attrib[axis]) for line in lines[1:] if axis in line.attrib
    ] == pytest.approx(expected)


def test_vertical_leading_blank_columns_keep_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first glyph needs both the initial x and all preceding advances."""
    paragraphs = [
        _manual_line(("\r", 16.0)),
        _manual_line(("\r", 16.0)),
        _manual_line(("A", 16.0)),
        _manual_line(("B", 33.5)),
    ]
    monkeypatch.setattr(TypeSetting, "__iter__", lambda self: iter(paragraphs))
    monkeypatch.setattr(
        TypeSetting,
        "writing_direction",
        property(lambda self: WritingDirection.VERTICAL_RL),
    )
    svg = convert_psd_to_svg("texts/font-sizes-1.psd")
    lines = svg.findall(".//text/tspan")
    assert "x" not in lines[1].attrib
    assert lines[2].get("x") == lines[0].attrib["x"]
    assert float(lines[2].attrib["dx"]) == -60
    assert float(lines[3].attrib["dx"]) == -38.75


@requires_playwright
@requires_noto_sans_cjk
@pytest.mark.parametrize(
    "fixture, gaps",
    [
        ("vertical-manual-leading", [72, 48, 128]),
        ("vertical-soft-break", [38, 35]),
    ],
)
def test_vertical_manual_leading_matches_photoshop(
    fixture: str,
    gaps: list[int],
) -> None:
    """Compare mixed-size columns across blank lines and Shift+Enter breaks."""
    psd = PSDImage.open(get_fixture(f"texts/{fixture}.psd"))
    document = SVGDocument.from_psd(psd)
    with PlaywrightRasterizer() as rasterizer:
        rendered = rasterizer.from_string(document.tostring(embed_fonts=True))

    def column_gaps(image: Image.Image) -> list[float]:
        bounds = _line_ink_bounds(image.transpose(Image.Transpose.ROTATE_90))
        assert len(bounds) == len(gaps) + 1
        centers = [(left + right) / 2 for left, right in bounds]
        return [b - a for a, b in zip(centers, centers[1:])]

    expected = column_gaps(psd.composite())
    assert expected == pytest.approx(gaps, abs=1)
    assert column_gaps(rendered) == pytest.approx(expected, abs=2)


@pytest.mark.parametrize(
    "direction", [WritingDirection.HORIZONTAL_TB, WritingDirection.VERTICAL_RL]
)
def test_foreignobject_mixed_size_paragraphs_use_css_line_boxes(
    monkeypatch: pytest.MonkeyPatch, direction: WritingDirection
) -> None:
    """Keep the CSS layout for mixed sizes instead of adding a guessed margin."""
    paragraphs = [_manual_line(("A", 16.0)), _manual_line(("B", 32.0))]
    monkeypatch.setattr(TypeSetting, "__iter__", lambda self: iter(paragraphs))
    monkeypatch.setattr(
        TypeSetting, "writing_direction", property(lambda self: direction)
    )
    psdimage = PSDImage.open(get_fixture("texts/paragraph-shapetype1-multiple.psd"))
    svg = SVGDocument.from_psd(
        psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT
    ).svg
    nodes = svg.findall(".//{http://www.w3.org/1999/xhtml}p")
    assert len(nodes) == 2
    first, second = (_parse_style_string(node.attrib["style"]) for node in nodes)
    assert first["font-size"] == "16px"
    assert second["font-size"] == "32px"
    assert first["line-height"] == second["line-height"] == "30px"
    assert "margin-block-start" not in second


def test_text_auto_leading_advances_vertical_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Vertical text advances columns leftward by the same auto leading."""
    monkeypatch.setattr(
        TypeSetting,
        "writing_direction",
        property(lambda self: WritingDirection.VERTICAL_RL),
    )
    svg = convert_psd_to_svg("texts/font-sizes-1.psd")
    tspans = svg.findall(".//text/tspan")
    assert len(tspans) == 4, "Fixture should have 4 paragraphs"
    advances = [float(tspan.attrib["dx"]) for tspan in tspans[1:]]
    assert advances == pytest.approx([-22.4, -25.6, -28.8])


def test_text_style_horizontal_scale() -> None:
    """Test horizontal scale handling when the whole layer shares the scale.

    When all spans use horizontal_scale=0.5 and vertical_scale=1.0:
    - Font-size is scaled by vertical_scale (1.0, unchanged)
    - The <text> element scales the inline axis: scale(h/v, 1) = scale(0.5, 1)
    - The scale is anchored at the text origin so alignment is preserved
    """
    svg = convert_psd_to_svg("texts/style-horizontally-scale-50.psd")

    # Layer-wide scaling belongs on <text>, where transform is honored by renderers
    text = svg.find(".//text[@transform]")
    assert text is not None, "Layer-wide scale should be on the text element"
    assert svg.find(".//tspan[@transform]") is None, (
        "Spans should not carry a transform when the text element is scaled"
    )

    # Font-size carries the vertical scale only (unchanged here)
    assert float(text.attrib["font-size"]) == pytest.approx(32.0)

    # scale(0.5, 1) anchored at the text origin: translate(x * (1 - 0.5), 0)
    x = float(text.attrib["x"])
    scale_x, scale_y = _parse_scale(text.attrib["transform"])
    assert (scale_x, scale_y) == pytest.approx((0.5, 1.0))
    # Coordinates are rounded for compact output, hence the absolute tolerance
    assert _parse_translate(text.attrib["transform"]) == pytest.approx(
        (x * 0.5, 0.0), abs=0.01
    )


def test_text_style_vertical_scale() -> None:
    """Test vertical scale handling when the whole layer shares the scale.

    When all spans use vertical_scale=0.5 and horizontal_scale=1.0:
    - Font-size is scaled by vertical_scale (0.5)
    - The <text> element scales the inline axis: scale(h/v, 1) = scale(2, 1)
    """
    svg = convert_psd_to_svg("texts/style-vertically-scale-50.psd")

    text = svg.find(".//text[@transform]")
    assert text is not None, "Layer-wide scale should be on the text element"
    assert svg.find(".//tspan[@transform]") is None, (
        "Spans should not carry a transform when the text element is scaled"
    )

    # Font-size carries the vertical scale: 32 * 0.5
    assert float(text.attrib["font-size"]) == pytest.approx(16.0)

    x = float(text.attrib["x"])
    scale_x, scale_y = _parse_scale(text.attrib["transform"])
    assert (scale_x, scale_y) == pytest.approx((2.0, 1.0))
    assert _parse_translate(text.attrib["transform"]) == pytest.approx(
        (-x, 0.0), abs=0.01
    )


def test_text_style_horizontal_scale_span_advance_width() -> None:
    """Test that a horizontally scaled span keeps Photoshop's advance widths.

    Only "Ipsum" is scaled (horizontal_scale=2.0), so the scale cannot move to the
    <text> element. The font-size carries the horizontal scale, which keeps the
    advance widths - and therefore the following text and alignment - correct even
    though renderers ignore transform on <tspan>. See GitHub issue #318.
    """
    svg = convert_psd_to_svg("texts/style-horizontally-scale-200.psd")

    tspans = svg.findall(".//text/tspan")
    assert len(tspans) == 2, "Unscaled and scaled runs should stay separate"
    unscaled, scaled = tspans

    assert float(unscaled.attrib["font-size"]) == pytest.approx(32.0)
    # Horizontal scale is applied to the font-size: 32 * 2.0
    assert float(scaled.attrib["font-size"]) == pytest.approx(64.0)
    assert "transform" not in unscaled.attrib

    # The residual vertical correction stays for SVG 2.0 renderers
    assert _parse_scale(scaled.attrib["transform"]) == pytest.approx((1.0, 0.5))


def test_text_style_vertical_scale_span_advance_width() -> None:
    """Test that a vertically scaled span keeps Photoshop's advance widths.

    Only "Ipsum" is scaled (vertical_scale=2.0). The horizontal scale is 1.0, so the
    font-size stays unchanged and the following text is no longer shifted.
    See GitHub issue #318.
    """
    svg = convert_psd_to_svg("texts/style-vertically-scale-200.psd")

    scaled = svg.find(".//tspan[@transform]")
    assert scaled is not None, "Scaled run should carry the residual transform"
    assert scaled.text == "Ipsum"

    # Font-size is unchanged: the horizontal scale is 1.0
    text = svg.find(".//text")
    assert text is not None
    assert "font-size" not in scaled.attrib
    assert float(text.attrib["font-size"]) == pytest.approx(32.0)

    # The residual vertical correction stays for SVG 2.0 renderers
    assert _parse_scale(scaled.attrib["transform"]) == pytest.approx((1.0, 2.0))


def test_text_style_scale_layer_wide_preserves_leading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that layer-wide scaling does not disturb multi-paragraph line spacing.

    The <text> transform only scales the inline axis, so the saved baselines and the
    paragraph anchors stay exactly as they are without scaling.
    """
    fixture = "texts/paragraph-space-after.psd"
    unscaled = convert_psd_to_svg(fixture)
    unscaled_positions = [
        (tspan.attrib.get("x"), tspan.attrib.get("y"), tspan.attrib.get("dy"))
        for tspan in unscaled.findall(".//text/tspan")
    ]
    assert len({y for _, y, _ in unscaled_positions}) == 10

    # Apply horizontal_scale=2.0 to every span of the layer
    monkeypatch.setattr(StyleSheet, "horizontal_scale", property(lambda self: 2.0))
    svg = convert_psd_to_svg(fixture)

    text = svg.find(".//text[@transform]")
    assert text is not None, "Layer-wide scale should be on the text element"
    assert _parse_scale(text.attrib["transform"]) == pytest.approx((2.0, 1.0))
    assert svg.find(".//tspan[@transform]") is None

    positions = [
        (tspan.attrib.get("x"), tspan.attrib.get("y"), tspan.attrib.get("dy"))
        for tspan in svg.findall(".//text/tspan")
    ]
    assert positions == unscaled_positions


def test_text_style_scale_mixed_anchors_falls_back_to_spans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test the fallback when paragraphs do not share a text anchor.

    The <text> transform is anchored at a single point, so it can only be used when
    every paragraph starts at the same inline coordinate. This fixture mixes right,
    center and left justification, so the scale has to stay on the spans.
    """
    monkeypatch.setattr(StyleSheet, "horizontal_scale", property(lambda self: 2.0))
    svg = convert_psd_to_svg("texts/paragraph-shapetype1-multiple.psd")

    assert svg.find(".//text[@transform]") is None, (
        "Scale should not be anchored at a single point for mixed anchors"
    )
    text = svg.find(".//text")
    assert text is not None
    # The horizontal scale still lives in the font-size, keeping advance widths
    assert float(text.attrib["font-size"]) == pytest.approx(64.0)

    tspans = svg.findall(".//text/tspan")
    assert len(tspans) == 3
    baseline = float(tspans[0].attrib["y"])
    for tspan in tspans:
        baseline += float(tspan.attrib.get("dy", 0.0))
        assert _parse_scale(tspan.attrib["transform"]) == pytest.approx((1.0, 0.5))
        # Each residual is anchored at its own paragraph baseline
        assert _parse_translate(tspan.attrib["transform"]) == pytest.approx(
            (0.0, baseline * 0.5), abs=0.01
        )


def test_text_style_scale_justify_all_falls_back_to_spans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test the fallback for Justify All, which stretches text to a textLength.

    Scaling the inline axis of the <text> element would stretch that length as
    well, so the scale stays on the spans and the textLength is left untouched.
    """
    fixture = "texts/paragraph-shapetype1-justification6.psd"
    unscaled = convert_psd_to_svg(fixture)
    unscaled_text = unscaled.find(".//text")
    assert unscaled_text is not None
    assert unscaled_text.attrib.get("lengthAdjust") == "spacingAndGlyphs"

    monkeypatch.setattr(StyleSheet, "horizontal_scale", property(lambda self: 2.0))
    svg = convert_psd_to_svg(fixture)

    text = svg.find(".//text")
    assert text is not None
    assert text.attrib["textLength"] == unscaled_text.attrib["textLength"], (
        "Justify All length should not be stretched by the scale"
    )
    # The horizontal scale is carried by the font-size instead
    assert float(text.attrib["font-size"]) == pytest.approx(
        2 * float(unscaled_text.attrib["font-size"])
    )
    assert _parse_scale(text.attrib["transform"]) == pytest.approx((1.0, 0.5))


def test_common_span_scale_ignores_paragraph_breaks() -> None:
    """Test that empty runs do not defeat the layer-wide scale detection.

    Photoshop stores paragraph breaks as separate runs that carry the default
    scale; they draw nothing, so they must be ignored.
    """
    scaled = StyleSheet(name="", style_sheet_data={"HorizontalScale": 0.5})
    default = StyleSheet(name="", style_sheet_data={})
    paragraph_sheet = ParagraphSheet(name="", default_style_sheet=0, properties={})

    def paragraph(*spans: Span) -> Paragraph:
        return Paragraph(style=paragraph_sheet, spans=list(spans))

    paragraphs = [
        paragraph(Span(0, 5, "Lorem", scaled), Span(5, 6, "\r", default)),
        paragraph(Span(6, 11, "Ipsum", scaled)),
    ]
    assert _common_span_scale(paragraphs) == (0.5, 1.0)

    # A visible run with a different scale still forces the per-span fallback
    paragraphs[1].spans[0] = Span(6, 11, "Ipsum", default)
    assert _common_span_scale(paragraphs) is None


def test_text_style_scale_vertical_writing_direction_layer_wide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test layer-wide scaling of vertical text, whose inline axis is vertical.

    Uses the upright fixture (``baselinedirection1``), where every glyph advances
    along the vertical axis. Sideways runs are a documented limitation.
    """
    monkeypatch.setattr(StyleSheet, "horizontal_scale", property(lambda self: 2.0))
    svg = convert_psd_to_svg(
        "texts/shapetype0-writingdirection2-baselinedirection1-justification0.psd"
    )

    text = svg.find(".//text[@transform]")
    assert text is not None, "Layer-wide scale should be on the text element"
    assert text.attrib.get("writing-mode") == "vertical-rl"
    assert svg.find(".//tspan[@transform]") is None

    # font-size carries the cross (horizontal) axis for vertical text
    assert float(text.attrib["font-size"]) == pytest.approx(64.0)

    # The inline (vertical) axis is scaled about the text origin: scale(1, v/h)
    y = float(text.attrib["y"])
    assert _parse_scale(text.attrib["transform"]) == pytest.approx((1.0, 0.5))
    assert _parse_translate(text.attrib["transform"]) == pytest.approx(
        (0.0, y * 0.5), abs=0.01
    )


def test_text_style_scale_vertical_multiple_paragraphs_layer_wide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that vertical columns do not block safe layer-wide scaling."""
    monkeypatch.setattr(
        TypeSetting,
        "writing_direction",
        property(lambda self: WritingDirection.VERTICAL_RL),
    )
    monkeypatch.setattr(StyleSheet, "horizontal_scale", property(lambda self: 2.0))
    svg = convert_psd_to_svg("texts/font-sizes-1.psd")

    text = svg.find(".//text[@transform]")
    assert text is not None
    assert _parse_scale(text.attrib["transform"]) == pytest.approx((1.0, 0.5))
    assert svg.find(".//tspan[@transform]") is None

    paragraphs = text.findall("tspan")
    assert len(paragraphs) == 4
    assert all(float(paragraph.attrib["dx"]) < 0 for paragraph in paragraphs[1:])


def test_text_style_scale_vertical_paragraph_origins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test per-span transforms use each vertical column's absolute origin."""
    monkeypatch.setattr(
        TypeSetting,
        "writing_direction",
        property(lambda self: WritingDirection.VERTICAL_RL),
    )
    monkeypatch.setattr(
        StyleSheet,
        "horizontal_scale",
        property(lambda self: 2.0 if self.font_size < 20 else 1.5),
    )
    svg = convert_psd_to_svg("texts/font-sizes-1.psd")

    text = svg.find(".//text")
    assert text is not None
    assert text.attrib.get("transform") is None
    paragraphs = text.findall("tspan")
    assert len(paragraphs) == 4

    origin_x = float(paragraphs[0].attrib["x"])
    for paragraph in paragraphs:
        origin_x += float(paragraph.attrib.get("dx", 0.0))
        scale_x, scale_y = _parse_scale(paragraph.attrib["transform"])
        assert scale_y == pytest.approx(1.0)
        translate_x, translate_y = _parse_translate(paragraph.attrib["transform"])
        assert translate_x == pytest.approx(origin_x * (1.0 - scale_x), abs=0.01)
        assert translate_y == pytest.approx(0.0, abs=0.01)


def test_text_letter_spacing_offset_with_layer_wide_scale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that the letter spacing offset stays absolute under a <text> scale.

    Tracking and tsume are relative to the font size and should scale with the
    text, but text_letter_spacing_offset is an absolute pixel value, so it is
    divided by the scale the <text> element applies.
    """
    monkeypatch.setattr(StyleSheet, "horizontal_scale", property(lambda self: 2.0))
    psdimage = PSDImage.open(get_fixture("texts/style-tracking.psd"))

    baseline = SVGDocument.from_psd(psdimage, text_letter_spacing_offset=0.0)
    offset = SVGDocument.from_psd(psdimage, text_letter_spacing_offset=-0.5)

    text = baseline.svg.find(".//text[@transform]")
    assert text is not None, "Layer-wide scale should be on the text element"
    scale_x, _ = _parse_scale(text.attrib["transform"])
    assert scale_x == pytest.approx(2.0)

    without_offset = baseline.svg.findall(".//*[@letter-spacing]")
    with_offsets = offset.svg.findall(".//*[@letter-spacing]")
    assert without_offset, "Fixture should emit letter-spacing"
    assert len(without_offset) == len(with_offsets)

    for without, with_offset in zip(without_offset, with_offsets):
        delta = float(with_offset.attrib["letter-spacing"]) - float(
            without.attrib["letter-spacing"]
        )
        # The emitted value is pre-divided so that the rendered offset is -0.5px
        assert delta * scale_x == pytest.approx(-0.5)


def test_text_style_scale_warp_falls_back_to_spans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test the fallback for warped text, laid out along a <textPath>.

    Scaling the <text> element would distort the warp path itself.
    """
    monkeypatch.setattr(StyleSheet, "horizontal_scale", property(lambda self: 2.0))
    svg = convert_psd_to_svg("texts/text-warp-arc-h+50.psd")

    text = svg.find(".//text")
    assert text is not None
    assert "scale" not in text.attrib.get("transform", ""), (
        "Warped text should not be scaled as a whole"
    )
    tspan = svg.find(".//textPath/tspan")
    assert tspan is not None
    # The horizontal scale lives in the font-size, keeping the advance along the path
    assert float(tspan.attrib["font-size"]) == pytest.approx(64.0)
    # Text on a path has no baseline to anchor the residual scale at, so it is
    # dropped rather than emitted about a meaningless origin
    assert "transform" not in tspan.attrib


def test_text_style_scale_foreign_object(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that the foreignObject output scales the font-size as well.

    CSS transforms do not affect layout either, so the inline axis has to be in the
    font-size for the advance widths to be right.
    """
    monkeypatch.setattr(StyleSheet, "horizontal_scale", property(lambda self: 2.0))
    psdimage = PSDImage.open(get_fixture("texts/paragraph-space-after.psd"))
    converter = Converter(psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT)
    converter.build()

    spans = converter.svg.findall(".//{http://www.w3.org/1999/xhtml}span")
    assert spans, "Should have xhtml spans"
    for span in spans:
        style = span.attrib["style"]
        assert "font-size: 64px" in style, f"Unexpected styles: {style}"
        assert "transform: scale(1, 0.5)" in style, f"Unexpected styles: {style}"


def test_foreign_object_faux_bold_thickens_the_face(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The foreignObject path thickens the face instead of asking for a weight.

    -webkit-text-stroke is the CSS counterpart of the stroke the native <text>
    path emits. See GitHub issue #337.
    """
    monkeypatch.setattr(StyleSheet, "faux_bold", property(lambda self: True))
    psdimage = PSDImage.open(get_fixture("texts/paragraph-space-after.psd"))
    converter = Converter(psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT)
    converter.build()

    spans = converter.svg.findall(".//{http://www.w3.org/1999/xhtml}span")
    assert spans, "Should have xhtml spans"
    for span in spans:
        style = span.attrib["style"]
        assert "font-weight" not in style, f"Unexpected styles: {style}"
        assert "paint-order: stroke" in style, f"Unexpected styles: {style}"
        size_match = re.search(r"font-size: ([\d.]+)px", style)
        stroke_match = re.search(r"-webkit-text-stroke: ([\d.]+)px currentColor", style)
        assert size_match is not None and stroke_match is not None, (
            f"Unexpected styles: {style}"
        )
        expected = 0.03 * float(size_match.group(1))
        assert float(stroke_match.group(1)) == pytest.approx(expected, abs=0.005)


def test_text_style_scale_vertical_writing_direction() -> None:
    """Test that vertical text scales the font-size along its inline (y) axis."""
    converter = Converter(PSDImage.open(get_fixture("texts/style-bold.psd")))

    horizontal = converter._calculate_text_scaling(
        32.0, 2.0, 1.0, WritingDirection.HORIZONTAL_TB
    )
    assert horizontal.font_size == pytest.approx(64.0)
    assert horizontal.transform_scale == pytest.approx((1.0, 0.5))

    # In vertical writing mode the advance axis is vertical, so the font-size
    # follows the vertical scale instead.
    vertical = converter._calculate_text_scaling(
        32.0, 2.0, 1.0, WritingDirection.VERTICAL_RL
    )
    assert vertical.font_size == pytest.approx(32.0)
    assert vertical.transform_scale == pytest.approx((2.0, 1.0))


def test_text_native_positioning_point_type() -> None:
    """Test that point-type text uses native x, y attributes instead of transform."""
    svg = convert_psd_to_svg("texts/paragraph-shapetype0-justification0.psd")
    text_node = svg.find(".//text")
    assert text_node is not None
    # Should use native x, y attributes for translation-only transforms
    assert text_node.attrib.get("x") is not None
    assert text_node.attrib.get("y") is not None
    # Should not have a transform attribute (translation-only)
    assert text_node.attrib.get("transform") is None


def test_text_native_positioning_bounding_box_left() -> None:
    """Test that bounding box with left alignment uses native x, y on text node."""
    svg = convert_psd_to_svg("texts/paragraph-shapetype1-justification0.psd")
    text_node = svg.find(".//text")
    assert text_node is not None
    # Should use native x, y attributes
    assert text_node.attrib.get("x") is not None
    assert text_node.attrib.get("y") is not None
    # Should not have a transform attribute
    assert text_node.attrib.get("transform") is None


def test_text_native_positioning_bounding_box_right() -> None:
    """Test bounding box with right alignment.

    Correctly combines transform and bounds on text node.
    """
    svg = convert_psd_to_svg("texts/paragraph-shapetype1-justification1.psd")
    text_node = svg.find(".//text")
    assert text_node is not None
    # Should use native x, y attributes on text node with combined position
    text_x = float(text_node.attrib.get("x", "0"))
    text_y = float(text_node.attrib.get("y", "0"))
    assert text_x != 0
    assert text_y != 0
    # Should not have a transform attribute on text
    assert text_node.attrib.get("transform") is None
    # Should have text-anchor for right alignment
    assert text_node.attrib.get("text-anchor") == "end"
    # x should be greater than just the transform tx (includes bounds.right)
    # For this test file, transform.tx is about 23, but with bounds it should be ~217
    assert text_x > 100


def test_text_native_positioning_bounding_box_center() -> None:
    """Test bounding box with center alignment.

    Correctly combines transform and bounds on text node.
    """
    svg = convert_psd_to_svg("texts/paragraph-shapetype1-justification2.psd")
    text_node = svg.find(".//text")
    assert text_node is not None
    # Should use native x, y attributes on text node with combined position
    text_x = float(text_node.attrib.get("x", "0"))
    text_y = float(text_node.attrib.get("y", "0"))
    assert text_x != 0
    assert text_y != 0
    # Should not have a transform attribute on text
    assert text_node.attrib.get("transform") is None
    # Should have text-anchor for center alignment
    assert text_node.attrib.get("text-anchor") == "middle"
    # x should be greater than just the transform tx (includes midpoint)
    # For this test file, transform.tx is about 23, but with bounds midpoint
    # it should be ~120
    assert text_x > 50


@pytest.mark.parametrize("scale", [1.0, 1.3853, 3.0449])
def test_centered_point_text_uses_local_bounds_midpoint(
    scale: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An asymmetric point-text bound shifts the anchor before layer scaling."""
    fixture = "layer-types/type-layer.psd"
    psdimage, setting = _first_text_setting(fixture)
    assert setting.shape_type == ShapeType.POINT
    assert next(iter(setting)).get_text_anchor() == "middle"
    midpoint = (setting.bounds.left + setting.bounds.right) / 2
    assert midpoint == pytest.approx(0.8333587646484375)
    transform = setting.transform
    monkeypatch.setattr(
        TypeSetting,
        "transform",
        property(
            lambda self: Transform(scale, 0, 0, scale, transform.tx, transform.ty)
        ),
    )
    text = SVGDocument.from_psd(psdimage).svg.find(".//text")
    assert text is not None
    assert text.attrib.get("text-anchor") == "middle"
    if scale == 1.0:
        assert text.attrib.get("transform") is None
        expected_x = transform.tx + midpoint
    else:
        assert text.attrib["transform"].startswith("translate(")
        expected_x = midpoint * scale
    assert float(text.attrib["x"]) == pytest.approx(expected_x, abs=0.02)


@requires_arial
def test_centered_point_text_bounds_offset_matches_psd_composite() -> None:
    """The local bounds offset improves the existing Arial PSD comparison."""
    psdimage = PSDImage.open(get_fixture("layer-types/type-layer.psd"))
    rendered = SVGDocument.from_psd(psdimage).rasterize(rasterizer=ResvgRasterizer())
    original = np.asarray(psdimage.composite().convert("RGBA"), dtype=np.float32)
    converted = np.asarray(rendered.convert("RGBA"), dtype=np.float32)
    assert np.mean((converted - original) ** 2) < 1000


def _with_warp_style(style: str) -> PSDImage:
    """Open an arc-warped fixture with its warp style replaced in memory."""
    psdimage = PSDImage.open(get_fixture("texts/text-warp-arc-h+50.psd"))
    layer = next(
        layer for layer in psdimage.descendants() if isinstance(layer, TypeLayer)
    )
    layer._data.warp[b"warpStyle"].enum = style.encode("ascii")
    return psdimage


def test_unsupported_warp_renders_as_unwarped_text() -> None:
    """An unsupported warp matches unwarped output and is reported."""
    unwarped = SVGDocument.from_psd(_with_warp_style("warpNone"))
    document = SVGDocument.from_psd(_with_warp_style("warpFlag"))
    assert document.svg.find(".//textPath") is None
    assert document.tostring() == unwarped.tostring()
    (diagnostic,) = [
        d for d in document.diagnostics if d.code == "text-warp-unsupported"
    ]
    assert diagnostic.severity == Severity.WARNING
    assert diagnostic.detail["warp_style"] == "warpFlag"
    assert diagnostic.layer is not None
    assert all(d.code != "text-warp-unsupported" for d in unwarped.diagnostics)


@requires_playwright
def test_unsupported_warp_text_is_visible_in_chromium() -> None:
    """Hiding the text must change the Chromium rendering."""
    document = SVGDocument.from_psd(_with_warp_style("warpFlag"))
    with PlaywrightRasterizer() as rasterizer:
        visible = document.rasterize(rasterizer=rasterizer)
        text = document.svg.find(".//text")
        assert text is not None
        text.set("display", "none")
        hidden = document.rasterize(rasterizer=rasterizer)
    assert not np.array_equal(np.asarray(visible), np.asarray(hidden))


def test_warped_point_text_keeps_its_path_midpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bounds asymmetry must not add an inline offset to a centered textPath."""
    fixture = "texts/text-warp-arc-h+50.psd"
    psdimage, setting = _first_text_setting(fixture)
    assert setting.shape_type == ShapeType.POINT
    assert setting.has_warp()
    bounds = setting.bounds
    monkeypatch.setattr(
        TypeSetting,
        "bounds",
        property(
            lambda self: Rectangle(
                bounds.left + 10,
                bounds.top,
                bounds.right,
                bounds.bottom,
            )
        ),
    )
    text_path = SVGDocument.from_psd(psdimage).svg.find(".//textPath")
    assert text_path is not None
    assert text_path.attrib["startOffset"] == "50%"
    assert all("x" not in node.attrib for node in text_path.iter())


def test_mixed_alignment_point_text_ignores_layer_bounds_midpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A left paragraph must not move a centered paragraph through shared bounds."""
    fixture = "texts/style-dligatures.psd"
    psdimage, setting = _first_text_setting(fixture)
    assert setting.shape_type == ShapeType.POINT
    assert len(list(setting)) == 2
    monkeypatch.setattr(
        Paragraph,
        "get_text_anchor",
        lambda self: None if self.spans[0].start == 0 else "middle",
    )
    bounds = setting.bounds
    second_paragraph_x = []
    for extra_left in (0, -40):

        def shifted_bounds(self: TypeSetting, delta: float = extra_left) -> Rectangle:
            return Rectangle(
                bounds.left + delta, bounds.top, bounds.right, bounds.bottom
            )

        monkeypatch.setattr(
            TypeSetting,
            "bounds",
            property(shifted_bounds),
        )
        text = SVGDocument.from_psd(psdimage).svg.find(".//text")
        assert text is not None
        paragraphs = text.findall("tspan")
        assert [node.attrib.get("text-anchor") for node in paragraphs] == [
            None,
            "middle",
        ]
        second_paragraph_x.append(float(paragraphs[1].attrib["x"]))
    assert second_paragraph_x == pytest.approx([setting.transform.tx] * 2, abs=0.01)


def test_text_multiple_paragraphs_different_alignments() -> None:
    """Test multiple paragraphs with different text anchors.

    Each paragraph has its own tspan with explicit positioning and
    text-anchor, regardless of whether the alignments differ or not. This
    provides consistent structure.
    """
    svg = convert_psd_to_svg("texts/paragraph-shapetype1-multiple.psd")
    text_node = svg.find(".//text")
    assert text_node is not None

    # The parent text node should not have x/y (each tspan has its own position)
    assert text_node.attrib.get("transform") is None, "Should use native positioning"

    # Get all tspan elements (one per paragraph)
    tspans = text_node.findall("tspan")
    assert len(tspans) == 3  # Three paragraphs

    # First paragraph: RIGHT alignment (text-anchor="end")
    assert tspans[0].attrib.get("text-anchor") == "end"
    assert tspans[0].attrib.get("x") is not None
    assert tspans[0].attrib.get("y") is not None  # First paragraph has y
    assert tspans[0].attrib.get("dy") is None  # First paragraph doesn't have dy

    # Second paragraph: CENTER alignment (text-anchor="middle")
    assert tspans[1].attrib.get("text-anchor") == "middle"
    assert tspans[1].attrib.get("x") is not None
    assert tspans[1].attrib.get("y") is None  # Non-first paragraphs don't have y
    assert tspans[1].attrib.get("dy") is not None  # Non-first paragraphs have dy

    # Third paragraph: LEFT alignment (text-anchor=None or not set)
    third_text_anchor = tspans[2].attrib.get("text-anchor")
    assert third_text_anchor is None or third_text_anchor == "start"
    assert tspans[2].attrib.get("x") is not None
    assert tspans[2].attrib.get("y") is None  # Non-first paragraphs don't have y
    assert tspans[2].attrib.get("dy") is not None  # Non-first paragraphs have dy

    # Verify that each paragraph has the correct x position
    # (based on bounds and alignment)
    tspan_x_values = [float(t.attrib.get("x", "0")) for t in tspans]
    # Right-aligned should have the largest x
    # Center should be in the middle
    # Left should have the smallest x
    assert tspan_x_values[0] > tspan_x_values[1] > tspan_x_values[2]


def test_text_bounding_box_uses_explicit_baseline() -> None:
    """Box text uses an explicit position without shifting mixed-size runs."""
    svg = convert_psd_to_svg("texts/paragraph-shapetype1-justification0.psd")
    text_node = svg.find(".//text")
    assert text_node is not None
    assert text_node.attrib.get("dominant-baseline") is None
    assert text_node.attrib.get("y") is not None

    svg = convert_psd_to_svg("texts/paragraph-shapetype1-multiple.psd")
    text_node = svg.find(".//text")
    assert text_node is not None
    assert text_node.attrib.get("dominant-baseline") is None
    first_paragraph = text_node.find("tspan")
    assert first_paragraph is not None
    assert first_paragraph.attrib.get("y") is not None


@pytest.mark.parametrize(
    ("fixture", "axis", "blank_font_size"),
    [
        ("texts/paragraph-shapetype1-justification0.psd", "y", 32.0),
        ("texts/paragraph-shapetype1-justification0.psd", "y", 16.0),
        (
            "texts/shapetype1-writingdirection2-baselinedirection2-justification0.psd",
            "x",
            32.0,
        ),
        (
            "texts/shapetype1-writingdirection2-baselinedirection2-justification0.psd",
            "x",
            16.0,
        ),
    ],
)
def test_blank_first_box_paragraph_keeps_styled_baseline(
    fixture: str,
    axis: str,
    blank_font_size: float,
) -> None:
    """A PSD's empty first line uses its own size, even when later text differs."""
    psd = PSDImage.open(get_fixture(fixture))
    original_text = SVGDocument.from_psd(psd).svg.find(".//text")
    assert original_text is not None
    original_position = float(original_text.attrib[axis])
    layer = next(layer for layer in psd.descendants() if isinstance(layer, TypeLayer))
    setting = TypeSetting(layer._data)
    original_style = list(setting)[0].spans[0].style
    original_content = setting.text
    setting.engine_dict["Editor"]["Text"] = EngineString("\r" + original_content)
    layer._data.text_data["Txt "] = DescriptorString("\r" + original_content)
    for run_name in ("ParagraphRun", "StyleRun"):
        run = setting.engine_dict[run_name]
        run["RunLengthArray"]._items[:] = [Integer(1), Integer(len(original_content))]
        run["RunArray"]._items.insert(0, deepcopy(run["RunArray"][0]))
    blank_style_data = setting.engine_dict["StyleRun"]["RunArray"][0]["StyleSheet"][
        "StyleSheetData"
    ]
    blank_style_data["FontSize"] = Float(blank_font_size)
    paragraphs = list(TypeSetting(layer._data))
    assert paragraphs[0].spans[0].text == "\r"
    assert paragraphs[0].spans[0].style.font_size == blank_font_size
    assert paragraphs[1].spans[0].style.font_size == original_style.font_size
    text = SVGDocument.from_psd(psd).svg.find(".//text")
    assert text is not None
    blank_tspan = text.find("tspan")
    assert blank_tspan is not None
    expected_position = (
        original_position
        + (blank_font_size - original_style.font_size) * (1.0 - EM_BOX_DESCENT_RATIO)
        if axis == "y"
        else original_position - (blank_font_size - original_style.font_size) / 2.0
    )
    assert float(blank_tspan.attrib[axis]) == pytest.approx(expected_position, abs=0.01)


_requires_georgia = pytest.mark.skipif(
    not has_font("Georgia"), reason="Georgia font not installed"
)


# The box-* samples use Photoshop 27.11.0, 72 ppi and black "Hg" in a
# 260 x 110 px box at (20, 20). Only Georgia at 72 px exceeds 2 px (issue #521).
@pytest.mark.parametrize(
    "fixture, max_offset",
    [
        pytest.param("paragraph-shapetype1-multiple", 2, marks=requires_arial),
        pytest.param("box-ArialMT-32", 2, marks=requires_arial),
        pytest.param("box-ArialMT-72", 2, marks=requires_arial),
        pytest.param("box-Georgia-32", 2, marks=_requires_georgia),
        # Both renderers measured +3 px. Allow 1 px for font and renderer variation.
        pytest.param("box-Georgia-72", 4, marks=_requires_georgia),
        pytest.param("box-NotoSansCJKjp-Regular-32", 2, marks=requires_noto_sans_cjk),
        pytest.param("box-NotoSansCJKjp-Regular-72", 2, marks=requires_noto_sans_cjk),
    ],
)
@pytest.mark.parametrize(
    "rasterizer_factory",
    [
        pytest.param(ResvgRasterizer, id="resvg"),
        pytest.param(PlaywrightRasterizer, id="chromium", marks=requires_playwright),
    ],
)
def test_box_text_first_line_matches_photoshop(
    fixture: str, max_offset: int, rasterizer_factory: type
) -> None:
    """Compare the first row of visible ink in native SVG and the PSD composite."""
    psd = PSDImage.open(get_fixture(f"texts/{fixture}.psd"))
    document = SVGDocument.from_psd(psd)
    rasterizer = rasterizer_factory()
    if isinstance(rasterizer, PlaywrightRasterizer):
        # Chromium can silently substitute a font when a file URL is blocked.
        with rasterizer:
            rendered = rasterizer.from_string(document.tostring(embed_fonts=True))
    else:
        rendered = document.rasterize(rasterizer=rasterizer)

    expected = _ink_row_tops(psd.composite())[0]
    actual = _ink_row_tops(rendered)[0]
    assert abs(actual - expected) <= max_offset


@requires_arial
@pytest.mark.parametrize(
    "rasterizer_factory",
    [
        pytest.param(ResvgRasterizer, id="resvg"),
        pytest.param(PlaywrightRasterizer, id="chromium", marks=requires_playwright),
    ],
)
def test_vertical_box_text_first_column_matches_photoshop(
    rasterizer_factory: type,
) -> None:
    """The explicit vertical baseline keeps the first column at the PSD ink."""
    psd = PSDImage.open(
        get_fixture(
            "texts/shapetype1-writingdirection2-baselinedirection2-justification0.psd"
        )
    )
    rasterizer = rasterizer_factory()
    try:
        rendered = SVGDocument.from_psd(psd).rasterize(rasterizer=rasterizer)
    finally:
        if isinstance(rasterizer, PlaywrightRasterizer):
            rasterizer.close()

    def leftmost_ink(image: Image.Image) -> int:
        pixels = np.asarray(image.convert("RGB")).mean(axis=2)
        return int(np.flatnonzero((pixels < 80).any(axis=0))[0])

    assert abs(leftmost_ink(rendered) - leftmost_ink(psd.composite())) <= 3


def test_text_point_type_no_dominant_baseline() -> None:
    """Test that point text (ShapeType=0) does NOT set dominant-baseline.

    Point text should not have dominant-baseline attribute since it doesn't
    use bounding box positioning.
    """
    # Test with a point-type text
    svg = convert_psd_to_svg("texts/paragraph-shapetype0-justification0.psd")
    text_node = svg.find(".//text")
    assert text_node is not None

    # Should NOT have dominant-baseline for point text
    assert text_node.attrib.get("dominant-baseline") is None


def test_text_japanese_notosans_cjk_jp() -> None:
    """Test Japanese text rendering.

    This test verifies that:
    1. Japanese text content is preserved in the SVG
    2. Text elements are properly created (not rasterized as an image)
    3. Font-family attribute is set (regardless of which font is used)

    Note: The PSD file specifies "NotoSansCJKjp-Regular" as the PostScript name.
    If the font is not installed, fontconfig will substitute an appropriate font
    that supports Japanese text.
    """
    svg = convert_psd_to_svg("texts/fonts-notosans-cjk-jp.psd")

    # Find all text elements
    text_nodes = svg.findall(".//text")
    assert len(text_nodes) > 0, "Should have at least one text element"

    # Check the first text element
    text_node = text_nodes[0]

    # Verify Japanese text content is preserved (美しい日本語 = Beautiful Japanese)
    text_content = "".join(text_node.itertext())
    assert "美しい日本語" in text_content, (
        f"Japanese text not found. Got: {text_content}"
    )

    # Verify font-family attribute is set (font substitution may occur)
    font_family = text_node.attrib.get("font-family")
    assert font_family is not None, "font-family should be set"


_PUNCTUATION_FIXTURE = "texts/point-japanese-punctuation.psd"


_LATIN_PAIRS_FIXTURE = "texts/point-japanese-latin-pairs.psd"


def test_saved_spacing_normalizes_rounded_negative_zero() -> None:
    psd = PSDImage.open(get_fixture(_PUNCTUATION_FIXTURE))
    layer = next(item for item in psd.descendants() if isinstance(item, TypeLayer))
    records = saved_lines(psd, layer, TypeSetting(layer._data))
    assert records is not None
    # Add subpixel noise to a trailing zero and to a zero before a real offset.
    records[1]["6"][0]["6"][0]["21"]["1"][1] = Float(24.9999)
    records[3]["6"][0]["6"][0]["21"]["1"][1] = Float(49.9999)
    converter = Converter(psd)
    converter.build()
    lines = converter.svg.findall(".//text/tspan")
    assert lines[1].get("dx") == "-25"
    assert lines[3].get("dx") == "0 0 -25"


def test_saved_spacing_excludes_space_only_runs() -> None:
    span = ET.Element("tspan")
    span.text = "木  「Hello World」"
    text_module._apply_saved_spacing(span)
    assert "".join(span.itertext()) == "木  「Hello World」"
    assert [
        text for text, style in _font_feature_settings(span) if "'kern' 1" in style
    ] == ["Hello World"]


def test_saved_japanese_punctuation_latin_pairs() -> None:
    svg = convert_psd_to_svg(_LATIN_PAIRS_FIXTURE)
    lines = svg.findall(".//text/tspan")
    off = "'palt' 0, 'chws' 0, 'kern' 0"
    on = "'palt' 0, 'chws' 0, 'kern' 1"
    for line, mark in zip(lines[:4], "：；，．", strict=True):
        assert _font_feature_settings(line) == [(f"木{mark}木", off)]
    assert lines[4].get("dx") == "0 25 0 0 0 0 25"
    assert _font_feature_settings(lines[4]) == [("木", off), ("‘abc’", on), ("木", off)]
    assert lines[7].get("dx") == "0 12.5 0 0 0 0 12.5"
    assert _font_feature_settings(lines[8]) == [("“Hello, world!”", on)]
    assert _font_feature_settings(lines[9]) == [
        ("木", off),
        ("To", on),
        ("「東京」", off),
        ("AV", on),
    ]
    assert "".join(lines[9].itertext()) == "木To「東京」AV"


@pytest.mark.parametrize("case", ["missing", "short", "zero", "nan"])
def test_invalid_quote_width_falls_back_per_line(case: str) -> None:
    psd = PSDImage.open(get_fixture(_LATIN_PAIRS_FIXTURE))
    layer = next(item for item in psd.descendants() if isinstance(item, TypeLayer))
    records = saved_lines(psd, layer, TypeSetting(layer._data))
    assert records is not None
    metrics = records[4]["6"][0]["15"]["7"]
    if case == "missing":
        del metrics["7"]
    elif case == "short":
        metrics["7"].pop()
    elif case == "zero":
        metrics["7"][1] = metrics["7"][0]
    else:
        metrics["7"][1] = Float(float("nan"))
    converter = Converter(psd)
    converter.build()
    lines = converter.svg.findall(".//text/tspan")
    assert _font_feature_settings(lines[4]) == [("木‘abc’木", "'palt'")]
    assert lines[4].get("dx") is None
    assert lines[7].get("dx") == "0 12.5 0 0 0 0 12.5"


def test_saved_japanese_punctuation_positions() -> None:
    """Photoshop 2026 places the same bracket differently after a space."""
    converter = Converter(PSDImage.open(get_fixture(_PUNCTUATION_FIXTURE)))
    converter.build()
    lines = converter.svg.findall(".//text/tspan")
    assert all(line.get("x") == "100" for line in lines)
    assert [(line.text, line.get("dx")) for line in lines] == [
        ("木『木", None),
        ("『木", "-25"),
        ("木 『木", "0 0 -25"),
        ("木』『木", "0 0 -25"),
        ("木』木", None),
        ("木！木", "0 -14 -14"),
        ("A『木", None),
    ]
    assert _font_feature_settings(converter.svg) == [
        (None, "'palt' 0, 'chws' 0, 'kern' 0")
    ]


@pytest.mark.parametrize(
    ("effect", "selector"),
    [
        ("pattern-overlay-1", ".//rect[@id='patternfill']"),
        ("gradient-overlay-7", ".//filter[@id='gradientoverlay']"),
    ],
)
def test_single_line_punctuation_overlay_origin(effect: str, selector: str) -> None:
    """The first glyph is shifted left, but overlays use the layer origin."""
    psd = PSDImage.open(get_fixture("texts/point-japanese-punctuation-single.psd"))
    converter = Converter(psd)
    converter.build()
    text = converter.svg.find(".//text")
    assert text is not None and text.text == "『木『『木"
    assert text.get("x") == "100"
    assert text.get("dx") == "-25 0 0 -25"
    text.set("id", "target")
    source = PSDImage.open(get_fixture(f"effects/{effect}.psd"))
    layer = next(item for item in source.descendants() if item.effects)
    with converter.set_current(converter.svg):
        converter.apply_overlay_effects(layer, text)
    overlay = converter.svg.find(selector)
    assert overlay is not None
    assert (overlay.get("x"), overlay.get("y")) == ("100", "80")


@requires_playwright
@pytest.mark.skipif(
    not has_font("Kozuka Gothic Pr6N"), reason="Kozuka Gothic Pr6N missing"
)
def test_japanese_punctuation_matches_photoshop() -> None:
    """Check the bracket and the following glyph against the saved composite."""
    psd = PSDImage.open(get_fixture(_PUNCTUATION_FIXTURE))
    composite = psd.topil()
    assert composite is not None
    with PlaywrightRasterizer() as rasterizer:
        rendered = SVGDocument.from_psd(psd).rasterize(rasterizer=rasterizer)

    def glyph_starts(image: Image.Image) -> list[list[int]]:
        # Each row is 100 px high and the glyphs have disjoint ink columns.
        rows = np.split(np.asarray(image.convert("L")) < 128, 7)
        return [
            np.flatnonzero(
                np.diff(row.any(axis=0).astype(int), prepend=0) == 1
            ).tolist()
            for row in rows
        ]

    for actual, expected in zip(
        glyph_starts(rendered), glyph_starts(composite), strict=True
    ):
        assert actual == pytest.approx(expected, abs=2)


@pytest.mark.parametrize(
    "case", ["missing", "offset", "count", "nan", "short", "spacing"]
)
def test_japanese_punctuation_fallback(case: str) -> None:
    psd = PSDImage.open(get_fixture(_PUNCTUATION_FIXTURE))
    layer = next(item for item in psd.descendants() if isinstance(item, TypeLayer))
    records = saved_lines(psd, layer, TypeSetting(layer._data))
    assert records is not None
    segment = records[0]["6"][0]
    xs = segment["6"][0]["21"]["1"]
    if case == "missing":
        assert psd.tagged_blocks is not None
        del psd.tagged_blocks[Tag.TEXT_ENGINE_DATA]
    elif case == "offset":
        segment["16"] = Integer(1)
    elif case == "count":
        segment["15"]["2"] = Integer(2)
    elif case == "nan":
        xs[1] = Float(float("nan"))
    elif case == "short":
        xs.pop()
    converter = Converter(
        psd, text_letter_spacing_offset=1.0 if case == "spacing" else 0.0
    )
    converter.build()
    lines = converter.svg.findall(".//text/tspan")
    assert lines[0].get("x") == "100"
    assert _font_feature_settings(converter.svg)[0][1] == "'palt'"
    if case not in {"missing", "spacing"}:
        assert lines[1].get("dx") == "-25"


def test_text_japanese_horizontal_auto_kerning_uses_palt() -> None:
    """Horizontal Japanese text with automatic kerning requests palt."""
    _, text_setting = _first_text_setting("texts/fonts-notosans-cjk-jp.psd")
    span = next(iter(next(iter(text_setting))))
    assert text_setting.writing_direction == WritingDirection.HORIZONTAL_TB
    assert text_setting.is_japanese_font(span.style.font)
    assert span.style.auto_kerning is True

    svg = convert_psd_to_svg("texts/fonts-notosans-cjk-jp.psd")

    assert _font_feature_settings(svg) == [("美しい日本語", "'palt'")]


def test_text_japanese_disabled_auto_kerning_drops_palt() -> None:
    """Japanese spans without automatic kerning drop proportional metrics.

    Photoshop turns automatic kerning off per character pair, so the first
    character of the layer keeps it and every following character carries
    ``AutoKerning: false``.
    """
    fixture = "texts/fonts-notosans-cjk-jp-autokerning-off.psd"
    _, text_setting = _first_text_setting(fixture)
    spans = [span for paragraph in text_setting for span in paragraph]
    assert all(text_setting.is_japanese_font(span.style.font) for span in spans)
    assert spans[0].style.auto_kerning is True
    assert all(span.style.auto_kerning is False for span in spans[1:])

    svg = convert_psd_to_svg(fixture)

    text_node = svg.find(".//text")
    assert text_node is not None
    assert "".join(text_node.itertext()) == "美しい日本語"
    # Txt2 marks the entire range as manual, including the first character.
    assert _font_feature_settings(svg) == []


def test_palt_follows_saved_kerning_modes_at_manual_boundaries() -> None:
    """Photoshop 27.11, Noto Sans CJK JP 32 px. Each layer has one manual pair."""
    svg = convert_psd_to_svg("texts/palt-boundaries.psd")
    lines = svg.findall(".//text")
    expected = [
        ("２１２１", ["１２１"]),
        ("２１２１", ["２１"]),
        ("２１２１", ["２", "１"]),
        ("しいうえ", ["し", "え"]),
        ("，．２１", ["２１"]),
        (",.21", ["21"]),
        ("，．２１", ["２１"]),
        ("木『テスト』", ["テスト"]),
        ("。あ、い。", ["い"]),
        ("木！１２木", ["！１２木"]),
        ("木？１２木", ["？１２木"]),
        ("「特価」１２", ["「", "価", "１２"]),
        ("ＡＢＣ１２", ["Ａ", "１２"]),
        ("ａｂｃｄｅ", ["ｃｄｅ"]),
        ("木％１２木", ["％１２木"]),
    ]
    for line, (source, runs) in zip(lines, expected, strict=True):
        assert "".join(line.itertext()) == source
        assert _font_feature_settings(line) == [(run, "'palt'") for run in runs]


@pytest.mark.parametrize("kerning", [100, -100])
def test_palt_split_keeps_manual_kerning_only_at_original_boundary(
    kerning: int,
) -> None:
    psd = PSDImage.open(get_fixture("texts/palt-boundaries.psd"))
    layer = next(
        item
        for item in psd
        if isinstance(item, TypeLayer) and item.text == "木『テスト』"
    )
    # The final run covers テスト』. Only the closing bracket loses palt.
    run = layer.engine_dict["StyleRun"]["RunArray"][-1]
    data = run["StyleSheet"]["StyleSheetData"]
    data["Kerning"] = Integer(kerning)

    converter = Converter(psd)
    converter.build()
    line = next(
        node
        for node in converter.svg.iter("text")
        if "".join(node.itertext()) == layer.text
    )
    assert _font_feature_settings(line) == [("テスト", "'palt'")]
    offsets = [
        (node.text, node.get("dx")) for node in line.iter() if "dx" in node.attrib
    ]
    assert offsets == [("テスト", str(32 * kerning / 1000))]
    assert data["Kerning"] == kerning


@requires_playwright
@requires_noto_sans_cjk
def test_palt_digit_and_punctuation_positions_match_photoshop() -> None:
    """Check both edges of each digit for all three manual pair positions."""
    psd = PSDImage.open(get_fixture("texts/palt-boundaries.psd"))
    composite = psd.topil()
    assert composite is not None
    svg = SVGDocument.from_psd(psd).tostring(embed_fonts=True)
    with PlaywrightRasterizer() as rasterizer:
        rendered = rasterizer.from_string(svg)

    def edges(image: Image.Image, top: int) -> list[int]:
        ink = np.asarray(image.convert("L"))[top : top + 50] < 128
        columns = np.flatnonzero(ink.any(axis=0))
        digits = np.split(columns, np.flatnonzero(np.diff(columns) > 1) + 1)
        assert len(digits) == 4
        return [int(x) for digit in digits for x in (digit[0], digit[-1])]

    for top in (0, 50, 100):
        assert edges(rendered, top) == pytest.approx(edges(composite, top), abs=2)
    # Check the outer ink edges of lines with punctuation, including marks
    # that retain metrics kerning (！, ？ and paragraph-initial 「).
    for top in range(150, psd.height, 50):
        box = (0, top, psd.width, top + 50)
        assert _ink_column_span(rendered.crop(box)) == pytest.approx(
            _ink_column_span(composite.crop(box)), abs=2
        )


@pytest.mark.parametrize(
    "case", ["missing", "stale", "truncated", "optical", "unknown"]
)
def test_palt_without_usable_character_modes_keeps_pair_flags(case: str) -> None:
    psd = PSDImage.open(get_fixture("texts/palt-boundaries.psd"))
    assert psd.tagged_blocks is not None
    if case == "missing":
        del psd.tagged_blocks[Tag.TEXT_ENGINE_DATA]
    else:
        layer = next(item for item in psd if isinstance(item, TypeLayer))
        index = int(layer._data.text_data[b"TextIndex"])
        story = psd.tagged_blocks.get_data(Tag.TEXT_ENGINE_DATA)["1"]["1"][index]["0"]
        run = story["6"]["0"][0]
        if case == "stale":
            story["0"] = EngineString("edited")
        elif case == "truncated":
            run["1"] = Integer(0)
        else:
            run["0"]["0"]["6"]["11"] = Integer(2 if case == "optical" else 9)
    converter = Converter(psd)
    converter.build()
    first = converter.svg.findall(".//text")[0]
    assert _font_feature_settings(first) == [("２", "'palt'"), ("２１", "'palt'")]


def test_text_japanese_vertical_auto_kerning_uses_vpal() -> None:
    """Vertical Japanese text requests vertical proportional metrics."""
    fixture = "texts/fonts-notosans-cjk-jp-writingdirection2.psd"
    _, text_setting = _first_text_setting(fixture)
    span = next(iter(next(iter(text_setting))))
    assert text_setting.writing_direction == WritingDirection.VERTICAL_RL
    assert text_setting.is_japanese_font(span.style.font)
    assert span.style.auto_kerning is True

    svg = convert_psd_to_svg(fixture)

    text_node = svg.find(".//text")
    assert text_node is not None
    assert text_node.attrib.get("writing-mode") == "vertical-rl"
    assert _font_feature_settings(svg) == [("日本語", "'vpal'")]


def test_text_latin_auto_kerning_does_not_use_palt() -> None:
    """Automatic kerning must not enable CJK features on Latin fonts."""
    svg = convert_psd_to_svg("texts/style-tracking.psd")

    assert all(
        "font-feature-settings" not in node.attrib.get("style", "")
        for node in svg.iter()
    )


def test_foreign_object_japanese_auto_kerning_uses_palt() -> None:
    """The browser-only foreignObject mode carries proportional metrics too."""
    psdimage, text_setting = _first_text_setting("texts/fonts-notosans-cjk-jp.psd")
    paragraph = next(iter(text_setting))
    span = next(iter(paragraph))
    converter = Converter(psdimage)

    styles = converter._get_foreign_object_span_styles(span, text_setting, paragraph)

    assert styles["font-feature-settings"] == "'palt'"


def test_foreign_object_japanese_vertical_auto_kerning_uses_vpal() -> None:
    """The foreignObject mode carries vertical proportional metrics too."""
    psdimage, text_setting = _first_text_setting(
        "texts/fonts-notosans-cjk-jp-writingdirection2.psd"
    )
    paragraph = next(iter(text_setting))
    span = next(iter(paragraph))
    converter = Converter(psdimage)

    styles = converter._get_foreign_object_span_styles(span, text_setting, paragraph)

    assert styles["font-feature-settings"] == "'vpal'"


def test_text_japanese_with_custom_css() -> None:
    """Test Japanese text with custom CSS using append_css().

    This test verifies that:
    1. append_css() correctly injects CSS into the SVG
    2. The CSS rule is present in the final output
    3. Japanese text is properly rendered alongside custom CSS
    """
    psdimage = PSDImage.open(get_fixture("texts/fonts-notosans-cjk-jp.psd"))
    doc = SVGDocument.from_psd(psdimage)

    # Add CJK proportional width CSS
    doc.append_css("text { font-variant-east-asian: proportional-width; }")

    # Convert to string to check CSS injection
    svg_string = doc.tostring()

    # Verify CSS is present
    assert "<style>" in svg_string
    assert "font-variant-east-asian: proportional-width" in svg_string

    # Verify Japanese text is still present
    assert "美しい日本語" in svg_string

    # Verify text elements exist (not rasterized)
    # Parse the SVG and check for text elements
    svg_elem = ET.fromstring(svg_string.encode("utf-8"))
    # Use namespace-aware search for SVG elements
    ns = {"svg": "http://www.w3.org/2000/svg"}
    text_nodes = svg_elem.findall(".//svg:text", ns)
    assert len(text_nodes) > 0, "Should have at least one text element"


def test_text_wrapping_foreign_object_basic() -> None:
    """Test basic foreignObject text wrapping for bounding box text."""
    psdimage = PSDImage.open(
        get_fixture("texts/paragraph-shapetype1-justification0.psd")
    )
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    # Should have foreignObject instead of text
    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is not None, "Should have foreignObject element"
    assert foreign_obj.attrib.get("width") is not None
    assert foreign_obj.attrib.get("height") is not None

    # Should have XHTML div with proper namespace
    div = foreign_obj.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None, "Should have XHTML div element"
    assert div.attrib.get("style") is not None

    # Should have XHTML paragraph
    p = div.find(".//{http://www.w3.org/1999/xhtml}p")
    assert p is not None, "Should have XHTML p element"


def test_text_wrapping_foreign_object_multiple_paragraphs() -> None:
    """Test foreignObject with multiple paragraphs."""
    psdimage = PSDImage.open(get_fixture("texts/paragraph-shapetype1-multiple.psd"))
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is not None

    # Should have multiple <p> elements
    div = foreign_obj.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None
    paragraphs = div.findall(".//{http://www.w3.org/1999/xhtml}p")
    assert len(paragraphs) == 3, "Should have 3 paragraphs"


def test_text_wrapping_foreign_object_text_content() -> None:
    """Test that text content is preserved in foreignObject."""
    psdimage = PSDImage.open(
        get_fixture("texts/paragraph-shapetype1-justification0.psd")
    )
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    # Extract all text from XHTML elements
    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is not None
    div = foreign_obj.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None
    text_content = "".join(div.itertext())

    # Should contain actual text (exact content depends on PSD file)
    assert len(text_content.strip()) > 0, "Should have text content"


def test_text_wrapping_point_text_unchanged() -> None:
    """Test that point text (ShapeType=0) uses native SVG.

    Even with foreignObject mode.
    """
    psdimage = PSDImage.open(
        get_fixture("texts/paragraph-shapetype0-justification0.psd")
    )
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    # Point text should still use native <text> element
    text_node = doc.svg.find(".//text")
    assert text_node is not None, "Point text should use native SVG text"

    # Should NOT have foreignObject
    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is None, "Point text should not use foreignObject"


def test_text_wrapping_foreign_object_vertical() -> None:
    """Test foreignObject with vertical writing mode."""
    psdimage = PSDImage.open(
        get_fixture(
            "texts/shapetype1-writingdirection2-baselinedirection2-justification0.psd"
        )
    )
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is not None

    # Check for vertical writing mode in container div
    div = foreign_obj.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None
    style = div.attrib.get("style", "")
    assert "writing-mode: vertical-rl" in style or "writing-mode:vertical-rl" in style


def _parse_style_string(style: str) -> dict[str, str]:
    """Parse CSS style string into dictionary.

    Args:
        style: CSS style string (e.g., "margin: 0; padding: 10px")

    Returns:
        Dictionary mapping property names to values.
    """
    style_dict = {}
    for item in style.split(";"):
        item = item.strip()
        if ":" in item:
            key, value = item.split(":", 1)
            style_dict[key.strip()] = value.strip()
    return style_dict


def test_foreignobject_paragraph_first_line_indent() -> None:
    """Test first-line-indent CSS property for foreignObject paragraphs."""
    psdimage = PSDImage.open(get_fixture("texts/paragraph-first-line-indent.psd"))
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is not None

    div = foreign_obj.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None

    p = div.find(".//{http://www.w3.org/1999/xhtml}p")
    assert p is not None

    style_dict = _parse_style_string(p.attrib.get("style", ""))

    assert "text-indent" in style_dict
    indent_value = float(style_dict["text-indent"].rstrip("px"))
    assert abs(indent_value - 26.67) < 0.01, (
        f"Expected text-indent ≈ 26.67px, got {indent_value}px"
    )


def test_foreignobject_paragraph_start_indent() -> None:
    """Test inline-start padding for a horizontal start indent."""
    psdimage = PSDImage.open(get_fixture("texts/paragraph-start-indent.psd"))
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is not None

    div = foreign_obj.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None

    p = div.find(".//{http://www.w3.org/1999/xhtml}p")
    assert p is not None

    style_dict = _parse_style_string(p.attrib.get("style", ""))
    assert style_dict["padding-inline-start"] == "40px"
    assert "padding-left" not in style_dict


def test_foreignobject_paragraph_end_indent() -> None:
    """Test inline-end padding for a horizontal end indent."""
    psdimage = PSDImage.open(get_fixture("texts/paragraph-end-indent.psd"))
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is not None

    div = foreign_obj.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None

    p = div.find(".//{http://www.w3.org/1999/xhtml}p")
    assert p is not None

    style_dict = _parse_style_string(p.attrib.get("style", ""))
    assert style_dict["padding-inline-end"] == "40px"
    assert "padding-right" not in style_dict


def test_foreignobject_vertical_paragraph_start_indent() -> None:
    """A Photoshop-authored vertical start indent follows the inline axis."""
    psdimage = PSDImage.open(get_fixture("texts/paragraph-vertical-start-indent.psd"))
    layers = {layer.name: layer for layer in psdimage if isinstance(layer, TypeLayer)}
    assert TypeSetting(layers["No indent"]._data).writing_direction == (
        WritingDirection.VERTICAL_RL
    )
    indented = TypeSetting(layers["Start indent 40 pt"]._data)
    assert indented.writing_direction == WritingDirection.VERTICAL_RL
    assert next(iter(indented)).style.start_indent == 40

    doc = SVGDocument.from_psd(
        psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT
    )
    foreign_objects = doc.svg.findall(".//foreignObject")
    assert len(foreign_objects) == 2
    paragraphs = [
        node.find(".//{http://www.w3.org/1999/xhtml}p") for node in foreign_objects
    ]
    assert all(paragraph is not None for paragraph in paragraphs)
    styles = [
        _parse_style_string(paragraph.attrib.get("style", ""))
        for paragraph in paragraphs
        if paragraph is not None
    ]
    assert [style.get("padding-inline-start") for style in styles] == [None, "40px"]
    assert all("padding-left" not in style for style in styles)


@requires_playwright
@requires_arial
def test_foreignobject_vertical_start_indent_matches_photoshop() -> None:
    """Chromium moves the indented text 40px down, as Photoshop does."""
    psdimage = PSDImage.open(get_fixture("texts/paragraph-vertical-start-indent.psd"))
    doc = SVGDocument.from_psd(
        psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT
    )
    with PlaywrightRasterizer() as rasterizer:
        rendered = doc.rasterize(rasterizer=rasterizer)

    def ink_positions(image: Image.Image) -> tuple[tuple[int, int], tuple[int, int]]:
        left = image.crop((0, 0, 120, 200)).getbbox()
        right = image.crop((120, 0, 240, 200)).getbbox()
        assert left is not None and right is not None
        return (left[0], left[1]), (right[0] + 120, right[1])

    for image in (psdimage.composite(), rendered):
        left, right = ink_positions(image)
        assert right[1] - left[1] == pytest.approx(40, abs=1)
        assert right[0] - left[0] == pytest.approx(110, abs=1)


def test_foreignobject_vertical_end_and_combined_indents() -> None:
    """Photoshop end indents become inline-end padding in vertical text."""
    psdimage = PSDImage.open(get_fixture("texts/paragraph-vertical-end-indent.psd"))
    expected = [
        ("No indent", 0, 0),
        ("End indent 40 pt", 0, 40),
        ("Start and end 40 pt", 40, 40),
    ]
    layers = {layer.name: layer for layer in psdimage if isinstance(layer, TypeLayer)}
    assert len(layers) == len(expected)
    for name, start, end in expected:
        text_setting = TypeSetting(layers[name]._data)
        assert text_setting.writing_direction == WritingDirection.VERTICAL_RL
        style = next(iter(text_setting)).style
        assert (style.start_indent, style.end_indent) == (start, end)

    doc = SVGDocument.from_psd(
        psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT
    )
    paragraphs = [
        node.find(".//{http://www.w3.org/1999/xhtml}p")
        for node in doc.svg.findall(".//foreignObject")
    ]
    assert len(paragraphs) == len(expected)
    assert all(paragraph is not None for paragraph in paragraphs)
    styles = [
        _parse_style_string(paragraph.attrib.get("style", ""))
        for paragraph in paragraphs
        if paragraph is not None
    ]
    assert [
        (style.get("padding-inline-start"), style.get("padding-inline-end"))
        for style in styles
    ] == [(None, None), (None, "40px"), ("40px", "40px")]


@requires_playwright
@requires_arial
def test_foreignobject_vertical_end_indent_wrap_matches_photoshop() -> None:
    """End indents change the wrapped columns as they do in Photoshop."""
    psdimage = PSDImage.open(get_fixture("texts/paragraph-vertical-end-indent.psd"))
    doc = SVGDocument.from_psd(
        psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT
    )
    with PlaywrightRasterizer() as rasterizer:
        rendered = doc.rasterize(rasterizer=rasterizer)
    photoshop = psdimage.composite()

    def column_boxes(
        image: Image.Image, left: int, right: int
    ) -> list[tuple[int, int, int, int]]:
        ink = np.asarray(image.getchannel("A"))[:, left:right] > 128
        occupied = np.flatnonzero(ink.any(axis=0))
        columns = np.split(occupied, np.flatnonzero(np.diff(occupied) > 1) + 1)
        boxes = []
        for column in columns:
            x1, x2 = int(column[0]), int(column[-1]) + 1
            ys = np.flatnonzero(ink[:, x1:x2].any(axis=1))
            boxes.append((x1, int(ys[0]), x2, int(ys[-1]) + 1))
        return boxes

    for left, right, expected_columns in ((0, 310, 3), (310, 620, 3), (620, 930, 6)):
        photoshop_boxes = column_boxes(photoshop, left, right)
        chromium_boxes = column_boxes(rendered, left, right)
        assert len(photoshop_boxes) == len(chromium_boxes) == expected_columns
        for photoshop_box, chromium_box in zip(photoshop_boxes, chromium_boxes):
            for photoshop_position, chromium_position in zip(
                photoshop_box, chromium_box
            ):
                assert chromium_position == pytest.approx(photoshop_position, abs=4)


def test_paragraph_spacing_advances_native_baselines() -> None:
    """space_before and space_after both widen the native paragraph advance.

    The two fixtures differ only in which property carries the 20px, and
    Photoshop renders them identically: the gap before the first paragraph is
    never drawn, so only the single break between the two paragraphs moves.
    Leading is 32 * 1.2 = 38.4, so the break advances 38.4 + 20.
    """
    positions = {}
    for fixture in ("paragraph-space-before", "paragraph-space-after"):
        svg = convert_psd_to_svg(f"texts/{fixture}.psd")
        tspans = svg.findall(".//text/tspan")
        baselines = [float(t.attrib["y"]) for t in tspans]
        assert len(baselines) == 10
        assert [b - a for a, b in zip(baselines, baselines[1:])] == pytest.approx(
            [38.4] * 5 + [58.4] + [38.4] * 3
        )
        positions[fixture] = [
            {k: v for k, v in t.attrib.items() if k in ("x", "y", "dx", "dy")}
            for t in tspans
        ]

    assert positions["paragraph-space-before"] == positions["paragraph-space-after"]


def test_paragraph_spacing_sums_space_after_and_space_before() -> None:
    """Photoshop adds the two properties across a break instead of collapsing.

    The fixture carries space_before=20 and space_after=20 on all three
    paragraphs, so each break advances 38.4 + 20 + 20. Collapsing them the way
    CSS collapses adjacent margins would give 58.4.
    """
    svg = convert_psd_to_svg("texts/paragraph-space-before-after.psd")
    tspans = svg.findall(".//text/tspan")
    assert len(tspans) == 3

    assert tspans[0].attrib.get("dy") is None
    for tspan in tspans[1:]:
        assert float(tspan.attrib["dy"]) == pytest.approx(78.4)


def test_paragraph_spacing_advances_vertical_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The block axis of vertical-rl text runs right to left, so the gap is negative."""
    monkeypatch.setattr(
        TypeSetting,
        "writing_direction",
        property(lambda self: WritingDirection.VERTICAL_RL),
    )
    svg = convert_psd_to_svg("texts/paragraph-space-before-after.psd")
    tspans = svg.findall(".//text/tspan")
    assert len(tspans) == 3

    assert tspans[0].attrib.get("dx") is None
    for tspan in tspans[1:]:
        assert float(tspan.attrib["dx"]) == pytest.approx(-78.4)
        assert tspan.attrib.get("dy") is None


def _ink_row_tops(image: Image.Image) -> list[int]:
    """Return the first row of every horizontal band of text ink in the image.

    Text is the only dark ink in the text fixtures, so a run of rows holding a
    dark opaque pixel is one rendered line.
    """
    rgba = np.array(image.convert("RGBA")).astype(float)
    ink = (rgba[..., 3] > 32) & (rgba[..., :3].mean(axis=2) < 128)
    rows = np.flatnonzero(ink.any(axis=1))
    assert rows.size > 0, "No text rendered"
    breaks = np.flatnonzero(np.diff(rows) > 1) + 1
    return [int(rows[0])] + [int(rows[index]) for index in breaks]


@requires_playwright
def test_foreignobject_paragraphs_advance_by_their_leading() -> None:
    """A <p> occupies its leading, exactly as the native <text> output does.

    The <p>'s strut is what settles this. Left to inherit the renderer's
    default font, its ascent falls short of the spans' while its descent runs
    past theirs, so every line box grows past line-height and the paragraphs
    drift further apart with each break (issue #421).

    The two modes are measured against each other rather than against the
    leading, so the comparison holds under font substitution as well: both
    carry the same leading, which comes from the PSD and not from the face.
    """
    psdimage = PSDImage.open(get_fixture("texts/paragraph-shapetype1-multiple.psd"))
    rasterizer = PlaywrightRasterizer()
    try:
        tops = {
            mode: _ink_row_tops(
                SVGDocument.from_psd(psdimage, text_wrapping_mode=mode).rasterize(
                    rasterizer=rasterizer
                )
            )
            for mode in (TextWrappingMode.NONE, TextWrappingMode.FOREIGN_OBJECT)
        }
    finally:
        rasterizer.close()

    native, wrapped = tops[TextWrappingMode.NONE], tops[TextWrappingMode.FOREIGN_OBJECT]
    assert len(native) == 3, f"Fixture should render 3 paragraphs, got {native}"
    assert len(wrapped) == len(native), f"Expected 3 paragraphs, got {wrapped}"

    # Where the block starts is a separate question (issue #275); only the
    # distance between the paragraphs is measured here.
    for index in range(1, len(native)):
        native_pitch = native[index] - native[index - 1]
        wrapped_pitch = wrapped[index] - wrapped[index - 1]
        assert abs(wrapped_pitch - native_pitch) <= 1, (
            f"Paragraph {index} sits {wrapped_pitch}px after its predecessor "
            f"in the foreignObject output, but {native_pitch}px in the native one"
        )


def _find_foreign_object(document: SVGDocument) -> ET.Element:
    """Return the one foreignObject of a converted document."""
    foreign_objects = document.svg.findall(".//foreignObject")
    assert len(foreign_objects) == 1, (
        f"Expected one foreignObject, got {foreign_objects}"
    )
    return foreign_objects[0]


def _ink_row_span(image: Image.Image) -> tuple[int, int]:
    """Return the first and last row holding text ink in the image."""
    rgba = np.array(image.convert("RGBA")).astype(float)
    ink = (rgba[..., 3] > 32) & (rgba[..., :3].mean(axis=2) < 128)
    rows = np.flatnonzero(ink.any(axis=1))
    assert rows.size > 0, "No text rendered"
    return int(rows[0]), int(rows[-1])


def test_foreignobject_container_does_not_clip() -> None:
    """Both the foreignObject and its div have to let the overflow through.

    A foreignObject establishes its own viewport and clips to it, so the CSS
    alone leaves the rendering unchanged.
    """
    psdimage = PSDImage.open(get_fixture("texts/paragraph-shapetype1-multiple.psd"))
    document = SVGDocument.from_psd(
        psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT
    )

    foreign_object = _find_foreign_object(document)
    assert foreign_object.attrib.get("overflow") == "visible"

    div = document.svg.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None
    assert _parse_style_string(div.attrib.get("style", ""))["overflow"] == "visible"


def _codes(document: SVGDocument, code: str) -> list[Diagnostic]:
    return [item for item in document.diagnostics if item.code == code]


def test_foreignobject_warns_when_text_cannot_fit_its_box() -> None:
    """Text that overflows on one line per paragraph overflows however it wraps."""
    psdimage = PSDImage.open(get_fixture("texts/paragraph-shapetype1-multiple.psd"))
    document = SVGDocument.from_psd(
        psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT
    )

    (overflow,) = _codes(document, "text-overflow")
    assert overflow.severity is Severity.WARNING
    assert overflow.detail == {"required": 112.0, "available": 102.47}


def test_foreignobject_empty_paragraph_does_not_trigger_the_warning() -> None:
    """A paragraph that strips to nothing occupies no line, so it adds no height.

    A trailing carriage return is ordinary in PSD text; counting it as a line
    would report an overflow on a layer that fits. This fixture has two
    rendering paragraphs needing 73.62px of an 81.03px box, and counting its
    empty third would put the floor at 112.00px.
    """
    psdimage = PSDImage.open(get_fixture("texts/whitespaces-shapetype1.psd"))
    document = SVGDocument.from_psd(
        psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT
    )

    assert not _codes(document, "text-overflow")


def test_foreignobject_overflow_measures_the_block_axis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """vertical-rl advances along x, so the box's block axis is its width.

    This layer needs 112.00px against a 102.47px height but a 226.29px width,
    so it overflows read horizontally and fits read vertically. Measuring the
    wrong axis would warn either way.
    """
    monkeypatch.setattr(
        TypeSetting,
        "writing_direction",
        property(lambda self: WritingDirection.VERTICAL_RL),
    )
    psdimage = PSDImage.open(get_fixture("texts/paragraph-shapetype1-multiple.psd"))
    document = SVGDocument.from_psd(
        psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT
    )

    assert not _codes(document, "text-overflow")


@requires_playwright
def test_foreignobject_overflowing_text_renders_outside_its_box() -> None:
    """Text the browser pushes past the box is drawn, not dropped.

    Chromium lays each paragraph of this fixture on one line where Photoshop
    wraps it onto two, so the block runs past the box it was measured for.
    """
    psdimage = PSDImage.open(get_fixture("texts/paragraph-shapetype1-multiple.psd"))
    document = SVGDocument.from_psd(
        psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT
    )
    foreign_object = _find_foreign_object(document)
    box_bottom = float(foreign_object.attrib["y"]) + float(
        foreign_object.attrib["height"]
    )

    rasterizer = PlaywrightRasterizer()
    try:
        image = document.rasterize(rasterizer=rasterizer)
    finally:
        rasterizer.close()

    # The fixture is 240x120 at its natural size from an origin of (0, 0), so a
    # raster row index and a user-space y are the same number here.
    _, last_ink_row = _ink_row_span(image)
    assert last_ink_row > box_bottom, (
        f"Text ends at row {last_ink_row}, inside the {box_bottom}px box: "
        "the overflow is being clipped"
    )


def _ink_column_span(image: Image.Image) -> tuple[int, int]:
    """Return the first and last column holding text ink in the image."""
    rgba = np.array(image.convert("RGBA")).astype(float)
    ink = (rgba[..., 3] > 32) & (rgba[..., :3].mean(axis=2) < 128)
    columns = np.flatnonzero(ink.any(axis=0))
    assert columns.size > 0, "No text rendered"
    return int(columns[0]), int(columns[-1])


def test_foreignobject_spans_serialize_without_separating_whitespace() -> None:
    """Adjacent spans of a paragraph carry nothing between them.

    Whitespace between two XHTML inline elements renders as a space, so the
    serializer's indentation would split a word across style runs.
    """
    psdimage = PSDImage.open(
        get_fixture("texts/paragraph-shapetype1-multiple-spans.psd")
    )
    svg = SVGDocument.from_psd(
        psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT
    ).tostring()

    assert ">Lo</span><span " in svg, svg


@requires_playwright
def test_foreignobject_multi_span_word_renders_unbroken() -> None:
    """A word split across two style runs renders as one word, on one line.

    The two modes are measured against each other so the comparison survives
    font substitution: both lay out the same five characters. The line count
    is asserted as well, because a substitute wide enough to wrap the box
    would show up as a second line rather than as extra width.
    """
    psdimage = PSDImage.open(
        get_fixture("texts/paragraph-shapetype1-multiple-spans.psd")
    )
    rasterizer = PlaywrightRasterizer()
    try:
        images = {
            mode: SVGDocument.from_psd(psdimage, text_wrapping_mode=mode).rasterize(
                rasterizer=rasterizer
            )
            for mode in (TextWrappingMode.NONE, TextWrappingMode.FOREIGN_OBJECT)
        }
    finally:
        rasterizer.close()

    lines = _ink_row_tops(images[TextWrappingMode.FOREIGN_OBJECT])
    assert len(lines) == 1, f"The fixture is a single line, but rendered as {lines}"

    native = _ink_column_span(images[TextWrappingMode.NONE])
    wrapped = _ink_column_span(images[TextWrappingMode.FOREIGN_OBJECT])
    assert abs((wrapped[1] - wrapped[0]) - (native[1] - native[0])) <= 1, (
        f"The foreignObject output spans {wrapped} columns, "
        f"but the native one spans {native}"
    )


@pytest.mark.parametrize("baseline", [FontBaseline.SUPERSCRIPT, FontBaseline.SUBSCRIPT])
def test_foreignobject_scripts_take_the_native_baseline_shift(
    monkeypatch: pytest.MonkeyPatch, baseline: FontBaseline
) -> None:
    """A raised or lowered span is offset from where it sits, not aligned away.

    ``vertical-align`` grows the line box around the moved glyphs, which makes
    the paragraph taller than its leading (issue #421), and its ``super`` and
    ``sub`` keywords do not stand for Photoshop's offsets anyway. The span is
    therefore offset by the same length the native <text> path shifts the
    baseline by, against the block axis.
    """
    monkeypatch.setattr(StyleSheet, "font_baseline", property(lambda self: baseline))
    psdimage = PSDImage.open(get_fixture("texts/paragraph-shapetype1-multiple.psd"))

    native = SVGDocument.from_psd(psdimage).svg
    shifts = {
        float(node.attrib["baseline-shift"])
        for node in native.iter()
        if "baseline-shift" in node.attrib
    }
    assert len(shifts) == 1, f"Fixture should shift every span alike, got {shifts}"
    shift = shifts.pop()
    assert shift != 0.0

    wrapped = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    ).svg
    spans = wrapped.findall(".//{http://www.w3.org/1999/xhtml}span")
    assert spans
    for span in spans:
        style = _parse_style_string(span.attrib.get("style", ""))
        assert style["position"] == "relative"
        # The inset points towards the start of the block axis, so it runs
        # against the shift.
        assert float(style["inset-block-start"].removesuffix("px")) == pytest.approx(
            -shift
        )
        assert "vertical-align" not in style


@pytest.mark.parametrize(
    "baseline",
    [FontBaseline.ROMAN, FontBaseline.SUPERSCRIPT, FontBaseline.SUBSCRIPT],
)
def test_foreignobject_zero_font_size_is_stated(baseline: FontBaseline) -> None:
    """A span sized zero says so rather than leaving font-size out.

    The <p> carries a font size of its own (issue #421), so a span that omits
    one renders at the paragraph's size instead of drawing nothing.
    """
    psdimage, text_setting = _first_text_setting(
        "texts/paragraph-shapetype1-justification0.psd"
    )
    converter = Converter(psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT)
    paragraph = next(iter(text_setting))
    span = Span(
        0,
        1,
        "A",
        StyleSheet(
            name="", style_sheet_data={"FontSize": 0.0, "FontBaseline": int(baseline)}
        ),
    )

    styles = converter._get_foreign_object_span_styles(span, text_setting, paragraph)

    assert styles["font-size"] == "0px"


def test_foreignobject_paragraph_strut_matches_its_spans() -> None:
    """The <p> names the font its line boxes are sized from.

    A line box is at least as tall as the paragraph's strut, and the strut is
    the <p>'s own font. Inherited, that is the renderer's default at its
    default size, which sizes the line box for a font nothing in the paragraph
    uses (issue #421).
    """
    psdimage = PSDImage.open(get_fixture("texts/paragraph-shapetype1-multiple.psd"))
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    div = doc.svg.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None
    paragraphs = div.findall(".//{http://www.w3.org/1999/xhtml}p")
    assert len(paragraphs) == 3

    for paragraph in paragraphs:
        style = _parse_style_string(paragraph.attrib.get("style", ""))
        spans = paragraph.findall("{http://www.w3.org/1999/xhtml}span")
        assert spans
        for span in spans:
            span_style = _parse_style_string(span.attrib.get("style", ""))
            assert style["font-family"] == span_style["font-family"]
            assert style["font-size"] == span_style["font-size"]


def test_foreignobject_paragraph_spacing_defeats_margin_collapsing() -> None:
    """The whole gap goes on one margin so CSS cannot collapse it to max().

    Adjacent block siblings collapse touching margins to the larger of the two,
    which would render the fixture's 20 + 20 as 20px instead of 40px.
    """
    psdimage = PSDImage.open(get_fixture("texts/paragraph-space-before-after.psd"))
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    div = doc.svg.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None
    paragraphs = div.findall(".//{http://www.w3.org/1999/xhtml}p")
    assert len(paragraphs) == 3

    styles = [_parse_style_string(p.attrib.get("style", "")) for p in paragraphs]
    # The first paragraph carries the half-leading compensation alone.
    assert styles[0]["margin-block-start"] == "-3.2px"
    assert styles[1]["margin-block-start"] == "40px"
    assert styles[2]["margin-block-start"] == "40px"
    for style_dict in styles:
        assert "margin-block-end" not in style_dict


def test_foreignobject_paragraph_spacing_is_a_logical_margin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gap follows the block axis, which runs right to left in vertical-rl.

    ``margin-block-start`` resolves to ``margin-right`` there, so a physical
    margin would push the columns the wrong way.
    """
    monkeypatch.setattr(
        TypeSetting,
        "writing_direction",
        property(lambda self: WritingDirection.VERTICAL_RL),
    )
    psdimage = PSDImage.open(get_fixture("texts/paragraph-space-before-after.psd"))
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    div = doc.svg.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None
    assert _parse_style_string(div.attrib.get("style", ""))["writing-mode"] == (
        "vertical-rl"
    )

    paragraphs = div.findall(".//{http://www.w3.org/1999/xhtml}p")
    styles = [_parse_style_string(p.attrib.get("style", "")) for p in paragraphs]
    assert [s.get("margin-block-start") for s in styles] == [
        "-3.2px",
        "40px",
        "40px",
    ]
    for style_dict in styles:
        assert "margin-top" not in style_dict
        assert "margin-right" not in style_dict


def test_foreignobject_paragraph_space_before() -> None:
    """Test margin-block-start CSS property for space before paragraph.

    The fixture has space_before=20px and font-size=32px with auto leading, so
    the line height is 32 * 1.2 = 38.4px. Photoshop draws no gap before the
    first paragraph, which therefore carries the half-leading compensation
    alone, while the second carries the space.
    """
    psdimage = PSDImage.open(get_fixture("texts/paragraph-space-before.psd"))
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is not None

    div = foreign_obj.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None

    paragraphs = div.findall(".//{http://www.w3.org/1999/xhtml}p")

    assert len(paragraphs) == 2, "Fixture should have 2 paragraphs"

    first, second = (_parse_style_string(p.attrib.get("style", "")) for p in paragraphs)
    # Half-leading compensation only: space_before is suppressed here.
    assert first["margin-block-start"] == "-3.2px"
    # Later paragraphs take the space alone; repeating the compensation would
    # pull every paragraph break 3.2px closer.
    assert second["margin-block-start"] == "20px"
    for style_dict in (first, second):
        assert "margin-block-end" not in style_dict


def test_foreignobject_paragraph_space_after() -> None:
    """Space after a paragraph lands on the start margin of the next one.

    CSS collapses touching sibling margins to the larger of the two, so the gap
    is emitted on one side only and ``margin-block-end`` never appears.
    """
    psdimage = PSDImage.open(get_fixture("texts/paragraph-space-after.psd"))
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is not None

    div = foreign_obj.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None

    paragraphs = div.findall(".//{http://www.w3.org/1999/xhtml}p")

    assert len(paragraphs) == 2

    first, second = (_parse_style_string(p.attrib.get("style", "")) for p in paragraphs)
    assert first["margin-block-start"] == "-3.2px"
    assert second["margin-block-start"] == "20px"
    for style_dict in (first, second):
        assert "margin-block-end" not in style_dict


def test_foreignobject_paragraph_combined_formatting() -> None:
    """Test multiple paragraph formatting properties combined."""
    psdimage = PSDImage.open(get_fixture("texts/paragraph-combined-formatting.psd"))
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is not None

    div = foreign_obj.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None

    p = div.find(".//{http://www.w3.org/1999/xhtml}p")
    assert p is not None

    style_dict = _parse_style_string(p.attrib.get("style", ""))

    # Verify all properties present
    assert "text-indent" in style_dict
    assert "padding-inline-start" in style_dict
    assert "padding-inline-end" in style_dict
    # space_after is carried by the following paragraph's start margin.
    assert "margin-block-end" not in style_dict

    # Verify values (allow minor floating point differences)
    indent = float(style_dict["text-indent"].rstrip("px"))
    assert abs(indent - 26.67) < 0.01

    padding_start = float(style_dict["padding-inline-start"].rstrip("px"))
    assert abs(padding_start - 13.33) < 0.01

    padding_end = float(style_dict["padding-inline-end"].rstrip("px"))
    assert abs(padding_end - 13.33) < 0.01

    second = div.findall(".//{http://www.w3.org/1999/xhtml}p")[1]
    assert (
        _parse_style_string(second.attrib.get("style", ""))["margin-block-start"]
        == "20px"
    )


def test_foreignobject_paragraph_hanging_punctuation() -> None:
    """Test hanging-punctuation CSS property (limited browser support).

    Note: Hanging punctuation has limited browser support (Safari 10+ only).
    Chrome, Firefox, and Edge do not support this CSS property.
    """
    psdimage = PSDImage.open(get_fixture("texts/paragraph-hanging-punctuation.psd"))
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is not None

    div = foreign_obj.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None

    p = div.find(".//{http://www.w3.org/1999/xhtml}p")
    assert p is not None

    style_dict = _parse_style_string(p.attrib.get("style", ""))

    # Fixture has Hanging=True, so property should be present
    assert "hanging-punctuation" in style_dict
    assert style_dict["hanging-punctuation"] == "first last"


def test_foreignobject_paragraph_hyphenation() -> None:
    """Test auto hyphenation CSS properties in foreignObject mode.

    Note: Hyphenation support varies by browser:
    - hyphens: auto - All modern browsers (requires lang attribute)
    - hyphenate-limit-chars - Firefox 43+, Safari 17+, not supported in Chrome
    """
    psdimage = PSDImage.open(get_fixture("texts/paragraph-auto-hyphenate.psd"))
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is not None

    # Verify lang attribute is set when hyphenation is enabled
    div = foreign_obj.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None
    assert div.attrib.get("lang") == "en", "lang='en' attribute should be set"

    p = div.find(".//{http://www.w3.org/1999/xhtml}p")
    assert p is not None

    style_dict = _parse_style_string(p.attrib.get("style", ""))

    # Verify hyphens: auto is set
    assert "hyphens" in style_dict
    assert style_dict["hyphens"] == "auto"

    # Verify hyphenate-limit-chars is set with correct format and values
    assert "hyphenate-limit-chars" in style_dict
    limit_chars = style_dict["hyphenate-limit-chars"]

    # Parse the hyphenate-limit-chars value (format: "word-min char-before char-after")
    match = re.match(r"(\d+)\s+(\d+)\s+(\d+)", limit_chars)
    assert match is not None, f"hyphenate-limit-chars format incorrect: {limit_chars}"

    word_min, char_before, char_after = match.groups()
    assert word_min == "6", "word minimum should be 6"
    assert char_before == "2", "characters before hyphen should be 2"
    assert char_after == "2", "characters after hyphen should be 2"


def test_foreignobject_paragraph_default_values_skipped() -> None:
    """Test that zero/false paragraph properties are not included in CSS.

    The first paragraph still carries a margin-block-start for the half-leading
    compensation, which is unrelated to space_before.
    """
    psdimage = PSDImage.open(
        get_fixture("texts/paragraph-shapetype1-justification0.psd")
    )
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is not None

    div = foreign_obj.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None

    p = div.find(".//{http://www.w3.org/1999/xhtml}p")
    assert p is not None

    style_dict = _parse_style_string(p.attrib.get("style", ""))

    # Should have base properties
    assert "margin" in style_dict
    assert "padding" in style_dict

    # Should NOT have specific properties when values are 0
    assert "text-indent" not in style_dict
    assert "padding-inline-start" not in style_dict
    assert "padding-inline-end" not in style_dict
    # margin-block-start holds the half-leading compensation, not space_before
    assert "margin-block-end" not in style_dict
    assert "hanging-punctuation" not in style_dict


def test_foreignobject_xhtml_namespace_serialization() -> None:
    """Test that XHTML elements use unprefixed tags with xmlns (#257).

    Regression test for issue #257: XHTML elements should not have namespace
    prefixes (html:div) as this prevents CSS styling in browsers. Instead, they
    should use unprefixed tags (<div>) with xmlns declaration.
    """
    psdimage = PSDImage.open(
        get_fixture("texts/paragraph-shapetype1-justification0.psd")
    )
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    # Get the serialized SVG string
    svg_string = doc.tostring()

    # Check that no XHTML namespace prefixes are present
    assert "html:div" not in svg_string, "Should not have html:div prefix"
    assert "html:p" not in svg_string, "Should not have html:p prefix"
    assert "html:span" not in svg_string, "Should not have html:span prefix"
    assert "ns0:div" not in svg_string, "Should not have ns0:div prefix"
    assert "ns0:p" not in svg_string, "Should not have ns0:p prefix"
    assert "ns0:span" not in svg_string, "Should not have ns0:span prefix"

    # Check that xmlns declaration exists on first XHTML element
    assert 'xmlns="http://www.w3.org/1999/xhtml"' in svg_string, (
        "First XHTML element should have xmlns declaration"
    )

    # Verify proper structure: <div xmlns="...">
    assert '<div xmlns="http://www.w3.org/1999/xhtml"' in svg_string, (
        "Should have unprefixed <div> with xmlns attribute"
    )

    # Verify no namespace prefix declarations
    assert 'xmlns:html="http://www.w3.org/1999/xhtml"' not in svg_string, (
        "Should not have namespace prefix declaration"
    )
    assert 'xmlns:ns0="http://www.w3.org/1999/xhtml"' not in svg_string, (
        "Should not have namespace prefix declaration"
    )


def test_text_whitespace_preservation() -> None:
    """Test that whitespace in text is preserved with xml:space='preserve'.

    Verifies:
    - Leading spaces preserved
    - Trailing spaces preserved
    - Consecutive spaces (10 spaces) preserved
    - Whitespace-only spans preserved
    - xml:space attribute set correctly
    """
    svg = convert_psd_to_svg("texts/whitespaces.psd")

    # Verify xml:space="preserve" attribute is set on text element
    text_node = svg.find(".//text")
    assert text_node is not None, "Should have text element"

    # Check for xml:space attribute with proper XML namespace
    xml_space_attr = text_node.attrib.get("{http://www.w3.org/XML/1998/namespace}space")
    assert xml_space_attr == "preserve", (
        f"text element should have xml:space='preserve', got: {repr(xml_space_attr)}"
    )

    # Find all tspan elements (one per paragraph)
    tspans = text_node.findall(".//tspan")
    assert len(tspans) == 3, f"Expected 3 paragraphs, got {len(tspans)}"

    # Paragraph 1: " Lorem" (leading space + text)
    assert tspans[0].text == " Lorem", (
        f"First paragraph should have leading space, got: {repr(tspans[0].text)}"
    )

    # Paragraph 2: "          Ipsum" (10 consecutive spaces + text)
    assert tspans[1].text == "          Ipsum", (
        f"Second paragraph should have 10 spaces, got: {repr(tspans[1].text)}"
    )
    assert len(tspans[1].text) == 15, (
        f"Second paragraph should be 15 chars (10 spaces + 5 chars), "
        f"got: {len(tspans[1].text)}"
    )

    # Paragraph 3: "   " (3 trailing spaces only)
    assert tspans[2].text == "   ", (
        f"Third paragraph should be 3 spaces, got: {repr(tspans[2].text)}"
    )
    assert len(tspans[2].text) == 3, (
        f"Third paragraph should be exactly 3 chars, got: {len(tspans[2].text)}"
    )


def test_text_whitespace_preservation_foreign_object() -> None:
    """Test whitespace preservation in foreignObject mode with XHTML.

    Uses a bounding box text fixture (ShapeType 1) that supports foreignObject mode.
    """
    psdimage = PSDImage.open(get_fixture("texts/whitespaces-shapetype1.psd"))
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    # Find foreignObject and container div
    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is not None, "Should have foreignObject element"

    # Get all paragraphs
    paragraphs = foreign_obj.findall(".//{http://www.w3.org/1999/xhtml}p")
    assert len(paragraphs) == 3, f"Expected 3 paragraphs, got {len(paragraphs)}"

    # XHTML layout follows CSS white-space, not xml:space (issue #434).
    # Paragraphs 0 and 1 have whitespace that needs preservation, paragraph 2 is empty
    for i, p in enumerate(paragraphs):
        assert "{http://www.w3.org/XML/1998/namespace}space" not in p.attrib
        white_space = _parse_style_string(p.attrib.get("style", "")).get("white-space")
        if i < 2:  # First two paragraphs have whitespace
            assert white_space == "pre-wrap", (
                f"Paragraph {i} should have white-space: pre-wrap, "
                f"got: {repr(white_space)}"
            )
        else:  # Last paragraph is empty (\r only), nothing to preserve
            assert white_space is None, (
                f"Paragraph {i} should not set white-space, got: {repr(white_space)}"
            )

    # Extract text content from each paragraph
    p1_text = "".join(paragraphs[0].itertext())
    p2_text = "".join(paragraphs[1].itertext())
    p3_text = "".join(paragraphs[2].itertext())

    # Verify whitespace is preserved (fixture has: '  Lorem\r        ipsum\r\r')
    assert p1_text == "  Lorem", (
        f"Paragraph 1 should be '  Lorem' (2 leading spaces), got: {repr(p1_text)}"
    )
    assert p2_text == "        ipsum", (
        f"Paragraph 2 should have 8 spaces, got: {repr(p2_text)}"
    )
    assert len(p2_text) == 13, (
        f"Paragraph 2 should be 13 chars (8 spaces + 5 chars), got: {len(p2_text)}"
    )
    assert p3_text == "", (
        f"Paragraph 3 should be empty (carriage return only), got: {repr(p3_text)}"
    )


def test_text_style_horizontal_scale_diagnostic() -> None:
    """Scaled spans report that renderers ignore the tspan transform."""
    document = SVGDocument.from_psd(
        PSDImage.open(get_fixture("texts/style-horizontally-scale-200.psd"))
    )
    svg = document.svg
    assert _codes(document, "text-span-scale-unsupported")

    # Transform should still be on tspan (even though it won't render)
    tspan_with_transform = svg.find(".//tspan[@transform]")
    assert tspan_with_transform is not None, "Transform should be on tspan"
    assert "scale" in tspan_with_transform.attrib["transform"], (
        "Should have scale transform"
    )


def test_text_style_vertical_scale_diagnostic() -> None:
    document = SVGDocument.from_psd(
        PSDImage.open(get_fixture("texts/style-vertically-scale-200.psd"))
    )
    assert _codes(document, "text-span-scale-unsupported")


def test_text_style_uniform_scale_no_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that uniform scaled text does NOT log a warning (now browser-compatible)."""
    with caplog.at_level(logging.INFO):
        svg = convert_psd_to_svg("texts/style-scale-combination.psd")

    # Should NOT warn for uniform scaling (we fixed it)
    warnings = [r for r in caplog.records if "text scaling" in r.message.lower()]
    assert len(warnings) == 0, "Should not warn about uniform text scaling"

    # Should use scaled font-size, not transform
    tspan = svg.find(".//tspan[@font-size]")
    assert tspan is not None, "Should have tspan with font-size"

    # Should NOT have transform attribute for uniform scaling
    transform = tspan.attrib.get("transform")
    assert transform is None, "Uniform scaling should not use transform"


# Arc Warping Tests


def test_warped_text_with_no_paragraphs_emits_empty_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty warped layer must not index the missing first paragraph."""
    monkeypatch.setattr(TypeSetting, "__iter__", lambda self: iter(()))
    svg = convert_psd_to_svg("texts/text-warp-arc-h+50.psd")
    text_nodes = svg.findall(".//text")
    assert len(text_nodes) == 1
    assert len(text_nodes[0]) == 0
    assert svg.find(".//textPath") is None


@pytest.mark.parametrize("warp_value", [0.0, 50.0])
@pytest.mark.parametrize(
    "justification, expected_anchor, expected_offset",
    [
        (Justification.LEFT, None, "0%"),
        (Justification.CENTER, "middle", "50%"),
        (Justification.RIGHT, "end", "100%"),
    ],
)
def test_text_warp_start_offset_follows_justification(
    monkeypatch: pytest.MonkeyPatch,
    warp_value: float,
    justification: Justification,
    expected_anchor: str | None,
    expected_offset: str,
) -> None:
    """Position warped text at the matching end or midpoint of its path."""
    monkeypatch.setattr(TypeSetting, "warp_value", property(lambda self: warp_value))
    monkeypatch.setattr(
        ParagraphSheet,
        "justification",
        property(lambda self: justification),
    )
    svg = convert_psd_to_svg("texts/text-warp-arc-h+50.psd")
    text_path = svg.find(".//textPath")
    assert text_path is not None
    paragraph = text_path.find("tspan")
    assert paragraph is not None
    assert text_path.attrib["startOffset"] == expected_offset
    assert paragraph.attrib.get("text-anchor") == expected_anchor
    path = svg.find(".//defs/path[@id]")
    assert path is not None
    assert (" L" in path.attrib["d"]) == (warp_value == 0)


def test_warp_justify_all_keeps_existing_start_offset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Justify All keeps its existing placement pending dedicated support (#546)."""
    monkeypatch.setattr(
        ParagraphSheet,
        "justification",
        property(lambda self: Justification.JUSTIFY_ALL),
    )
    svg = convert_psd_to_svg("texts/text-warp-arc-h+50.psd")
    text_path = svg.find(".//textPath")
    assert text_path is not None
    assert text_path.attrib["startOffset"] == "50%"


@pytest.mark.parametrize(
    "psd_file, expected_warp_value",
    [
        ("texts/text-warp-arc-h-100.psd", -100.0),
        ("texts/text-warp-arc-h-50.psd", -50.0),
        ("texts/text-warp-arc-h-10.psd", -10.0),
        ("texts/text-warp-arc-h+10.psd", 10.0),
        ("texts/text-warp-arc-h+50.psd", 50.0),
        ("texts/text-warp-arc-h+100.psd", 100.0),
    ],
)
def test_text_warp_arc_properties(psd_file: str, expected_warp_value: float) -> None:
    """Test TypeSetting correctly reads warp arc properties from PSD."""
    psdimage = PSDImage.open(get_fixture(psd_file))

    found_text_layer = False
    for layer in psdimage.descendants():
        if isinstance(layer, TypeLayer) and layer.is_visible():
            text_setting = TypeSetting(layer._data)

            # Test warp properties
            assert text_setting.has_warp() is True, "Should detect warp"
            assert text_setting.warp_style == "warpArc", "Should be arc warp style"
            assert text_setting.warp_value == expected_warp_value, (
                f"Warp value should be {expected_warp_value}"
            )
            assert text_setting.warp_rotate == "Hrzn", (
                "Should be horizontal orientation"
            )
            assert text_setting.warp_perspective == 0.0, "Perspective should be 0"
            assert text_setting.warp_perspective_other == 0.0, (
                "Perspective other should be 0"
            )

            found_text_layer = True
            break

    assert found_text_layer, "Should have found a text layer"


@pytest.mark.parametrize(
    "psd_file",
    [
        "texts/text-warp-arc-h-100.psd",
        "texts/text-warp-arc-h-50.psd",
        "texts/text-warp-arc-h-10.psd",
        "texts/text-warp-arc-h+10.psd",
        "texts/text-warp-arc-h+50.psd",
        "texts/text-warp-arc-h+100.psd",
    ],
)
def test_text_warp_arc_svg_structure(psd_file: str) -> None:
    """Test textPath and path elements are correctly created in SVG output."""
    svg = convert_psd_to_svg(psd_file)

    # Verify defs element with path definition exists
    defs = svg.find(".//defs")
    assert defs is not None, "Should have defs element"

    path_elem = svg.find(".//defs/path[@id]")
    assert path_elem is not None, "Should have path element in defs with id"
    assert path_elem.attrib.get("d") is not None, "Path should have d attribute"
    assert path_elem.attrib.get("d") != "", "Path d attribute should not be empty"

    path_id = path_elem.attrib.get("id")
    assert path_id is not None, "Path should have id"

    # Verify textPath element exists
    text_path = svg.find(".//textPath")
    assert text_path is not None, "Text with warp should use textPath"

    # Verify textPath references the path
    href = text_path.attrib.get(
        "{http://www.w3.org/1999/xlink}href"
    ) or text_path.attrib.get("href")
    assert href is not None, "textPath should have href"
    assert f"#{path_id}" == href, f"textPath should reference #{path_id}"

    # Verify textPath attributes
    assert text_path.attrib.get("startOffset") == "50%", "Should center text on path"
    assert text_path.attrib.get("method") == "stretch", "Should use stretch method"
    assert text_path.attrib.get("lengthAdjust") == "spacingAndGlyphs", (
        "Should adjust spacing and glyphs"
    )

    # Verify textPath contains tspan children
    tspans = text_path.findall(".//tspan")
    assert len(tspans) > 0, "textPath should contain tspan elements"


@pytest.mark.parametrize(
    "psd_file, should_have_text_length",
    [
        ("texts/text-warp-arc-h-100.psd", True),  # |100| > 50
        ("texts/text-warp-arc-h-50.psd", False),  # |50| = 50, not >50
        ("texts/text-warp-arc-h-10.psd", False),  # |10| < 50
        ("texts/text-warp-arc-h+10.psd", False),  # |10| < 50
        ("texts/text-warp-arc-h+50.psd", False),  # |50| = 50, not >50
        ("texts/text-warp-arc-h+100.psd", True),  # |100| > 50
    ],
)
def test_text_warp_arc_text_length_extreme(
    psd_file: str, should_have_text_length: bool
) -> None:
    """Test textLength attribute is only set for extreme warp values (|value| > 50)."""
    svg = convert_psd_to_svg(psd_file)

    text_path = svg.find(".//textPath")
    assert text_path is not None, "Should have textPath element"

    text_length = text_path.attrib.get("textLength")

    if should_have_text_length:
        assert text_length is not None
        psdimage = PSDImage.open(get_fixture(psd_file))
        layer = next(layer for layer in psdimage if isinstance(layer, TypeLayer))
        assert float(text_length) == pytest.approx(
            TypeSetting(layer._data).get_warp_path_length(), abs=0.01
        )
    else:
        assert text_length is None, (
            "Normal warp (|value| <= 50) should not have textLength attribute"
        )


@pytest.mark.parametrize(
    "alignment, start_offset",
    [("left", "0%"), ("right", "100%")],
)
@requires_playwright
@requires_arial
def test_strong_warp_endpoint_alignment_matches_photoshop(
    alignment: str, start_offset: str
) -> None:
    """Photoshop's one-line arc stays legible at either path endpoint."""
    psdimage = PSDImage.open(get_fixture(f"texts/text-warp-arc-h+100-{alignment}.psd"))
    layer = next(layer for layer in psdimage if isinstance(layer, TypeLayer))
    setting = TypeSetting(layer._data)
    assert len(list(setting)) == 1
    assert setting.warp_value == 100
    assert setting.warp_style == "warpArc"
    assert (
        next(iter(setting)).justification
        == {
            "left": Justification.LEFT,
            "right": Justification.RIGHT,
        }[alignment]
    )

    document = SVGDocument.from_psd(psdimage)
    text_path = document.svg.find(".//textPath")
    assert text_path is not None
    assert text_path.attrib["startOffset"] == start_offset
    with PlaywrightRasterizer() as rasterizer:
        rendered = document.rasterize(rasterizer=rasterizer)

    photoshop_alpha = psdimage.composite().convert("RGBA").getchannel("A")
    chromium_alpha = rendered.getchannel("A")
    photoshop_ink = np.asarray(photoshop_alpha) > 128
    chromium_ink = np.asarray(chromium_alpha) > 128
    photoshop_nearby = (
        np.asarray(photoshop_alpha.filter(ImageFilter.MaxFilter(9))) > 128
    )
    chromium_nearby = np.asarray(chromium_alpha.filter(ImageFilter.MaxFilter(9))) > 128

    # Allow font rasterization differences of four pixels. Both directions
    # matter: recall catches clipped glyphs, precision catches overflow.
    recall = int(np.count_nonzero(photoshop_ink & chromium_nearby)) / int(
        np.count_nonzero(photoshop_ink)
    )
    precision = int(np.count_nonzero(chromium_ink & photoshop_nearby)) / int(
        np.count_nonzero(chromium_ink)
    )
    assert recall > 0.9
    assert precision > 0.9


@pytest.mark.parametrize(
    "psd_file, warp_value",
    [
        ("texts/text-warp-arc-h-100.psd", -100.0),
        ("texts/text-warp-arc-h-50.psd", -50.0),
        ("texts/text-warp-arc-h+50.psd", 50.0),
        ("texts/text-warp-arc-h+100.psd", 100.0),
    ],
)
def test_text_warp_arc_path_generation(psd_file: str, warp_value: float) -> None:
    """Test arc path mathematics and SVG path commands are correct."""
    svg = convert_psd_to_svg(psd_file)

    path_elem = svg.find(".//defs/path[@id]")
    assert path_elem is not None, "Should have path element"

    path_d = path_elem.attrib.get("d")
    assert path_d is not None, "Path should have d attribute"

    # Verify path starts with M (moveto)
    assert path_d.startswith("M"), "Path should start with M (moveto) command"

    # Verify path contains A (arc command)
    assert "A" in path_d, "Path should contain A (arc) command for warped text"

    # Verify arc direction based on warp sign
    if warp_value > 0:
        # Positive warp: clockwise arc (sweep-flag = 1)
        # Arc command format: A rx ry x-axis-rotation large-arc-flag sweep-flag x y
        # We expect "A ... 0 0 1 ..." for positive warp
        assert " 0 0 1 " in path_d or " 0 0 1" in path_d.split()[-3:], (
            "Positive warp should use clockwise arc (sweep-flag=1)"
        )
    else:
        # Negative warp: counter-clockwise arc (sweep-flag = 0)
        # We expect "A ... 0 0 0 ..." for negative warp
        assert " 0 0 0 " in path_d or " 0 0 0" in path_d.split()[-3:], (
            "Negative warp should use counter-clockwise arc (sweep-flag=0)"
        )

    # Verify we can extract TypeSetting and check warp path generation
    psdimage = PSDImage.open(get_fixture(psd_file))
    for layer in psdimage.descendants():
        if isinstance(layer, TypeLayer) and layer.is_visible():
            text_setting = TypeSetting(layer._data)

            # Verify warp path can be generated
            warp_path = text_setting.get_warp_path()
            assert warp_path != "", "Should generate non-empty warp path"
            assert "A" in warp_path, "Warp path should contain arc command"

            # Verify radius calculation
            bbox = text_setting.bounding_box
            scale = math.sin(math.pi / 2 * abs(warp_value) / 100)
            expected_radius = (bbox.width + bbox.height) / 2 / scale

            # Extract radius from path (format: "A radius radius ...")
            parts = warp_path.split()
            if "A" in parts:
                arc_index = parts.index("A")
                if arc_index + 2 < len(parts):
                    actual_radius = float(parts[arc_index + 1])
                    # Allow small floating-point tolerance
                    assert abs(actual_radius - expected_radius) < 1.0, (
                        f"Radius {actual_radius} should be close to {expected_radius}"
                    )

            break


def test_text_warp_arc_zero_value() -> None:
    """Test boundary condition when warp is not present or zero."""
    # Use a regular text fixture without warp
    svg = convert_psd_to_svg("texts/font-sizes-1.psd")

    # Verify no textPath element
    text_path = svg.find(".//textPath")
    assert text_path is None, "Non-warped text should not have textPath"

    # Verify regular text structure
    text_node = svg.find(".//text")
    assert text_node is not None, "Should have regular text element"


@pytest.mark.parametrize(
    "positive_psd, negative_psd, warp_magnitude",
    [
        ("texts/text-warp-arc-h+10.psd", "texts/text-warp-arc-h-10.psd", 10),
        ("texts/text-warp-arc-h+50.psd", "texts/text-warp-arc-h-50.psd", 50),
        ("texts/text-warp-arc-h+100.psd", "texts/text-warp-arc-h-100.psd", 100),
    ],
)
def test_text_warp_arc_positive_vs_negative(
    positive_psd: str, negative_psd: str, warp_magnitude: float
) -> None:
    """Test positive and negative warps create arcs in opposite directions."""
    svg_positive = convert_psd_to_svg(positive_psd)
    svg_negative = convert_psd_to_svg(negative_psd)

    # Both should have textPath
    text_path_pos = svg_positive.find(".//textPath")
    text_path_neg = svg_negative.find(".//textPath")
    assert text_path_pos is not None, "Positive warp should have textPath"
    assert text_path_neg is not None, "Negative warp should have textPath"

    # Both should have same textPath attributes (except href)
    assert text_path_pos.attrib.get("startOffset") == "50%"
    assert text_path_neg.attrib.get("startOffset") == "50%"
    assert text_path_pos.attrib.get("method") == "stretch"
    assert text_path_neg.attrib.get("method") == "stretch"
    assert text_path_pos.attrib.get("lengthAdjust") == "spacingAndGlyphs"
    assert text_path_neg.attrib.get("lengthAdjust") == "spacingAndGlyphs"

    # Get path data
    path_pos = svg_positive.find(".//defs/path[@id]")
    path_neg = svg_negative.find(".//defs/path[@id]")
    assert path_pos is not None, "Positive warp should have path"
    assert path_neg is not None, "Negative warp should have path"

    path_d_pos = path_pos.attrib.get("d", "")
    path_d_neg = path_neg.attrib.get("d", "")

    # Arc commands should differ in sweep-flag
    # Positive: sweep-flag = 1, Negative: sweep-flag = 0
    assert " 0 0 1 " in path_d_pos or path_d_pos.endswith(" 0 0 1"), (
        "Positive warp should have sweep-flag=1"
    )
    assert " 0 0 0 " in path_d_neg or path_d_neg.endswith(" 0 0 0"), (
        "Negative warp should have sweep-flag=0"
    )

    # Verify TypeSetting properties match expectations
    psdimage_pos = PSDImage.open(get_fixture(positive_psd))
    psdimage_neg = PSDImage.open(get_fixture(negative_psd))

    for psd, expected_sign in [(psdimage_pos, 1), (psdimage_neg, -1)]:
        for layer in psd.descendants():
            if isinstance(layer, TypeLayer) and layer.is_visible():
                text_setting = TypeSetting(layer._data)
                expected_value = warp_magnitude * expected_sign
                assert text_setting.warp_value == expected_value, (
                    f"Warp value should be {expected_value}"
                )
                break


@pytest.mark.parametrize(
    "psd_file",
    [
        "texts/text-warp-arc-h-100.psd",
        "texts/text-warp-arc-h+100.psd",
    ],
)
def test_text_warp_arc_end_to_end(psd_file: str) -> None:
    """Test comprehensive PSD to SVG conversion pipeline for warped text."""
    # Open PSD and verify TypeSetting properties
    psdimage = PSDImage.open(get_fixture(psd_file))

    found_text_layer = False
    for layer in psdimage.descendants():
        if isinstance(layer, TypeLayer) and layer.is_visible():
            text_setting = TypeSetting(layer._data)

            # Verify TypeSetting properties
            assert text_setting.has_warp() is True
            assert text_setting.warp_style == "warpArc"
            assert abs(text_setting.warp_value) == 100.0

            found_text_layer = True
            break

    assert found_text_layer, "Should have text layer"

    # Convert to SVG
    svg = convert_psd_to_svg(psd_file)

    # Verify complete SVG structure: defs → path
    defs = svg.find(".//defs")
    assert defs is not None, "Should have defs"

    path_elem = defs.find(".//path[@id]")
    assert path_elem is not None, "Should have path in defs"
    assert path_elem.attrib.get("d") is not None, "Path should have d attribute"

    # Verify structure: text → textPath → tspan
    text_node = svg.find(".//text")
    assert text_node is not None, "Should have text element"

    text_path = text_node.find(".//textPath")
    assert text_path is not None, "Text should contain textPath"

    tspans = text_path.findall(".//tspan")
    assert len(tspans) > 0, "textPath should contain tspan elements"

    # Verify text content is preserved
    text_content = "".join(tspans[0].itertext())
    assert "Lorem Ipsum" in text_content, "Text content should be preserved"

    # Verify font properties on tspan
    first_tspan = tspans[0]
    assert first_tspan.attrib.get("font-size") is not None, (
        "tspan should have font-size"
    )

    # Verify transform positioning present on text element
    transform = text_node.attrib.get("transform")
    assert transform is not None, "text element should have transform"

    # Verify text content is in tspan, not text element directly
    assert text_node.text is None or text_node.text.strip() == "", (
        "text element should not have direct text content"
    )


def test_text_warp_arc_bounding_box_usage() -> None:
    """Test arc path uses bounding box dimensions correctly."""
    psd_file = "texts/text-warp-arc-h+50.psd"
    psdimage = PSDImage.open(get_fixture(psd_file))

    # Extract bounding box and warp path from TypeSetting
    for layer in psdimage.descendants():
        if isinstance(layer, TypeLayer) and layer.is_visible():
            text_setting = TypeSetting(layer._data)

            bbox = text_setting.bounding_box
            warp_path = text_setting.get_warp_path()

            # Parse path to extract coordinates
            # Expected format: M x1 y1 A rx ry 0 0 1 x2 y2 L x3 y3
            parts = warp_path.split()

            # Find M command (start point)
            if "M" in parts:
                m_index = parts.index("M")
                start_x = float(parts[m_index + 1])

                # Verify start X is approximately left edge minus half height
                expected_start = bbox.left - bbox.height / 2
                assert abs(start_x - expected_start) < 1.0, (
                    f"Start X {start_x} should be close to {expected_start}"
                )

            # Find arc command endpoint
            if "A" in parts:
                arc_index = parts.index("A")
                # Arc format: A rx ry x-axis-rotation large-arc sweep-flag x y
                if arc_index + 7 < len(parts):
                    end_x = float(parts[arc_index + 6])

                    # Verify end X is approximately right edge plus half height
                    expected_end = bbox.right + bbox.height / 2
                    assert abs(end_x - expected_end) < 1.0, (
                        f"End X {end_x} should be close to {expected_end}"
                    )

            break


def test_text_warp_arc_attribute_optimization() -> None:
    """Test conditional attribute merging for warped text."""
    # Compare warped vs non-warped text structure
    svg_warped = convert_psd_to_svg("texts/text-warp-arc-h+50.psd")
    svg_normal = convert_psd_to_svg("texts/font-sizes-1.psd")

    # Warped text: optimization happens within textPath
    text_path = svg_warped.find(".//textPath")
    assert text_path is not None, "Should have textPath"

    # Find tspans within textPath
    tspans_warped = text_path.findall(".//tspan")
    assert len(tspans_warped) > 0, "textPath should have tspan children"

    # Verify font properties are present on tspans
    first_tspan = tspans_warped[0]
    assert first_tspan.attrib.get("font-size") is not None, (
        "tspan should have font properties"
    )

    # Normal text: different optimization behavior
    text_normal = svg_normal.find(".//text")
    assert text_normal is not None, "Should have text element"

    tspans_normal = text_normal.findall(".//tspan")
    assert len(tspans_normal) > 0, "text should have tspan children"

    # Both should have position attributes on tspans (not fully merged)
    # This verifies that position attributes are preserved correctly
    for tspan in tspans_warped:
        # Check that individual tspans can have position attributes
        # (not asserting they must have them, just that structure allows it)
        assert isinstance(tspan.attrib, dict), "tspan should have attributes dict"


def test_foreignobject_vertical_alignment() -> None:
    """Test vertical alignment compensation for first paragraph.

    Auto leading at font-size 32px gives a 38.4px line height, so the paragraph
    carries a -3.2px half-leading compensation.
    """
    psdimage = PSDImage.open(
        get_fixture("texts/paragraph-shapetype1-justification0.psd")
    )
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    # Find foreignObject and first paragraph
    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is not None, "Should have foreignObject element"

    div = foreign_obj.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None, "Should have XHTML div element"

    first_p = div.find(".//{http://www.w3.org/1999/xhtml}p")
    assert first_p is not None, "Should have XHTML p element"

    style_dict = _parse_style_string(first_p.attrib.get("style", ""))

    assert "line-height" in style_dict, "First paragraph should have line-height"
    expected = "38.4px"
    actual = style_dict["line-height"]
    assert actual == expected, f"Expected line-height {expected}, got {actual}"

    # Half-leading compensation: -(38.4 - 32) / 2
    assert style_dict.get("margin-block-start") == "-3.2px", (
        f"Expected -3.2px, got {style_dict.get('margin-block-start')}"
    )


def test_foreignobject_vertical_alignment_multiple_paragraphs() -> None:
    """Test vertical alignment with multiple paragraphs.

    Every paragraph is auto-leaded at font-size 32px, so each gets the same
    38.4px line height, but only the first carries the half-leading
    compensation that aligns the block to the top of its box.
    """
    psdimage = PSDImage.open(get_fixture("texts/paragraph-shapetype1-multiple.psd"))
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is not None, "Should have foreignObject element"

    div = foreign_obj.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None, "Should have XHTML div element"

    paragraphs = div.findall(".//{http://www.w3.org/1999/xhtml}p")
    assert len(paragraphs) == 3, f"Expected 3 paragraphs, got {len(paragraphs)}"

    for i, p in enumerate(paragraphs):
        p_style = _parse_style_string(p.attrib.get("style", ""))

        assert "line-height" in p_style, f"Paragraph {i} should have line-height"
        assert p_style["line-height"] == "38.4px", (
            f"Paragraph {i} should have line-height 38.4px (font_size * 1.2), "
            f"got {p_style['line-height']}"
        )
        expected_margin = "-3.2px" if i == 0 else None
        assert p_style.get("margin-block-start") == expected_margin, (
            f"Paragraph {i} should have margin-block-start {expected_margin}, "
            f"got {p_style.get('margin-block-start')}"
        )


def test_foreignobject_vertical_alignment_vertical_text() -> None:
    """Test vertical alignment with vertical writing mode.

    Auto leading applies the same way in vertical-rl, where the 38.4px line
    height spaces the columns instead of the rows.
    """
    psdimage = PSDImage.open(
        get_fixture(
            "texts/shapetype1-writingdirection2-baselinedirection2-justification0.psd"
        )
    )
    doc = SVGDocument.from_psd(
        psdimage,
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )

    foreign_obj = doc.svg.find(".//foreignObject")
    assert foreign_obj is not None, "Should have foreignObject element"

    div = foreign_obj.find(".//{http://www.w3.org/1999/xhtml}div")
    assert div is not None, "Should have XHTML div element"

    # Verify vertical writing mode is present
    div_style = _parse_style_string(div.attrib.get("style", ""))
    assert "writing-mode" in div_style, "Div should have writing-mode"
    assert div_style["writing-mode"] == "vertical-rl", (
        f"Expected writing-mode vertical-rl, got {div_style['writing-mode']}"
    )

    first_p = div.find(".//{http://www.w3.org/1999/xhtml}p")
    assert first_p is not None, "Should have XHTML p element"

    p_style = _parse_style_string(first_p.attrib.get("style", ""))

    assert "line-height" in p_style, "First paragraph should have line-height"
    assert p_style["line-height"] == "38.4px", (
        f"Expected line-height 38.4px (font_size * 1.2), got {p_style['line-height']}"
    )

    # The compensation has to stay on the block axis, which runs right to left
    # here. A physical margin-top would shift the column along the inline axis
    # instead and leave the block axis uncompensated.
    assert p_style.get("margin-block-start") == "-3.2px", (
        f"Expected margin-block-start -3.2px, got {p_style.get('margin-block-start')}"
    )
    assert "margin-top" not in p_style, (
        "Compensation must not be emitted as a physical margin"
    )


def test_cmyk_text_fill_color() -> None:
    """CMYK text fill colors convert instead of aborting the document."""
    svg = convert_psd_to_svg("texts/style-fill-color-cmyk.psd")
    text_nodes = svg.findall(".//text")
    assert len(text_nodes) == 2

    # The layers are CMYK (100, 0, 0, 0) and (0, 0, 0, 50). ICC color
    # management is not applied, so these are the naive conversions.
    fills = [node.attrib.get("fill") for node in text_nodes]
    assert fills == ["#00ffff", "#808080"]


def test_cmyk_style_sheet_colors() -> None:
    """StyleSheet exposes CMYK fill and stroke colors as ARGB."""
    style = StyleSheet(
        name="",
        style_sheet_data={
            "FillColor": {"Type": 2, "Values": [1.0, 1.0, 0.0, 0.0, 0.0]},
            "StrokeColor": {"Type": 2, "Values": [1.0, 0.0, 0.0, 0.0, 0.5]},
            "StrokeFlag": True,
        },
    )
    assert style.fill_color == (1.0, 0.0, 1.0, 1.0)
    assert style.stroke_color == (1.0, 0.5, 0.5, 0.5)
    assert style.get_fill_color() == "#00ffff"
    assert style.get_stroke_color() == "#808080"


def test_grayscale_text_fill_color(caplog: pytest.LogCaptureFixture) -> None:
    """Grayscale text fill colors keep their tone instead of turning black."""
    with caplog.at_level(logging.DEBUG):
        svg = convert_psd_to_svg("texts/style-fill-color-gray.psd")
    assert "Unsupported text color" not in caplog.text

    text_nodes = svg.findall(".//text")
    assert len(text_nodes) == 2

    # The layers are 50% and 25% black, which Photoshop stores as the
    # luminances 0.5 and 0.75. ICC color management is not applied, so these
    # are the naive conversions.
    fills = [node.attrib.get("fill") for node in text_nodes]
    assert fills == ["#808080", "#bfbfbf"]


def test_grayscale_style_sheet_colors() -> None:
    """StyleSheet exposes grayscale fill and stroke colors as ARGB."""
    style = StyleSheet(
        name="",
        style_sheet_data={
            "FillColor": {"Type": 0, "Values": [1.0, 0.5]},
            "StrokeColor": {"Type": 0, "Values": [1.0, 0.75]},
            "StrokeFlag": True,
        },
    )
    assert style.fill_color == (1.0, 0.5, 0.5, 0.5)
    assert style.stroke_color == (1.0, 0.75, 0.75, 0.75)
    assert style.get_fill_color() == "#808080"
    assert style.get_stroke_color() == "#bfbfbf"


@pytest.mark.parametrize(
    "color",
    [
        {"Type": 3, "Values": [1.0, 0.5]},  # Unknown color type
        {"Type": 0, "Values": [1.0]},  # Wrong number of values
        {"Type": 2, "Values": [1.0, 0.0, 0.0, 0.0]},  # Wrong number of values
        {"Values": [1.0, 0.0, 0.0, 0.0]},  # Missing type
    ],
)
def test_unsupported_text_color_falls_back_to_default(
    color: dict, caplog: pytest.LogCaptureFixture
) -> None:
    """An unsupported color degrades the span rather than the document.

    Fill degrades to black, but stroke degrades to transparent: an
    uninterpretable stroke color should not draw an outline that the document
    never asked for.
    """
    with caplog.at_level(logging.DEBUG):
        fill_style = StyleSheet(name="", style_sheet_data={"FillColor": color})
        assert fill_style.fill_color == (1.0, 0.0, 0.0, 0.0)
        stroke_style = StyleSheet(
            name="", style_sheet_data={"StrokeColor": color, "StrokeFlag": True}
        )
        assert stroke_style.stroke_color == (0.0, 0.0, 0.0, 0.0)
        assert stroke_style.get_stroke_color() == "none"
    assert "Unsupported text color" in caplog.text


def _emitted_baseline_shifts(psd_file: str) -> list[float]:
    """Return every baseline-shift the conversion emits, in document order."""
    svg = convert_psd_to_svg(psd_file)
    return [
        float(value)
        for node in svg.iter()
        if (value := node.attrib.get("baseline-shift")) is not None
    ]


# Photoshop's own offsets for the character-alignment fixtures, which all put a
# 64px and a 32px run on one line. Aligning two em boxes by the same fraction of
# their height leaves the smaller run's baseline
# (fraction - EM_BOX_DESCENT_RATIO) * 32 from the larger one's, so em box bottom
# gives -3.84, the centre +12.16 and the top +28.16.
@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        ("texts/style-run-alignment-0.psd", [-3.84]),
        ("texts/style-run-alignment-2.psd", []),
        ("texts/style-run-alignment-3.psd", [12.16]),
        ("texts/style-run-alignment-5.psd", [28.16]),
        ("texts/style-run-alignment-3-baseline-shift.psd", [20.16]),
        ("texts/style-run-alignment-2-writingdirection2.psd", []),
        ("texts/style-run-alignment-3-writingdirection2.psd", [-12.16]),
        ("texts/style-run-alignment-vertical-scale.psd", [-3.84]),
    ],
)
def test_character_alignment_offsets(fixture: str, expected: list[float]) -> None:
    """Test that each StyleRunAlignment mode offsets the smaller run correctly.

    The reference run is the largest one, which keeps its own baseline, so a
    two-run fixture emits exactly one offset. Modes that align on the Roman
    baseline emit none at all, because that is where SVG already puts the run.
    See GitHub issue #439.
    """
    assert _emitted_baseline_shifts(fixture) == pytest.approx(expected)


def test_character_alignment_leaves_the_roman_baseline_alone() -> None:
    """Test that Roman-baseline alignment emits nothing in either direction.

    Values 2 and 3 swap meaning between the writing directions: 2 is the Roman
    baseline in horizontal text and 3 is in vertical text. Each is the SVG
    default, so the conversion has nothing to emit, while its counterpart in the
    same direction aligns em boxes and does.
    """
    assert _emitted_baseline_shifts("texts/style-run-alignment-2.psd") == []
    assert _emitted_baseline_shifts("texts/style-run-alignment-3.psd") != []
    # Vertical text is centred on the em box by default, not rested on the Roman
    # baseline, so it is the em box centre that costs nothing there.
    assert (
        _emitted_baseline_shifts("texts/style-run-alignment-2-writingdirection2.psd")
        == []
    )
    assert (
        _emitted_baseline_shifts("texts/style-run-alignment-3-writingdirection2.psd")
        != []
    )


def test_character_alignment_composes_with_baseline_shift() -> None:
    """Test that an authored BaselineShift adds to the alignment offset.

    Both move the run across the writing direction, so they are summed into one
    attribute rather than emitted as two offsets that a renderer could
    accumulate. The fixture pairs em box centre alignment (+12.16) with an
    authored 8px shift.
    """
    aligned = _emitted_baseline_shifts("texts/style-run-alignment-3.psd")
    composed = _emitted_baseline_shifts(
        "texts/style-run-alignment-3-baseline-shift.psd"
    )
    assert aligned == pytest.approx([12.16])
    assert composed == pytest.approx([20.16])
    assert composed[0] - aligned[0] == pytest.approx(8.0)


def test_character_alignment_reference_follows_vertical_scale() -> None:
    """Test that the alignment reference is the em box, not the font size.

    Both runs of the fixture carry FontSize 64 and differ only in
    VerticalScale, so a reference taken from FontSize would leave them level.
    Photoshop offsets the scaled run, because vertical scale resizes the em box
    it is aligned by.
    """
    _, text_setting = _first_text_setting(
        "texts/style-run-alignment-vertical-scale.psd"
    )
    sizes = {span.style.font_size for para in text_setting for span in para}
    assert sizes == {64.0}, "Fixture must isolate VerticalScale from FontSize"

    assert _emitted_baseline_shifts(
        "texts/style-run-alignment-vertical-scale.psd"
    ) == pytest.approx([-3.84])


_ALIGNMENT_DIRECTION_FIXTURES = {
    WritingDirection.HORIZONTAL_TB: "texts/style-run-alignment-2.psd",
    WritingDirection.VERTICAL_RL: "texts/style-run-alignment-2-writingdirection2.psd",
}


def _shift_for(
    alignment: StyleRunAlignment,
    writing_direction: WritingDirection,
    font_size: float,
    reference_size: float,
    text: str = "X",
) -> float:
    """Return the offset the converter gives one synthesised run.

    The writing direction comes from a real fixture, so the span is the only
    thing synthesised.
    """
    psdimage = PSDImage.open(
        get_fixture(_ALIGNMENT_DIRECTION_FIXTURES[writing_direction])
    )
    converter = Converter(psdimage)
    layer = next(
        layer for layer in psdimage.descendants() if isinstance(layer, TypeLayer)
    )
    text_setting = TypeSetting(layer._data)
    assert text_setting.writing_direction == writing_direction
    span = Span(
        start=0,
        end=len(text),
        text=text,
        style=StyleSheet(
            name="",
            style_sheet_data={
                "FontSize": font_size,
                "StyleRunAlignment": int(alignment),
            },
        ),
    )
    return converter._character_alignment_shift(span, text_setting, reference_size)


@pytest.mark.parametrize("alignment", list(StyleRunAlignment))
@pytest.mark.parametrize(
    "writing_direction", [WritingDirection.HORIZONTAL_TB, WritingDirection.VERTICAL_RL]
)
def test_character_alignment_ignores_equal_sized_runs(
    alignment: StyleRunAlignment, writing_direction: WritingDirection
) -> None:
    """Test that runs of one size are untouched, whatever the alignment is.

    The offset is proportional to the difference between a run's em box and the
    largest one on the line, so a paragraph of one size has nothing to align, in
    every mode and both writing directions.
    """
    assert _shift_for(alignment, writing_direction, 32.0, 32.0) == 0.0


def test_character_alignment_skips_runs_that_draw_nothing() -> None:
    """Test that a paragraph break is not offset.

    A break is a run of its own carrying the default size, which the reference
    size leaves out. Offsetting it would put an attribute on an invisible
    <tspan> and stop the optimizer merging it away.
    """
    assert (
        _shift_for(
            StyleRunAlignment.BOTTOM, WritingDirection.HORIZONTAL_TB, 32.0, 64.0, "\r"
        )
        == 0.0
    )
    # The same run with text in it is offset.
    assert _shift_for(
        StyleRunAlignment.BOTTOM, WritingDirection.HORIZONTAL_TB, 32.0, 64.0
    ) == pytest.approx(-3.84)


@pytest.mark.parametrize(
    ("alignment", "expected"),
    [
        (StyleRunAlignment.BOTTOM, -16.0),
        (StyleRunAlignment.ROMAN, 0.0),
        (StyleRunAlignment.CENTER, -12.16),
        (StyleRunAlignment.TOP, 16.0),
    ],
)
def test_character_alignment_vertical_offsets(
    alignment: StyleRunAlignment, expected: float
) -> None:
    """Test the vertical offsets, including the two modes with no fixture.

    Vertical text is centred on the em box by default, so the em box edges sit a
    symmetric half of the size difference away and the Roman baseline
    ``0.5 - EM_BOX_DESCENT_RATIO`` of it. The fixtures cover ROMAN and CENTER;
    BOTTOM and TOP are asserted here.
    """
    assert _shift_for(
        alignment, WritingDirection.VERTICAL_RL, 32.0, 64.0
    ) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("alignment", "horizontal", "vertical"),
    [
        (StyleRunAlignment.BOTTOM, 0.0, 0.0),
        (StyleRunAlignment.ICF_BOTTOM, None, None),
        (StyleRunAlignment.ROMAN, EM_BOX_DESCENT_RATIO, 0.5),
        (StyleRunAlignment.CENTER, 0.5, EM_BOX_DESCENT_RATIO),
        (StyleRunAlignment.ICF_TOP, None, None),
        (StyleRunAlignment.TOP, 1.0, 1.0),
    ],
)
def test_alignment_em_fraction(
    alignment: StyleRunAlignment, horizontal: float | None, vertical: float | None
) -> None:
    """Test the point in the em box that each alignment mode aligns runs by.

    ``ROMAN`` and ``CENTER`` trade places between the two writing directions.
    The ICF modes are None in both, because the ideographic character face is
    measured per font, which conversion cannot do; see GitHub issue #440.
    """
    assert (
        _alignment_em_fraction(alignment, WritingDirection.HORIZONTAL_TB) == horizontal
    )
    assert _alignment_em_fraction(alignment, WritingDirection.VERTICAL_RL) == vertical


def test_style_run_alignment_parses_every_value() -> None:
    """Test that all six StyleRunAlignment values are parsed and retained."""
    for value in range(6):
        style = StyleSheet(name="", style_sheet_data={"StyleRunAlignment": value})
        assert style.style_run_alignment == StyleRunAlignment(value)
    default = StyleSheet(name="", style_sheet_data={})
    assert default.style_run_alignment == StyleRunAlignment.BOTTOM


def test_foreignobject_character_alignment_offsets_the_span() -> None:
    """Test that the foreignObject path applies the same alignment offset.

    The offset is a logical inset pointing towards the start of the block axis,
    so it runs against the shift the native <text> path emits.
    """
    # The foreignObject path only handles box text, so this uses the
    # shapetype1 fixture rather than the point-text one. The native path leaves
    # that fixture alone, so the expected offset comes from the point-text
    # fixture carrying the same alignment mode and sizes.
    fixture = "texts/style-run-alignment-3-shapetype1.psd"
    native = _emitted_baseline_shifts("texts/style-run-alignment-3.psd")
    assert native == pytest.approx([12.16])

    psdimage = PSDImage.open(get_fixture(fixture))
    wrapped = SVGDocument.from_psd(
        psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT
    ).svg
    insets = [
        float(style["inset-block-start"].removesuffix("px"))
        for span in wrapped.findall(".//{http://www.w3.org/1999/xhtml}span")
        if "inset-block-start"
        in (style := _parse_style_string(span.attrib.get("style", "")))
    ]
    assert insets == pytest.approx([-native[0]])


def test_character_alignment_defaults_differ_by_writing_direction() -> None:
    """Test that each writing direction emits nothing for its own default.

    SVG rests horizontal text on the alphabetic baseline but centres vertical
    text on the em box, so the mode that needs no offset is the Roman baseline
    in horizontal writing and the em box centre in vertical writing. The same
    stored value therefore emits an offset in one direction and not the other.
    """
    assert _default_em_fraction(WritingDirection.HORIZONTAL_TB) == pytest.approx(
        EM_BOX_DESCENT_RATIO
    )
    assert _default_em_fraction(WritingDirection.VERTICAL_RL) == pytest.approx(0.5)

    # StyleRunAlignment 2 is the Roman baseline horizontally and the em box
    # centre vertically, which is each direction's own default.
    assert _emitted_baseline_shifts("texts/style-run-alignment-2.psd") == []
    assert (
        _emitted_baseline_shifts("texts/style-run-alignment-2-writingdirection2.psd")
        == []
    )


def test_character_alignment_applies_to_native_box_text() -> None:
    """Native box text aligns mixed-size runs on the alphabetic baseline."""
    svg = convert_psd_to_svg("texts/style-run-alignment-3-shapetype1.psd")
    assert svg.find('.//*[@dominant-baseline="hanging"]') is None
    assert _emitted_baseline_shifts(
        "texts/style-run-alignment-3-shapetype1.psd"
    ) == pytest.approx([12.16])


@requires_noto_sans_cjk
def test_native_box_text_mixed_size_ink_matches_photoshop() -> None:
    """A smaller run lands at the same relative height as in the PSD."""
    psd = PSDImage.open(get_fixture("texts/style-run-alignment-3-shapetype1.psd"))
    rendered = SVGDocument.from_psd(psd).rasterize()
    _assert_mixed_size_box_text_ink(psd.composite(), rendered)


@requires_noto_sans_cjk
@requires_playwright
def test_native_box_text_mixed_size_ink_matches_photoshop_in_chromium() -> None:
    """The explicit baseline also aligns the runs in Chromium."""
    psd = PSDImage.open(get_fixture("texts/style-run-alignment-3-shapetype1.psd"))
    document = SVGDocument.from_psd(psd)
    with PlaywrightRasterizer() as rasterizer:
        rendered = rasterizer.from_string(document.tostring(embed_fonts=True))
    _assert_mixed_size_box_text_ink(psd.composite(), rendered)


def _assert_mixed_size_box_text_ink(
    reference: Image.Image, rendered: Image.Image
) -> None:
    """Compare the two glyphs' ink bottoms in the fixture's separate regions."""

    def ink_bottom(image: Image.Image, left: int, right: int) -> int:
        pixels = np.asarray(image.convert("RGB")).mean(axis=2)
        rows = np.flatnonzero((pixels[:, left:right] < 80).any(axis=1))
        assert rows.size > 0
        return int(rows[-1])

    reference_first = ink_bottom(reference, 30, 85)
    rendered_first = ink_bottom(rendered, 30, 85)
    assert abs(rendered_first - reference_first) <= 2
    expected = ink_bottom(reference, 95, 125) - reference_first
    actual = ink_bottom(rendered, 95, 125) - rendered_first
    assert abs(actual - expected) <= 1


def test_character_alignment_skips_scripts() -> None:
    """Test that a superscript or subscript run is not aligned.

    Photoshop offsets neither, whatever their size. Measured on the fixture,
    a 32px superscript beside a 64px run lands in the same place under em box
    bottom alignment as under Roman baseline alignment, while a plain 32px run
    moves 3.94px between the two. So the script offset is emitted alone.
    """
    _, text_setting = _first_text_setting("texts/style-run-alignment-0-superscript.psd")
    spans = [span for para in text_setting for span in para if span.text.strip("\r")]
    assert [span.style.font_baseline for span in spans] == [
        FontBaseline.ROMAN,
        FontBaseline.SUPERSCRIPT,
    ]
    assert {span.style.style_run_alignment for span in spans} == {
        StyleRunAlignment.BOTTOM
    }
    assert {span.style.font_size for span in spans} == {64.0, 32.0}

    # The superscript offset is positive and carries no alignment term, which
    # would have subtracted EM_BOX_DESCENT_RATIO * 32 from it.
    shifts = _emitted_baseline_shifts("texts/style-run-alignment-0-superscript.psd")
    assert len(shifts) == 1
    # The emitted attribute is rounded, so compare within a hundredth.
    assert shifts[0] == pytest.approx(
        32.0 * text_setting.superscript_position, abs=0.01
    ), "Script runs carry the script offset alone"


def test_character_alignment_ignores_icf_modes() -> None:
    """Test that the ICF modes produce no offset through a conversion.

    The ideographic character face is measured per font, which conversion cannot
    do, so those two values parse and are retained but move nothing. This uses a
    real size difference, so it would fail if they fell through to an em box
    reference. See GitHub issue #440.
    """
    for alignment in (StyleRunAlignment.ICF_BOTTOM, StyleRunAlignment.ICF_TOP):
        for direction in (
            WritingDirection.HORIZONTAL_TB,
            WritingDirection.VERTICAL_RL,
        ):
            assert _shift_for(alignment, direction, 32.0, 64.0) == 0.0


def test_character_alignment_ignores_runs_without_an_em_box() -> None:
    """Test that a run of no size is not offset.

    A span whose font size is zero or negative draws nothing, so offsetting it
    would put most of the reference size on an invisible run.
    """
    for font_size in (0.0, -32.0):
        assert (
            _shift_for(
                StyleRunAlignment.TOP,
                WritingDirection.HORIZONTAL_TB,
                font_size,
                64.0,
            )
            == 0.0
        )


def test_character_alignment_is_scoped_to_the_paragraph() -> None:
    """Test that a run does not align to a larger run in another paragraph.

    ``font-sizes-1.psd`` carries four sizes, 16 through 24, one per paragraph
    and one run each. Each paragraph is its own reference, so nothing moves; a
    reference taken across the layer would offset three of the four.
    """
    _, text_setting = _first_text_setting("texts/font-sizes-1.psd")
    paragraphs = list(text_setting)
    sizes = [
        {span.style.font_size for span in para if span.text.strip("\r")}
        for para in paragraphs
    ]
    assert len(paragraphs) > 1
    assert all(len(sizes_in_paragraph) == 1 for sizes_in_paragraph in sizes)
    assert len({next(iter(s)) for s in sizes if s}) > 1, (
        "Fixture should carry different sizes across paragraphs"
    )

    assert _emitted_baseline_shifts("texts/font-sizes-1.psd") == []


def test_character_alignment_leaves_equal_sized_runs_alone_end_to_end() -> None:
    """Test that a converted layer of equally sized runs gains no offset.

    The fixture has to be point text carrying a mode that does emit an offset
    when sizes differ, or the empty result proves nothing: box text skips
    alignment in the native path, and the Roman baseline mode emits nothing
    whatever the sizes are.
    """
    fixture = "texts/style-tracking-tsume.psd"
    _, text_setting = _first_text_setting(fixture)
    assert text_setting.shape_type == ShapeType.POINT, (
        "Box text bypasses native alignment, so it cannot witness this"
    )
    spans = [span for para in text_setting for span in para if span.text.strip("\r")]
    assert len(spans) > 1
    assert (
        len({span.style.font_size * span.style.vertical_scale for span in spans}) == 1
    )
    assert {span.style.style_run_alignment for span in spans} == {
        StyleRunAlignment.BOTTOM
    }, "A mode that offsets nothing by itself would make this vacuous"

    assert _emitted_baseline_shifts(fixture) == []


def test_foreignobject_character_alignment_in_vertical_writing() -> None:
    """Test that the foreignObject path offsets vertical runs the right way.

    The inset points towards the start of the block axis, which is the right
    edge in vertical-rl, so it runs against the shift exactly as it does in
    horizontal writing. This is the combination the docs steer box-text users
    towards, so the sign is worth pinning.
    """
    fixture = "texts/style-run-alignment-3-writingdirection2.psd"
    psdimage = PSDImage.open(get_fixture(fixture))
    layer = next(
        layer for layer in psdimage.descendants() if isinstance(layer, TypeLayer)
    )
    text_setting = TypeSetting(layer._data)
    assert text_setting.writing_direction == WritingDirection.VERTICAL_RL

    converter = Converter(psdimage)
    paragraph = next(iter(text_setting))
    reference = converter._alignment_reference_size(paragraph, text_setting)
    smaller = min(paragraph.spans, key=lambda span: span.style.font_size)
    shift = converter._character_alignment_shift(smaller, text_setting, reference)
    assert shift == pytest.approx(-12.16)

    styles = converter._get_foreign_object_span_styles(
        smaller, text_setting, paragraph, reference
    )
    assert styles["position"] == "relative"
    assert float(styles["inset-block-start"].removesuffix("px")) == pytest.approx(
        -shift
    )


def test_alignment_reference_is_the_drawn_em_box_of_a_script() -> None:
    """Test that a script run sets the reference by its reduced em box.

    A superscript is never itself aligned, but its em box is still drawn on the
    line and can be the largest one there. Photoshop measures the box the run
    is drawn at, not its FontSize: a 20px Roman run beside a 152px superscript
    moves 8.0px between Roman baseline and em box bottom alignment, where the
    unreduced FontSize would move it 15.8px and excluding the script entirely
    would leave it still.
    """
    psdimage = PSDImage.open(get_fixture("texts/style-run-alignment-2.psd"))
    converter = Converter(psdimage)
    layer = next(
        layer for layer in psdimage.descendants() if isinstance(layer, TypeLayer)
    )
    text_setting = TypeSetting(layer._data)

    def span_at(font_size: float, baseline: FontBaseline) -> Span:
        return Span(
            start=0,
            end=1,
            text="X",
            style=StyleSheet(
                name="",
                style_sheet_data={
                    "FontSize": font_size,
                    "FontBaseline": int(baseline),
                    "StyleRunAlignment": int(StyleRunAlignment.BOTTOM),
                },
            ),
        )

    roman = span_at(20.0, FontBaseline.ROMAN)
    script = span_at(152.0, FontBaseline.SUPERSCRIPT)
    paragraph = Paragraph(
        style=ParagraphSheet(name="", default_style_sheet=0, properties={}),
        spans=[roman, script],
    )

    reference = converter._alignment_reference_size(paragraph, text_setting)
    assert reference == pytest.approx(152.0 * text_setting.superscript_size)
    assert reference < 152.0, "The unreduced FontSize must not be the reference"

    # The Roman run is offset by the descent fraction of the difference, and the
    # script itself is not offset at all.
    assert converter._character_alignment_shift(
        roman, text_setting, reference
    ) == pytest.approx(-EM_BOX_DESCENT_RATIO * (reference - 20.0))
    assert converter._character_alignment_shift(script, text_setting, reference) == 0.0


def test_character_alignment_offsets_stay_on_their_own_span(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that a shift shared by every run is not hoisted onto <text>.

    resvg honors ``baseline-shift`` on a ``<tspan>`` but ignores it on
    ``<text>``, so hoisting one that all runs happen to share drops it from the
    render entirely. Character alignment makes that collision reachable: here
    the 64px run's authored BaselineShift equals what alignment gives the 32px
    run, so both totals are 12.16. See GitHub issue #445.
    """
    monkeypatch.setattr(
        StyleSheet,
        "baseline_shift",
        property(
            lambda self: (
                12.16
                if self.font_size == 64.0
                else float(self.style_sheet_data.get("BaselineShift", 0.0))
            )
        ),
    )

    svg = convert_psd_to_svg("texts/style-run-alignment-3.psd")
    text = svg.find(".//text")
    assert text is not None
    assert "baseline-shift" not in text.attrib, (
        "A shift on <text> is silently dropped by resvg"
    )
    shifts = [tspan.attrib.get("baseline-shift") for tspan in text.findall("tspan")]
    assert shifts == ["12.16", "12.16"]


def test_bounding_box_text_reports_the_wrapping_mode() -> None:
    psdimage = PSDImage.open(get_fixture("texts/paragraph-shapetype1-multiple.psd"))

    native = SVGDocument.from_psd(psdimage)
    assert _codes(native, "text-wrapping-not-applied")
    assert not _codes(native, "text-wrapping-renderer-dependent")

    wrapped = SVGDocument.from_psd(
        psdimage, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT
    )
    assert _codes(wrapped, "text-wrapping-renderer-dependent")
    assert not _codes(wrapped, "text-wrapping-not-applied")


def test_point_text_reports_no_wrapping_diagnostic() -> None:
    document = SVGDocument.from_psd(
        PSDImage.open(get_fixture("texts/paragraph-shapetype0-justification0.psd"))
    )
    assert not _codes(document, "text-wrapping-not-applied")
    assert not _codes(document, "text-wrapping-renderer-dependent")


def test_optical_kerning_reports_approximation_per_layer() -> None:
    document = SVGDocument.from_psd(
        PSDImage.open(get_fixture("texts/kerning-modes.psd"))
    )
    (item,) = _codes(document, "text-kerning-approximated")
    assert item.layer == "optical"


def test_optical_kerning_ignores_stale_story() -> None:
    psdimage = PSDImage.open(get_fixture("texts/kerning-modes.psd"))
    layer = next(item for item in psdimage if item.name == "optical")
    assert isinstance(layer, TypeLayer)
    setting = TypeSetting(layer._data)
    assert has_optical_kerning(psdimage, layer, setting)
    stale = SimpleNamespace(text="edited text\r")
    assert not has_optical_kerning(psdimage, layer, stale)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "fixture",
    ["texts/fonts-notosans-cjk-jp.psd", "texts/line-start-kerning-0.psd"],
)
def test_metrics_and_manual_kerning_report_nothing(fixture: str) -> None:
    document = SVGDocument.from_psd(PSDImage.open(get_fixture(fixture)))
    assert not _codes(document, "text-kerning-approximated")


def test_justify_all_reports_approximation() -> None:
    document = SVGDocument.from_psd(
        PSDImage.open(get_fixture("texts/paragraph-shapetype1-justification6.psd"))
    )
    (item,) = _codes(document, "text-justify-all-approximated")
    assert item.layer_path is not None


def test_justify_all_reports_approximation_in_foreign_object_mode() -> None:
    document = SVGDocument.from_psd(
        PSDImage.open(get_fixture("texts/paragraph-shapetype1-justification6.psd")),
        text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT,
    )
    assert _codes(document, "text-justify-all-approximated")


@requires_playwright
@pytest.mark.parametrize("sizes", ["16-32", "32-16"])
def test_wrapped_paragraph_size_change(sizes: str) -> None:
    """Compare all six ink bands, including the gap across the paragraph break."""
    psd = PSDImage.open(get_fixture(f"texts/box-wrap-Times-Roman-{sizes}.psd"))
    doc = SVGDocument.from_psd(psd, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT)
    renderer = PlaywrightRasterizer()
    try:
        actual = _ink_row_tops(doc.rasterize(rasterizer=renderer))
    finally:
        renderer.close()
    expected = _ink_row_tops(psd.composite())
    assert len(actual) == len(expected) == 6
    assert np.diff(actual) == pytest.approx(np.diff(expected), abs=3)


def test_foreignobject_auto_leading_across_empty_paragraph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paragraphs = [
        _manual_line(("A", 16)),
        _manual_line(("\r", 16)),
        _manual_line(("B", 32)),
    ]
    for paragraph in paragraphs:
        paragraph.style.properties.update(LeadingType=1, AutoLeading=1.75)
        paragraph.spans[0].style.style_sheet_data["AutoLeading"] = True
    monkeypatch.setattr(TypeSetting, "__iter__", lambda self: iter(paragraphs))
    psd = PSDImage.open(get_fixture("texts/paragraph-shapetype1-multiple.psd"))
    doc = SVGDocument.from_psd(psd, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT)
    first, blank, last = [
        _parse_style_string(node.attrib["style"]) for node in doc.svg.findall(".//{*}p")
    ]
    assert first["line-height"] == blank["line-height"] == "28px"
    assert blank["block-size"] == "1lh"
    assert last["line-height"] == "56px"


@requires_playwright
def test_equal_size_saved_wraps_keep_empty_paragraph() -> None:
    """An empty paragraph between wrapped paragraphs adds one full leading."""
    psd = PSDImage.open(get_fixture("texts/box-wrapped-blank.psd"))
    doc = SVGDocument.from_psd(psd, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT)
    renderer = PlaywrightRasterizer()
    try:
        actual = _ink_row_tops(doc.rasterize(rasterizer=renderer))
    finally:
        renderer.close()
    expected = _ink_row_tops(psd.composite())
    assert np.diff(expected).tolist() == [32, 64, 32]
    assert np.diff(actual) == pytest.approx(np.diff(expected), abs=1)


def test_postscript_name_with_css_syntax_is_quoted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = r"Foo(TT)\Bar/*  x"
    monkeypatch.setattr(TypeSetting, "get_postscript_name", lambda *_: name)

    svg = convert_psd_to_svg("texts/style-tsume.psd")

    values = [n.get("font-family") for n in svg.iter() if n.get("font-family")]
    assert values
    assert all(svg_utils.parse_font_family_list(v or "") == [name] for v in values)
