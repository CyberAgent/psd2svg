import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from PIL import Image
from psd_tools import PSDImage
from psd_tools.api.layers import PixelLayer

from psd2svg import ResourceLimitError, ResourceLimits, Severity, SVGDocument
from psd2svg.__main__ import main
from psd2svg.core.converter import Converter
from psd2svg.core.layer import LayerConverter
from psd2svg.diagnostics import Diagnostic

from .conftest import get_fixture

pytestmark = pytest.mark.allow_skipped_layers

# Solid fill, shape, and posterize adjustment.
ADJUSTMENT = "adjustments/posterize-levels4.psd"


def _fail(*args: Any, **kwargs: Any) -> Any:
    raise KeyError("boom")


def _failed(diagnostics: list[Diagnostic]) -> list[Diagnostic]:
    return [d for d in diagnostics if d.code == "layer-failed"]


def _convert(name: str, **kwargs: Any) -> Converter:
    converter = Converter(PSDImage.open(get_fixture(name)), **kwargs)
    converter.build()
    return converter


def test_failed_adjustment_leaves_the_backdrop_untouched() -> None:
    # Fails after the earlier layers have been moved into a <symbol>.
    with mock.patch.object(Converter, "_composite_adjustment", _fail):
        converter = _convert(ADJUSTMENT)

    tags = [node.tag for node in converter.svg]
    assert "symbol" not in tags and "use" not in tags and "filter" not in tags
    assert "rect" in tags and "circle" in tags
    (diagnostic,) = _failed(converter.diagnostics.items)
    assert diagnostic.severity == Severity.ERROR
    assert diagnostic.layer_path == (2,)
    assert "KeyError" in diagnostic.message


def test_failed_layer_registers_no_image() -> None:
    def fail_after_register(self: Converter, *args: Any) -> None:
        raise KeyError("boom")

    with mock.patch.object(Converter, "set_layer_attributes", fail_after_register):
        converter = _convert("layer-types/pixel-layer.psd")

    assert _failed(converter.diagnostics.items)
    assert converter.images == {}
    assert converter._registered_pixels == 0
    assert not list(converter.svg.iter("image"))


@pytest.mark.parametrize(
    "name, method",
    [
        # Vector base, converted as a <clipPath>.
        ("clipping/clipping-1-vector-with-transform.psd", "create_shape"),
        # Raster base, converted as a <mask> through add_layer().
        ("clipping/clipping-1-raster-with-transform.psd", "add_pixel"),
    ],
)
def test_failed_clipping_base_reports_clipped_layers(name: str, method: str) -> None:
    psdimage = PSDImage.open(get_fixture(name))
    base = next(layer for layer in psdimage if layer.has_clip_layers())
    original = getattr(Converter, method)

    def fail_base(self: Converter, layer: Any, *args: Any, **kwargs: Any) -> Any:
        if layer is base:
            raise KeyError("boom")
        return original(self, layer, *args, **kwargs)

    with mock.patch.object(Converter, method, fail_base):
        converter = Converter(psdimage)
        converter.build()

    reasons = [d.detail["reason"] for d in _failed(converter.diagnostics.items)]
    assert reasons == ["exception"] + ["clipping-base"] * len(base.clip_layers)
    svg = ET.tostring(converter.svg, encoding="unicode")
    assert "<mask" not in svg and "<clipPath" not in svg


def _grouped_psd() -> PSDImage:
    """A group of two pixel layers, followed by a sibling."""
    psdimage = PSDImage.new("RGB", (8, 8))
    image = Image.new("RGB", (8, 8))
    children = [psdimage.create_pixel_layer(image, name=n) for n in ("a", "b")]
    psdimage.create_group(children, name="group")
    psdimage.create_pixel_layer(image, name="sibling")
    return psdimage


@pytest.mark.parametrize(
    "method, failing, images",
    [
        # A child fails: only that child is dropped.
        ("add_pixel", "a", ["b", "sibling"]),
        # The group fails after its children: the whole group is dropped.
        ("apply_stroke_effect", "group", ["sibling"]),
    ],
)
def test_failure_in_group(method: str, failing: str, images: list[str]) -> None:
    original = getattr(Converter, method)

    def fail(self: Converter, layer: Any, *args: Any, **kwargs: Any) -> Any:
        if layer.name == failing:
            raise KeyError("boom")
        return original(self, layer, *args, **kwargs)

    with mock.patch.object(Converter, method, fail):
        converter = Converter(_grouped_psd(), enable_title=True)
        converter.build()

    titles = [node.findtext("title") for node in converter.svg.iter("image")]
    assert titles == images
    assert len(converter.images) == len(images)
    assert converter._registered_pixels == 64 * len(images)
    assert [d.layer for d in _failed(converter.diagnostics.items)] == [failing]


def test_clipping_base_failing_after_clipped_layers_rolls_them_back() -> None:
    psdimage = PSDImage.open(
        get_fixture("clipping/clipping-1-raster-with-transform.psd")
    )
    base = next(layer for layer in psdimage if layer.has_clip_layers())
    original = Converter.apply_stroke_effect

    def fail_base(self: Converter, layer: Any, target: ET.Element) -> None:
        if layer is base:
            raise KeyError("boom")
        original(self, layer, target)

    with mock.patch.object(Converter, "apply_stroke_effect", fail_base):
        converter = Converter(psdimage)
        converter.build()

    reasons = [d.detail["reason"] for d in _failed(converter.diagnostics.items)]
    assert reasons == ["exception"] + ["clipping-base"] * len(base.clip_layers)
    # Only the unrelated background fill is left.
    assert [node.tag for node in converter.svg] == ["rect"]
    assert converter.images == {}
    assert converter._registered_pixels == 0


@pytest.mark.parametrize("name", ["a", "sibling"])
def test_visibility_check_failure_is_skipped(name: str) -> None:
    psdimage = _grouped_psd()
    original = PixelLayer.is_visible

    def fail(self: Any) -> bool:
        if self.name == name:
            raise KeyError("boom")
        return original(self)

    with mock.patch.object(PixelLayer, "is_visible", fail):
        converter = Converter(psdimage)
        converter.build()

    assert [d.layer for d in _failed(converter.diagnostics.items)] == [name]
    assert len(converter.images) == 2


def test_from_psd_forwards_strict() -> None:
    with mock.patch.object(Converter, "_composite_adjustment", _fail):
        document = SVGDocument.from_psd(PSDImage.open(get_fixture(ADJUSTMENT)))
        assert _failed(document.diagnostics)
        with pytest.raises(KeyError):
            SVGDocument.from_psd(PSDImage.open(get_fixture(ADJUSTMENT)), strict=True)


def test_unreadable_layer_name_is_skipped() -> None:
    psdimage = _grouped_psd()
    broken = psdimage[1]

    def name(self: Any) -> str:
        if self is broken:
            raise KeyError("boom")
        return str(self._record.name)

    with mock.patch.object(PixelLayer, "name", property(name)):
        converter = Converter(psdimage, enable_title=True)
        converter.build()

    (diagnostic,) = _failed(converter.diagnostics.items)
    assert diagnostic.layer is None
    assert diagnostic.layer_path == (1,)
    assert len(converter.images) == 2


@pytest.mark.parametrize("error", [MemoryError, RecursionError, ResourceLimitError])
def test_fatal_errors_reading_the_name_propagate(error: type[BaseException]) -> None:
    def name(self: Any) -> str:
        raise error

    converter = Converter(_grouped_psd(), strict=True)
    layer = converter.psd[1]
    with mock.patch.object(PixelLayer, "name", property(name)):
        with converter.layer_context(layer), pytest.raises(error):
            converter.report("layer-test", "message")


def test_failure_while_recording_returns_no_node() -> None:
    psdimage = _grouped_psd()
    converter = Converter(psdimage)
    with mock.patch.object(Converter, "record_layer_node", _fail):
        assert converter.add_layer(psdimage[1]) is None
    assert list(converter.svg) == []


def test_failed_base_check_reports_clipped_layers() -> None:
    psdimage = PSDImage.open(
        get_fixture("clipping/clipping-1-raster-with-transform.psd")
    )
    base = next(layer for layer in psdimage if layer.has_clip_layers())
    original = type(base).has_clip_layers

    def fail(self: Any, visible: bool = False) -> bool:
        if self is base:
            raise KeyError("boom")
        return original(self, visible=visible)

    with mock.patch.object(type(base), "has_clip_layers", fail):
        converter = Converter(psdimage)
        converter.build()

    reasons = [d.detail["reason"] for d in _failed(converter.diagnostics.items)]
    assert reasons == ["exception"] + ["clipping-base"] * len(base.clip_layers)


def test_strict_raises() -> None:
    with mock.patch.object(Converter, "_composite_adjustment", _fail):
        with pytest.raises(KeyError):
            _convert(ADJUSTMENT, strict=True)


@pytest.mark.parametrize("error", [MemoryError, RecursionError, ResourceLimitError])
def test_fatal_errors_are_not_skipped(error: type[BaseException]) -> None:
    with mock.patch.object(LayerConverter, "add_fill", side_effect=error):
        with pytest.raises(error):
            _convert(ADJUSTMENT)


def test_oversized_layer_is_fatal() -> None:
    with pytest.raises(ResourceLimitError):
        SVGDocument.from_psd(
            PSDImage.open(get_fixture("layer-types/pixel-layer.psd")),
            resource_limits=ResourceLimits(max_image_dimension=1),
        )


@pytest.mark.skipif(sys.platform == "win32", reason="Timeout uses a thread")
def test_timeout_is_not_skipped() -> None:
    def slow(*args: Any, **kwargs: Any) -> None:
        time.sleep(2)

    with mock.patch.object(LayerConverter, "add_fill", slow):
        with pytest.raises(TimeoutError):
            SVGDocument.from_psd(
                PSDImage.open(get_fixture(ADJUSTMENT)),
                resource_limits=ResourceLimits(timeout=1),
            )


def test_cli_exit_code(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    output = tmp_path / "out.svg"
    argv = ["psd2svg", get_fixture(ADJUSTMENT), str(output)]
    with mock.patch.object(Converter, "_composite_adjustment", _fail):
        with mock.patch.object(sys, "argv", argv), pytest.raises(SystemExit) as error:
            main()
        assert error.value.code == 3
        assert output.exists()
        assert "1 error" in capsys.readouterr().err

        with mock.patch.object(sys, "argv", [*argv, "--strict"]):
            with pytest.raises(KeyError):
                main()


def test_failed_group_forgets_its_layer_nodes() -> None:
    def fail(self: Converter, layer: Any, *args: Any, **kwargs: Any) -> Any:
        if layer.name == "group":
            raise KeyError("boom")

    with mock.patch.object(Converter, "apply_stroke_effect", fail):
        converter = Converter(_grouped_psd(), emit_diagnostics=True)
        converter.build()

    assert list(converter._layer_nodes) == [(1,)]


def test_unreadable_clip_layers_do_not_abort() -> None:
    psdimage = _grouped_psd()
    original = PixelLayer.clip_layers

    def clip_layers(self: Any) -> Any:
        if self.name == "a":
            raise KeyError("boom")
        return original.__get__(self)

    with mock.patch.object(PixelLayer, "clip_layers", property(clip_layers)):
        converter = Converter(psdimage)
        converter.build()

    assert [d.layer for d in _failed(converter.diagnostics.items)] == ["a"]
    assert len(converter.images) == 2


def test_success_does_not_index_layer_paths() -> None:
    converter = Converter(_grouped_psd())
    converter.build()

    assert converter._layer_paths is None
