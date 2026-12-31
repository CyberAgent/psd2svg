import contextlib
import logging
import xml.etree.ElementTree as ET
from typing import Any, Iterator

from PIL import Image
from psd_tools import PSDImage
from psd_tools.api import layers

from psd2svg import svg_utils
from psd2svg.core.adjustment import AdjustmentConverter
from psd2svg.core.counter import AutoCounter
from psd2svg.core.effects import EffectConverter
from psd2svg.core.layer import LayerConverter
from psd2svg.core.paint import PaintConverter
from psd2svg.core.shape import ShapeConverter
from psd2svg.core.text import TextConverter
from psd2svg.diagnostics import (
    DIAGNOSTICS_ATTRIBUTE,
    DetailValue,
    Diagnostic,
    DiagnosticCollector,
    Severity,
)
from psd2svg.resource_limits import ResourceLimitError, ResourceLimits

logger = logging.getLogger(__name__)


def _layer_name(layer: layers.Layer) -> str | None:
    """The layer name, or None when it cannot be read."""
    try:
        return layer.name
    except (MemoryError, RecursionError, ResourceLimitError):
        raise
    except Exception:
        return None


class Converter(
    AdjustmentConverter,
    LayerConverter,
    PaintConverter,
    ShapeConverter,
    TextConverter,
    EffectConverter,
):
    """Converter main class.

    Example usage:

        from psd2svg.core.converter import Converter

        Converter.convert("example.psd", "output.svg")

    Example usage:

        from psd_tools import PSDImage
        from psd2svg.core.conveter import Converter

        psd = PSDImage.open("example.psd")
        converter = Converter(psd)
        document = converter.build()
        document.embed_images()  # or document.export_images("output/image_%02d")
        svg_string = document.export()

    Args:
        psdimage: Source PSDImage to convert.
        enable_live_shapes: Enable live shape conversion when possible.
        enable_text: Enable text layer conversion when possible.
        enable_title: Enable insertion of <title> elements with layer names. When True
            (default), each layer in the SVG will have a <title> element containing the
            Photoshop layer name for accessibility and debugging. Set to False to omit
            title elements and reduce file size.
        emit_diagnostics: Set ``data-psd2svg-diagnostics`` on each layer's node to the
            space-separated codes of its diagnostics. Default False.
        enable_class: Enable insertion of class attributes on SVG elements for debugging
            purposes. When False (default), elements will not have class attributes,
            producing cleaner SVG output. Set to True to add class attributes for layer
            types, effects, and semantic roles (e.g., "shape-layer",
            "drop-shadow-effect", "fill") for debugging or styling.
        include_hidden_layers: Include layers hidden in Photoshop. When False
            (default), hidden layers are omitted from the SVG.
        crop_layers_to_canvas: Crop each layer's rasterized image to the
            intersection with the document canvas before embedding it.
            Default False. Useful when a layer's bounding box (e.g. a Smart
            Object at a fraction of its native resolution) is far larger
            than the canvas, since those extra pixels are never rendered
            but still cost memory. Skipped for a layer with effects, or
            nested beneath a group with effects, since those effects
            composite against the full bounding box. Off by default because
            it also discards the cropped-out pixels for good, making the
            layer no longer freely movable or resizable in an SVG editor,
            and because cropping has been observed to shift resvg's
            rendering of a non-normal blend mode. The resource_limits
            max_image_dimension check still applies to the pre-crop size,
            since topil() decodes the full bbox regardless.
        text_letter_spacing_offset: Global offset (in pixels) to add to all
            letter-spacing values. This can be used to compensate for differences
            between Photoshop's text rendering and SVG's text rendering. Typical values
            range from -0.02 to 0.02. Default is 0.0 (no offset).
        text_wrapping_mode: Text wrapping mode for bounding box text.
            Use 0 for native SVG with saved breaks (default), or 1 for <foreignObject>
            with XHTML wrapping. Import TextWrappingMode from psd2svg.core.text for enum
            values. Only affects bounding box text (ShapeType=1); point text always uses
            native SVG <text> elements.
        strict: Raise when a layer fails to convert. When False (default), the
            layer is skipped and reported as a ``layer-failed`` diagnostic.
        font_mapping: Optional custom font mapping dictionary. Takes priority over
            built-in static mapping.
            Format: {"PostScriptName": {"family": str, "style": str, "weight": float}}.
            When not provided, uses built-in mapping for ~4,950 fonts
            (539 default + 370 Hiragino + 4,042 Morisawa) with automatic fallback to
            system font resolution (fontconfig/Windows registry) if needed.
    """

    _id_counter: AutoCounter | None = None

    def __init__(
        self,
        psdimage: PSDImage,
        enable_live_shapes: bool = True,
        enable_text: bool = True,
        enable_title: bool = False,
        enable_class: bool = False,
        text_letter_spacing_offset: float = 0.0,
        text_wrapping_mode: int = 0,
        font_mapping: dict[str, dict[str, float | str]] | None = None,
        resource_limits: ResourceLimits | None = None,
        include_hidden_layers: bool = False,
        crop_layers_to_canvas: bool = False,
        emit_diagnostics: bool = False,
        strict: bool = False,
    ) -> None:
        """Initialize the converter internal state."""
        # Source PSD image.
        if not isinstance(psdimage, PSDImage):
            raise TypeError("psdimage must be an instance of PSDImage")
        self.psd = psdimage
        self.enable_live_shapes = enable_live_shapes
        self.enable_text = enable_text
        self.enable_title = enable_title
        self.enable_class = enable_class
        self.emit_diagnostics = emit_diagnostics
        self.strict = strict
        self.text_letter_spacing_offset = text_letter_spacing_offset
        self.text_wrapping_mode = text_wrapping_mode
        self.font_mapping = font_mapping
        self.resource_limits = resource_limits
        self.include_hidden_layers = include_hidden_layers
        self.crop_layers_to_canvas = crop_layers_to_canvas
        # Depth of nested ancestor groups with active effects. A group's
        # effects consume the composited alpha of its children, so
        # crop_layers_to_canvas must not crop any layer beneath one.
        self._effects_ancestor_depth = 0
        self._clipping_group: tuple[ET.Element, int, layers.Layer] | None = None

        self.diagnostics = DiagnosticCollector()
        self._layer_stack: list[layers.Layer] = []
        self._layer_nodes: dict[tuple[int, ...], ET.Element] = {}
        self._layer_paths: dict[int, tuple[int, ...]] | None = None
        self._failed_paths: set[tuple[int, ...] | None] = set()

        # Initialize the SVG root element.
        self.svg = svg_utils.create_node(
            "svg",
            xmlns=svg_utils.NAMESPACE,
            width=psdimage.width,
            height=psdimage.height,
            viewBox=svg_utils.seq2str([0, 0, psdimage.width, psdimage.height], sep=" "),
        )
        self.images: dict[str, Image.Image] = {}  # Store PIL images keyed by image ID.
        self._registered_pixels = 0  # Pixels held in self.images.
        # Note: Font tracking removed - PostScript names are stored directly
        # in SVG font-family attributes

        # Initialize the current node pointer.
        self.current = self.svg

    def build(self) -> None:
        """Build the SVG structure and internally save the result."""
        assert self.psd is not None, "PSD image is not set."

        if len(self.psd) == 0 and self.psd.has_preview():
            # Special case: No layers, just a flat image.
            # Check before compositing so an oversized canvas is never allocated.
            description = "Flattened composite"
            self.check_image_dimension(
                self.psd.width, self.psd.height, description=description
            )
            image_id = self.register_image(
                self.psd.composite(), description=description
            )
            self.create_node(
                "image",
                id=image_id,
                width=self.psd.width,
                height=self.psd.height,
            )
        else:
            self.add_children(self.psd)
            # After the conversion, so that a failed layer can still roll back.
            svg_utils.unnest_symbols(self.svg)

        if self.emit_diagnostics:
            self._stamp_diagnostics()

    def report(
        self,
        code: str,
        message: str,
        *,
        severity: Severity = Severity.NOTE,
        **detail: DetailValue,
    ) -> None:
        """Record a diagnostic for the layer being converted, and log it."""
        layer = self._layer_stack[-1] if self._layer_stack else None
        if code == "layer-failed" and layer is not None:
            self._failed_paths.add(self._layer_path(layer))
        self.diagnostics.add(
            Diagnostic(
                code=code,
                severity=severity,
                message=message,
                layer=_layer_name(layer) if layer is not None else None,
                layer_path=self._layer_path(layer) if layer is not None else None,
                detail=detail,
            )
        )

    @contextlib.contextmanager
    def isolate_failure(self, layer: layers.Layer) -> Iterator[None]:
        """Skip the layer converted inside the block if it raises.

        Anything the block added to the current node, any image it registered,
        and any layer node it recorded is discarded. Resource limits still propagate.
        """
        if self.strict:
            yield
            return

        parent = self.current
        children = list(parent)
        image_count = len(self.images)
        registered_pixels = self._registered_pixels
        node_count = len(self._layer_nodes)
        try:
            yield
        except (MemoryError, RecursionError, ResourceLimitError):
            raise
        except Exception as e:
            # Slice assignment also returns nodes an adjustment moved away.
            parent[:] = children
            for image_id in list(self.images)[image_count:]:
                del self.images[image_id]
            self._registered_pixels = registered_pixels
            while len(self._layer_nodes) > node_count:
                self._layer_nodes.popitem()
            logger.debug(
                f"Failed to convert layer '{_layer_name(layer)}'", exc_info=True
            )
            with self.layer_context(layer):
                self.report(
                    "layer-failed",
                    f"Skipped {layer.kind} layer: {type(e).__name__}: {e}",
                    severity=Severity.ERROR,
                    reason="exception",
                )

    def has_failed(self, layer: layers.Layer) -> bool:
        """Whether the layer was skipped because it failed to convert."""
        # Looking up a path indexes the whole tree, so only do it after a failure.
        return (
            bool(self._failed_paths) and self._layer_path(layer) in self._failed_paths
        )

    def record_layer_node(self, layer: layers.Layer, node: ET.Element) -> None:
        """Remember the node a layer was converted to, for emit_diagnostics."""
        if self.emit_diagnostics:
            path = self._layer_path(layer)
            if path is not None:
                self._layer_nodes[path] = node

    def _stamp_diagnostics(self) -> None:
        """Set the diagnostic codes of each layer on its node."""
        codes: dict[tuple[int, ...], list[str]] = {}
        for diagnostic in self.diagnostics.items:
            if diagnostic.layer_path is not None:
                layer_codes = codes.setdefault(diagnostic.layer_path, [])
                if diagnostic.code not in layer_codes:
                    layer_codes.append(diagnostic.code)
        for path, layer_codes in codes.items():
            node = self._layer_nodes.get(path)
            if node is not None:
                node.set(DIAGNOSTICS_ATTRIBUTE, " ".join(layer_codes))

    @contextlib.contextmanager
    def layer_context(self, layer: layers.Layer) -> Iterator[None]:
        """Attribute diagnostics reported inside the block to the layer."""
        self._layer_stack.append(layer)
        try:
            yield
        finally:
            self._layer_stack.pop()

    def _layer_path(self, layer: layers.Layer) -> tuple[int, ...] | None:
        if self._layer_paths is None:
            self._layer_paths = {}
            self._index_layers(self.psd)
        return self._layer_paths.get(id(layer))

    def _index_layers(self, root: Any) -> None:
        assert self._layer_paths is not None
        pending: list[tuple[Any, tuple[int, ...]]] = [(root, ())]
        while pending:
            group, prefix = pending.pop()
            for index, layer in enumerate(group):
                path = (*prefix, index)
                self._layer_paths[id(layer)] = path
                if isinstance(layer, (layers.Group, layers.Artboard)):
                    pending.append((layer, path))

    def auto_id(self, prefix: str = "") -> str:
        """Generate a unique ID for SVG elements."""
        if self._id_counter is None:
            self._id_counter = AutoCounter()
        return self._id_counter.get_id(prefix)

    def check_image_dimension(
        self, width: int, height: int, *, description: str
    ) -> None:
        """Check a bitmap size against the image dimension and total pixel limits.

        Call this before decoding whenever the size is known from metadata, so an
        oversized bitmap is rejected instead of allocated.

        Args:
            width: Bitmap width in pixels.
            height: Bitmap height in pixels.
            description: What the bitmap is, used to open the error message.

        Raises:
            ValueError: If either dimension exceeds the limit, or the bitmap
                would push the registered pixels over the total budget.
        """
        if self.resource_limits is not None:
            self.resource_limits.check_image_dimension(
                width, height, description=description
            )
            self.resource_limits.check_total_pixels(
                self._registered_pixels, width, height, description=description
            )

    def register_image(self, image: Image.Image, *, description: str) -> str:
        """Validate an image and store it, returning its generated element ID.

        Every bitmap that ends up in the SVG goes through here, so the dimension
        limit and the total pixel budget apply to all of them. This does not
        create the ``<image>`` node; the caller does that with the returned ID.

        Args:
            image: The bitmap to store.
            description: What the bitmap is, used to open the error message.

        Returns:
            The generated element ID to use for the ``<image>`` node.

        Raises:
            ValueError: If either dimension exceeds the limit, or the total pixel
                budget is exhausted.
        """
        self.check_image_dimension(image.width, image.height, description=description)
        self._registered_pixels += image.width * image.height
        image_id = self.auto_id("image")
        self.images[image_id] = image
        return image_id

    def create_node(
        self,
        tag: str,
        parent: ET.Element | None = None,
        class_: str = "",
        title: str = "",
        text: str = "",
        desc: str = "",
        **kwargs: Any,
    ) -> ET.Element:
        """Create an SVG node with the current element as default parent.

        This is a convenience wrapper around svg_utils.create_node that automatically
        uses self.current as the parent if no parent is specified.

        Args:
            tag: The XML tag name.
            parent: Optional parent element. Defaults to self.current.
            class_: Optional class attribute.
            title: Optional title element.
            text: Optional text content.
            desc: Optional description element.
            **kwargs: Additional attributes to pass to svg_utils.create_node.

        Returns:
            The created XML element.
        """
        if parent is None:
            parent = self.current

        # Conditionally suppress class based on enable_class flag
        if not self.enable_class:
            class_ = ""

        # Conditionally suppress title based on enable_title flag
        if not self.enable_title:
            title = ""

        return svg_utils.create_node(
            tag,
            parent=parent,
            class_=class_,
            title=title,
            text=text,
            desc=desc,
            **kwargs,
        )

    @contextlib.contextmanager
    def set_current(self, node: ET.Element) -> Iterator[None]:
        """Set the current node for the converter."""
        previous = self.current
        self.current = node
        try:
            yield
        finally:
            self.current = previous
