"""Photoshop 27.11 point text at 40 px, each with a manual zero pair."""

import pytest
from psd_tools import PSDImage
from psd_tools.api.layers import TypeLayer
from psd_tools.constants import Tag
from psd_tools.psd.engine_data import Float

from psd2svg import SVGDocument
from psd2svg.core.converter import Converter
from psd2svg.core.text_composition import saved_lines
from psd2svg.core.typesetting import TypeSetting
from psd2svg.rasterizer import PlaywrightRasterizer
from tests.conftest import get_fixture, requires_noto_sans_cjk, requires_playwright


def _fixture() -> PSDImage:
    return PSDImage.open(get_fixture("texts/quarter-em.psd"))


def test_quarter_em_boundaries() -> None:
    converter = Converter(_fixture())
    converter.build()
    lines = converter.svg.findall(".//text")
    assert {"".join(line.itertext()): line.get("dx") for line in lines} == {
        "AVあTo": "0 0 0.25em 0.25em",
        "木“１２木": "0 0.25em",
        "木”１２木": "0 0.25em",
        "木×１２木": "0 0.25em",
        "木★１２木": None,
        "木Ａ木": None,
        "木A木": "0 0.25em 0.25em",
        "木1木": "0 0.25em 0.25em",
        "木ABC木": "0 0.25em 0 0 0.25em",
        "木 A 木": None,
        "A木": "0 0.25em",
        "木A": "0 0.25em",
    }


@pytest.mark.parametrize(
    "case", ["missing", "offset", "bad_gap", "invalid", "truncated"]
)
def test_quarter_em_requires_matching_composition(case: str) -> None:
    psd = _fixture()
    layer = next(x for x in psd if isinstance(x, TypeLayer))
    records = saved_lines(psd, layer, TypeSetting(layer._data))
    assert records is not None
    origins = records[0]["6"][0]["6"][0]["21"]["4"]
    if case == "missing":
        assert psd.tagged_blocks is not None
        del psd.tagged_blocks[Tag.TEXT_ENGINE_DATA]
    elif case == "bad_gap":
        origins[3] = Float(86.12)
    elif case == "invalid":
        origins[2] = Float(float("nan"))
    elif case == "truncated":
        origins.pop()
    converter = Converter(psd, text_letter_spacing_offset=1 if case == "offset" else 0)
    converter.build()
    assert converter.svg.findall(".//text")[0].get("dx") is None


@pytest.mark.parametrize(
    ("field", "source", "index", "bad_origin"),
    [
        ("4", "A木", 1, 34.28),  # The Japanese base origin must precede the gap.
        ("4", "木A木", 1, 40.0),  # The Latin base origin must include the gap.
        ("4", "木A木", 2, 84.28),  # Only the first gap belongs in this base origin.
        ("1", "A木", 1, 24.28),  # Missing quarter-em gap.
        ("1", "A木", 1, 29.28),  # Only half the required gap.
        ("1", "A木", 1, 39.28),
        ("1", "木A木", 1, 40.0),  # A Latin glyph cannot omit the leading gap.
        ("1", "AVあTo", 2, 47.28),  # Beyond the proportional glyph's side bearings.
        ("1", "AVあTo", 3, 96.12),
    ],
)
def test_quarter_em_rejects_inconsistent_origin(
    field: str, source: str, index: int, bad_origin: float
) -> None:
    psd = _fixture()
    layer = next(x for x in psd if isinstance(x, TypeLayer) and x.text == source)
    records = saved_lines(psd, layer, TypeSetting(layer._data))
    assert records is not None
    glyphs = records[0]["6"][0]["6"][0]["21"]
    assert "4" in glyphs
    glyphs[field][index] = Float(bad_origin)

    converter = Converter(psd)
    converter.build()
    offsets = {"".join(t.itertext()): t.get("dx") for t in converter.svg.iter("text")}
    assert offsets[source] is None
    assert offsets["木A"] == "0 0.25em"


@requires_playwright
@requires_noto_sans_cjk
def test_quarter_em_ink_matches_photoshop() -> None:
    psd = _fixture()
    composite = psd.topil()
    assert composite is not None
    svg = SVGDocument.from_psd(psd).tostring(embed_fonts=True)
    with PlaywrightRasterizer() as renderer:
        actual = renderer.from_string(svg)
    for i in (1, 2, 3, 6, 7, 8, 10, 11):
        box = (0, 64 * i, psd.width, 64 * i + 64)
        expected = (
            composite.crop(box)
            .convert("L")
            .point(lambda x: 255 if x < 128 else 0)
            .getbbox()
        )
        rendered = (
            actual.crop(box)
            .convert("L")
            .point(lambda x: 255 if x < 128 else 0)
            .getbbox()
        )
        assert expected and rendered
        assert rendered[::2] == pytest.approx(expected[::2], abs=2)
