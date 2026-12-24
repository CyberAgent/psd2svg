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

# A family no document requests, inherited by text that requests none.
_UNSET = "psd2svg-unset"

# A CSS escape: up to six hex digits and one optional space, or any character.
_ESCAPE_RE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})\s?|(.))", re.DOTALL)

# Chromium drops an invalid declaration, such as an unquoted name ending in a
# number, so computed style no longer names it. Restoring it quoted lets the
# cascade decide whether it is the requested family. A presentation attribute is
# restored as a rule rather than rewritten, which would change what attribute
# selectors match; the rule ranks where the attribute does.
_PREPARE_SCRIPT = r"""unset => {
    const string = String.raw`"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'`;
    const declaration = new RegExp(`(?:${string}|[^;"'])+`, 'g');
    const first = new RegExp(`^\\s*(${string}|[^,]*)`);
    const repair = value => {
        if (CSS.supports('font-family', value)) return value;
        const name = value.match(first)[1].trim();
        if (name && CSS.supports('font-family', name)) return name;
        return JSON.stringify(name.replace(/^['"]|['"]$/g, ''));
    };
    const rules = [];
    document.querySelectorAll('svg, svg *').forEach((element, index) => {
        const attribute = element.getAttribute('font-family');
        if (element.namespaceURI === 'http://www.w3.org/2000/svg'
                && attribute !== null
                && !CSS.supports('font-family', attribute)) {
            element.setAttribute('data-psd2svg-repair', index);
            rules.push(`:where([data-psd2svg-repair="${index}"])`
                + `{font-family:${repair(attribute)}}`);
        }
        const style = element.getAttribute('style');
        if (style !== null) {
            element.setAttribute('style', style.replace(declaration, part => {
                const match = part.match(
                    /^(\s*font-family\s*:\s*)([\s\S]*?)(\s*!\s*important)?\s*$/i);
                return match
                    ? match[1] + repair(match[2].trim()) + (match[3] || '')
                    : part;
            }));
        }
    });
    const sheet = document.createElement('style');
    sheet.textContent = rules.join('');
    document.head.prepend(sheet);
    document.body.style.setProperty('font-family', unset, 'important');
}"""


def _unescape(value: str) -> str:
    """Decode the CSS escapes of a serialized name."""

    def decode(match: re.Match[str]) -> str:
        digits, character = match.groups()
        if digits is None:
            return character
        codepoint = int(digits, 16)
        return chr(codepoint) if 0 < codepoint <= 0x10FFFF else "\ufffd"

    return _ESCAPE_RE.sub(decode, value)


def _first_family(value: str) -> tuple[str, bool]:
    """Return the first family of a list and whether it was quoted."""
    match = _FIRST_FAMILY_RE.match(value)
    assert match is not None
    double, single, bare = match.groups()
    if bare is not None:
        return _unescape(bare.strip()), False
    return _unescape(double if double is not None else single), True


def _text_nodes(node: dict[str, Any]) -> Iterator[tuple[int, int]]:
    """Yield (text node, parent node) IDs below an element."""
    for child in node.get("children", []):
        if child["nodeType"] == 3:
            if child["nodeValue"].strip():
                yield child["nodeId"], node["nodeId"]
        elif child["nodeType"] == 1 and child["localName"] not in _NON_RENDERED:
            yield from _text_nodes(child)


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


def _requested_family(session: "CDPSession", node_id: int) -> tuple[str, bool] | None:
    """Return the family an element asks for, or None if it asks for none."""
    style = session.send("CSS.getComputedStyleForNode", {"nodeId": node_id})
    computed = next(
        item["value"]
        for item in style["computedStyle"]
        if item["name"] == "font-family"
    )
    family, quoted = _first_family(computed)
    if family in ("", _UNSET):
        return None
    return family, quoted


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
    painted = []
    for node_id, parent_id in _text_nodes(svg):
        fonts = session.send("CSS.getPlatformFontsForNode", {"nodeId": node_id})
        # Faces loaded from @font-face are taken to be the intended ones.
        system = [font for font in fonts["fonts"] if not font["isCustomFont"]]
        if system:
            painted.append((parent_id, system))
    # Changes the styles, so only after every painted face has been read.
    page.evaluate(_PREPARE_SCRIPT, _UNSET)

    found: dict[tuple[str, str], Diagnostic] = {}
    for parent_id, system in painted:
        requested = _requested_family(session, parent_id)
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
