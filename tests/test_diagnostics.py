"""Tests for structured conversion diagnostics."""

import logging
import re
from pathlib import Path

import pytest
from psd_tools import PSDImage
from psd_tools.api import layers

from psd2svg import Diagnostic, Severity, SVGDocument
from psd2svg.core.converter import Converter
from psd2svg.core.font_utils import FontInfo
from psd2svg.diagnostics import CATEGORIES, DiagnosticCollector
from tests.conftest import get_fixture

NESTED = "clipping/nested-group-with-clip.psd"


class ReportingConverter(Converter):
    """Reports once per pixel layer, to exercise the layer context."""

    def add_pixel(self, layer, depth=0, **attrib):  # type: ignore[no-untyped-def]
        self.report("test-case", "approximated", size=3)
        return super().add_pixel(layer, depth=depth, **attrib)


def _resolve(psd: PSDImage, path: tuple[int, ...]) -> layers.Layer:
    node: object = psd
    for index in path:
        node = list(node)[index]  # type: ignore[call-overload]
    return node  # type: ignore[return-value]


def test_report_records_layer_name_and_path() -> None:
    psd = PSDImage.open(get_fixture(NESTED))
    converter = ReportingConverter(psd)
    converter.build()

    items = converter.diagnostics.items
    assert items
    for item in items:
        assert item.layer_path is not None
        assert _resolve(psd, item.layer_path).name == item.layer
        assert item.detail == {"size": 3}
        assert item.severity is Severity.NOTE


def test_paths_are_unique_per_layer() -> None:
    psd = PSDImage.open(get_fixture(NESTED))
    converter = ReportingConverter(psd)
    converter.build()

    paths = [item.layer_path for item in converter.diagnostics.items]
    assert len(paths) == len(set(paths))


def test_report_outside_layer_has_no_layer() -> None:
    converter = Converter(PSDImage.open(get_fixture(NESTED)))
    converter.report("test-case", "message")

    (item,) = converter.diagnostics.items
    assert item.layer is None
    assert item.layer_path is None


def test_duplicate_reports_are_collapsed() -> None:
    converter = Converter(PSDImage.open(get_fixture(NESTED)))
    for _ in range(3):
        converter.report("test-case", "message", font="A")
    converter.report("test-case", "message", font="B")

    assert [d.detail["font"] for d in converter.diagnostics.items] == ["A", "B"]


@pytest.mark.parametrize(
    ("severity", "level"),
    [(Severity.NOTE, logging.DEBUG), (Severity.WARNING, logging.WARNING)],
)
def test_report_logs_once_at_mapped_level(
    caplog: pytest.LogCaptureFixture, severity: Severity, level: int
) -> None:
    collector = DiagnosticCollector()
    diagnostic = Diagnostic("test-case", severity, "message")
    with caplog.at_level(logging.DEBUG, logger="psd2svg"):
        collector.add(diagnostic)
        collector.add(diagnostic)

    records = [r for r in caplog.records if r.name == "psd2svg.diagnostics"]
    assert [r.levelno for r in records] == [level]
    assert "test-case" in records[0].getMessage()


def test_document_exposes_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    original = Converter.add_pixel

    def add_pixel(self, layer, depth=0, **attrib):  # type: ignore[no-untyped-def]
        self.report("test-case", "message")
        return original(self, layer, depth=depth, **attrib)

    monkeypatch.setattr(Converter, "add_pixel", add_pixel)
    document = SVGDocument.from_psd(PSDImage.open(get_fixture(NESTED)))

    assert document.diagnostics
    assert all(isinstance(d, Diagnostic) for d in document.diagnostics)


def test_document_diagnostics_default_empty() -> None:
    document = SVGDocument.from_psd(PSDImage.open(get_fixture(NESTED)))
    assert document.diagnostics == []


def test_diagnostic_is_hashable_and_detail_read_only() -> None:
    diagnostic = Diagnostic("test-case", Severity.NOTE, "m", detail={"a": 1})
    hash(diagnostic)
    with pytest.raises(TypeError):
        diagnostic.detail["a"] = 2  # type: ignore[index]


def test_nan_detail_deduplicates() -> None:
    collector = DiagnosticCollector()
    for _ in range(2):
        collector.add(Diagnostic("c", Severity.NOTE, "m", detail={"x": float("nan")}))
    assert len(collector.items) == 1


@pytest.mark.parametrize(
    "method", ["create_shape", "apply_vector_fill", "apply_vector_stroke"]
)
def test_clip_path_base_reports_against_its_layer(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    original = getattr(Converter, method)

    def wrapper(self, layer, *args, **kwargs):  # type: ignore[no-untyped-def]
        self.report(f"test-{method}", "m")
        return original(self, layer, *args, **kwargs)

    monkeypatch.setattr(Converter, method, wrapper)
    psd = PSDImage.open(get_fixture("clipping/clipping-4-shape-mask-clippath.psd"))
    shape = next(
        layer
        for layer in psd.descendants()
        if isinstance(layer, layers.ShapeLayer) and layer.has_vector_mask()
    )
    converter = Converter(psd)
    with converter.add_clip_path(shape):
        pass

    (item,) = converter.diagnostics.items
    assert item.layer == shape.name
    assert item.layer_path is not None


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [(1, 1.0, True), (0.0, -0.0, True), (1, "1", False), (1, 2, False)],
)
def test_numerically_equal_details_deduplicate(
    a: object, b: object, same: bool
) -> None:
    collector = DiagnosticCollector()
    for value in (a, b):
        collector.add(Diagnostic("c", Severity.NOTE, "m", detail={"x": value}))  # type: ignore[dict-item]
    assert len(collector.items) == (1 if same else 2)


def test_document_reports_font_missing_once_per_font(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(FontInfo, "resolve", classmethod(lambda cls, *a, **k: None))
    document = SVGDocument.from_psd(PSDImage.open(get_fixture("texts/style-bold.psd")))
    document.tostring(embed_fonts=True)
    document.tostring(embed_fonts=True)

    missing = [d for d in document.diagnostics if d.code == "font-missing"]
    assert missing
    assert all(d.severity is Severity.WARNING and d.layer is None for d in missing)
    assert len({d.detail["font"] for d in missing}) == len(missing)


def test_document_reports_font_substituted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_resolve(cls: type[FontInfo], name: str, *a: object, **k: object):  # type: ignore[no-untyped-def]
        return FontInfo(
            postscript_name=name,
            file=str(get_fixture("texts/style-bold.psd")),
            family="Other",
            style="Medium",
            weight=100.0,
            substituted=True,
            matched_postscript_name="Other-Medium",
        )

    monkeypatch.setattr(FontInfo, "resolve", classmethod(fake_resolve))
    document = SVGDocument.from_psd(PSDImage.open(get_fixture("texts/style-bold.psd")))
    document.tostring(embed_fonts=True)

    found = [d for d in document.diagnostics if d.code == "font-substituted"]
    assert found
    assert all(d.severity is Severity.WARNING and d.layer is None for d in found)
    assert all(d.detail["resolved"] == "Other" for d in found)
    assert all(d.detail["resolved_postscript_name"] == "Other-Medium" for d in found)


@pytest.mark.parametrize(
    ("requested", "returned", "expected"),
    [
        ("ArialMT", "ArialMT", False),
        ("ArialMT", "arialmt", False),
        ("ArialMT", "NotoSans-Medium", True),
        ("ArialMT", "", False),
        ("ArialMT", None, False),
    ],
)
def test_fontconfig_match_flags_substitute(
    monkeypatch: pytest.MonkeyPatch,
    requested: str,
    returned: str | None,
    expected: bool,
) -> None:
    match = {"file": "f.ttf", "family": "F", "style": "S", "weight": 80.0, "index": 0}
    if returned is not None:
        match["postscriptname"] = returned
    monkeypatch.setattr(FontInfo, "_match_fontconfig", staticmethod(lambda *a: match))
    font = FontInfo._resolve_via_fontconfig(requested, None)
    assert font is not None and font.substituted is expected
    assert font.matched_postscript_name == (returned or None)


@pytest.mark.parametrize(
    "fixture, adjustment",
    [
        ("black-and-white", "black-white"),
        ("channel-mixer", "channel-mixer"),
        ("color-lookup", "color-lookup"),
        ("gradient-map", "gradient-map"),
        ("photo-filter", "photo-filter"),
        ("selective-color", "selective-color"),
        ("vibrance", "vibrance"),
    ],
)
def test_unsupported_adjustment_is_a_warning(fixture: str, adjustment: str) -> None:
    document = SVGDocument.from_psd(
        PSDImage.open(get_fixture(f"layer-types/{fixture}.psd"))
    )

    found = [d for d in document.diagnostics if d.code == "adjustment-unsupported"]
    assert [d.detail["adjustment"] for d in found] == [adjustment]
    assert found[0].severity is Severity.WARNING
    assert found[0].layer is not None
    assert found[0].layer_path is not None


def test_preserve_luminosity_is_approximated() -> None:
    document = SVGDocument.from_psd(
        PSDImage.open(
            get_fixture("adjustments/colorbalance-s+50_0_-50-m0_0_0-h0_0_0.psd")
        )
    )

    assert any(
        d.code == "adjustment-approximated"
        and d.detail["reason"] == "preserve-luminosity"
        for d in document.diagnostics
    )


def _stamped(document: SVGDocument) -> list[str]:
    return [
        value
        for node in document.svg.iter()
        if (value := node.get(ATTRIBUTE)) is not None
    ]


ATTRIBUTE = "data-psd2svg-diagnostics"
APPROXIMATED = "adjustments/colorbalance-s+50_0_-50-m0_0_0-h0_0_0.psd"


def test_emit_diagnostics_is_off_by_default() -> None:
    document = SVGDocument.from_psd(PSDImage.open(get_fixture(APPROXIMATED)))

    assert document.diagnostics
    assert _stamped(document) == []


def test_emit_diagnostics_sets_codes_on_layer_node() -> None:
    document = SVGDocument.from_psd(
        PSDImage.open(get_fixture(APPROXIMATED)),
        emit_diagnostics=True,
    )

    codes = {d.code for d in document.diagnostics if d.layer_path is not None}
    assert codes
    assert {c for value in _stamped(document) for c in value.split()} == codes
    assert ATTRIBUTE in document.tostring()


def test_emit_diagnostics_skips_omitted_layers() -> None:
    document = SVGDocument.from_psd(
        PSDImage.open(get_fixture("layer-types/vibrance.psd")),
        emit_diagnostics=True,
    )

    assert document.diagnostics
    assert _stamped(document) == []


def test_emit_diagnostics_joins_distinct_codes_once() -> None:
    class TwoCodes(ReportingConverter):
        def add_pixel(self, layer, depth=0, **attrib):  # type: ignore[no-untyped-def]
            self.report("test-other", "approximated", size=1)
            return super().add_pixel(layer, depth=depth, **attrib)

    converter = TwoCodes(PSDImage.open(get_fixture(NESTED)), emit_diagnostics=True)
    converter.build()

    stamped = [
        n.get(ATTRIBUTE) for n in converter.svg.iter() if n.get(ATTRIBUTE) is not None
    ]
    assert stamped
    assert set(stamped) == {"test-other test-case"}


def test_emit_diagnostics_stamps_clip_path_base() -> None:
    psd = PSDImage.open(get_fixture("clipping/clipping-4-shape-mask-clippath.psd"))
    shape = next(
        layer
        for layer in psd.descendants()
        if isinstance(layer, layers.ShapeLayer) and layer.has_vector_mask()
    )
    converter = Converter(psd, emit_diagnostics=True)
    with converter.layer_context(shape):
        converter.report("test-clip", "m")
    with converter.add_clip_path(shape):
        pass
    converter._stamp_diagnostics()

    clip = next(n for n in converter.svg.iter("clipPath"))
    assert [n.get(ATTRIBUTE) for n in clip] == ["test-clip"]


@pytest.mark.parametrize(
    "code, category",
    [("font-missing", "font"), ("text-overflow", "text"), ("plain", "plain")],
)
def test_category_is_code_prefix(code: str, category: str) -> None:
    assert Diagnostic(code, Severity.NOTE, "m").category == category


def test_documented_categories_match_known_categories() -> None:
    docs = Path(__file__).parents[1] / "docs" / "limitations.rst"
    codes = re.findall(
        r"^   \* - ``([a-z]+-[a-z-]+)``$", docs.read_text(encoding="utf-8"), re.M
    )
    assert codes
    assert {code.partition("-")[0] for code in codes} == CATEGORIES
