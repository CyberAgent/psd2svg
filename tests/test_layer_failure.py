import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from psd_tools import PSDImage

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
