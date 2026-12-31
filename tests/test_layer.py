"""Tests for the SVG structure produced by layer conversion."""

import logging
from pathlib import Path
from typing import cast
from xml.etree import ElementTree as ET

import pytest
from psd_tools import PSDImage
from psd_tools.api import layers
from psd_tools.constants import BlendMode, Tag

from psd2svg import ResourceLimits, SVGDocument
from psd2svg.core.converter import Converter
from psd2svg.core.layer import DEFINITION_TAGS
from psd2svg.rasterizer import PlaywrightRasterizer
from tests.conftest import get_fixture, requires_playwright

SVG_NS = "{http://www.w3.org/2000/svg}"


def build_svg(psd_file: str, optimize: bool = False) -> ET.Element:
    """Convert a fixture and parse the resulting SVG."""
    document = SVGDocument.from_psd(PSDImage.open(get_fixture(psd_file)))
    return ET.fromstring(document.tostring(optimize=optimize))


class TestArtboardBackground:
    """Test that an artboard paints its background behind its content."""

    @pytest.mark.parametrize("optimize", [False, True])
    def test_background_rect_per_type(self, optimize: bool) -> None:
        """Test white, black, transparent and custom color backgrounds.

        The artboards are, in order, white, black, transparent and custom. Photoshop
        stores white in the color of every type but custom, so black must come
        from the background type.
        """
        svg = build_svg("layer-types/artboard-background.psd", optimize)
        fills = [
            [
                (r.get("x"), r.get("y"), r.get("width"), r.get("height"), r.get("fill"))
                for r in artboard.findall(f"{SVG_NS}rect")
            ]
            for artboard in svg.findall(f"{SVG_NS}svg")
        ]
        assert fills == [
            [("0", "0", "100", "100", "#ffffff")],
            [("120", "0", "100", "100", "#000000")],
            [],
            [("360", "0", "100", "100", "#9c190f")],
        ]
        # The background sits behind the content.
        for artboard in svg.findall(f"{SVG_NS}svg"):
            tags = [child.tag for child in artboard]
            if f"{SVG_NS}rect" in tags:
                assert tags[0] == f"{SVG_NS}rect"


class TestGroupFillOpacity:
    """Test that group fill opacity is applied to the content only."""

    @pytest.mark.parametrize("optimize", [False, True])
    def test_fill_opacity_multiplies_layer_opacity(self, optimize: bool) -> None:
        """Test fill opacity without effects, in document order.

        The fixture groups are 'Fill 50 Pass Through', 'Fill 50 Normal',
        'Fill 0' and 'Fill 25 Opacity 50' (0.25 * 0.5 rounds to 0.13).
        """
        svg = build_svg("layer-types/group-fill-opacity.psd", optimize)
        groups = svg.findall(f"{SVG_NS}g")
        assert [g.get("opacity") for g in groups] == ["0.5", "0.5", "0", "0.13"]

    @pytest.mark.parametrize("optimize", [False, True])
    def test_fill_opacity_is_not_applied_to_effects(self, optimize: bool) -> None:
        """Test that layer effects keep the original alpha of the content.

        The fixture groups are 'Overlay Fill 50', 'Overlay Fill 0' and
        'Overlay Fill 50 Multiply', each with a color overlay at 50% effect
        opacity. The content is faded by the fill opacity while the overlay
        keeps its own opacity, so the second group renders as its overlay only.
        """
        svg = build_svg("effects/color-overlay-10-group-fill-opacity.psd", optimize)

        # The content is defined in <defs> and keeps the original alpha.
        definitions = [
            g for defs in svg.iter(f"{SVG_NS}defs") for g in defs.findall(f"{SVG_NS}g")
        ]
        assert len(definitions) == 3
        assert all("opacity" not in g.attrib for g in definitions)

        uses = svg.findall(f"{SVG_NS}use")
        fills = [use for use in uses if "filter" not in use.attrib]
        effects = [use for use in uses if "filter" in use.attrib]
        assert [use.get("opacity") for use in fills] == ["0.5", "0", "0.5"]
        assert [use.get("opacity") for use in effects] == ["0.5", "0.5", "0.5"]

        # Every element references a definition rather than duplicating it.
        ids = {g.get("id") for g in definitions}
        assert {use.get("href") for use in uses} == {f"#{id_}" for id_ in ids}

    @pytest.mark.parametrize("optimize", [False, True])
    def test_group_blend_mode_is_applied_to_the_fill(self, optimize: bool) -> None:
        """Test that the group blend mode travels with the fill, not the effect.

        Only the third fixture group blends, so exactly one element may carry
        mix-blend-mode, and it must be the one carrying the fill opacity.
        """
        svg = build_svg("effects/color-overlay-10-group-fill-opacity.psd", optimize)
        blended = [
            use
            for use in svg.findall(f"{SVG_NS}use")
            if "mix-blend-mode" in use.get("style", "")
        ]
        assert len(blended) == 1
        assert "mix-blend-mode: multiply" in blended[0].get("style", "")
        assert "filter" not in blended[0].attrib
        assert blended[0].get("opacity") == "0.5"

    @pytest.mark.parametrize("optimize", [False, True])
    def test_reduced_fill_opacity_isolates_the_content(self, optimize: bool) -> None:
        """Test that a group with reduced fill opacity composites on its own.

        Photoshop stops treating a pass-through group as pass-through once its
        fill opacity drops below 100%, so the content must not blend with the
        backdrop through the <use> reference.
        """
        svg = build_svg("effects/color-overlay-10-group-fill-opacity.psd", optimize)
        definitions = [
            g for defs in svg.iter(f"{SVG_NS}defs") for g in defs.findall(f"{SVG_NS}g")
        ]
        assert len(definitions) == 3
        assert all("isolation: isolate" in g.get("style", "") for g in definitions)


class TestClippingBase:
    """Test that a clipping base paints the same inside and outside the mask."""

    def test_shape_without_vector_mask_uses_raster_clipping_base(self) -> None:
        """A shape with raster pixels but no vector path still clips its sibling."""
        psdimage = PSDImage.open(get_fixture("clipping/shape-with-clip-stroke.psd"))
        base = next(layer for layer in psdimage.descendants() if layer.clip_layers)
        assert isinstance(base, layers.ShapeLayer)
        for tag in (Tag.VECTOR_MASK_SETTING1, Tag.VECTOR_MASK_SETTING2):
            base.tagged_blocks.pop(tag, None)
        assert base.has_pixels() and base.has_stroke() and not base.has_vector_mask()

        svg = ET.fromstring(SVGDocument.from_psd(psdimage).tostring(optimize=False))
        assert not list(svg.iter(f"{SVG_NS}clipPath"))
        masks = list(svg.iter(f"{SVG_NS}mask"))
        assert len(masks) == 1
        assert list(masks[0].iter(f"{SVG_NS}image"))
        assert any(image.get("mask") for image in svg.iter(f"{SVG_NS}image"))

    @pytest.mark.parametrize(
        "psd_file, points",
        [
            # A shadow cast from outside the base, and one leaving it.
            ("clipping/clipped-drop-shadow.psd", [(38, 15), (46, 44), (44, 15)]),
            # Inside strokes follow the layer, outside strokes stop at the base.
            ("clipping/clipped-stroke-effect.psd", [(38, 30), (30, 38), (42, 14)]),
        ],
    )
    def test_clipped_layer_effects_stay_inside_the_base(
        self, psd_file: str, points: list[tuple[int, int]]
    ) -> None:
        """Test that effects use the unclipped layer and paint inside the base."""
        psdimage = PSDImage.open(get_fixture(psd_file))
        expected = psdimage.topil()
        assert expected is not None
        actual = SVGDocument.from_psd(psdimage).rasterize()
        for point in points:
            assert actual.convert("RGB").getpixel(point) == pytest.approx(
                expected.convert("RGB").getpixel(point), abs=2
            ), point

    def test_clipped_group_is_wrapped_to_keep_its_effects_unclipped(self) -> None:
        """Test that the content referenced by effects does not carry the clipping."""
        psdimage = PSDImage.open(
            get_fixture("clipping/group-with-clip-stroke-effect.psd")
        )
        group = next(
            layer
            for layer in psdimage.descendants()
            if isinstance(layer, layers.Group) and layer.has_effects()
        )
        converter = Converter(psdimage)
        converter._add_clipped_layer(group, 0, {"mask": "url(#clip)"})

        painted = [node for node in converter.svg if node.tag not in DEFINITION_TAGS]
        assert painted and all(node.get("mask") == "url(#clip)" for node in painted)
        referenced = {use.get("href") for use in converter.svg.iter("use")}
        targets = [
            node for node in converter.svg.iter() if f"#{node.get('id')}" in referenced
        ]
        assert targets and not any("mask" in node.attrib for node in targets)

    def test_clipped_text_without_effects_is_clipped(self) -> None:
        """Test that a plain text layer takes the clipping."""
        psdimage = PSDImage.open(get_fixture("texts/style-tsume.psd"))
        text = next(
            layer
            for layer in psdimage.descendants()
            if isinstance(layer, layers.TypeLayer) and not layer.has_effects()
        )
        converter = Converter(psdimage)
        converter._add_clipped_layer(text, 0, {"mask": "url(#clip)"})

        painted = [node for node in converter.svg if node.tag not in DEFINITION_TAGS]
        assert painted and all(node.get("mask") == "url(#clip)" for node in painted)

    def test_clipping_mask_covers_an_off_canvas_base(self) -> None:
        """Test that the clipping group survives outside the canvas."""
        psdimage = PSDImage.open(get_fixture("clipping/clipped-drop-shadow.psd"))
        base = next(layer for layer in psdimage.descendants() if layer.clip_layers)
        base.left = -10
        converter = Converter(psdimage)
        with converter.add_clipping_target(base) as attrib:
            assert attrib is not None

        mask = next(converter.svg.iter("mask"))
        assert (mask.get("x"), mask.get("width")) == ("-10", "74")

    def test_clipping_mask_covers_hidden_children_of_a_group_base(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test that the mask region includes hidden content that gets emitted."""
        psdimage = PSDImage.open(get_fixture("clipping/group-with-clip-stroke.psd"))
        base = next(layer for layer in psdimage.descendants() if layer.clip_layers)
        assert isinstance(base, layers.Group)
        base[0].visible = False
        monkeypatch.setattr(
            layers.ShapeLayer, "bbox", property(lambda self: (-10, 2, 31, 31))
        )
        converter = Converter(psdimage, include_hidden_layers=True)
        with converter.add_clipping_target(base) as attrib:
            assert attrib is not None

        mask = next(
            node
            for node in converter.svg.iter("mask")
            if node.get("class") is None and node.get("maskUnits")
        )
        assert mask.get("x") == "-10"

    @requires_playwright
    def test_clipped_foreign_object_text_is_clipped(self) -> None:
        """Test that wrapped text paints only inside the clipping."""
        psdimage = PSDImage.open(get_fixture("texts/box-ArialMT-32.psd"))
        text = next(
            layer
            for layer in psdimage.descendants()
            if isinstance(layer, layers.TypeLayer)
        )
        converter = Converter(psdimage, text_wrapping_mode=1)
        middle = (text.left + text.right) // 2
        mask = converter.create_node(
            "mask", id="clip", maskUnits="userSpaceOnUse", mask_type="alpha"
        )
        with converter.set_current(mask):
            converter.create_node("rect", width=middle, height=psdimage.height)
        converter._add_clipped_layer(text, 0, {"mask": "url(#clip)"})
        assert next(converter.svg.iter("foreignObject"), None) is not None

        with PlaywrightRasterizer() as rasterizer:
            image = rasterizer.from_string(ET.tostring(converter.svg, "unicode"))
        alpha = image.getchannel("A")
        assert alpha.crop((0, 0, middle, image.height)).getbbox() is not None
        assert alpha.crop((middle, 0, image.width, image.height)).getbbox() is None

    def test_clipped_masked_element_keeps_its_blend_mode(self) -> None:
        """Test that the wrapper takes over the blending of a masked element."""
        converter = Converter(PSDImage.new("RGB", (8, 8)))
        converter.create_node(
            "rect", mask="url(#layer)", style="mix-blend-mode: multiply"
        )
        converter._clip_elements(0, {"mask": "url(#clip)"})

        (group,) = converter.svg
        assert group.get("mask") == "url(#clip)"
        assert group.get("style") == "mix-blend-mode: multiply"
        assert group[0].attrib == {"mask": "url(#layer)"}

    def test_shape_without_vector_mask_uses_raster_effects(self) -> None:
        """Effects on a shape without a vector path render from its pixels."""
        psdimage = PSDImage.open(
            get_fixture("clipping/shape-mask-with-clip-stroke-effect.psd")
        )
        base = next(layer for layer in psdimage.descendants() if layer.clip_layers)
        assert isinstance(base, layers.ShapeLayer)
        for tag in (Tag.VECTOR_MASK_SETTING1, Tag.VECTOR_MASK_SETTING2):
            base.tagged_blocks.pop(tag, None)
        assert base.has_effects() and not base.has_vector_mask()

        svg = ET.fromstring(SVGDocument.from_psd(psdimage).tostring(optimize=False))
        images = {image.get("id") for image in svg.iter(f"{SVG_NS}image")}
        uses = [
            use
            for use in svg.iter(f"{SVG_NS}use")
            if use.get("href", "").removeprefix("#") in images
        ]
        assert uses
        for use in uses:
            assert use.get("fill") is None and use.get("stroke") is None
        # The stroke effect is drawn with a raster filter inside and outside
        # the clipping mask.
        assert sum(1 for use in uses if use.get("filter")) == 2

    @pytest.mark.parametrize("optimize", [False, True])
    def test_empty_pixel_base_skips_clipped_layers(
        self, monkeypatch: pytest.MonkeyPatch, optimize: bool
    ) -> None:
        """An empty base and its clips paint nothing; other layers still convert."""
        psdimage = PSDImage.open(get_fixture("clipping/pixel-with-blend.psd"))
        base = next(layer for layer in psdimage if layer.clip_layers)
        monkeypatch.setattr(base, "has_pixels", lambda: False)

        svg = ET.fromstring(SVGDocument.from_psd(psdimage).tostring(optimize=optimize))

        assert len(list(svg.iter(f"{SVG_NS}image"))) == 1  # Background only.
        assert not list(svg.iter(f"{SVG_NS}mask"))
        assert not list(svg.iter(f"{SVG_NS}defs"))

    @staticmethod
    def split_fills(svg: ET.Element) -> tuple[list[ET.Element], list[ET.Element]]:
        """Return the main fills inside and outside the clipping mask.

        Effects reference the same definition through a filter, so the main
        fill is the reference that carries no filter. A layer mask is a mask of
        its own, so the clipping mask is the one masking alpha.
        """
        masks = [
            mask
            for mask in svg.iter(f"{SVG_NS}mask")
            if mask.get("mask-type") == "alpha"
        ]
        assert len(masks) == 1
        masked = set(masks[0].iter(f"{SVG_NS}use"))
        fills = [use for use in svg.iter(f"{SVG_NS}use") if "filter" not in use.attrib]
        return (
            [use for use in fills if use in masked],
            [use for use in fills if use not in masked],
        )

    @pytest.mark.parametrize("optimize", [False, True])
    @pytest.mark.parametrize(
        "psd_file",
        [
            "clipping/pixel-with-clip-fill-opacity.psd",
            "clipping/group-with-clip-fill-opacity.psd",
        ],
    )
    def test_fill_opacity_and_blend_mode_survive_clipping(
        self, psd_file: str, optimize: bool
    ) -> None:
        """Test that the visible base keeps the fill opacity and the blend mode.

        Both fixtures hold a base at 25% fill opacity blending in multiply. The
        base has effects, so its content is defined in <defs> and the copy
        painted outside the mask has to repeat the main fill instead of
        referencing the bare definition.
        """
        svg = build_svg(psd_file, optimize)
        masked, visible = self.split_fills(svg)
        assert len(masked) == 1
        assert len(visible) == 1
        assert visible[0].get("href") == masked[0].get("href")
        assert visible[0].get("opacity") == masked[0].get("opacity") == "0.25"
        assert "mix-blend-mode: multiply" in visible[0].get("style", "")

    @pytest.mark.parametrize("optimize", [False, True])
    def test_vector_base_keeps_its_paint(self, optimize: bool) -> None:
        """Test that a shape base with effects is painted and stroked.

        A shape layer that carries a layer mask is clipped through a <mask>,
        where the shape definition holds the geometry only. The stroke of the
        base paints over the clipped layers.
        """
        svg = build_svg("clipping/shape-mask-with-clip-stroke-effect.psd", optimize)

        definitions = list(svg.iter(f"{SVG_NS}path"))
        assert len(definitions) == 1
        assert "fill" not in definitions[0].attrib

        masked, visible = self.split_fills(svg)
        assert len(masked) == 2
        fill, stroke = visible
        assert fill.get("fill") == "#7f7f7f"
        assert stroke.get("fill") == "none"
        assert stroke.get("stroke") == "#000000"
        clipped = [
            image for image in svg.findall(f"{SVG_NS}image") if image.get("mask")
        ]
        assert len(clipped) == 1
        assert list(svg).index(clipped[0]) == list(svg).index(stroke) - 1

    @pytest.mark.parametrize("optimize", [False, True])
    def test_full_fill_opacity_group_references_the_definition(
        self, optimize: bool
    ) -> None:
        """Test that a group base only splits its fill once it is reduced.

        A group with effects keeps its content and its layer attributes on the
        group node while the fill opacity is 100%, so the copy painted outside
        the mask is a plain reference.
        """
        svg = build_svg("clipping/group-with-clip-stroke-effect.psd", optimize)
        masked, visible = self.split_fills(svg)
        assert masked == []
        assert len(visible) == 1
        assert visible[0].attrib.keys() == {"href"}

    @pytest.mark.parametrize("optimize", [False, True])
    def test_fill_opacity_is_not_applied_twice_without_effects(
        self, optimize: bool
    ) -> None:
        """Test that a base without effects keeps carrying its own attributes.

        Without effects the layer node itself carries the fill opacity and the
        blend mode, and the reference painted outside the mask must not apply
        them a second time. No fixture holds that combination, so the base of
        a plain clipping fixture is faded here.
        """
        psdimage = PSDImage.open(get_fixture("clipping/pixel-with-blend.psd"))
        base = next(
            layer for layer in psdimage.descendants() if layer.name == "Rectangle 1"
        )
        base.fill_opacity = 64
        base.blend_mode = BlendMode.MULTIPLY
        svg = ET.fromstring(SVGDocument.from_psd(psdimage).tostring(optimize=optimize))

        masked, visible = self.split_fills(svg)
        assert masked == []
        assert len(visible) == 1
        assert "opacity" not in visible[0].attrib
        assert "mix-blend-mode" not in visible[0].get("style", "")
        image = next(
            image
            for image in svg.iter(f"{SVG_NS}image")
            if image.get("opacity") is not None
        )
        assert image.get("opacity") == "0.25"
        assert "mix-blend-mode: multiply" in image.get("style", "")


class TestTextFill:
    """Test the main fill of a text layer that has effects."""

    @pytest.mark.parametrize("optimize", [False, True])
    def test_fill_carries_fill_opacity_and_blend_mode(self, optimize: bool) -> None:
        """Test that the text content is painted like any other main fill.

        The content is defined in <defs> and referenced once for the text
        itself and once per effect, so the fill opacity and the blend mode
        belong to the reference that carries no filter.
        """
        psdimage = PSDImage.open(get_fixture("effects/stroke-3-text.psd"))
        text = next(layer for layer in psdimage.descendants() if layer.has_effects())
        text.fill_opacity = 64
        text.blend_mode = BlendMode.MULTIPLY
        svg = ET.fromstring(SVGDocument.from_psd(psdimage).tostring(optimize=optimize))

        uses = list(svg.iter(f"{SVG_NS}use"))
        fills = [use for use in uses if "filter" not in use.attrib]
        effects = [use for use in uses if "filter" in use.attrib]
        assert len(fills) == 1
        assert fills[0].get("opacity") == "0.25"
        assert "mix-blend-mode: multiply" in fills[0].get("style", "")
        # Effects keep the original alpha and do not blend with the backdrop.
        assert effects
        assert all("opacity" not in use.attrib for use in effects)
        assert all("mix-blend-mode" not in use.get("style", "") for use in effects)


class TestConversionParameters:
    """Test that conversion parameters stay out of the SVG output."""

    @pytest.mark.parametrize(
        "psd_file",
        [
            "layer-types/solid-color-fill.psd",
            "layer-types/gradient-fill.psd",
            "layer-types/pattern-fill.psd",
            "layer-types/invert.psd",
            "layer-types/posterize.psd",
            "layer-types/artboard.psd",
            "adjustments/invert-clipping-mask.psd",
        ],
    )
    @pytest.mark.parametrize("optimize", [False, True])
    def test_depth_is_not_written_as_an_attribute(
        self, psd_file: str, optimize: bool
    ) -> None:
        """Test that the nesting depth of a layer does not reach the output.

        Fill and adjustment converters used to collect the dispatch keyword in
        their extra attributes and write it out as `depth` on the node.
        """
        nodes = list(build_svg(psd_file, optimize).iter())
        assert len(nodes) > 1
        assert all("depth" not in node.attrib for node in nodes)


class TestClippingBaseDepth:
    """Test the nesting depth accounted for a clipping base.

    The fixture nests the clipping base three levels down::

        Background
        A
          B
            C        <- clipping base
              D
                Leaf
            Clip     <- clipped to C

    so `add_children` is entered for D at depth 4. The clipping base used to be
    converted by a bare `add_layer(layer)` call that restarted the count at 0,
    which capped the walk at depth 2 and let a PSD slip past `max_layer_depth`.
    """

    FIXTURE = "clipping/nested-group-with-clip.psd"

    def test_clipping_base_is_converted_at_its_own_depth(self) -> None:
        """Test that the clipping base keeps the depth it sits at.

        Being a clipping base does not nest a layer any deeper, so it is
        converted at the depth a plain sibling would be, neither restarted at
        zero nor pushed a level down like the clip layers it carries.
        """
        psdimage = PSDImage.open(get_fixture(self.FIXTURE))
        converter = Converter(psdimage)
        base = next(layer for layer in psdimage.descendants() if layer.clip_layers)

        depths: list[int] = []
        add_layer = converter.add_layer

        def record(
            layer: layers.Layer, depth: int = 0, **attrib: str
        ) -> ET.Element | None:
            depths.append(depth)
            return add_layer(layer, depth=depth, **attrib)

        converter.add_layer = record  # type: ignore[method-assign]
        with converter.add_clipping_target(base, depth=7):
            pass

        assert depths[0] == 7

    @pytest.mark.parametrize("max_layer_depth", [3, 4])
    def test_depth_limit_counts_through_a_clipping_base(
        self, max_layer_depth: int
    ) -> None:
        """Test that the limit sees the layers nested under a clipping base.

        Both limits are below the depth of 4 the fixture actually reaches, and
        both used to convert without complaint.
        """
        psdimage = PSDImage.open(get_fixture(self.FIXTURE))
        with pytest.raises(ValueError, match="exceeds limit"):
            SVGDocument.from_psd(
                psdimage,
                resource_limits=ResourceLimits(max_layer_depth=max_layer_depth),
            )

    def test_depth_limit_is_checked_before_the_base_bbox(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test that a group base past the limit is not walked for its bbox."""

        def walk(*args: object, **kwargs: object) -> None:
            pytest.fail("bbox walked before the depth limit")

        psdimage = PSDImage.open(get_fixture("clipping/group-with-clip-stroke.psd"))
        monkeypatch.setattr(layers.Group, "extract_bbox", walk)
        with pytest.raises(ValueError, match="exceeds limit"):
            SVGDocument.from_psd(
                psdimage,
                include_hidden_layers=True,
                resource_limits=ResourceLimits(max_layer_depth=1),
            )

    def test_depth_limit_above_the_nesting_still_converts(self) -> None:
        """Test that the limit does not fire on a file that stays within it."""
        psdimage = PSDImage.open(get_fixture(self.FIXTURE))
        document = SVGDocument.from_psd(
            psdimage, resource_limits=ResourceLimits(max_layer_depth=5)
        )
        assert document.tostring()


def backdrop_references(svg: ET.Element) -> dict[str, int]:
    """Count the <use> references to each backdrop symbol."""
    nodes = [(node.tag.rpartition("}")[2], node) for node in svg.iter()]
    counts = {node.get("id", ""): 0 for tag, node in nodes if tag == "symbol"}
    for tag, node in nodes:
        target = node.get("href", "").removeprefix("#")
        if tag == "use" and target in counts:
            counts[target] += 1
    return counts


class TestAdjustmentBackdrop:
    """Test how often an adjustment references the backdrop it filters."""

    @pytest.mark.parametrize("optimize", [False, True])
    def test_opaque_adjustment_references_backdrop_once(self, optimize: bool) -> None:
        """Test that an unmasked, opaque, normal adjustment drops the plain copy."""
        svg = build_svg("adjustments/posterize-levels4.psd", optimize)
        assert list(backdrop_references(svg).values()) == [1]

    @pytest.mark.parametrize(
        "psd_file", ["adjustments/posterize-levels4.psd", "adjustments/invert-mask.psd"]
    )
    def test_stacked_adjustments_reference_each_backdrop_once(
        self, psd_file: str
    ) -> None:
        """Test that a stack of adjustments keeps the render tree linear."""
        psdimage = PSDImage.open(get_fixture(psd_file))
        adjustment = next(
            layer
            for layer in psdimage.descendants()
            if isinstance(layer, layers.AdjustmentLayer)
        )
        converter = Converter(psdimage)
        converter.build()
        with converter.set_current(converter.svg):
            for _ in range(3):
                converter.add_layer(adjustment)
        assert list(backdrop_references(converter.svg).values()) == [1] * 4

    def test_deep_stack_does_not_nest_backdrops(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test that a deep stack of adjustments stays cheap to render."""
        psdimage = PSDImage.open(get_fixture("adjustments/invert-mask.psd"))
        children = list(psdimage)
        adjustment = next(
            layer for layer in children if isinstance(layer, layers.AdjustmentLayer)
        )
        stack = children + [adjustment] * 19
        monkeypatch.setattr(PSDImage, "__iter__", lambda self: iter(stack))
        document = SVGDocument.from_psd(psdimage)

        svg = ET.fromstring(document.tostring(optimize=False))
        assert len(backdrop_references(svg)) == 20
        assert not any(
            symbol.findall(f".//{SVG_NS}symbol")
            for symbol in svg.iter(f"{SVG_NS}symbol")
        )
        # resvg fails with "nodes limit reached" on nested backdrops.
        document.rasterize()

    @pytest.mark.parametrize("optimize", [False, True])
    def test_masked_adjustment_references_backdrop_once(self, optimize: bool) -> None:
        """Test that the filter composites the layer mask with the backdrop."""
        svg = build_svg("adjustments/invert-mask.psd", optimize)
        assert list(backdrop_references(svg).values()) == [1]
        use = next(node for node in svg.iter(f"{SVG_NS}use"))
        assert "mask" not in use.attrib
        image = next(svg.iter(f"{SVG_NS}feImage"))
        assert image.get("href", "").startswith("data:image/")

    @pytest.mark.parametrize("optimize", [False, True])
    def test_clipped_adjustment_filters_its_clipping_group_alone(
        self, optimize: bool
    ) -> None:
        """Test that the layers below the clipping base stay outside the backdrop."""
        svg = build_svg("adjustments/invert-clipping-opacity.psd", optimize)
        assert list(backdrop_references(svg).values()) == [1]
        use = next(node for node in svg.iter(f"{SVG_NS}use") if "filter" in node.attrib)
        assert "mask" not in use.attrib
        backdrop = next(svg.iter(f"{SVG_NS}symbol"))
        assert len(list(backdrop.iter(f"{SVG_NS}use"))) == 1
        assert not list(backdrop.iter(f"{SVG_NS}image"))

    def test_stacked_clipped_adjustments_reference_each_backdrop_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test that a stack of clipped adjustments keeps the render tree linear."""
        clip_layers = layers.Layer.clip_layers
        assert isinstance(clip_layers, property) and clip_layers.fget
        fget = clip_layers.fget
        monkeypatch.setattr(
            layers.Layer, "clip_layers", property(lambda self: fget(self) * 3)
        )
        svg = build_svg("adjustments/invert-clipping-opacity.psd")
        assert list(backdrop_references(svg).values()) == [1] * 3

    @pytest.mark.parametrize("optimize", [False, True])
    def test_clipping_group_blends_with_the_mode_of_its_base(
        self, optimize: bool
    ) -> None:
        """Test that a <g> around the filtered <use> carries the base blend mode."""
        svg = build_svg("adjustments/invert-clipping-blend.psd", optimize)
        group = next(
            node
            for node in svg.iter(f"{SVG_NS}g")
            if node.find(f"{SVG_NS}use[@filter]") is not None
        )
        assert "mix-blend-mode: multiply" in group.get("style", "")

    @pytest.mark.parametrize(
        "attribute, value",
        [
            ("opacity", 128),
            ("blend_mode", BlendMode.MULTIPLY),
            ("blend_mode", BlendMode.LINEAR_DODGE),
        ],
    )
    def test_translucent_adjustment_references_backdrop_once(
        self, attribute: str, value: object
    ) -> None:
        """Test that the filter composites the opacity and blend mode."""
        psdimage = PSDImage.open(get_fixture("adjustments/posterize-levels4.psd"))
        for layer in psdimage.descendants():
            if isinstance(layer, layers.AdjustmentLayer):
                setattr(layer, attribute, value)
        svg = ET.fromstring(SVGDocument.from_psd(psdimage).tostring())
        assert list(backdrop_references(svg).values()) == [1]
        use = next(node for node in svg.iter(f"{SVG_NS}use"))
        assert "opacity" not in use.attrib
        assert "mix-blend-mode" not in use.get("style", "")

    def test_mask_image_is_saved_to_file(self, tmp_path: Path) -> None:
        """Test that a mask bitmap inside the filter is saved like an <image>."""
        document = SVGDocument.from_psd(
            PSDImage.open(get_fixture("adjustments/invert-mask.psd"))
        )
        svg_file = tmp_path / "output.svg"
        document.save(str(svg_file), image_prefix="images/img", image_format="png")
        image = next(ET.parse(svg_file).iter(f"{SVG_NS}feImage"))
        assert (tmp_path / image.get("href", "")).is_file()

    def test_loaded_mask_image_is_embedded(self) -> None:
        """Test that the mask bitmap inside the filter survives export and load."""
        document = SVGDocument.from_psd(
            PSDImage.open(get_fixture("adjustments/invert-mask.psd"))
        )
        exported = document.export()
        loaded = SVGDocument.load(str(exported["svg"]), cast(dict, exported["images"]))
        image = next(ET.fromstring(loaded.tostring()).iter(f"{SVG_NS}feImage"))
        assert image.get("href", "").startswith("data:image/")

    @pytest.mark.parametrize(
        "blend_mode, logged",
        [
            (BlendMode.DARKER_COLOR, True),
            (BlendMode.LINEAR_DODGE, False),
            (BlendMode.LINEAR_BURN, False),
        ],
    )
    def test_approximated_blend_mode_is_logged(
        self, blend_mode: BlendMode, logged: bool, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Test that only approximated blend modes are logged inside the filter."""
        psdimage = PSDImage.open(get_fixture("adjustments/posterize-levels4.psd"))
        for layer in psdimage.descendants():
            if isinstance(layer, layers.AdjustmentLayer):
                layer.blend_mode = blend_mode
        with caplog.at_level(logging.DEBUG, logger="psd2svg"):
            SVGDocument.from_psd(psdimage)
        assert ("not accurately supported" in caplog.text) is logged

    def test_filter_region_covers_canvas(self) -> None:
        """Test that strokes and effects outside the backdrop bbox stay visible."""
        svg = build_svg("adjustments/posterize-levels4.psd")
        filter = next(svg.iter(f"{SVG_NS}filter"))
        assert filter.get("filterUnits") == "userSpaceOnUse"
        assert (filter.get("x"), filter.get("y")) == ("0", "0")
        assert (filter.get("width"), filter.get("height")) == (
            svg.get("width"),
            svg.get("height"),
        )
