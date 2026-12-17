"""Native SVG line placement from Photoshop paragraph text."""

import pytest
from psd_tools import PSDImage
from psd_tools.api.layers import TypeLayer
from psd_tools.constants import Tag
from psd_tools.psd.engine_data import Integer

from psd2svg import SVGDocument
from tests.conftest import get_fixture


def _open(name: str) -> PSDImage:
    return PSDImage.open(get_fixture(f"texts/{name}.psd"))


@pytest.mark.parametrize(
    "name, count, first_x, next_x",
    [
        ("long-paragraphs", 7, 29.16, 29.16),
        ("paragraph-start-indent", 6, 59.65, 59.65),
        ("paragraph-end-indent", 6, 19.65, 19.65),
        ("paragraph-first-line-indent", 6, 46.32, 19.65),
    ],
)
def test_native_wraps(name: str, count: int, first_x: float, next_x: float) -> None:
    doc = SVGDocument.from_psd(_open(name))
    assert not any(d.code == "text-wrapping-not-applied" for d in doc.diagnostics)
    lines = doc.svg.findall(".//text/tspan")
    assert len(lines) == count
    assert [float(line.attrib["x"]) for line in lines] == [first_x] + [next_x] * (
        count - 1
    )
    if name == "long-paragraphs":
        assert lines[1].text == "consectetur adipiscing elit, sed"
        assert lines[-1].text == "commodo viverra maecenas"


def test_saved_baselines_across_font_size_change() -> None:
    doc = SVGDocument.from_psd(_open("box-wrap-Times-Roman-16-32"))
    lines = doc.svg.findall(".//text/tspan")
    assert [float(line.attrib["y"]) for line in lines] == [
        30.93,
        60.93,
        104.22,
        134.22,
        164.22,
        194.22,
    ]
    assert all("dy" not in line.attrib for line in lines)


def test_single_line_overset() -> None:
    doc = SVGDocument.from_psd(_open("box-single-line-overset"))
    assert doc.svg.findtext(".//text") == "Visible text"


def test_missing_baseline_keeps_wraps_and_uses_leading() -> None:
    psd = _open("wrap-mixed-japanese")
    assert psd.tagged_blocks is not None
    story = psd.tagged_blocks.get_data(Tag.TEXT_ENGINE_DATA)["1"]["1"][0]
    records = story["1"]["2"][0]["6"][0]["6"][0]["6"][0]["6"]
    del records[2]["0"]
    lines = SVGDocument.from_psd(psd).svg.findall(".//text/tspan")
    assert len(lines) == 5
    assert lines[0].text == "新しいデザインは、Photoshop 2026で"
    assert all(line.get("dy") == "46" for line in lines[1:])


def test_hyphenation_and_paragraph_indents() -> None:
    doc = SVGDocument.from_psd(_open("paragraph-combined-formatting"))
    lines = doc.svg.findall(".//text/tspan")
    assert len(lines) == 10
    assert lines[1].text == "adipiscing elit, sed do eiusmod tempor incidi-"
    assert (lines[2].text or "").startswith("dunt ")
    assert lines[0].get("x") == lines[6].get("x") == "59.65"
    assert lines[1].get("x") == lines[7].get("x") == "32.98"


@pytest.mark.parametrize(
    ("alignment", "anchor", "x"), [(1, "end", "579.72"), (2, "middle", "299.68")]
)
def test_end_indent_moves_saved_line_anchors(
    alignment: int, anchor: str, x: str
) -> None:
    psd = _open("paragraph-end-indent")
    layer = next(n for n in psd.descendants() if isinstance(n, TypeLayer))
    runs = layer.engine_dict["ParagraphRun"]["RunArray"]
    runs[0]["ParagraphSheet"]["Properties"]["Justification"] = Integer(alignment)
    text = SVGDocument.from_psd(psd).svg.find(".//text")
    assert text is not None and text.get("text-anchor") == anchor
    assert [line.get("x") for line in text.findall("tspan")] == [x] * 6


def test_justify_all_constrains_each_saved_line() -> None:
    psd = _open("wrap-mixed-japanese")
    layer = next(n for n in psd.descendants() if isinstance(n, TypeLayer))
    runs = layer.engine_dict["ParagraphRun"]["RunArray"]
    runs[0]["ParagraphSheet"]["Properties"]["Justification"] = Integer(6)
    text = SVGDocument.from_psd(psd).svg.find(".//text")
    assert text is not None
    assert "textLength" not in text.attrib and "lengthAdjust" not in text.attrib
    lines = text.findall("tspan")
    assert len(lines) == 5
    for line in lines:
        assert line.get("textLength") == "570"
        assert line.get("lengthAdjust") == "spacingAndGlyphs"


@pytest.mark.parametrize(("alignment", "x"), [(0, "60"), (1, "630"), (2, "345")])
def test_saved_lines_include_frame_origin(alignment: int, x: str) -> None:
    psd = _open("wrap-mixed-japanese")
    layer = next(n for n in psd.descendants() if isinstance(n, TypeLayer))
    runs = layer.engine_dict["ParagraphRun"]["RunArray"]
    runs[0]["ParagraphSheet"]["Properties"]["Justification"] = Integer(alignment)
    shape = layer.engine_dict["Rendered"]["Shapes"]["Children"][0]
    bounds = shape["Cookie"]["Photoshop"]["BoxBounds"]
    # Shift the 570 px frame by 40 px before the layer's 20 px translation.
    bounds[0].value += 40
    bounds[2].value += 40
    lines = SVGDocument.from_psd(psd).svg.findall(".//text/tspan")
    assert [line.get("x") for line in lines] == [x] * 5
