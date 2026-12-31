import logging
import os
from pathlib import Path
from typing import Callable, cast
from unittest.mock import patch

import numpy as np
import pytest
from psd_tools import PSDImage
from psd_tools.api import layers
from psd_tools.api.adjustments import ColorBalance, Curves, Invert, Levels
from psd_tools.api.shape import Line
from psd_tools.constants import BlendMode, Tag
from psd_tools.psd.adjustments import CurvesExtraItem

from psd2svg import SVGDocument, convert
from psd2svg.core.converter import Converter
from psd2svg.eval import compute_conversion_quality
from psd2svg.rasterizer import BaseRasterizer, PlaywrightRasterizer, ResvgRasterizer
from tests.conftest import get_fixture, requires_playwright


@pytest.mark.parametrize(
    "psd_file",
    [
        "layer-types/black-and-white.psd",
        "layer-types/brightness-contrast.psd",
        "layer-types/channel-mixer.psd",
        "layer-types/color-balance.psd",
        "layer-types/curves-with-vectormask.psd",
        "layer-types/curves.psd",
        "layer-types/exposure.psd",
        "layer-types/gradient-map-v3-classic.psd",
        "layer-types/gradient-map-v3-linear.psd",
        "layer-types/gradient-map.psd",
        "layer-types/hue-saturation.psd",
        "layer-types/invert.psd",
        "layer-types/levels.psd",
        "layer-types/photo-filter.psd",
        "layer-types/selective-color.psd",
        "layer-types/threshold.psd",
        "layer-types/vibrance.psd",
        "layer-types/gradient-fill.psd",
        "layer-types/solid-color-fill.psd",
        "layer-types/pattern-fill.psd",
        "layer-types/artboard.psd",
        "layer-types/artboard-background.psd",
        "layer-types/group.psd",
        "layer-types/group-fill-opacity.psd",
        "layer-types/pixel-layer.psd",
        "layer-types/shape-layer.psd",
        "layer-types/smartobject-layer.psd",
        "layer-types/type-layer.psd",
    ],
)
def test_convert(tmp_path: Path, psd_file: str) -> None:
    """Test conversion succeeds for various file types."""
    input_path = get_fixture(psd_file)
    output_path = str(tmp_path / "output.svg")
    images_path = str(tmp_path / "images")
    convert(input_path, output_path, images_path)
    assert os.path.exists(output_path)


def evaluate_quality(psd_file: str, quality: float) -> None:
    """Generic quality evaluation helper."""
    psdimage = PSDImage.open(get_fixture(psd_file))
    score = compute_conversion_quality(psdimage, "MSE")
    logging.info(f"MSE for {psd_file}: {score} vs. {quality}")
    assert score < quality, f"MSE is too high: {score} vs. {quality}"


@pytest.mark.parametrize(
    "psd_file, quality",
    [
        pytest.param("layer-types/artboard.psd", 0.01),
        pytest.param("layer-types/artboard-background.psd", 0.01),
        pytest.param("layer-types/group.psd", 0.01),
        pytest.param("layer-types/group-fill-opacity.psd", 0.01),
        pytest.param("layer-types/pixel-layer.psd", 0.01),
        pytest.param(
            "layer-types/shape-layer.psd", 0.02
        ),  # Shape layers may require a bit more tolerance
        pytest.param("layer-types/smartobject-layer.psd", 0.01),
        pytest.param(
            "layer-types/type-layer.psd",
            0.01,
            marks=pytest.mark.xfail(
                reason="Text layer support is not fully implemented."
            ),
        ),
        pytest.param("layer-types/gradient-fill.psd", 0.01),
        pytest.param("layer-types/solid-color-fill.psd", 0.01),
        pytest.param("layer-types/pattern-fill.psd", 0.01),
    ],
)
def test_layer_types_quality(psd_file: str, quality: float) -> None:
    """Test conversion quality for various layer types."""
    evaluate_quality(psd_file, quality)


@pytest.mark.parametrize(
    "psd_file, quality",
    [
        pytest.param(
            "clipping/group-with-clip-stroke-effect.psd",
            0.02,
            marks=pytest.mark.xfail(reason="Stroke effect is inaccurate."),
        ),
        pytest.param("clipping/group-with-clip-stroke.psd", 0.02),
        # Clipping bases that reduce the fill opacity or blend, with effects.
        pytest.param("clipping/pixel-with-clip-fill-opacity.psd", 0.01),
        pytest.param(
            "clipping/group-with-clip-fill-opacity.psd",
            0.03,
        ),  # Loose like its sibling above, whose stroke effect is inaccurate
        pytest.param("clipping/shape-mask-with-clip-stroke-effect.psd", 0.02),
        pytest.param("clipping/pixel-with-clip-stroke-effect.psd", 0.02),
        pytest.param("clipping/shape-with-clip-stroke-effect.psd", 0.02),
        pytest.param("clipping/shape-with-clip-stroke.psd", 0.02),
        pytest.param("clipping/shape-with-clip2-stroke.psd", 0.02),
        pytest.param("clipping/shape-with-invisible-clip.psd", 0.01),
        pytest.param("clipping/nested-group-with-clip.psd", 0.01),
        pytest.param(
            "clipping/shape-with-blend.psd", 0.01
        ),  # Blend mode for clipping shape layer
        pytest.param(
            "clipping/pixel-with-blend.psd", 0.01
        ),  # Blend mode for clipping pixel layer
        # Tests for clipping with transforms.
        pytest.param("clipping/clipping-1-raster-with-transform.psd", 0.005),
        pytest.param("clipping/clipping-1-vector-with-transform.psd", 0.005),
        pytest.param("clipping/clipping-2-raster-with-transform.psd", 0.005),
        pytest.param("clipping/clipping-2-vector-with-transform.psd", 0.005),
        pytest.param("clipping/clipping-3-raster-with-transform.psd", 0.005),
        pytest.param("clipping/clipping-3-vector-with-transform.psd", 0.005),
        # Tests for clipping with masks and transforms.
        pytest.param(
            "clipping/clipping-4-pixel-mask-with-transform-w-mask.psd",
            0.001,
        ),
        pytest.param(
            "clipping/clipping-4-pixel-mask-with-transform-wo-mask.psd",
            0.001,
        ),
        pytest.param(
            "clipping/clipping-4-shape-mask-with-transform-w-mask.psd",
            0.001,
        ),
        pytest.param(
            "clipping/clipping-4-shape-mask-with-transform-wo-mask.psd",
            0.001,
        ),
        pytest.param(
            "clipping/clipping-4-shape-mask-clippath.psd",
            0.001,
        ),
        pytest.param(
            "clipping/clipping-5-mask-with-effect.psd",
            0.001,
        ),
    ],
)
def test_clipping(psd_file: str, quality: float) -> None:
    """Test converting PSD files with clipping masks to SVG."""
    evaluate_quality(psd_file, quality)


@pytest.mark.parametrize(
    "psd_file, quality",
    [
        pytest.param("blend-modes/effect-color-burn.psd", 0.01),
        pytest.param("blend-modes/effect-color-dodge.psd", 0.01),
        pytest.param("blend-modes/effect-color.psd", 0.01),
        pytest.param("blend-modes/effect-darken.psd", 0.01),
        pytest.param("blend-modes/effect-darker-color.psd", 0.01),
        pytest.param("blend-modes/effect-difference.psd", 0.01),
        pytest.param(
            "blend-modes/effect-dissolve.psd", 0.01
        ),  # Dissolve is not supported, but MSE is low.
        pytest.param("blend-modes/effect-divide.psd", 0.01),
        pytest.param("blend-modes/effect-exclusion.psd", 0.01),
        pytest.param("blend-modes/effect-hard-light.psd", 0.01),
        pytest.param(
            "blend-modes/effect-hard-mix.psd",
            0.01,
            marks=pytest.mark.xfail(reason="Hard mix is not accurately supported."),
        ),
        pytest.param("blend-modes/effect-hue.psd", 0.01),
        pytest.param("blend-modes/effect-lighten.psd", 0.01),
        pytest.param("blend-modes/effect-lighter-color.psd", 0.01),
        pytest.param("blend-modes/effect-linear-burn.psd", 0.01),
        pytest.param("blend-modes/effect-linear-dodge.psd", 0.01),
        pytest.param(
            "blend-modes/effect-linear-light.psd",
            0.01,
            marks=pytest.mark.xfail(reason="Linear light is not accurately supported."),
        ),
        pytest.param("blend-modes/effect-luminosity.psd", 0.01),
        pytest.param("blend-modes/effect-multiply.psd", 0.01),
        pytest.param("blend-modes/effect-normal.psd", 0.01),
        pytest.param("blend-modes/effect-overlay.psd", 0.01),
        pytest.param(
            "blend-modes/effect-pin-light.psd",
            0.01,
            marks=pytest.mark.xfail(reason="Pin light is not accurately supported."),
        ),
        pytest.param("blend-modes/effect-saturation.psd", 0.01),
        pytest.param("blend-modes/effect-screen.psd", 0.01),
        pytest.param("blend-modes/effect-soft-light.psd", 0.01),
        pytest.param("blend-modes/effect-subtract.psd", 0.01),
        pytest.param(
            "blend-modes/effect-vivid-light.psd",
            0.01,
            marks=pytest.mark.xfail(reason="Vivid light is not accurately supported."),
        ),
    ],
)
def test_blend_mode_quality(psd_file: str, quality: float) -> None:
    """Test conversion quality for various blend modes."""
    evaluate_quality(psd_file, quality)


@pytest.mark.parametrize(
    "psd_file",
    [
        "shapes/triangle-1.psd",
        "shapes/triangle-2.psd",
        "shapes/custom-1.psd",  # Complex custom shape with a subpath
        "shapes/custom-2.psd",  # Complex custom shape with a subpath and a mask
        "shapes/custom-3.psd",  # Complex custom shape with composite subpaths
        "shapes/ellipse-1.psd",
        "shapes/ellipse-2.psd",
        "shapes/ellipse-3.psd",
        "shapes/line-1.psd",
        "shapes/line-2.psd",
        "shapes/polygon-1.psd",
        "shapes/polygon-2.psd",
        "shapes/rectangle-1.psd",
        "shapes/rectangle-2.psd",
        "shapes/rectangle-3.psd",
        "shapes/rectangle-4.psd",
        "shapes/rectangle-5.psd",
        "shapes/rectangle-6-transform-mask.psd",  # Rectangle with transform and mask
        "shapes/star-1.psd",
        "shapes/star-2.psd",
        "shapes/multi-1.psd",  # Union + Subtract
        "shapes/multi-2.psd",  # Union + Subtract + Intersect
        "shapes/multi-3.psd",  # Union + Subtract + Union
        # Union + XOR with composite subpaths, requires 0.02 threshold
        "shapes/multi-4.psd",
        "shapes/multi-5-mask.psd",  # Multi-shape with mask
        "shapes/multi-5-mask-disabled.psd",  # Multi-shape with disabled mask
    ],
)
def test_shapes(psd_file: str) -> None:
    """Test conversion quality of shape layers."""
    evaluate_quality(psd_file, 0.02)


def test_enable_live_shapes_flag() -> None:
    """Test that disabling live shapes works."""
    psdimage = PSDImage.open(get_fixture("shapes/rectangle-1.psd"))

    converter = Converter(psdimage, enable_live_shapes=True)
    converter.build()
    assert converter.svg.find(".//rect") is not None, (
        "Expected <rect> element in SVG with live shapes enabled."
    )
    assert converter.svg.find(".//path") is None, (
        "Did not expect <path> element in SVG with live shapes enabled."
    )

    converter = Converter(psdimage, enable_live_shapes=False)
    converter.build()
    assert converter.svg.find(".//rect") is None, (
        "Did not expect <rect> element in SVG with live shapes disabled."
    )
    assert converter.svg.find(".//path") is not None, (
        "Expected <path> element in SVG with live shapes disabled."
    )


def test_live_line_with_stroke_keeps_outline() -> None:
    psdimage = PSDImage.open(get_fixture("shapes/line-1.psd"))
    converter = Converter(psdimage)
    converter.build()

    assert converter.svg.find(".//line") is None
    assert converter.svg.find(".//path") is not None
    assert compute_conversion_quality(psdimage, "MSE") < 0.0005


def test_live_line_with_arrowheads_keeps_outline() -> None:
    psdimage = PSDImage.open(get_fixture("shapes/line-2.psd"))
    converter = Converter(psdimage)
    converter.build()

    assert converter.svg.find(".//line") is None
    assert converter.svg.find(".//path") is not None


def test_live_line_fill_paints_svg_stroke() -> None:
    psdimage = PSDImage.open(get_fixture("shapes/line-1.psd"))
    layer = next(layer for layer in psdimage.descendants() if layer.kind == "shape")
    assert layer.stroke is not None
    # Exercise the fill-only variant using the fixture's live line and fill.
    layer.stroke._data[b"strokeEnabled"] = False
    layer.stroke._data[b"fillEnabled"] = True

    converter = Converter(psdimage)
    converter.build()

    line = converter.svg.find(".//line")
    assert line is not None
    assert line.get("stroke") == "#00ff00"
    assert line.get("stroke-width") == "1"
    assert line.get("fill") is None


def _axis_aligned_line(axis: str) -> tuple[PSDImage, layers.ShapeLayer]:
    psdimage = PSDImage.open(get_fixture("shapes/line-1.psd"))
    layer = next(layer for layer in psdimage.descendants() if layer.kind == "shape")
    assert isinstance(layer, layers.ShapeLayer)
    origin = layer.origination[0]
    assert isinstance(origin, Line)
    coordinate = b"Vrtc" if axis == "horizontal" else b"Hrzn"
    origin.line_end[coordinate] = origin.line_start[coordinate]
    assert layer.stroke is not None
    layer.stroke._data[b"strokeEnabled"] = False
    layer.stroke._data[b"fillEnabled"] = True
    return psdimage, layer


@pytest.mark.parametrize("axis", ["horizontal", "vertical"])
def test_live_axis_aligned_line_with_solid_fill_is_native(axis: str) -> None:
    psdimage, layer = _axis_aligned_line(axis)

    converter = Converter(psdimage)
    assert converter.create_shape(layer).tag == "line"


@pytest.mark.parametrize("axis", ["horizontal", "vertical"])
@pytest.mark.parametrize(
    "gradient_file, expected_tag",
    [
        ("paint/linear-gradient-3-align.psd", "path"),
        ("paint/linear-gradient-3-no-align.psd", "line"),
    ],
)
def test_live_axis_aligned_line_with_gradient_fill(
    axis: str, gradient_file: str, expected_tag: str
) -> None:
    psdimage, layer = _axis_aligned_line(axis)
    assert layer.stroke is not None
    layer.stroke._data[b"strokeEnabled"] = False
    layer.stroke._data[b"fillEnabled"] = True

    gradient_psd = PSDImage.open(get_fixture(gradient_file))
    gradient_layer = next(
        layer for layer in gradient_psd.descendants() if layer.kind == "shape"
    )
    fill = layer.tagged_blocks.get_data(Tag.VECTOR_STROKE_CONTENT_DATA)
    fill.clear()
    fill.update(gradient_layer.tagged_blocks.get_data(Tag.VECTOR_STROKE_CONTENT_DATA))

    converter = Converter(psdimage)
    assert converter.create_shape(layer).tag == expected_tag


@pytest.mark.parametrize("axis", ["horizontal", "vertical"])
def test_live_axis_aligned_line_with_gradient_stroke_keeps_outline(axis: str) -> None:
    psdimage, layer = _axis_aligned_line(axis)
    assert layer.stroke is not None
    layer.stroke._data[b"strokeEnabled"] = True
    layer.stroke._data[b"fillEnabled"] = False

    gradient_psd = PSDImage.open(get_fixture("paint/stroke-1-gradient.psd"))
    gradient_layer = next(
        layer for layer in gradient_psd.descendants() if layer.kind == "shape"
    )
    assert gradient_layer.stroke is not None
    layer.stroke._data[b"strokeStyleContent"] = gradient_layer.stroke.content

    converter = Converter(psdimage)
    assert converter.create_shape(layer).tag == "path"


@pytest.mark.parametrize("axis", ["horizontal", "vertical"])
def test_live_axis_aligned_line_with_raster_mask_keeps_outline(axis: str) -> None:
    psdimage, layer = _axis_aligned_line(axis)

    converter = Converter(psdimage)
    with patch.object(converter, "has_raster_mask", return_value=True):
        assert converter.create_shape(layer).tag == "path"


@pytest.mark.parametrize("axis", ["horizontal", "vertical"])
def test_live_axis_aligned_line_clipped_to_pixel_layer_stays_a_line(axis: str) -> None:
    psdimage, layer = _axis_aligned_line(axis)
    origin = layer.origination[0]
    assert isinstance(origin, Line)
    start, end = ((45, 64), (85, 64)) if axis == "horizontal" else ((64, 45), (64, 85))
    origin.line_start[b"Hrzn"], origin.line_start[b"Vrtc"] = start
    origin.line_end[b"Hrzn"], origin.line_end[b"Vrtc"] = end
    clipping_psd = PSDImage.open(
        get_fixture("clipping/clipping-1-raster-with-transform.psd")
    )
    pixel_base = next(
        candidate
        for candidate in clipping_psd.descendants()
        if candidate.kind == "pixel" and candidate.has_clip_layers()
    )
    converter = Converter(psdimage)

    with converter.add_clipping_target(pixel_base) as attrib:
        assert attrib is not None and "mask" in attrib
        converter._add_clipped_layer(layer, 0, attrib)

    node = converter.svg[-1]
    assert node.tag == "line"
    assert node.get("mask") == attrib["mask"]


@pytest.mark.parametrize("axis", ["horizontal", "vertical"])
def test_live_axis_aligned_line_masked_by_shape_operation_keeps_outline(
    axis: str,
) -> None:
    psdimage, layer = _axis_aligned_line(axis)
    converter = Converter(psdimage)

    assert converter.create_shape(layer).tag == "line"
    assert layer.vector_mask is not None
    node = converter.create_single_shape(
        layer, layer.vector_mask.paths[0], mask="url(#previous)"
    )
    assert node.tag == "path"


def test_live_diagonal_line_with_aligned_gradient_keeps_outline() -> None:
    psdimage, layer = _axis_aligned_line("horizontal")
    origin = layer.origination[0]
    assert isinstance(origin, Line)
    origin.line_end[b"Hrzn"], origin.line_end[b"Vrtc"] = 103, 106
    gradient_psd = PSDImage.open(get_fixture("paint/linear-gradient-3-align.psd"))
    gradient_layer = next(
        layer for layer in gradient_psd.descendants() if layer.kind == "shape"
    )
    fill = layer.tagged_blocks.get_data(Tag.VECTOR_STROKE_CONTENT_DATA)
    fill.clear()
    fill.update(gradient_layer.tagged_blocks.get_data(Tag.VECTOR_STROKE_CONTENT_DATA))

    assert Converter(psdimage).create_shape(layer).tag == "path"


@pytest.mark.parametrize(
    "rise, expected_tag",
    [(0.0004, "path"), (4.0, "path"), (60.0, "line")],
)
def test_live_near_horizontal_masked_line(rise: float, expected_tag: str) -> None:
    psdimage, layer = _axis_aligned_line("horizontal")
    origin = layer.origination[0]
    assert isinstance(origin, Line)
    origin._data[b"keyOriginLineWeight"] = 4.0
    origin.line_end[b"Vrtc"] = origin.line_start[b"Vrtc"] + rise
    converter = Converter(psdimage)

    with patch.object(converter, "has_raster_mask", return_value=True):
        assert converter.create_shape(layer).tag == expected_tag


def test_live_thick_line_aligned_gradient_matches_photoshop() -> None:
    """Compare the fill inside the 30 px diagonal with Photoshop's saved composite."""
    psd = PSDImage.open(get_fixture("shapes/line-gradient-aligned.psd"))
    preview = psd.topil()
    assert preview is not None
    reference = np.asarray(preview.convert("RGBA"), dtype=np.int16)
    svg = SVGDocument.from_psd(psd).tostring()
    assert "<path " in svg
    rendered = np.asarray(ResvgRasterizer().from_string(svg).convert("RGBA"))

    # Ignore antialiased edges. The grayscale ramp averages about 8 levels
    # of error on the outline and 19 on the narrower centerline bounds.
    opaque = reference[:, :, 3] == 255
    assert np.abs(rendered[opaque, 0] - reference[opaque, 0]).mean() < 12


@pytest.mark.parametrize("rise, tag", [(20, "path"), (120, "path"), (150, "line")])
def test_live_thick_masked_line_matches_photoshop(rise: int, tag: str) -> None:
    """A 30 px line spans 300 px horizontally, with a masked gap in the middle."""
    psd = PSDImage.open(get_fixture(f"shapes/line-mask-rise-{rise}.psd"))
    preview = psd.topil()
    assert preview is not None
    reference = np.asarray(preview.getchannel("A"), dtype=np.int16)
    svg = SVGDocument.from_psd(psd).tostring()
    assert f"<{tag} " in svg
    rendered = np.asarray(ResvgRasterizer().from_string(svg).getchannel("A"))

    # Allow isolated edge differences while catching clipping at the line ends.
    diff = np.abs(rendered - reference)
    assert np.count_nonzero(diff > 128) < 5


def test_live_zero_length_line_keeps_outline() -> None:
    psdimage = PSDImage.open(get_fixture("shapes/line-1.psd"))
    layer = next(layer for layer in psdimage.descendants() if layer.kind == "shape")
    assert isinstance(layer, layers.ShapeLayer)
    assert layer.stroke is not None
    layer.stroke._data[b"strokeEnabled"] = False
    layer.stroke._data[b"fillEnabled"] = True
    origin = layer.origination[0]
    assert isinstance(origin, Line)
    origin.line_end[b"Hrzn"] = origin.line_start[b"Hrzn"]
    origin.line_end[b"Vrtc"] = origin.line_start[b"Vrtc"]

    converter = Converter(psdimage)
    assert converter.create_shape(layer).tag == "path"


def test_live_line_in_reusable_definition_keeps_outline() -> None:
    psdimage = PSDImage.open(get_fixture("shapes/line-1.psd"))
    layer = next(layer for layer in psdimage.descendants() if layer.kind == "shape")
    assert isinstance(layer, layers.ShapeLayer)
    assert layer.vector_mask is not None
    converter = Converter(psdimage)

    defs = converter.create_node("defs")
    with converter.set_current(defs):
        previous = converter.create_node("mask", id="previous")
        with converter.set_current(previous):
            converter.create_node("rect", fill="#ffffff", width="100%", height="100%")
        converter.apply_xor_operation(
            layer, [layer.vector_mask.paths[0]], previous, previous, "fill-rule"
        )

    assert len(defs.findall(".//path")) == 1
    assert defs.find(".//line") is None


def test_enable_title_flag() -> None:
    """Test that enabling title elements works."""
    psdimage = PSDImage.open(get_fixture("layer-types/group.psd"))

    # Test with enable_title=True
    converter = Converter(psdimage, enable_title=True)
    converter.build()
    title_elements = converter.svg.findall(".//title")
    assert len(title_elements) > 0, (
        "Expected <title> elements in SVG with enable_title=True."
    )

    # Test with enable_title=False (default behavior)
    converter = Converter(psdimage, enable_title=False)
    converter.build()
    title_elements = converter.svg.findall(".//title")
    assert len(title_elements) == 0, (
        "Did not expect <title> elements in SVG with enable_title=False."
    )


@pytest.mark.parametrize(
    "psd_file",
    [
        "paint/transparent-1.psd",
        "paint/color-1.psd",
        "paint/color-2.psd",  # Fill opacity test for shape layer
        "paint/color-3.psd",  # Fill opacity test for raster layer
        "paint/color-gray.psd",  # Grayscale color descriptors
    ],
)
def test_paint_color(psd_file: str) -> None:
    """Test conversion quality for painting."""
    evaluate_quality(psd_file, 0.005)


@pytest.mark.parametrize(
    "psd_file",
    [
        "paint/linear-gradient-1.psd",
        "paint/linear-gradient-2.psd",  # Fill opacity test
        # Gradient interpolation methods: quality may vary.
        "paint/linear-gradient-3-interp-classic.psd",  # Classic interpolation
        "paint/linear-gradient-3-interp-linear.psd",  # Linear interpolation
        "paint/linear-gradient-3-interp-perceptual.psd",  # Perceptual interpolation
        "paint/linear-gradient-3-interp-smooth.psd",  # Smooth interpolation
        pytest.param(
            "paint/linear-gradient-3-interp-stripes.psd",
            marks=pytest.mark.xfail(reason="Stripes interpolation is not supported."),
        ),
        # Gradient alignment tests.
        "paint/linear-gradient-3-align.psd",
        "paint/linear-gradient-3-no-align.psd",
        # Gradient transformation tests.
        "paint/linear-gradient-4-00deg.psd",
        "paint/linear-gradient-4-45deg.psd",
        "paint/linear-gradient-4-90deg.psd",
        "paint/linear-gradient-5-00deg.psd",
        "paint/linear-gradient-5-45deg.psd",
        "paint/linear-gradient-5-90deg.psd",
        "paint/linear-gradient-6-00deg.psd",
        "paint/linear-gradient-6-45deg.psd",
        "paint/linear-gradient-6-90deg.psd",
        # Offset test.
        "paint/linear-gradient-7-offset.psd",
        # Interpolation test.
        "paint/linear-gradient-8-stops.psd",
        # Grayscale color descriptors in gradient stops.
        "paint/gradient-gray.psd",
        # Radial gradients.
        "paint/radial-gradient-1.psd",
    ],
)
def test_paint_gradient(psd_file: str) -> None:
    """Test conversion quality for gradient painting."""
    evaluate_quality(psd_file, 0.005)


@pytest.mark.parametrize(
    "psd_file",
    [
        "paint/pattern-1.psd",
        "paint/pattern-2.psd",  # Transformed pattern
    ],
)
def test_paint_pattern(psd_file: str) -> None:
    """Test conversion quality for pattern painting."""
    evaluate_quality(psd_file, 0.005)


@pytest.mark.parametrize(
    "psd_file",
    [
        "paint/stroke-1-color.psd",
        "paint/stroke-1-gradient.psd",
        "paint/stroke-1-pattern.psd",
        "paint/stroke-2-dashed.psd",  # Dashed stroke with a fractional offset.
        # Dash offset at 144 ppi, where points and pixels diverge. Emitting the
        # stored 7 pt as 7 px instead of 14 px scores MSE 3.4e-02 here.
        "paint/stroke-3-dash-offset-144ppi.psd",
    ],
)
def test_paint_stroke(psd_file: str) -> None:
    """Test conversion quality for stroke painting."""
    evaluate_quality(psd_file, 0.005)


@pytest.mark.parametrize(
    "psd_file",
    [
        "effects/color-overlay-1.psd",
        "effects/color-overlay-2.psd",
        pytest.param(
            "effects/color-overlay-3.psd",
            marks=pytest.mark.xfail(reason="Outset stroke is not supported."),
        ),
        "effects/color-overlay-4.psd",
        "effects/color-overlay-5.psd",  # transparent fill opacity test
        "effects/color-overlay-6.psd",  # raster fill opacity and mask test
        "effects/color-overlay-7.psd",  # vector fill opacity and mask test
        # Blend modes written as long string IDs by recent Photoshop versions.
        "effects/color-overlay-9-long-blend-mode.psd",
        # Group fill opacity must not be applied to the overlay effect.
        "effects/color-overlay-10-group-fill-opacity.psd",
        "effects/gradient-overlay-1.psd",
        "effects/gradient-overlay-2.psd",
        "effects/gradient-overlay-3.psd",
        "effects/gradient-overlay-4.psd",
        "effects/gradient-overlay-5.psd",
        "effects/gradient-overlay-6.psd",  # fill layer with overlay effect
        "effects/gradient-overlay-7.psd",  # fill layer with overlay effect and offset
        "effects/pattern-overlay-1.psd",  # raster pattern overlay
        "effects/pattern-overlay-2.psd",  # raster pattern overlay with transform
        "effects/pattern-overlay-3.psd",  # shape pattern overlay
        "effects/pattern-overlay-4.psd",  # shape pattern overlay with transform
        "effects/drop-shadow-1.psd",
        "effects/drop-shadow-2.psd",
        "effects/drop-shadow-3.psd",
        "effects/drop-shadow-4.psd",
        pytest.param(
            "effects/drop-shadow-5.psd",
            marks=pytest.mark.xfail(reason="Morphology filter is limited."),
        ),
        "effects/drop-shadow-6.psd",
        "effects/inner-shadow-1.psd",
        "effects/inner-shadow-2.psd",
        "effects/outer-glow-1.psd",
        "effects/outer-glow-2.psd",
        "effects/inner-glow-1.psd",
        "effects/inner-glow-2.psd",
        "effects/inner-glow-3.psd",
        # Multiple overlay effects. Priority is color > gradient > pattern.
        "effects/multiple-overlays-1-all.psd",  # All overlay effects together
        "effects/multiple-overlays-1-no-color.psd",  # Without color overlay
        "effects/multiple-overlays-1-duplicate-colors.psd",  # Duplicate color overlays
    ],
)
def test_effects(psd_file: str) -> None:
    """Test effects quality in the raster format."""
    evaluate_quality(psd_file, 0.01)


@pytest.mark.parametrize(
    "psd_file",
    [
        "effects/stroke-1-raster-color.psd",
        "effects/stroke-1-raster-gradient.psd",
        "effects/stroke-1-raster-pattern.psd",
        "effects/stroke-1-vector-color.psd",
        "effects/stroke-1-vector-gradient.psd",
        "effects/stroke-1-vector-pattern.psd",
        "effects/stroke-2-vector-color.psd",  # Stroke around stroke case.
        # The only fixture with an effect below 100% opacity. Its stroke is
        # thicker than its siblings' so the error is visible to MSE.
        "effects/stroke-4-vector-color-opacity.psd",
    ],
)
def test_stroke_effects(psd_file: str) -> None:
    """Test stroke effect quality in the raster format."""
    evaluate_quality(psd_file, 0.01)


@pytest.mark.parametrize(
    "psd_file, quality",
    [
        pytest.param(
            "effects/color-overlay-8-text.psd",
            0.05,
            marks=pytest.mark.requires_arial,
        ),
        pytest.param(
            "effects/drop-shadow-7-text.psd",
            0.05,
            marks=pytest.mark.requires_arial,
        ),
        pytest.param(
            "effects/stroke-3-text.psd",
            0.05,
            marks=pytest.mark.requires_arial,
        ),
    ],
)
def test_text_effects_quality(psd_file: str, quality: float) -> None:
    """Test conversion quality for text layers with effects."""
    evaluate_quality(psd_file, quality)


@pytest.mark.parametrize(
    "psd_file",
    [
        "layer-types/gradient-fill.psd",
        "layer-types/pattern-fill.psd",
        "layer-types/solid-color-fill.psd",
    ],
)
def test_fill_layers(psd_file: str) -> None:
    """Test conversion quality of fill layers."""
    evaluate_quality(psd_file, 0.01)


@pytest.mark.parametrize(
    "psd_file",
    [
        "adjustments/invert-mask.psd",
        "adjustments/invert-clipping-mask.psd",
        "adjustments/invert-clipping-blend.psd",
        "adjustments/invert-clipping-group.psd",
        "adjustments/invert-clipping-opacity.psd",
        pytest.param(
            "adjustments/invert-clipping-effects.psd",
            marks=pytest.mark.xfail(
                reason="The layer does not knock out its drop shadow."
            ),
        ),
        pytest.param(
            "adjustments/invert-clippingbase.psd",
            marks=pytest.mark.xfail(
                reason="Adjustment layer for clipping base is not supported."
            ),
        ),
        "adjustments/invert-mask-transparent.psd",
    ],
)
def test_adjustment_invert(psd_file: str) -> None:
    """Test conversion quality of invert adjustment layer."""
    evaluate_quality(psd_file, 0.01)


def _render_invert(
    rasterizer: BaseRasterizer,
    visible: bool = True,
    blend_mode: BlendMode = BlendMode.NORMAL,
    opacity: int = 255,
) -> tuple[np.ndarray, np.ndarray]:
    """Render the masked invert over a semi-transparent ellipse, and its mask."""
    psdimage = PSDImage.open(get_fixture("adjustments/invert-mask-transparent.psd"))
    layer = next(layer for layer in psdimage.descendants() if isinstance(layer, Invert))
    layer.visible = visible
    layer.blend_mode = blend_mode
    layer.opacity = opacity
    assert layer.mask is not None
    mask_image = layer.mask.topil()
    assert mask_image is not None
    image = rasterizer.from_string(SVGDocument.from_psd(psdimage).tostring())
    return (
        np.asarray(image.convert("RGBA"), dtype=np.float64) / 255,
        np.asarray(mask_image, dtype=np.float64)[..., None] / 255,
    )


@pytest.mark.parametrize(
    "rasterizer_class",
    [
        pytest.param(ResvgRasterizer, id="resvg"),
        pytest.param(PlaywrightRasterizer, id="chromium", marks=requires_playwright),
    ],
)
@pytest.mark.parametrize(
    "blend_mode, blend",
    [
        (BlendMode.NORMAL, lambda adjusted, source: adjusted),
        (BlendMode.MULTIPLY, lambda adjusted, source: adjusted * source),
        (
            BlendMode.LINEAR_DODGE,
            lambda adjusted, source: np.minimum(1, adjusted + source),
        ),
        (
            BlendMode.LINEAR_BURN,
            lambda adjusted, source: np.maximum(0, adjusted + source - 1),
        ),
    ],
    ids=["normal", "multiply", "linear-dodge", "linear-burn"],
)
@pytest.mark.parametrize("opacity", [255, 128])
def test_adjustment_composites_over_transparent_backdrop(
    rasterizer_class: type[BaseRasterizer],
    blend_mode: BlendMode,
    blend: Callable[[np.ndarray, np.ndarray], np.ndarray],
    opacity: int,
) -> None:
    """Test that a masked adjustment blends by opacity and keeps the backdrop alpha."""
    rasterizer = rasterizer_class()
    try:
        source, _ = _render_invert(rasterizer, visible=False)
        actual, mask = _render_invert(
            rasterizer, blend_mode=blend_mode, opacity=opacity
        )

        color = source[..., :3]
        weight = mask * opacity / 255
        expected = blend(1 - color, color) * weight + color * (1 - weight)
        covered = source[..., 3] > 0.25
        error = np.abs(actual[..., :3] - expected)[covered].mean() * 255
        assert error < 3, f"Mean color error is {error:.1f}/255"
        assert np.abs(actual[..., 3] - source[..., 3]).max() * 255 <= 3
    finally:
        if isinstance(rasterizer, PlaywrightRasterizer):
            rasterizer.close()


@pytest.mark.parametrize(
    "psd_file",
    [
        "adjustments/posterize-levels4.psd",
        "adjustments/posterize-levels16.psd",
    ],
)
def test_adjustment_posterize(psd_file: str) -> None:
    """Test conversion quality of posterize adjustment layer."""
    evaluate_quality(psd_file, 0.01)


@pytest.mark.parametrize(
    "psd_file",
    [
        "adjustments/huesaturation-h0-s0-l0.psd",
        "adjustments/huesaturation-h+180-s0-l0.psd",
        "adjustments/huesaturation-h-180-s0-l0.psd",
        "adjustments/huesaturation-h0-s+100-l0.psd",
        "adjustments/huesaturation-h0-s-100-l0.psd",
        "adjustments/huesaturation-h0-s0-l+100.psd",
        "adjustments/huesaturation-h0-s0-l-100.psd",
        "adjustments/huesaturation-colorize.psd",
    ],
)
def test_adjustment_huesaturation(psd_file: str) -> None:
    """Test conversion quality of hue/saturation adjustment layer."""
    # Use 0.02 threshold for lightness (RGB approximation of HSL)
    # and extreme hue rotations (±180 degrees have edge case rounding)
    # Use 0.01 for saturation (accurate with feColorMatrix)
    if (
        "l+" in psd_file
        or "l-" in psd_file
        or "h+180" in psd_file
        or "h-180" in psd_file
    ):
        threshold = 0.02
    else:
        threshold = 0.01
    evaluate_quality(psd_file, threshold)


@pytest.mark.parametrize(
    "psd_file",
    [
        "adjustments/exposure-e0.0-o0.0-g1.0.psd",
        "adjustments/exposure-e+4.0-o0.0-g1.0.psd",
        "adjustments/exposure-e-4.0-o0.0-g1.0.psd",
        "adjustments/exposure-e0.0-o+0.4-g1.0.psd",
        "adjustments/exposure-e0.0-o-0.4-g1.0.psd",
        "adjustments/exposure-e0.0-o0.0-g4.0.psd",
        "adjustments/exposure-e0.0-o0.0-g0.4.psd",
    ],
)
def test_adjustment_exposure(psd_file: str) -> None:
    """Test conversion quality of exposure adjustment layer."""
    # Use adaptive threshold based on parameter extremes
    # Extreme exposure or gamma values may have higher numerical error
    if (
        "e+4.0" in psd_file
        or "e-4.0" in psd_file
        or "g4.0" in psd_file
        or "g0.4" in psd_file
    ):
        threshold = 0.02
    else:
        threshold = 0.01
    evaluate_quality(psd_file, threshold)


@pytest.mark.parametrize(
    "psd_file",
    [
        "adjustments/brightnesscontrast-b0-c0.psd",
        "adjustments/brightnesscontrast-b+150-c0.psd",
        "adjustments/brightnesscontrast-b-150-c0.psd",
        "adjustments/brightnesscontrast-b0-c+100.psd",
        "adjustments/brightnesscontrast-b0-c-50.psd",
    ],
)
def test_adjustment_brightnesscontrast(psd_file: str) -> None:
    """Test conversion quality of brightness/contrast adjustment layer."""
    # Use adaptive threshold based on parameter extremes
    # Note: Extreme negative brightness has higher error due to differences between
    # Photoshop's complex curves-based algorithm and our linear approximation
    if "b-150" in psd_file:
        threshold = 0.09  # Higher tolerance for extreme negative brightness
    elif "b+150" in psd_file or "c+100" in psd_file or "c-50" in psd_file:
        threshold = 0.02
    else:
        threshold = 0.01
    evaluate_quality(psd_file, threshold)


@pytest.mark.parametrize(
    "psd_file",
    [
        "adjustments/threshold-1.psd",
        "adjustments/threshold-128.psd",
        "adjustments/threshold-255.psd",
    ],
)
def test_adjustment_threshold(psd_file: str) -> None:
    """Test conversion quality of threshold adjustment layer."""
    # Threshold is a binary operation with some tolerance for anti-aliasing
    # threshold-128 has slightly higher error due to more edge pixels
    if "threshold-128" in psd_file:
        threshold = 0.03
    else:
        threshold = 0.02
    evaluate_quality(psd_file, threshold)


@pytest.mark.parametrize(
    "psd_file,threshold",
    [
        ("adjustments/colorbalance-s0_0_0-m0_0_0-h0_0_0.psd", 0.01),
        ("adjustments/colorbalance-s+50_0_-50-m0_0_0-h0_0_0.psd", 0.03),
        ("adjustments/colorbalance-s0_0_0-m-50_0_+50-h0_0_0.psd", 0.02),
        ("adjustments/colorbalance-s0_0_0-m0_0_0-h0_-50_-50.psd", 0.03),
        # Note: This file demonstrates neutral color preservation limitation
        # White pixels become tinted (RGB(255,127,127)) vs Photoshop keeping them white
        ("adjustments/colorbalance-s0_0_0-m0_0_0-h0_-50_-50-nolum.psd", 0.04),
        (
            "adjustments/colorbalance-s+100_+100_+100-m+100_+100_+100-h+100_+100_+100.psd",
            0.08,
        ),
        # Extreme negative adjustments marked as xfail due to high error from
        # color clipping, neutral color preservation, and grayscale approximation
        pytest.param(
            "adjustments/colorbalance-s-100_-100_-100-m-100_-100_-100-h-100_-100_-100.psd",
            0.36,
            marks=pytest.mark.xfail(
                reason=(
                    "Extreme negative adjustment with preserve luminosity has "
                    "high error (MSE ~0.35) due to color clipping and neutral "
                    "color preservation limitation"
                ),
                strict=False,
            ),
        ),
        # Note: -nolum suffix files have luminosity=0 (preserve luminosity DISABLED)
        (
            "adjustments/colorbalance-s+100_+100_+100-m+100_+100_+100-h+100_+100_+100-nolum.psd",
            0.02,
        ),
        pytest.param(
            "adjustments/colorbalance-s-100_-100_-100-m-100_-100_-100-h-100_-100_-100-nolum.psd",
            0.30,
            marks=pytest.mark.xfail(
                reason="Extreme negative adjustment has high error (MSE ~0.30) "
                "due to color clipping and neutral color preservation limitation",
                strict=False,
            ),
        ),
    ],
)
def test_adjustment_colorbalance(psd_file: str, threshold: float) -> None:
    """Test conversion quality of color balance adjustment layer.

    Note: Extreme negative adjustments (-100) are marked as xfail due to
    high error from color clipping, neutral color preservation, and the
    grayscale approximation used for luminance.
    """
    evaluate_quality(psd_file, threshold)


def test_adjustment_colorbalance_noop() -> None:
    """Test that ColorBalance with zero adjustments returns None (no filter created)."""
    # Load the no-op test fixture
    psd = PSDImage.open(
        get_fixture("adjustments/colorbalance-s0_0_0-m0_0_0-h0_0_0.psd")
    )

    # Find the ColorBalance layer
    colorbalance_layer = None
    for layer in psd.descendants():
        if layer.kind == "colorbalance":
            colorbalance_layer = layer
            break

    assert colorbalance_layer is not None, "ColorBalance layer not found in fixture"
    assert isinstance(colorbalance_layer, ColorBalance)

    # Verify parameters are all zero
    assert colorbalance_layer.shadows == (0, 0, 0)
    assert colorbalance_layer.midtones == (0, 0, 0)
    assert colorbalance_layer.highlights == (0, 0, 0)

    # Create converter and test the method directly
    converter = Converter(psd)

    # Call add_color_balance_adjustment directly
    result = converter.add_color_balance_adjustment(colorbalance_layer)

    # Should return None for no-op case
    assert result is None, (
        "Expected None for no-op ColorBalance, but filter was created"
    )


@pytest.mark.parametrize(
    ("psd_file", "threshold"),
    [
        ("adjustments/curves-rgb.psd", 0.02),
        ("adjustments/curves-r.psd", 0.02),
        ("adjustments/curves-g.psd", 0.02),
        ("adjustments/curves-b.psd", 0.01),
        ("adjustments/curves-r-g-b.psd", 0.01),
        ("adjustments/curves-rgb-r.psd", 0.02),
        ("adjustments/curves-rgb-extreme.psd", 0.01),
    ],
)
def test_adjustment_curves(psd_file: str, threshold: float) -> None:
    """Test conversion quality of curves adjustment layer."""
    evaluate_quality(psd_file, threshold)


def test_adjustment_curves_legacy_map() -> None:
    """A legacy map uses its 256 values directly as the SVG lookup table."""
    psd = PSDImage.open(get_fixture("adjustments/curves-legacy-map.psd"))
    layer = cast(
        Curves, next(layer for layer in psd.descendants() if layer.kind == "curves")
    )
    assert layer.data is not None
    extra = cast(list[CurvesExtraItem], layer.data.extra)
    values = extra[0].points
    expected = [value / 255 for value in values]

    for lut in Converter(psd)._generate_curves_luts(layer, layer.data):
        assert lut == pytest.approx(expected)

    document = SVGDocument.from_psd(psd)
    functions = [
        node
        for node in document.svg.iter()
        if node.tag.rpartition("}")[2] in {"feFuncR", "feFuncG", "feFuncB"}
    ]
    assert len(functions) == 3
    for function in functions:
        table = [float(value) for value in function.attrib["tableValues"].split()]
        assert len(table) == 256
        for index in (0, 32, 128, 255):
            assert table[index] == pytest.approx(values[index] / 255, abs=0.005)


def test_adjustment_curves_legacy_map_channel_composition() -> None:
    """Per-channel maps apply after the composite map."""
    psd = PSDImage.open(get_fixture("adjustments/curves-legacy-map.psd"))
    layer = cast(
        Curves, next(layer for layer in psd.descendants() if layer.kind == "curves")
    )
    assert layer.data is not None
    extra = cast(list[CurvesExtraItem], layer.data.extra)
    inverted = [0] * 256
    for index in range(256):
        inverted[index] = 255 - index
    red_map = CurvesExtraItem(channel_id=1)
    red_map.points = inverted
    extra.append(red_map)

    red, green, blue = Converter(psd)._generate_curves_luts(layer, layer.data)
    composite = extra[0].points
    for index in (0, 32, 128, 255):
        assert red[index] == pytest.approx(1 - composite[index] / 255)
        assert green[index] == pytest.approx(composite[index] / 255)
        assert blue[index] == pytest.approx(composite[index] / 255)


@pytest.mark.parametrize(
    ("psd_file", "threshold"),
    [
        ("adjustments/levels-identity.psd", 0.01),
        ("adjustments/levels-rgb-1.psd", 0.01),
        ("adjustments/levels-rgb-2.psd", 0.01),
        ("adjustments/levels-r-g-b.psd", 0.01),
        ("adjustments/levels-rgb-extreme-1.psd", 0.02),
        (
            "adjustments/levels-rgb-extreme-2.psd",
            0.04,
        ),  # Higher threshold for extreme darkening
        ("adjustments/levels-rgb-extreme-3.psd", 0.01),
        ("adjustments/levels-rgb-extreme-4.psd", 0.01),
        ("adjustments/levels-rgb-invert.psd", 0.01),
    ],
)
def test_adjustment_levels(psd_file: str, threshold: float) -> None:
    """Test conversion quality of levels adjustment layer."""
    evaluate_quality(psd_file, threshold)


def test_adjustment_levels_noop() -> None:
    """Test that Levels with identity adjustments returns None (no filter created)."""
    # Load the identity test fixture
    psd = PSDImage.open(get_fixture("adjustments/levels-identity.psd"))

    # Find the Levels layer
    levels_layer = None
    for layer in psd.descendants():
        if layer.kind == "levels":
            levels_layer = layer
            break

    assert levels_layer is not None, "Levels layer not found in fixture"
    assert isinstance(levels_layer, Levels)

    # Verify parameters are identity
    assert levels_layer.data is not None
    for i in range(4):
        record = levels_layer.data[i]
        assert record.input_floor == 0
        assert record.input_ceiling == 255
        assert record.output_floor == 0
        assert record.output_ceiling == 255
        assert record.gamma == 100

    # Create converter and test the method directly
    converter = Converter(psd)

    # Call add_levels_adjustment directly
    result = converter.add_levels_adjustment(levels_layer)

    # Should return None for identity case
    assert result is None, "Expected None for identity Levels, but filter was created"


@pytest.mark.parametrize(
    "psd_file",
    [
        "texts/paragraph-shapetype0-justification0.psd",
        "texts/paragraph-shapetype0-justification1.psd",
        "texts/paragraph-shapetype0-justification2.psd",
    ],
)
def test_text_paragraph_justification(psd_file: str) -> None:
    """Test text paragraph justification handling."""
    # We need a higher threshold depending on the available fonts.
    evaluate_quality(psd_file, 0.02)


def test_convert_with_options(tmp_path: Path) -> None:
    """Test convert() function with various options."""
    input_path = get_fixture("shapes/rectangle-1.psd")
    output_path = str(tmp_path / "output.svg")
    images_path = str(tmp_path / "images")

    # Test with enable_text=False
    convert(
        input_path,
        output_path,
        image_prefix=images_path,
        enable_text=False,
    )
    assert os.path.exists(output_path)

    # Test with enable_live_shapes=False
    output_path2 = str(tmp_path / "output2.svg")
    convert(
        input_path,
        output_path2,
        image_prefix=images_path,
        enable_live_shapes=False,
    )
    assert os.path.exists(output_path2)

    # Test with enable_title=False
    output_path3 = str(tmp_path / "output3.svg")
    convert(
        input_path,
        output_path3,
        image_prefix=images_path,
        enable_title=False,
    )
    assert os.path.exists(output_path3)

    # Test with different image_format
    output_path4 = str(tmp_path / "output4.svg")
    convert(
        input_path,
        output_path4,
        image_prefix=images_path,
        image_format="png",
    )
    assert os.path.exists(output_path4)

    # Test with text_letter_spacing_offset
    output_path5 = str(tmp_path / "output5.svg")
    convert(
        input_path,
        output_path5,
        image_prefix=images_path,
        text_letter_spacing_offset=-0.015,
    )
    assert os.path.exists(output_path5)


def test_image_prefix_dot(tmp_path: Path) -> None:
    """Test image_prefix='.' saves images in same directory as SVG."""
    input_path = get_fixture("layer-types/pixel-layer.psd")

    # Create a subdirectory for output
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    output_path = str(output_dir / "pixel-layer.svg")

    # Convert with image_prefix="."
    convert(input_path, output_path, image_prefix=".")

    # Check that SVG exists
    assert os.path.exists(output_path)

    # Check that image file exists in the same directory
    expected_image = output_dir / "01.webp"
    assert expected_image.exists(), f"Expected image file at {expected_image}"

    # Verify the href in the SVG is correct (relative path)
    with open(output_path, "r", encoding="utf-8") as f:
        svg_content = f.read()
        assert 'href="01.webp"' in svg_content, "Expected href='01.webp' in SVG"


def test_image_prefix_with_subdirectory(tmp_path: Path) -> None:
    """Test image_prefix with subdirectory path."""
    input_path = get_fixture("layer-types/pixel-layer.psd")
    output_path = str(tmp_path / "output.svg")

    # Convert with image_prefix="images/"
    convert(input_path, output_path, image_prefix="images/img")

    # Check that SVG exists
    assert os.path.exists(output_path)

    # Check that image file exists in subdirectory
    expected_image = tmp_path / "images" / "img01.webp"
    assert expected_image.exists(), f"Expected image file at {expected_image}"

    # Verify the href in the SVG is correct (relative path)
    with open(output_path, "r", encoding="utf-8") as f:
        svg_content = f.read()
        # On Windows, path separator might be different
        assert (
            'href="images/img01.webp"' in svg_content
            or 'href="images\\img01.webp"' in svg_content
        ), "Expected href='images/img01.webp' in SVG"


def test_image_prefix_nested_output_directory(tmp_path: Path) -> None:
    """Test image_prefix with nested output directory structure."""
    input_path = get_fixture("layer-types/pixel-layer.psd")

    # Create nested directory structure
    output_dir = tmp_path / "nested" / "deep" / "path"
    output_dir.mkdir(parents=True)
    output_path = str(output_dir / "output.svg")

    # Convert with image_prefix="."
    convert(input_path, output_path, image_prefix=".")

    # Check that SVG exists
    assert os.path.exists(output_path)

    # Check that image file exists in the same directory
    expected_image = output_dir / "01.webp"
    assert expected_image.exists(), f"Expected image file at {expected_image}"

    # Verify the href in the SVG is correct
    with open(output_path, "r", encoding="utf-8") as f:
        svg_content = f.read()
        assert 'href="01.webp"' in svg_content, "Expected href='01.webp' in SVG"
