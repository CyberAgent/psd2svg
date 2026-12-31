import contextlib
import logging
from typing import Callable, Iterator
from xml.etree import ElementTree as ET

from PIL import Image
from psd_tools import PSDImage
from psd_tools.api import adjustments, layers
from psd_tools.constants import BlendMode, Tag

from psd2svg import svg_utils
from psd2svg.core.base import ConverterProtocol, is_vector_shape
from psd2svg.core.color_utils import rgb2hex
from psd2svg.core.constants import BLEND_MODE, INACCURATE_BLEND_MODES
from psd2svg.diagnostics import Severity
from psd2svg.resource_limits import ResourceLimitError

logger = logging.getLogger(__name__)

# Artboard background type -> fill; transparent (3) is absent.
ARTBOARD_BACKGROUND_FILL = {1: "#ffffff", 2: "#000000", 4: "custom"}

# Elements that paint nothing where they are defined.
DEFINITION_TAGS = frozenset(
    {"defs", "filter", "linearGradient", "radialGradient", "pattern", "mask"}
    | {"clipPath", "symbol", "marker"}
)


def get_svg_blend_mode(psd_mode: bytes | BlendMode) -> str:
    """Convert a Photoshop blend mode, logging approximated modes.

    Raises:
        ValueError: If the blend mode is not supported.
    """
    if psd_mode not in BLEND_MODE:
        raise ValueError(f"Unsupported blend mode: {psd_mode!r}")

    svg_mode = BLEND_MODE[psd_mode]
    if psd_mode in INACCURATE_BLEND_MODES:
        # Format the mode name for display
        mode_name = (
            psd_mode.name
            if hasattr(psd_mode, "name")
            else psd_mode.decode()
            if isinstance(psd_mode, bytes)
            else str(psd_mode)
        )
        logger.debug(
            f"Blend mode '{mode_name}' is not accurately supported in SVG. "
            f"Using approximation '{svg_mode}' instead."
        )
    return svg_mode


class LayerConverter(ConverterProtocol):
    """Main layer converter mixin."""

    _clipping_group: tuple[ET.Element, int, layers.Layer] | None

    def add_layer(self, layer: layers.Layer, depth: int = 0) -> ET.Element | None:
        """Add a layer to the svg document.

        Args:
            layer: The PSD layer to add.
            depth: Current nesting depth (for resource limit checking).
        """
        # Simple registry-based dispatch.
        # Note: Type annotation simplified to avoid complex variance issues
        registry: dict[type, Callable] = {
            layers.Artboard: self.add_artboard,
            layers.Group: self.add_group,
            layers.PixelLayer: self.add_pixel,
            layers.ShapeLayer: self.add_shape,
            layers.SmartObjectLayer: self.add_pixel,
            layers.TypeLayer: self.add_text,
            adjustments.BlackAndWhite: self.add_black_and_white_adjustment,
            adjustments.BrightnessContrast: self.add_brightness_contrast_adjustment,
            adjustments.ChannelMixer: self.add_channel_mixer_adjustment,
            adjustments.ColorBalance: self.add_color_balance_adjustment,
            adjustments.ColorLookup: self.add_color_lookup_adjustment,
            adjustments.Curves: self.add_curves_adjustment,
            adjustments.Exposure: self.add_exposure_adjustment,
            adjustments.GradientFill: self.add_fill,
            adjustments.GradientMap: self.add_gradient_map_adjustment,
            adjustments.HueSaturation: self.add_hue_saturation_adjustment,
            adjustments.Invert: self.add_invert_adjustment,
            adjustments.Levels: self.add_levels_adjustment,
            adjustments.PatternFill: self.add_fill,
            adjustments.PhotoFilter: self.add_photo_filter_adjustment,
            adjustments.Posterize: self.add_posterize_adjustment,
            adjustments.SelectiveColor: self.add_selective_color_adjustment,
            adjustments.SolidColorFill: self.add_fill,
            adjustments.Threshold: self.add_threshold_adjustment,
            adjustments.Vibrance: self.add_vibrance_adjustment,
        }
        with self.isolate_failure(layer):
            if not self.include_hidden_layers and not layer.is_visible():
                logger.debug(
                    f"Layer '{layer.name}' ({layer.kind}) is invisible, skipping."
                )
                return None
            logger.debug(f"Adding layer: '{layer.name}' ({layer.kind})")
            # Default layer_fn is a plain pixel layer.
            layer_fn = registry.get(type(layer), self.add_pixel)
            if isinstance(layer, layers.ShapeLayer) and not is_vector_shape(layer):
                layer_fn = self.add_pixel
            with self.layer_context(layer):
                node = layer_fn(layer, depth=depth)
            if node is not None:
                self.record_layer_node(layer, node)
            return node
        return None

    def add_artboard(self, layer: layers.Artboard, depth: int = 0) -> ET.Element | None:
        """Add an artboard layer to the svg document."""
        node = self.create_node(
            "svg",
            class_=layer.kind,
            title=layer.name,
            x=layer.left,
            y=layer.top,
            width=layer.width,
            height=layer.height,
            viewBox=svg_utils.seq2str(
                [layer.left, layer.top, layer.width, layer.height]
            ),
            id=self.auto_id("artboard") if layer.has_effects() else None,
        )
        with self.set_current(node):
            self.add_artboard_background(layer)
            self.add_children(layer, depth=depth + 1)
        return node

    def add_artboard_background(self, layer: layers.Artboard) -> None:
        """Fill the artboard with its background; transparent adds nothing."""
        data = layer.tagged_blocks.get_data(Tag.ARTBOARD_DATA1)
        if data is None:
            return
        # Only the custom type reads the stored color, which stays white otherwise.
        fill = ARTBOARD_BACKGROUND_FILL.get(data.get(b"artboardBackgroundType", 1))
        if fill is None:
            return
        if fill == "custom":
            color = data.get(b"Clr ")
            channels = [b"Rd  ", b"Grn ", b"Bl  "]
            if color is None or any(key not in color for key in channels):
                logger.debug(f"Artboard '{layer.name}' has no RGB background color.")
                return
            fill = rgb2hex([color[key] for key in channels])
        self.create_node(
            "rect",
            x=layer.left,
            y=layer.top,
            width=layer.width,
            height=layer.height,
            fill=fill,
        )

    def add_group(self, layer: layers.Group, depth: int = 0) -> ET.Element | None:
        """Add a group layer to the svg document."""
        fill_opacity = layer.tagged_blocks.get_data(Tag.BLEND_FILL_OPACITY, 255)

        # Fill opacity applies to the group content but not to its effects, so
        # when both are present the content has to be defined in <defs> and
        # referenced by a separate <use> carrying the fill opacity. Effects then
        # reference the definition and keep the original alpha.
        if self.has_separate_fill(layer):
            defs = self.create_node("defs")
            node = self.create_node(
                "g",
                parent=defs,
                class_=layer.kind,
                title=layer.name,
                id=self.auto_id("group"),
            )
            with self.set_current(node), self._track_effects_ancestor(layer):
                self.add_children(layer, depth=depth + 1)

            self.set_opacity(layer.opacity / 255, node)
            # Reduced fill opacity makes a group composite on its own, so
            # pass-through blending no longer applies to the content.
            svg_utils.add_style(node, "isolation", "isolate")
            node = self.apply_mask(layer, node)

            self.apply_background_effects(layer, node, insert_before_target=False)
            self.apply_raster_fill(layer, node)
            self.apply_overlay_effects(layer, node)
            self.apply_stroke_effect(layer, node)
            return node

        node = self.create_node(
            "g",
            class_=layer.kind,
            title=layer.name,
            id=self.auto_id("group") if layer.has_effects() else None,
        )
        with self.set_current(node), self._track_effects_ancestor(layer):
            self.add_children(layer, depth=depth + 1)

        self.apply_background_effects(layer, node, insert_before_target=True)
        self.apply_overlay_effects(layer, node)
        self.apply_stroke_effect(layer, node)
        # Without effects, fill opacity and layer opacity simply multiply.
        self.set_opacity(fill_opacity / 255, node)
        self.set_layer_attributes(layer, node)
        node = self.apply_mask(layer, node)
        return node

    @contextlib.contextmanager
    def _track_effects_ancestor(
        self, layer: layers.Group | layers.Layer
    ) -> Iterator[None]:
        """Track descent beneath a group with active effects.

        A group's effects (e.g. a drop shadow) consume the composited alpha
        of its children, so crop_layers_to_canvas must not crop a layer
        beneath one, even if that layer has no effects of its own.
        """
        if layer.has_effects():
            self._effects_ancestor_depth += 1
        try:
            yield
        finally:
            if layer.has_effects():
                self._effects_ancestor_depth -= 1

    def add_children(
        self, group: layers.Group | layers.Artboard | PSDImage, depth: int = 0
    ) -> None:
        """Add child layers to the current node.

        Args:
            group: Group/Artboard/PSDImage to process.
            depth: Current nesting depth (for resource limit checking).

        Raises:
            ResourceLimitError: If depth exceeds resource_limits.max_layer_depth.
        """
        # Check depth limit
        if self.resource_limits and self.resource_limits.is_layer_depth_limited():
            if depth >= self.resource_limits.max_layer_depth:
                raise ResourceLimitError(
                    f"Layer depth {depth} exceeds limit {self.resource_limits.max_layer_depth}. "  # noqa: E501
                    f"PSD has deeply nested layer groups. "
                    f"To process: set PSD2SVG_MAX_LAYER_DEPTH={depth + 50} environment variable, "  # noqa: E501
                    f"or use ResourceLimits(max_layer_depth={depth + 50}) in Python API."  # noqa: E501
                )
            self.resource_limits.warn_near_limit(
                "Layer depth", depth, self.resource_limits.max_layer_depth, 0.8
            )

        for layer in group:
            with self.isolate_failure(layer):
                if layer.clipping or (
                    not self.include_hidden_layers and not layer.is_visible()
                ):
                    continue

                if layer.has_clip_layers(visible=not self.include_hidden_layers):
                    with self.add_clipping_target(layer, depth=depth) as attrib:
                        if attrib is not None:
                            for clip_layer in layer.clip_layers:
                                self._add_clipped_layer(clip_layer, depth + 1, attrib)
                else:
                    # Regular layer.
                    self.add_layer(layer, depth=depth)
            if self.has_failed(layer):
                self._report_skipped_clip_layers(layer)

    def _add_clipped_layer(
        self, layer: layers.Layer, depth: int, attrib: dict[str, str]
    ) -> None:
        """Add a layer and confine what it paints to its clipping base.

        The clipping goes on the painted elements rather than on the content they
        reference, so that effects are computed from the unclipped layer.
        """
        start = len(self.current)
        self.add_layer(layer, depth=depth)
        # An adjustment already filters its clipping group alone.
        if not isinstance(layer, layers.AdjustmentLayer):
            self._clip_elements(start, attrib)

    def _clip_elements(self, start: int, attrib: dict[str, str]) -> None:
        """Apply the clipping to the painted children of the current node."""
        painted = [
            (index, self.current[index])
            for index in range(start, len(self.current))
            if self.current[index].tag not in DEFINITION_TAGS
        ]
        referenced = {
            use.get("href") for _, node in painted for use in node.iter("use")
        }
        for index, node in painted:
            # Clip on a wrapper where the node cannot carry the attribute itself:
            # it is already masked, transformed, or the source of an effect.
            wrap = "transform" in node.attrib or (
                "id" in node.attrib and svg_utils.get_uri(node) in referenced
            )
            for name, value in attrib.items():
                if wrap or name in node.attrib:
                    group = svg_utils.create_node("g")
                    # The mask isolates the group, so the blending moves out to it.
                    svg_utils.move_style(node, group, "mix-blend-mode")
                    group.append(node)
                    self.current[index] = node = group
                svg_utils.set_attribute(node, name, value)

    def _report_skipped_clip_layers(self, base: layers.Layer) -> None:
        """Report the layers lost along with their failed clipping base."""
        with self.isolate_failure(base):
            for layer in base.clip_layers:
                if self.has_failed(layer):
                    continue
                with self.isolate_failure(layer), self.layer_context(layer):
                    if not self.include_hidden_layers and not layer.is_visible():
                        continue
                    self.report(
                        "layer-failed",
                        f"Skipped {layer.kind} layer: its clipping base failed.",
                        severity=Severity.ERROR,
                        reason="clipping-base",
                    )

    def add_pixel(self, layer: layers.Layer, depth: int = 0) -> ET.Element | None:
        """Add a general pixel-based layer to the svg document."""
        if not layer.has_pixels():
            logger.debug(
                f"Layer has no pixels, skipping: '{layer.name}' ({layer.kind})."
            )
            return None

        # Checked pre-decode against the full, pre-crop size: topil() always
        # decodes the full bbox, so crop_layers_to_canvas can't rescue an
        # oversized layer here, only reduce memory held after decoding.
        description = f"Layer '{layer.name}'"
        self.check_image_dimension(layer.width, layer.height, description=description)

        # We will later fill in the href attribute when embedding images.
        image = layer.topil()
        if image is None:
            logger.debug(
                f"Layer has no image data, skipping: '{layer.name}' ({layer.kind})."
            )
            return None

        left, top, width, height = layer.left, layer.top, layer.width, layer.height
        has_separate_fill = self.has_separate_fill(layer)
        is_offcanvas = False
        if (
            self.crop_layers_to_canvas
            and not layer.has_effects()
            and self._effects_ancestor_depth == 0
        ):
            # has_effects() is checked directly rather than
            # has_separate_fill(), which also returns False for an
            # Artboard/AdjustmentLayer regardless of has_effects() - that
            # distinction is for node structure below, not crop safety.
            cropped = self._crop_to_canvas(image, left, top, width, height)
            if cropped is None:
                # add_clipping_target() requires a node even for an empty
                # base; a zero-size placeholder renders nothing, same as an
                # uncropped off-canvas layer would have.
                logger.debug(
                    f"Layer bbox is entirely outside the canvas: "
                    f"'{layer.name}' ({layer.kind})."
                )
                is_offcanvas = True
                left, top, width, height = 0, 0, 0, 0
            else:
                image, left, top, width, height = cropped

        # Off-canvas: no image content, and the placeholder below is a
        # <rect>, not an <image>.
        image_id = (
            None
            if is_offcanvas
            else self.register_image(image.convert("RGBA"), description=description)
        )

        # Raster layers can have both fill opacity and overall opacity.
        fill_opacity = layer.tagged_blocks.get_data(Tag.BLEND_FILL_OPACITY, 255)

        # When the layer has effects, we need to create a separate <image>
        # to handle fill opacity.
        if has_separate_fill:
            defs = self.create_node("defs")
            node = self.create_node(
                "image",
                parent=defs,
                x=left,
                y=top,
                width=width,
                height=height,
                title=layer.name,
                class_=layer.kind,
                id=image_id,
            )
            self.set_opacity(layer.opacity / 255, node)
            node = self.apply_mask(layer, node)

            self.apply_background_effects(layer, node, insert_before_target=False)
            self.apply_raster_fill(layer, node)
            self.apply_overlay_effects(layer, node)
            self.apply_stroke_effect(layer, node)
        else:
            node = self.create_node(
                "rect" if is_offcanvas else "image",
                id=image_id,
                x=left,
                y=top,
                width=width,
                height=height,
                title=layer.name,
                class_=layer.kind,
            )
            if fill_opacity < 255:
                self.set_opacity(fill_opacity / 255, node)
            self.set_layer_attributes(layer, node)
            node = self.apply_mask(layer, node)
        return node

    def _crop_to_canvas(
        self, image: Image.Image, left: int, top: int, width: int, height: int
    ) -> tuple[Image.Image, int, int, int, int] | None:
        """Crop a layer's image to the intersection of its bbox and the canvas.

        Returns the cropped image with its new (left, top, width, height), or
        None if the bbox lies entirely outside the canvas.
        """
        canvas_width, canvas_height = self.psd.width, self.psd.height
        crop_left = max(left, 0)
        crop_top = max(top, 0)
        crop_right = min(left + width, canvas_width)
        crop_bottom = min(top + height, canvas_height)
        if crop_right <= crop_left or crop_bottom <= crop_top:
            return None
        if (crop_left, crop_top, crop_right, crop_bottom) == (
            left,
            top,
            left + width,
            top + height,
        ):
            return image, left, top, width, height
        cropped = image.crop(
            (crop_left - left, crop_top - top, crop_right - left, crop_bottom - top)
        )
        return (
            cropped,
            crop_left,
            crop_top,
            crop_right - crop_left,
            crop_bottom - crop_top,
        )

    def add_shape(self, layer: layers.ShapeLayer, depth: int = 0) -> ET.Element | None:
        """Add a shape layer to the svg document."""
        if self.has_separate_fill(layer):
            # We need to split the shape definition and effects.
            defs = self.create_node("defs")
            with self.set_current(defs):
                node = self.create_shape(
                    layer,
                    title=layer.name,
                    id=self.auto_id("shape"),
                    class_=layer.kind,
                )
                self.set_opacity(layer.opacity / 255.0, node)
                node = self.apply_mask(layer, node)

            # We need to set stroke for the shape here when fill is none.
            # Otherwise, effects won't use the correct alpha.
            if (
                layer.has_stroke()
                and layer.stroke is not None
                and layer.stroke.enabled
                and not layer.stroke.fill_enabled
            ):
                svg_utils.set_attribute(node, "fill", "none")
                self.set_stroke(layer, node)

            self.apply_background_effects(layer, node, insert_before_target=False)
            self.apply_vector_fill(layer, node)  # main filled shape.
            self.apply_overlay_effects(layer, node)
            self.apply_vector_stroke(layer, node)  # main stroke.
            self.apply_stroke_effect(layer, node)
        else:
            # We can directly create the shape.
            node = self.create_shape(layer, title=layer.name, class_=layer.kind)
            self.set_fill(layer, node)
            if (
                node.tag == "line"
                and node.get("fill") != "none"
                and "stroke" not in node.attrib
            ):
                # Photoshop's line body is a filled shape; SVG lines paint
                # their body with a stroke instead.
                node.set("stroke", node.attrib.pop("fill", "black"))
                if "fill-opacity" in node.attrib:
                    node.set("stroke-opacity", node.attrib.pop("fill-opacity"))
            self.set_stroke(layer, node)
            self.set_layer_attributes(layer, node)
            node = self.apply_mask(layer, node)
        return node

    def add_text(self, layer: layers.TypeLayer, depth: int = 0) -> ET.Element | None:
        """Add a text layer to the svg document."""
        if not self.enable_text:
            return self.add_pixel(layer, depth=depth)

        # Check if layer has effects
        if self.has_separate_fill(layer):
            # Create defs section and target node with ID
            defs = self.create_node("defs")
            with self.set_current(defs):
                node = self.create_text_node(layer)
                svg_utils.set_attribute(node, "id", self.auto_id("text"))
                if self.enable_class:
                    svg_utils.append_attribute(node, "class", layer.kind)
                # Set opacity on the base text node
                self.set_opacity(layer.opacity / 255.0, node)
                node = self.apply_mask(layer, node)

            # Apply effects in order (text already has fill/stroke from _add_text_span)
            self.apply_background_effects(layer, node, insert_before_target=False)

            # Create main visible text using <use>
            self.apply_raster_fill(layer, node)

            self.apply_overlay_effects(layer, node)
            self.apply_stroke_effect(layer, node)
            return node
        else:
            # No effects - simple path
            node = self.create_text_node(layer)
            self.set_layer_attributes(layer, node)
            node = self.apply_mask(layer, node)
            return node

    @contextlib.contextmanager
    def add_clipping_target(
        self, layer: layers.Layer | layers.Group, depth: int = 0
    ) -> Iterator[dict | None]:
        """Context manager to handle clipping target.

        Args:
            layer: The layer the clip layers are clipped to.
            depth: Nesting depth of the clipping base, i.e. the depth of the
                layer itself rather than of the clip layers it carries.

        Yields:
            Dictionary with the attribute to apply to the clipped elements, or
            None when the base has no content.
        """
        # NOTE: We decide between clip-path and mask based on content.
        # <clipPath> has bad interactions with <mask> in SVG renderers.
        if is_vector_shape(layer) and not layer.has_mask():
            # NOTE: add_clip_path() builds the base with create_shape() instead
            # of re-entering add_layer(), so it has no depth to keep track of.
            with self.add_clip_path(layer) as clip_attrib:
                yield clip_attrib
        else:
            with self.add_clip_mask(layer, depth=depth) as clip_attrib:
                yield clip_attrib

    @contextlib.contextmanager
    def _record_clipping_group(self, base: layers.Layer, start: int) -> Iterator[None]:
        """Record where the clipping group of the base starts in the current node."""
        previous = self._clipping_group
        self._clipping_group = (self.current, start, base)
        try:
            yield
        finally:
            self._clipping_group = previous

    @contextlib.contextmanager
    def add_clip_path(self, layer: layers.ShapeLayer) -> Iterator[dict]:
        """Add a clipping path and associated elements.

        Usage::

            with self.add_clip_path(layer) as clip_attrib:
                # Create elements inside the clipping mask.
                for clip_layer in layer.clip_layers:
                    self._add_clipped_layer(clip_layer, depth, clip_attrib)

        Args:
            layer: The shape layer to use as a clipping path.

        Yields:
            Dictionary with clip-path attribute to apply to clipped elements.

        NOTE: Due to the bad interactions between clip-path and masks in SVG,
              we recommend using add_clip_mask instead of this method.
        """
        if not layer.has_vector_mask():
            raise ValueError(f"Layer has no vector mask: '{layer.name}'")

        # Create a clipping path definition.
        defs = self.create_node("defs")
        with self.set_current(defs):
            clip_path = self.create_node(
                "clipPath", id=self.auto_id("clip"), class_="clipping"
            )
        with self.set_current(clip_path), self.layer_context(layer):
            target = self.create_shape(
                layer,
                title=layer.name,
                id=self.auto_id("shape"),
                class_=f"{layer.kind} clipping-base",
            )
            self.set_opacity(layer.opacity / 255.0, target)
            self.apply_mask(layer, target)
        self.record_layer_node(layer, target)

        # NOTE: We actually need to apply the mask to the <clipPath> node
        # to combine effects, but SVG viewers have poor support for that.

        with self.layer_context(layer):
            self.apply_background_effects(layer, target, insert_before_target=False)
            start = len(self.current)
            self.apply_vector_fill(layer, target)  # main filled shape.
            self.apply_overlay_effects(layer, target)
        # Yield to the context block.
        with self._record_clipping_group(layer, start):
            yield {"clip-path": svg_utils.get_funciri(clip_path)}
        with self.layer_context(layer):
            self.apply_vector_stroke(layer, target)
            self.apply_stroke_effect(layer, target)

    @contextlib.contextmanager
    def add_clip_mask(
        self, layer: layers.Layer | layers.Group, depth: int = 0
    ) -> Iterator[dict | None]:
        """Add a clipping mask and associated elements.

        Usage::

            with self.add_clip_mask(layer, depth=depth) as clip_attrib:
                # Create elements inside the clipping mask.
                for clip_layer in layer.clip_layers:
                    self._add_clipped_layer(clip_layer, depth + 1, clip_attrib)

        Args:
            layer: The layer to use as a clipping mask.
            depth: Nesting depth of the layer. Being a clipping base does not
                nest the layer any deeper, so it is converted at the depth a
                plain sibling would be.

        Yields:
            Dictionary with mask attribute to apply to clipped elements, or
            None when the base has no content.
        """

        # Create a clipping mask definition.
        parent = self.current
        defs = self.create_node("defs")
        with self.set_current(defs):
            mask = self.create_node(
                "mask",
                class_="clipping",
                id=self.auto_id("mask"),
                mask_type="alpha",
                maskUnits="userSpaceOnUse",
            )
        with self.set_current(mask):
            target = self.add_layer(layer, depth=depth)
            if target is None:
                parent.remove(defs)
                logger.debug(
                    "Clipping base has no content, skipping clipped layers: "
                    f"'{layer.name}' ({layer.kind})."
                )
                yield None
                return
            # NOTE: Maybe move clip-path or mask out of the outer mask container?

        # Off-canvas content of the clipping group still counts towards the
        # effects of an ancestor group. Measured after the base is converted, so
        # that the layer depth limit is checked before the bbox walks the tree.
        left, top, right, bottom = self._content_bbox(layer)
        x, y = min(left, 0), min(top, 0)
        svg_utils.set_attribute(mask, "x", x)
        svg_utils.set_attribute(mask, "y", y)
        svg_utils.set_attribute(mask, "width", max(right, self.psd.width) - x)
        svg_utils.set_attribute(mask, "height", max(bottom, self.psd.height) - y)

        if self.enable_class:
            svg_utils.append_attribute(target, "class", "clipping-base")
        if "id" not in target.attrib:
            target.set("id", self.auto_id("clippingbase"))

        self.apply_background_effects(layer, target, insert_before_target=False)
        # Paint the base again outside the mask. A base that keeps its content
        # in <defs> has to repeat its main fill here; referencing the bare
        # definition would drop the fill opacity, the blend mode and, for a
        # vector layer, the paint.
        vector_base: layers.ShapeLayer | adjustments.FillLayer | None = None
        start = len(self.current)
        if not self.has_separate_fill(layer):
            # The target itself carries the fill opacity and the blend mode.
            self.create_node("use", href=svg_utils.get_uri(target))
        elif is_vector_shape(layer) or isinstance(layer, adjustments.FillLayer):
            vector_base = layer
            self.apply_vector_fill(layer, target)
        else:
            self.apply_raster_fill(layer, target)
        self.apply_overlay_effects(layer, target)
        # Yield to the context block.
        with self._record_clipping_group(layer, start):
            yield {"mask": svg_utils.get_funciri(mask)}
        if vector_base is not None:
            # The stroke of the base paints over the clipped layers.
            self.apply_vector_stroke(vector_base, target)
        self.apply_stroke_effect(layer, target)

    def has_separate_fill(self, layer: layers.Layer) -> bool:
        """Whether the layer keeps its content separate from its main fill.

        A layer with effects keeps its content in <defs> so that the effects can
        reference it at the original alpha, and paints a separate main fill that
        carries the fill opacity, the blend mode and, for a vector layer, the
        paint. A group only needs the split once its fill opacity is reduced.
        """
        if not layer.has_effects():
            return False
        if isinstance(layer, (layers.Artboard, layers.AdjustmentLayer)):
            # Artboards and adjustments paint their content in place instead.
            return False
        if isinstance(layer, layers.Group):
            return layer.tagged_blocks.get_data(Tag.BLEND_FILL_OPACITY, 255) < 255
        return True

    def add_fill(
        self,
        layer: adjustments.SolidColorFill
        | adjustments.GradientFill
        | adjustments.PatternFill,
        depth: int = 0,
    ) -> ET.Element | None:
        """Add fill node to the given element."""
        logger.debug(f"Adding fill layer: '{layer.name}'")
        viewbox = layer.bbox
        if viewbox == (0, 0, 0, 0):
            viewbox = (0, 0, self.psd.width, self.psd.height)
        if self.has_separate_fill(layer):
            defs = self.create_node("defs", parent=self.current)
            node = self.create_node(
                "rect",
                parent=defs,
                x=viewbox[0],
                y=viewbox[1],
                width=viewbox[2] - viewbox[0],
                height=viewbox[3] - viewbox[1],
                title=layer.name,
                class_=layer.kind,
                id=self.auto_id("fill"),
            )

            self.set_opacity(layer.opacity / 255.0, node)
            node = self.apply_mask(layer, node)
            self.apply_background_effects(layer, node, insert_before_target=False)
            self.apply_vector_fill(layer, node)  # main filled shape.
            self.apply_overlay_effects(layer, node)
            self.apply_vector_stroke(layer, node)
            self.apply_stroke_effect(layer, node)
        else:
            node = self.create_node(
                "rect",
                parent=self.current,
                x=viewbox[0],
                y=viewbox[1],
                width=viewbox[2] - viewbox[0],
                height=viewbox[3] - viewbox[1],
                title=layer.name,
                class_=layer.kind,
            )
            self.set_fill(layer, node)
            self.set_layer_attributes(layer, node)
            node = self.apply_mask(layer, node)
        return node

    def apply_raster_fill(self, layer: layers.Layer, node: ET.Element) -> ET.Element:
        """Add a raster main fill to the svg document."""
        use = self.create_node(
            "use",
            parent=self.current,
            class_="fill",
            href=svg_utils.get_uri(node),
        )
        fill_opacity = layer.tagged_blocks.get_data(Tag.BLEND_FILL_OPACITY, 255)
        if fill_opacity < 255:
            self.set_opacity(fill_opacity / 255, use)
        self.set_blend_mode(layer.blend_mode, use)
        return use

    def set_layer_attributes(self, layer: layers.Layer, node: ET.Element) -> None:
        """Set common layer attributes to a layer node."""
        self.set_opacity(layer.opacity / 255, node)
        self.set_blend_mode(layer.blend_mode, node)
        self.set_isolation(layer, node)

    def set_opacity(self, opacity: float, node: ET.Element) -> None:
        """Set opacity style to the node."""
        if opacity < 1.0:
            if "opacity" in node.attrib:
                # Combine opacities if already set.
                existing_opacity = float(node.attrib["opacity"])
                opacity *= existing_opacity
            svg_utils.set_attribute(node, "opacity", svg_utils.num2str(opacity))

    def set_blend_mode(self, psd_mode: bytes | BlendMode, node: ET.Element) -> None:
        """Set blend mode style to the node.

        Args:
            psd_mode: The Photoshop blend mode to convert.
            node: The XML element to apply the blend mode to.

        Raises:
            ValueError: If the blend mode is not supported.
        """
        svg_mode = get_svg_blend_mode(psd_mode)
        if svg_mode not in ("normal", "pass-through"):
            svg_utils.add_style(node, "mix-blend-mode", svg_mode)

    def set_isolation(self, layer: layers.Layer, node: ET.Element) -> None:
        """Add isolation to a group.

        NOTE:
          1. The default blending mode of a PSD group is passthrough,
             which corresponds to SVG isolation: auto (default)
          2. When the group has blending mode normal,
             it corresponds to SVG isolation: isolate.
          3. Other blending modes also isolate the group, and in SVG setting
             mix-blend-mode on a <g> to a value other than normal isolates
             the group by default.
        """
        if (
            isinstance(layer, layers.Group)
            and layer.blend_mode != BlendMode.PASS_THROUGH
        ):
            svg_utils.add_style(node, "isolation", "isolate")

    def has_raster_mask(self, layer: layers.Layer) -> bool:
        """Whether the layer has an enabled, non-empty raster mask."""
        return (
            layer.has_mask()
            and layer.mask is not None
            and not layer.mask.disabled
            and layer.mask.width > 0
            and layer.mask.height > 0
        )

    def register_mask_image(self, layer: layers.Layer) -> str | None:
        """Register the grayscale raster mask of the layer, returning its image ID."""
        if layer.mask is None:
            return None
        description = f"Mask of layer '{layer.name}'"
        self.check_image_dimension(
            layer.mask.width, layer.mask.height, description=description
        )
        mask_image = layer.mask.topil()
        if mask_image is None:
            return None
        return self.register_image(mask_image.convert("L"), description=description)

    def _content_bbox(self, layer: layers.Layer) -> tuple[int, int, int, int]:
        """The bbox of the content the layer emits.

        Group.bbox excludes invisible children, so include them when they are
        also emitted in the SVG.
        """
        if self.include_hidden_layers and isinstance(layer, layers.Group):
            return layers.Group.extract_bbox(layer, include_invisible=True)
        return layer.bbox

    def apply_mask(self, layer: layers.Layer, target: ET.Element) -> ET.Element:
        """Add a layer mask to the target node."""
        if not self.has_raster_mask(layer) or layer.mask is None:
            return target
        logger.debug(f"Adding mask: '{layer.name}' ({layer.kind})")

        # If the target already has a mask or a clip-path,
        # we need to transfer them to the content.
        # NOTE: Nested mask references like <mask mask="url(#id)">
        # don't work reliably in browsers.
        # Instead, we apply the existing mask/clip-path to the mask content
        # elements themselves, creating a proper composition hierarchy
        # where masking operations combine at the content level.
        context: dict[str, str] = {}
        if "mask" in target.attrib:
            context["mask"] = target.attrib.pop("mask")
        if "clip-path" in target.attrib:
            context["clip-path"] = target.attrib.pop("clip-path")

        viewbox = self._content_bbox(layer)
        if viewbox == (0, 0, 0, 0):
            viewbox = (0, 0, self.psd.width, self.psd.height)

        # Create the mask node.
        defs = self.create_node("defs")
        with self.set_current(defs):
            mask = self.create_node(
                "mask",
                class_="layer-mask",
                id=self.auto_id("mask"),
            )

        # If the mask has a background color (invert mask), add a white rectangle first.
        if layer.mask.background_color > 0:
            with self.set_current(mask):
                self.create_node(
                    "rect",
                    x=viewbox[0],
                    y=viewbox[1],
                    width=viewbox[2] - viewbox[0],
                    height=viewbox[3] - viewbox[1],
                    fill="#ffffff",
                    **context,  # type: ignore[arg-type]
                )

        # Mask image. A mask bbox is unclipped, so it can exceed the canvas.
        image_id = self.register_mask_image(layer)
        if image_id is not None:
            with self.set_current(mask):
                self.create_node(
                    "image",
                    id=image_id,
                    x=layer.mask.left,
                    y=layer.mask.top,
                    width=layer.mask.width,
                    height=layer.mask.height,
                    **context,  # type: ignore[arg-type]
                )

        # If the target has a transform, we cannot directly apply it to the mask.
        if "transform" in target.attrib:
            if "id" not in target.attrib:
                target.set("id", self.auto_id(target.tag.lower()))
            if self.current.tag != "defs":
                defs = self.create_node("defs")
                svg_utils.wrap_element(target, self.current, defs)
            return self.create_node(
                "use",
                href=svg_utils.get_uri(target),
                mask=svg_utils.get_funciri(mask),
                id=self.auto_id("use"),
            )

        svg_utils.set_attribute(target, "mask", svg_utils.get_funciri(mask))
        return target
