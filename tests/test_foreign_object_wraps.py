"""Photoshop-authored paragraph text, with and without saved automatic wraps."""

from copy import deepcopy
from pathlib import Path

import pytest
from psd_tools import PSDImage
from psd_tools.api.layers import TypeLayer
from psd_tools.constants import Tag
from psd_tools.psd.engine_data import Integer

from psd2svg import SVGDocument
from psd2svg.core.text_wrapping import saved_wraps
from psd2svg.core.typesetting import Span, TextWrappingMode, TypeSetting
from tests.conftest import get_fixture


def _open(name: str) -> PSDImage:
    return PSDImage.open(get_fixture(f"texts/{name}.psd"))


def _wrapped(psd: PSDImage) -> SVGDocument:
    return SVGDocument.from_psd(psd, text_wrapping_mode=TextWrappingMode.FOREIGN_OBJECT)


def test_japanese_wrapping(tmp_path: Path) -> None:
    psd = _open("wrap-mixed-japanese")
    doc = _wrapped(psd)
    assert not any(
        d.code == "text-wrapping-renderer-dependent" for d in doc.diagnostics
    )
    p = doc.svg.find(".//{*}p")
    assert p is not None
    assert "white-space: pre" in p.attrib["style"]
    assert [s.text for s in p.findall("{*}span")] == [
        "新しいデザインは、Photoshop 2026で",
        "作成しました。価格は1,980円（税込）",
        "です。「SVGに変換すると、どこで改行さ",
        "れる？」という質問に答えるため、ABC",
        "と日本語を混ぜて検証します。",
    ]
    target = tmp_path / "mixed.svg"
    doc.save(str(target))
    assert target.read_text(encoding="utf-8").count("<br") == 4
    assert len(SVGDocument.from_psd(psd).svg.findall(".//text")) == 1


def test_overset_and_discretionary_hyphens() -> None:
    doc = _wrapped(_open("long-paragraphs"))
    p = doc.svg.find(".//{*}p")
    assert p is not None
    assert len(p.findall("{*}br")) == 6
    assert p[-1].text == "commodo viverra maecenas"
    doc = _wrapped(_open("paragraph-combined-formatting"))
    first, second = doc.svg.findall(".//{*}p")
    assert len(first.findall("{*}br")) == 5
    assert len(second.findall("{*}br")) == 3
    assert first[2].text == "adipiscing elit, sed do eiusmod tempor incidi-"
    assert (first[4].text or "").startswith("dunt ")


@pytest.mark.parametrize(
    "problem", ["missing", "stale", "bad_length", "bad_index", "short_final"]
)
def test_invalid_layout_preserves_full_text(problem: str) -> None:
    psd = _open("long-paragraphs")
    layer = next(node for node in psd.descendants() if isinstance(node, TypeLayer))
    assert psd.tagged_blocks is not None
    story = psd.tagged_blocks.get_data(Tag.TEXT_ENGINE_DATA)["1"]["1"][0]
    if problem == "missing":
        del psd.tagged_blocks[Tag.TEXT_ENGINE_DATA]
    elif problem == "bad_index":
        layer._data.text_data[b"TextIndex"].value = -1
    elif problem == "stale":
        story["0"]["0"].value = "changed"
    else:
        records = story["1"]["2"][0]["6"][0]["6"][0]["6"][0]["6"]
        if problem == "short_final":
            records[-1]["6"][0]["15"]["0"] = Integer(1)
        else:
            records[2]["6"][0]["15"]["0"] = Integer(9999)
    doc = _wrapped(psd)
    assert any(d.code == "text-wrapping-renderer-dependent" for d in doc.diagnostics)
    p = doc.svg.find(".//{*}p")
    assert p is not None and not p.findall("{*}br")
    assert "".join(p.itertext()) == layer.text
    native = SVGDocument.from_psd(psd)
    assert any(d.code == "text-wrapping-not-applied" for d in native.diagnostics)
    text = native.svg.find(".//text")
    assert text is not None and "".join(text.itertext()) == layer.text


def test_style_boundary_inside_wrapped_line() -> None:
    psd = _open("long-paragraphs")
    layer = next(node for node in psd.descendants() if isinstance(node, TypeLayer))
    setting = TypeSetting(layer._data)
    (paragraph,) = setting
    (original,) = paragraph
    other = deepcopy(original.style)
    paragraph.spans = [
        Span(0, 5, original.text[:5], original.style),
        Span(5, original.end, original.text[5:], other),
    ]
    (lines,) = saved_wraps(psd, layer, setting, [paragraph])
    first, second = lines[0].spans
    assert first.text == "Lorem" and first.style is original.style
    assert second.text == " ipsum dolor sit amet," and second.style is other
    assert lines[1].spans[0].style is other


@pytest.mark.parametrize("sizes", ["16-32", "32-16"])
def test_adjust_leading_without_saved_lines(sizes: str) -> None:
    psd = _open("box-wrap-Times-Roman-" + sizes)
    assert psd.tagged_blocks is not None
    del psd.tagged_blocks[Tag.TEXT_ENGINE_DATA]
    doc = _wrapped(psd)
    assert not doc.svg.findall(".//{*}br")
    for p in doc.svg.findall(".//{*}p"):
        assert "margin-block-start: calc((1em - 1lh) / 2)" in p.attrib["style"]
        assert "margin-block-end: calc((1lh - 1em) / 2)" in p.attrib["style"]


def test_baseline_leading_keeps_paragraph_gap() -> None:
    doc = _wrapped(_open("box-space-Times-Roman-32-16"))
    first, second = doc.svg.findall(".//{*}p")
    rule = doc.svg.find(".//{*}div/{*}style")
    assert rule is not None and rule.text
    assert "@supports (text-box: trim-both cap alphabetic)" in rule.text
    assert "and (margin-block-start: calc(1lh - 1cap))" in rule.text
    assert "text-box: var(--psd2svg-trim, normal)" in first.attrib["style"]
    assert "padding-block-start: 12px" in second.attrib["style"]
    assert "margin-block-start: var(--psd2svg-gap, 0px)" in second.attrib["style"]


@pytest.mark.parametrize(
    "fixture, correction",
    [
        ("box-wrap-Times-Roman-16-32", "calc((1em - 1lh) / 2)"),
        ("box-space-Times-Roman-32-16", "var(--psd2svg-gap, 0px)"),
    ],
)
def test_negative_spacing_preserves_leading_correction(
    fixture: str, correction: str
) -> None:
    psd = _open(fixture)
    layer = next(node for node in psd.descendants() if isinstance(node, TypeLayer))
    runs = layer.engine_dict["ParagraphRun"]["RunArray"]
    runs[0]["ParagraphSheet"]["Properties"]["SpaceAfter"] = Integer(4)
    runs[1]["ParagraphSheet"]["Properties"]["SpaceBefore"] = Integer(-14)
    _, second = _wrapped(psd).svg.findall(".//{*}p")
    style = second.attrib["style"]
    assert "padding-block-start" not in style
    assert f"margin-block-start: calc({correction} - 10px)" in style


def test_vertical_paragraphs_use_logical_margins() -> None:
    doc = _wrapped(_open("box-vertical-HiraKakuProN-W3-16-32"))
    div = doc.svg.find(".//{*}div")
    assert div is not None
    assert "writing-mode: vertical-rl" in div.attrib["style"]
    assert "flex-direction: column" in div.attrib["style"]
    assert "margin-block-start: calc((1em - 1lh) / 2)" in div[1].attrib["style"]


@pytest.mark.parametrize("justification", [3, 4, 5, 6])
def test_justify_only_reflows_the_affected_paragraph(justification: int) -> None:
    psd = _open("box-wrapped-blank")
    layer = next(node for node in psd.descendants() if isinstance(node, TypeLayer))
    runs = layer.engine_dict["ParagraphRun"]["RunArray"]
    runs[0]["ParagraphSheet"]["Properties"]["Justification"] = Integer(justification)
    doc = _wrapped(psd)
    first, blank, last = doc.svg.findall(".//{*}p")
    assert "text-align: justify" in first.attrib["style"]
    assert not first.findall("{*}br")
    assert "white-space: pre" not in first.attrib["style"]
    assert "".join(first.itertext()) == "HHH HHH HHH HHH"
    assert "block-size: 1lh" in blank.attrib["style"]
    assert len(last.findall("{*}br")) == 1
    assert "white-space: pre" in last.attrib["style"]
    assert any(d.code == "text-wrapping-renderer-dependent" for d in doc.diagnostics)


@pytest.mark.parametrize("justified", [False, True])
def test_single_line_overset(justified: bool) -> None:
    psd = _open("box-single-line-overset")
    layer = next(node for node in psd.descendants() if isinstance(node, TypeLayer))
    assert layer.text.startswith("Visible text hidden")
    if justified:
        runs = layer.engine_dict["ParagraphRun"]["RunArray"]
        runs[0]["ParagraphSheet"]["Properties"]["Justification"] = Integer(3)
    doc = _wrapped(psd)
    p = doc.svg.find(".//{*}p")
    assert p is not None
    assert not p.findall("{*}br")
    assert "".join(p.itertext()) == "Visible text"
    assert ("white-space: pre" in p.attrib["style"]) == (not justified)
