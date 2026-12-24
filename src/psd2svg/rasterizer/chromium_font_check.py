"""Detect text that Chromium painted with a face other than the requested one."""

import re
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from psd2svg.diagnostics import Diagnostic, Severity

if TYPE_CHECKING:
    from playwright.sync_api import CDPSession, Page

# First entry of a font-family list, quoted or not.
_FIRST_FAMILY_RE = re.compile(
    r"""\s*(?:"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)'|([^,]*))"""
)

# Keywords whose face the browser chooses, so there is nothing to compare.
_UNCOMPARABLE = frozenset(
    {
        "-apple-system",
        "blinkmacsystemfont",
        "cursive",
        "emoji",
        "fangsong",
        "fantasy",
        "math",
        "monospace",
        "sans-serif",
        "serif",
        "system-ui",
        "ui-monospace",
        "ui-rounded",
        "ui-sans-serif",
        "ui-serif",
    }
)

# Levels of the DOM fetched per CDP request.
_SLICE_DEPTH = 50

_NON_RENDERED = frozenset({"desc", "metadata", "script", "style", "title"})

_STYLE_FAMILY_RE = re.compile(r"(?:^|;)\s*font-family\s*:\s*([^;]+)", re.IGNORECASE)
# Not part of the value that CSS.supports() judges.
_IMPORTANT_RE = re.compile(r"\s*!\s*important\s*$", re.IGNORECASE)


def _first_family(value: str) -> tuple[str, bool]:
    """Return the first family of a list and whether it was quoted."""
    match = _FIRST_FAMILY_RE.match(value)
    assert match is not None
    double, single, bare = match.groups()
    if bare is not None:
        return bare.strip(), False
    return double if double is not None else single, True


def _text_nodes(
    node: dict[str, Any], declared: str | None = None
) -> Iterator[tuple[int, int, str | None]]:
    """Yield (text node, parent node, declared font-family) below an element."""
    values = node.get("attributes", [])
    attributes = dict(zip(values[::2], values[1::2]))
    style = _STYLE_FAMILY_RE.search(attributes.get("style", ""))
    if style:
        declared = _IMPORTANT_RE.sub("", style.group(1)).strip()
    else:
        declared = attributes.get("font-family", declared)
    for child in node.get("children", []):
        if child["nodeType"] == 3:
            if child["nodeValue"].strip():
                yield child["nodeId"], node["nodeId"], declared
        elif child["nodeType"] == 1 and child["localName"] not in _NON_RENDERED:
            yield from _text_nodes(child, declared)


def _document(session: "CDPSession") -> dict[str, Any]:
    """Return the whole DOM tree, fetched in slices.

    A single ``DOM.getDocument`` of a deeply nested tree exceeds CDP's
    serialization depth limit.
    """
    children: dict[int, list[dict[str, Any]]] = {}
    session.on(
        "DOM.setChildNodes",
        lambda event: children.__setitem__(event["parentId"], event["nodes"]),
    )
    root: dict[str, Any] = session.send("DOM.getDocument", {"depth": 1})["root"]
    pending = [root]
    while pending:
        node = pending.pop()
        if "children" not in node and node.get("childNodeCount"):
            session.send(
                "DOM.requestChildNodes",
                {"nodeId": node["nodeId"], "depth": _SLICE_DEPTH},
            )
            node["children"] = children[node["nodeId"]]
        pending.extend(node.get("children", []))
    return root


def _find_svg(node: dict[str, Any]) -> dict[str, Any] | None:
    if node.get("localName") == "svg":
        return node
    for child in node.get("children", []):
        found = _find_svg(child)
        if found is not None:
            return found
    return None


def _requested_family(
    page: "Page",
    session: "CDPSession",
    parent_id: int,
    declared: str | None,
    default: str,
) -> tuple[str, bool] | None:
    """Return the family a text node asks for, or None if it asks for none."""
    # Chromium drops an invalid declaration, such as an unquoted name ending in
    # a number, so the computed style no longer names what the document asked for.
    if declared is not None and not page.evaluate(
        "value => CSS.supports('font-family', value)", declared
    ):
        return _first_family(declared)
    style = session.send("CSS.getComputedStyleForNode", {"nodeId": parent_id})
    computed = next(
        item["value"]
        for item in style["computedStyle"]
        if item["name"] == "font-family"
    )
    if declared is None and computed == default:
        return None
    return _first_family(computed)


def check_fonts(page: "Page") -> list[Diagnostic]:
    """Report the fallback faces on a page whose SVG has been rendered."""
    session = page.context.new_cdp_session(page)
    session.send("DOM.enable")
    session.send("CSS.enable")
    svg = _find_svg(_document(session))
    if svg is None:
        return []
    web_fonts = {
        family.strip("'\"").casefold()
        for family in page.evaluate("Array.from(document.fonts, f => f.family)")
    }
    default = page.evaluate("getComputedStyle(document.body).fontFamily")

    found: dict[tuple[str, str], Diagnostic] = {}
    for node_id, parent_id, declared in _text_nodes(svg):
        fonts = session.send("CSS.getPlatformFontsForNode", {"nodeId": node_id})
        # Faces loaded from @font-face are taken to be the intended ones.
        system = [font for font in fonts["fonts"] if not font["isCustomFont"]]
        if not system:
            continue
        requested = _requested_family(page, session, parent_id, declared, default)
        if requested is None:
            continue
        family, quoted = requested
        key = family.casefold()
        if not quoted and key in _UNCOMPARABLE:
            continue
        for font in system:
            actual = font.get("postScriptName") or font["familyName"]
            names = {font["familyName"].casefold(), actual.casefold()}
            if key not in web_fonts and key in names:
                continue
            found[family, actual] = Diagnostic(
                code="font-fallback",
                severity=Severity.WARNING,
                message=(
                    f"Chromium painted text requesting '{family}' with '{actual}'."
                ),
                detail={"font": family, "actual": actual, "renderer": "chromium"},
            )
    return list(found.values())
