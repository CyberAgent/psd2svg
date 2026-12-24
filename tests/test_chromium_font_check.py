"""Tests for the Chromium font fallback check."""

import base64
from io import BytesIO

import pytest
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
from psd_tools import PSDImage

from psd2svg import SVGDocument
from psd2svg.core.font_utils import FontInfo
from psd2svg.rasterizer import PlaywrightRasterizer
from tests.conftest import get_fixture, requires_playwright


def _font_uri(characters: str) -> str:
    """Build a font that covers only the given characters, as a data URI."""
    names = [".notdef", *(f"g{ord(char)}" for char in characters)]
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(names)
    builder.setupCharacterMap({ord(char): f"g{ord(char)}" for char in characters})
    pen = TTGlyphPen(None)
    pen.moveTo((0, 0))
    pen.lineTo((0, 700))
    pen.lineTo((500, 700))
    pen.closePath()
    glyph = pen.glyph()
    builder.setupGlyf({name: glyph for name in names})
    builder.setupHorizontalMetrics({name: (600, 0) for name in names})
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": "Probe", "styleName": "Regular"})
    builder.setupOS2()
    builder.setupPost()
    buffer = BytesIO()
    builder.save(buffer)
    return "data:font/ttf;base64," + base64.b64encode(buffer.getvalue()).decode()


def _svg(body: str) -> str:
    uri = _font_uri("Hgab")
    faces = "".join(
        f"@font-face {{ font-family: '{name}'; src: url({uri}); }}"
        for name in ("Probe", "Probe Sans 3")
    )
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="100" '
        f'font-size="32"><style>{faces}</style>{body}</svg>'
    )


def _requested(body: str) -> set[str]:
    with PlaywrightRasterizer(check_fonts=True) as rasterizer:
        rasterizer.from_string(_svg(body))
        return {str(d.detail["font"]) for d in rasterizer.diagnostics}


@requires_playwright
@pytest.mark.parametrize(
    "body",
    [
        '<text y="40" font-family="Probe">Hg</text>',
        '<text y="40" font-family="\'Probe Sans 3\'">Hg</text>',
        '<text y="40" style="font-family: Probe">Hg</text>',
        '<text y="40" style="font-family: sans-serif !important">Hg</text>',
        '<defs><text id="t" y="40" font-family="Probe">Hg</text></defs>'
        '<use href="#t"/>',
        '<text y="40" font-family="sans-serif">Hg</text>',
        '<text y="40">Hg</text>',
        # Invalid names that a valid declaration overrides.
        '<text y="40" font-family="NoSuchFace 3" style="font: 32px sans-serif">'
        "Hg</text>",
        '<text y="40" style="font-family: NoSuchFace 3; font-family: Probe">Hg</text>',
        "<style>text { font-family: Probe; }</style>"
        '<text y="40" font-family="NoSuchFace 3">Hg</text>',
        # The rule matches the attribute as written and overrides it.
        '<style>text[font-family="NoSuchFace 3"] { font-family: sans-serif; }</style>'
        '<text y="40" font-family="NoSuchFace 3">Hg</text>',
        '<text y="40" display="none" font-family="NoSuchFace">Hg</text>',
    ],
)
def test_no_fallback_reported(body: str) -> None:
    assert _requested(body) == set()


@requires_playwright
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('<text y="40" font-family="NoSuchFace">Hg</text>', "NoSuchFace"),
        # Partial fallback: the embedded font has no "Z".
        ('<text y="40" font-family="Probe">HgZ</text>', "Probe"),
        # Invalid unquoted name, which Chromium drops.
        ('<text y="40" font-family="Probe Sans 3">Hg</text>', "Probe Sans 3"),
        ('<g font-family="NoSuchFace"><text y="40">Hg</text></g>', "NoSuchFace"),
        (
            '<style>* { font-family: NoSuchFace; }</style><text y="40">Hg</text>',
            "NoSuchFace",
        ),
        (
            '<text y="40" style="font-family: Probe Sans 3 !important">Hg</text>',
            "Probe Sans 3",
        ),
        ('<text y="40" style=\'font-family: "No;Such"\'>Hg</text>', "No;Such"),
        ('<text y="40" style=\'font-family: "No!Such"\'>Hg</text>', "No!Such"),
        ('<text y="40" style=\'font-family: "No\\"Such"\'>Hg</text>', 'No"Such'),
        (
            '<foreignObject width="200" height="100">'
            '<div xmlns="http://www.w3.org/1999/xhtml" '
            'style="font-family: NoSuchFace">Hg</div></foreignObject>',
            "NoSuchFace",
        ),
        (
            "<g>" * 200
            + '<text y="40" font-family="NoSuchFace">Hg</text>'
            + "</g>" * 200,
            "NoSuchFace",
        ),
    ],
    ids=[
        "missing",
        "partial",
        "invalid-name",
        "inherited",
        "stylesheet",
        "invalid-important",
        "semicolon",
        "exclamation",
        "escape",
        "foreign",
        "deep",
    ],
)
def test_fallback_reported(body: str, expected: str) -> None:
    assert _requested(body) == {expected}


@requires_playwright
def test_mixed_font_spans_are_judged_separately() -> None:
    body = (
        '<text y="40" font-family="Probe">ab'
        '<tspan font-family="NoSuchFace">cd</tspan>ab</text>'
    )
    assert _requested(body) == {"NoSuchFace"}


@requires_playwright
def test_diagnostics_reset_between_calls() -> None:
    with PlaywrightRasterizer(check_fonts=True) as rasterizer:
        rasterizer.from_string(_svg('<text font-family="NoSuchFace">Hg</text>'))
        assert [d.code for d in rasterizer.diagnostics] == ["font-fallback"]
        rasterizer.from_string(_svg(""))
        assert rasterizer.diagnostics == []


@requires_playwright
def test_check_is_off_by_default() -> None:
    with PlaywrightRasterizer() as rasterizer:
        rasterizer.from_string(_svg('<text font-family="NoSuchFace">Hg</text>'))
        assert rasterizer.diagnostics == []


@requires_playwright
def test_document_collects_fallback_once(monkeypatch: pytest.MonkeyPatch) -> None:
    # Unresolved, so the SVG keeps the name and Chromium has to fall back.
    monkeypatch.setattr(FontInfo, "resolve", lambda *args, **kwargs: None)
    document = SVGDocument.from_psd(PSDImage.open(get_fixture("layer-types/group.psd")))
    document.svg.append(document.svg.makeelement("text", {"font-family": "NoSuchFace"}))
    document.svg[-1].text = "Hg"
    with PlaywrightRasterizer(check_fonts=True) as rasterizer:
        document.rasterize(rasterizer=rasterizer)
        document.rasterize(rasterizer=rasterizer)
    found = [d for d in document.diagnostics if d.code == "font-fallback"]
    assert [d.detail["font"] for d in found] == ["NoSuchFace"]


def test_check_fonts_requires_chromium() -> None:
    with pytest.raises(ValueError, match="chromium"):
        PlaywrightRasterizer(browser_type="firefox", check_fonts=True)
