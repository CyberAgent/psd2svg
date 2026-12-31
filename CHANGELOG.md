# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Python 3.15 support** (#587)
  - `requires-python` is now `>=3.11,<4.0`.
- **Opt-in font fallback check in Chromium** (#589)
  - `PlaywrightRasterizer(check_fonts=True)` reports `font-fallback` diagnostics.

### Changed

- **Repeated warning diagnostics are logged as one line per code** (#600)
  - Each occurrence is logged at `DEBUG`; `SVGDocument.diagnostics` is unchanged.

### Fixed

- **Optimized output no longer leaves `<use href>` pointing at a removed definition** (#614)
- **Effects of clipped layers stay inside the clipping base** (#612)
  - Effects are computed from the unclipped layer, and clipped text without effects is now clipped.
- **Clipped adjustment layers adjust only their clipping group** (#610)
  - Layers below the clipping base were adjusted too, and stacks rendered in exponential time.
- **Stacked adjustment layers no longer render in exponential time without optimization** (#608)
  - `rasterize()` could time out or fail with "nodes limit reached".
- **Control characters in font names no longer produce unparsable SVG** (#606)
- **Subset fonts keep the uppercase glyphs for all-caps and small-caps text** (#593)
  - Chromium painted those letters with a fallback font.
- **Subset fonts keep combining marks and variation selectors** (#595)
  - Thai, Devanagari and accented text could render as missing-glyph boxes.
- **Font matching counts text after a child element towards the parent's font** (#598)
- **Remove all Unicode noncharacters from U+FDD0 to U+FDEF in SVG text** (#601)
- **Quote `font-family` names in SVG output** (#597)
  - Chromium ignored names such as `Source Sans 3` and painted its default font.

### Dependencies

- **`tinycss2` is now required**, to parse CSS font declarations (#597)

## [0.16.0] - 2026-12-23

### Added

- **Diagnostic categories** (#572)
  - `Diagnostic.category` is the code prefix (`text`, `font`, ...); `--report` output includes it and `--report-category` filters by it.

- **Substituted fonts reported as a diagnostic** (#566)
  - With `embed_fonts=True` on Linux/macOS, a font matched to a different installed font reports `font-substituted` in `SVGDocument.diagnostics`.

- **Optical kerning reported as a diagnostic** (#564)
  - Text with an optical-kerning run reports `text-kerning-approximated` in `SVGDocument.diagnostics`.

- **Opt-in `emit_diagnostics` SVG attribute** (#556)
  - `emit_diagnostics=True` or `--emit-diagnostics` sets `data-psd2svg-diagnostics="code1 code2"` on each layer's element; off by default.

- **CLI diagnostics summary and `--report`** (#554)
  - A one-line count of notes and warnings goes to stderr (suppressed by `-q`); `--report text|json` with `--report-file` writes the full list. `convert()` now returns the `SVGDocument`.

- **Adjustment, gradient, stroke and effect limitations reported as diagnostics** (#551)
  - Unsupported adjustments, gradients, fills, strokes and effects, and approximated ones, appear in `SVGDocument.diagnostics`; codes are listed in `docs/limitations.rst`.

- **Text and font cases reported as diagnostics** (#548)
  - Wrapping, Justify All, overflow, span scaling, faux bold, missing fonts and embedding failures appear in `SVGDocument.diagnostics`; codes are listed in `docs/limitations.rst`.

- **Structured conversion diagnostics** (#542)
  - `SVGDocument.diagnostics` holds `Diagnostic` records; converters report through `Converter.report()`, which also logs.

- **Native SVG lines for simple Photoshop line shapes** (#522)
  - Filled straight lines without arrowheads, transforms, or effects become `<line>`; others, including aligned gradients and thin masked lines, stay paths.

- **Warnings when conversion approaches resource limits** (#501)
  - Warn once per conversion at 80% of file-size and layer-depth limits, 90% of the image-dimension limit, and 50% and 75% of the timeout.

### Changed

- **A layer that fails to convert is skipped instead of aborting the conversion** (#574)
  - Reported as `layer-failed` with the new `Severity.ERROR`, and the CLI exits with `3`; `strict=True` or `--strict` raises as before.

### Fixed

- **Text with an unsupported warp style no longer disappears in Chromium** (#581)
  - Rendered unwarped and reported as `text-warp-unsupported`.

- **Respect Western and Japanese leading across horizontal SVG line breaks and blank lines** (#577)

- **Preserve vertical SVG column spacing across font size changes and blank columns** (#571)

- **Preserve Photoshop’s Japanese punctuation spacing in simple horizontal point text** (#565)

- **Japanese proportional spacing at manual kerning boundaries** (#568)

- **Native SVG preserves Photoshop line breaks and baselines in supported paragraph text boxes** (#562)

- **Load fonts from percent-encoded file URLs in resvg** (#558)
  - The resvg rasterizer now decodes spaces and non-ASCII characters in local font paths before checking whether the files exist.

- **Preserve saved quarter-em gaps in mixed Japanese point text** (#569)

- **Negative manual kerning after narrow characters** (#560)
  - Limit negative horizontal kerning using Photoshop's saved character advances, with median widths as a fallback.

- **Preserve Photoshop wraps and improve paragraph spacing in `foreignObject` text** (#555)
  - Use saved breaks for compatible horizontal text boxes and adjust CSS line spacing when font size changes between paragraphs.

- **Single-paragraph warped text follows paragraph alignment on its path** (#541)
  - Set `textPath` startOffset to the start, midpoint, or end for left, center, or right alignment.
- **Native text lines keep their position when font size changes across a break** (#539)
  - Font-size changes after paragraph and Shift+Enter breaks no longer displace manually led lines.
- **Tracked text can render wider than in Photoshop** (#540)
  - Remove trailing tracking from left-aligned SVG lines as well as centered and right-aligned lines, while preserving terminal ASCII kerning pairs in the resolved font.
- **Manual kerning on the first character positions the line** (#537)
  - Normalize the first drawable character's kerning to a font-relative line offset before the text transform.
- **Center-aligned point text respects asymmetric local text bounds** (#536)
  - Use the bounds midpoint as the local horizontal anchor before applying the layer transform.
- **Vertical paragraph indents follow the text direction** (#525)
  - Start and end indents in `foreignObject` text use logical inline padding.
- **Restore SVG element names after loading an exported document** (#517)
  - Export and load round trips retain unprefixed SVG tags and work with optimization and image handling.
- **Mixed-size runs in native bounding box text align to Photoshop's baseline** (#519)
  - Place the first baseline explicitly so runs with different font sizes keep their alignment.

- **Playwright rasterization loads resolved fonts in Chromium** (#511)
  - Playwright embeds the used glyph subsets as data URIs; Resvg continues to use local font files.

### Dependencies

- **Bumped tornado, docutils and `github/codeql-action`** (#520, #578, #573)

## [0.15.0] - 2026-10-30

### Added

- **CLI `-v`/`-vv`/`-q` verbosity flags** (#494)
  - `-v` logs INFO, `-vv` DEBUG, `-q` errors only; `--loglevel` overrides them.

- **Total and output pixel limits** (#512)
  - `ResourceLimits.max_total_pixels` (`PSD2SVG_MAX_TOTAL_PIXELS`, `--max-total-pixels`) caps pixels summed over all decoded bitmaps; `max_output_pixels` (`PSD2SVG_MAX_OUTPUT_PIXELS`) is the default cap on a rasterized image, also set per rasterizer via `max_output_pixels=`.

### Changed

- **Dropped Python 3.10 support** (#504)
  - Python 3.10 reaches end of life on 2026-10-31; the minimum is now 3.11.
- **Expected limitations no longer log warnings by default** (#494)
  - Unsupported blend modes, approximated effects, and repaired values now log at DEBUG; the missing-font warning appears once per font.

### Security

- **PlaywrightRasterizer blocks service workers and downloads** (#513)

- **PlaywrightRasterizer disables JavaScript and network access** (#508)
  - SVG that relies on scripts or external resources no longer renders them; `data:` URIs still work.

- **Pillow upgraded to 13.0.0** (#504)
  - Resolves the open Pillow Dependabot advisories; the minimum is now `pillow>=13.0.0`.

### Fixed

- **XHTML namespace declarations survive unrevised names in `foreignObject`** (#495)
  - Prefixed attributes and tags keep their declarations, including Unicode names and
    names beginning with `div`, `p`, or `span`.

- **Stacked adjustment layers no longer render in exponential time in Chromium** (#497, #500)
  - Only clipped adjustments still double the render tree; masked, translucent, and blended ones now also render correctly over a transparent backdrop.

### Dependencies

- Lock file refreshes and CI action bumps (certifi, brotli, tornado, github/codeql-action)

## [0.14.0] - 2026-10-21

### Added

- **`PlaywrightRasterizer` launch options, timeout, and `restart()`** (#458)
  - New `launch_args`, `launch_kwargs`, and `timeout` parameters; a failed render or dead browser is discarded and relaunched on the next call.

- **`crop_layers_to_canvas` option to cap layer memory use** (#454)
  - Opt-in; crops each layer's rasterized image to the canvas before
    embedding it, so a layer whose bounding box extends far beyond the
    canvas (e.g. a Smart Object placed at a fraction of its native
    resolution) no longer holds and encodes its full, mostly invisible,
    pixel data. Skipped for layers with effects. Off by default: for a
    layer with a non-normal blend mode, cropping has been observed to
    shift resvg's already-approximate mix-blend-mode rendering.

### Changed

- **`ResvgRasterizer` sizes a root with only `width` or `height` from the viewBox aspect ratio** (#478)
  - Requires `resvg-py>=0.5.0`; `PlaywrightRasterizer` keeps its per-axis size.

- **The `browser` extra requires `playwright>=1.58.0`** (#483)

### Fixed

- **Uniform text-layer scales are folded into SVG text and layout lengths** (#487, #489)
  - When the emitted transform does not match the scale, conversion warns and keeps the original transform instead of aborting.

- **XHTML serialization avoids repeated full-document copies and preserves prefixed content outside `foreignObject`** (#480)

- **Noise gradients in overlays, strokes, and fills are skipped with a warning instead of aborting conversion** (#481)

- **Short text style runs retain their final style through the remaining text** (#474)

- **Clipping bases without a vector mask convert from their raster pixels** (#473)

- **Empty clipping bases no longer abort conversion** (#479)
  - Clipped layers are skipped when their base has no content.

- **Playwright viewport follows inline SVG dimensions** (#436)
  - Supported absolute or unitless root `style` width and height now size the
    screenshot when they override the SVG presentation attributes.

- **Stroked shapes with a scaling transform no longer get an oversized stroke** (#468)
  - They are emitted as `<path>` instead of a scaled live shape, which multiplied the stroke width.

- **Artboard background color is now painted** (#467)
  - White, black and custom color backgrounds fill the artboard; transparent adds nothing.

- **Faces sharing one TTC/OTC collection are embedded separately** (#461)
  - Named instances of a variable font are embedded pinned to their axis
    coordinates rather than as the default instance

- **numpy has a minimum version for each supported Python** (#460)
  - `numpy>=1.26.0` below Python 3.13, `>=2.1.0` on 3.13, `>=2.3.2` on 3.14

### Dependencies

- psd-tools 1.23.1 is now the minimum (#477); lock file refreshes and CI action bumps (actions/cache, github/codeql-action)

## [0.13.0] - 2026-09-28

### Added

- **Photoshop character alignment for mixed-size text runs** (#444)
  - `StyleRunAlignment` 0, 2, 3 and 5 align runs by the em box or the Roman
    baseline; not yet applied to the ideographic character face (1 and 4), nor
    to bounding box text outside the `<foreignObject>` text wrapping mode

- **Hidden layers can be included in SVG output** (#423)
  - Pass `include_hidden_layers=True` or use `--include-hidden-layers` to
    convert layers that Photoshop marks as hidden

- **`rasterize()` accepts `image_format`** (#403)
  - Matches `tostring()`, `save()` and `export()`; pass `"png"` for images
    beyond WebP's 16383px limit

### Changed

- **psd-tools 1.20.0 is now the minimum** (#424)
  - Earlier releases fabricate a stroke effect's position rather than
    reporting that the descriptor omits it

- **Unsupported adjustment layers now say so precisely** (#371)
  - Black & White, Selective Color, Vibrance and Color Lookup are documented as
    unrepresentable in SVG filters rather than pending, and every unsupported
    adjustment now warns that the layer is omitted from the output

- **Removed `svg_utils.add_font_family()`** (#395)
  - The helper had no callers and wrote an inert `font-family` attribute on
    XHTML elements

- **Removed the stale `psd2svg.version` module** (#452)
  - It reported `0.3.0` regardless of the installed release; read the version
    from `importlib.metadata.version("psd2svg")`

### Fixed

- **foreignObject text was silently clipped when it did not fit its box** (#450)
  - The overflow now renders outside the box, and a layer that cannot fit
    however it wraps warns at conversion time

- **A lone text run lost its baseline shift** (#446)
  - The optimizer merged the run into the `<text>` element, where resvg ignores
    `baseline-shift`; the shift now stays on the `<tspan>` that owns it

- **`save()` wrote `html:`-prefixed XHTML** (#437)
  - A saved file now holds the same markup `tostring()` returns, so Chromium
    applies `<foreignObject>` paragraph spacing instead of ignoring it

- **foreignObject text keeps leading and repeated spaces** (#441)
  - Paragraphs that need it now carry `white-space: pre-wrap`

- **`dpi` had no effect with the default rasterizer** (#431)
  - `ResvgRasterizer` now scales by `dpi / 96` as `PlaywrightRasterizer` does,
    so `rasterize(dpi=300)` returns 9.8x the pixels it used to

- **`ResvgRasterizer(dpi=0)` dropped elements sized in physical units** (#431)

- **`PlaywrightRasterizer` mis-sized documents in physical units** (#431)
  - `pt`, `mm` and `in` on the root now resolve as CSS lengths instead of
    being read as pixels or ignored

- **foreignObject spans were separated by a space** (#432)
  - The serializer no longer indents the XHTML inside a `<foreignObject>`, so a
    word split across two style runs renders as one word

- **foreignObject paragraphs were taller than their leading** (#425)
  - Each `<p>` now names the font of its tallest span, so a paragraph whose
    spans share a size occupies its leading instead of drifting down the box

- **foreignObject superscripts and subscripts sat at the CSS offsets** (#425)
  - They now carry Photoshop's own shift, as the native output does, without
    stretching the line they sit on

- **Stroke effects whose descriptor omits the position crashed the conversion** (#424)
  - psd-tools now reports an omitted stroke position as `None`; it falls back
    to Photoshop's Outside default

- **Paragraph space before/after was dropped in native SVG output** (#420)
  - Both properties now widen the paragraph advance, summed across a break and
    suppressed before the first paragraph, as Photoshop draws them

- **foreignObject collapsed the gap between paragraphs** (#420)
  - The whole gap is emitted as one `margin-block-start`, so CSS margin
    collapsing no longer renders `space_after` + `space_before` as the larger
    of the two

- **`PlaywrightRasterizer` DPI padded the canvas without scaling the content** (#418)
  - DPI now drives Chromium's device scale factor, so the rendering itself is
    scaled instead of being drawn at 1x in a larger frame

- **`PlaywrightRasterizer` could hang forever resizing the viewport** (#415)
  - The viewport is set when the page is created, so a slow render stays
    bounded by the screenshot timeout instead of blocking indefinitely

- **Auto-leaded lines used the wrong line height** (#409)
  - Auto leading now scales the font size by the paragraph's Auto Leading
    percentage instead of adding the leftover `Leading` value to it

- **Tracked text drifted when centered or right-aligned** (#406)
  - The final character of an anchored line is now emitted without letter
    spacing, which SVG counts in the alignment but Photoshop does not

- **`max_image_dimension` guarded pixel layers only** (#402)
  - Layer masks, pattern fills and the no-layer flat composite reached the WebP
    encoder unchecked and failed with Pillow's error instead of an actionable one

- **Dashed strokes shifted phase at any resolution other than 72 ppi** (#400)
  - `stroke-dashoffset` is stored in points and was emitted as pixels

- **Pattern overlays emitted a redundant `translate(0, 0)`** (#384)
  - The layer reference point is a `ListElement`, so it never compared equal
    to the `(0, 0)` default and an inert `patternTransform` was always written

- **Wrapped text ignored the resolved font weight and style** (#380)
  - `<foreignObject>` spans got inert XHTML `font-weight`/`font-style`
    attributes, so a bold or italic face rendered as Regular

- **Faux bold rendered too heavy and discarded the specified face's weight** (#375)
  - It is now an outline thickening on the resolved face instead of
    `font-weight: 700`, and Japanese `W`-suffixed faces get distinct CSS
    weights (Hiragino `W2` is 250, not 300); fontconfig weight 215 now maps to
    `font-weight: 1000`
- **Japanese metrics kerning omitted proportional glyph advances** (#335)
  - Browser output now enables the font's `palt` or `vpal` OpenType feature
    when automatic kerning is active

- **Gradient stops were rounded to a whole percent** (#364)
  - Stop offsets and opacities now go through the shared number formatter,
    keeping the sub-percent positions Photoshop's 0-4096 scale produces

- **Stroke effects below 100% opacity rendered fully opaque** (#363)
  - The percentage was written straight into `stroke-opacity`, which SVG
    clamps to 0-1

- **Vertical paragraph breaks advanced downward instead of creating columns** (#341)

- **Dashed strokes emitted an unformatted `stroke-dashoffset`** (#356)
  - The number formatting helpers now accept psd-tools numeric wrappers instead
    of silently skipping formatting for them

- **Grayscale shape, stroke, effect and gradient colors aborted the conversion** (#354)
  - The stored value was also read inverted, turning every grayscale color white

- **CMYK gradients rendered white** (#354)
  - Interpolated gradient stops kept the source color mode, so their RGB
    values were read back as an absent color

- **Manual kerning used the current character's size across mixed-size runs** (#351)
  - Boundary offsets now use the preceding drawable character's scaled size

- **Grayscale text rendered black regardless of its tone** (#350)

- **CMYK colors converted incorrectly** (#348)
  - CMYK text aborted the whole conversion, and CMYK shape, stroke and effect
    colors rendered near-black

- **Divide and Subtract blend modes rendered as `difference`, inverting colors** (#339)
  - Divide, Subtract, Linear Burn and Linear Dodge are now exact on Color,
    Gradient and Pattern Overlay effects

### Dependencies

- Dependency and CI action bumps (psd-tools, github/codeql-action)

## [0.12.1] - 2026-09-14

### Fixed

- **Layer depth limit ignored everything under a clipping base** (#332)
  - Deeply nested files slipped past `max_layer_depth` and now correctly raise,
    which may call for a higher limit

- **Fill and adjustment layers leaked a `depth` attribute** (#329)
  - Every fill and adjustment layer wrote the internal nesting depth into the
    output as an invalid `depth` attribute

- **Fill opacity and blend mode lost on layers with effects** (#326)
  - Clipping bases and text layers painted a bare `<use>` copy, rendering fully
    opaque and unblended; shape and fill clipping bases rendered unpainted

- **Fill opacity applied to layer groups** (#324)
  - Group layers now honor fill opacity in addition to layer opacity

- **Long string ID descriptor blend modes** (#323)
  - PSDs saved by Photoshop 2026 with a layer effect aborted conversion with
    "Unsupported blend mode"

- **Glyph widths and text positions for non-uniform text scaling** (#320)
  - Character scaling was encoded as a `<tspan>` transform that renderers
    ignore, shifting following characters and aligned lines

- **Positional adjustments lost when merging text spans** (#317)
  - Spans carrying `x`/`y`/`dx`/`dy` are no longer concatenated

### Security

- **Pillow >= 12.3.0** (#309)
  - Resolves 13 Dependabot alerts, including heap out-of-bounds writes and an
    OS command injection in `WindowsViewer.get_command()`

### Dependencies

- Dependency and CI action bumps (psd-tools, tornado, actions/setup-python,
  github/codeql-action)

## [0.12.0] - 2026-07-08

### Added

- **Stroke blend mode support for paint strokes** (#287)
  - Paint strokes now honor the layer's stroke blend mode

### Changed

- **Merge tspans differing only in dx/dy into coordinate lists** (#305)
  - Consecutive tspans that differ only in `dx`/`dy` are now emitted as
    coordinate lists, producing more compact text output

### Fixed

- **CVE-2026-25990**: upgrade Pillow to >=12.1.1 (#288)

### Dependencies

- Numerous dependency and CI action bumps (tornado, urllib3, idna, requests,
  psd-tools, pillow, actions/checkout, actions/upload-artifact,
  softprops/action-gh-release)

## [0.11.0] - 2026-01-06

### Status Update

**Alpha → Beta**: Core PSD→SVG conversion is now considered Beta quality. The public API (SVGDocument, convert) is stable and production-ready. Text conversion and adjustment layers remain experimental features (see Experimental Features below).

### Added

- **Text wrapping mode CLI option** (#268)
  - New `--text-wrapping-mode foreignobject` flag for HTML/CSS-based text wrapping
  - Alternative to native SVG text for bounding box text (ShapeType=1)
  - Requires browser-based rendering (not supported by ResvgRasterizer)

- **CSS hyphens support** (#259)
  - Auto hyphenation for foreignObject text mode
  - Includes `lang` attribute for proper dictionary-based hyphenation
  - Browser-dependent support (Chrome/Edge/Firefox/Safari)

- **Paragraph formatting for foreignObject** (#256)
  - First line indent (`text-indent`)
  - Start/end indent (`padding-left`/`padding-right`)
  - Space before/after (`margin-top`/`margin-bottom`)
  - Hanging punctuation (`hanging-punctuation`, Safari only)

- **Resource limit CLI configuration** (#248)
  - New flags: `--max-file-size`, `--max-processing-time`, `--max-layer-depth`, `--max-dimension`
  - Allows customization of DoS prevention limits

- **Text configuration in ConverterProtocol** (#266)
  - Added text_wrapping_mode and text_letter_spacing_offset attributes
  - Improved extensibility for converter implementations

### Fixed

- **foreignObject rendering improvements**
  - Fixed line-height with inline-block spans (#274, #273)
  - Fixed auto-leading calculation (#272, #271)
  - Fixed font resolution for text wrapping mode (#264)
  - Fixed XHTML namespace serialization (#258, #257)
  - Removed unnecessary font-family from container (#261)

### Changed

- **resvg-py upgrade** (#255, #242)
  - Updated from 0.2.3 to 0.2.5 (now required minimum version)
  - Malformed/invalid SVG files now raise `ValueError` instead of crashing (SIGABRT)
  - Missing files now raise `ValueError` with proper error messages
  - Added error handling to ResvgRasterizer for better stability
  - Added 4 new edge case tests for error handling validation

- **Code quality improvements**
  - Unified resource limit validation in ResourceLimits class (#250)
  - Added num2str_with_unit() helper for consistent numeric formatting (#265)

### Documentation

- **Text kerning documentation** (#269)
  - Documented optical vs metrics kerning differences
  - Explained Photoshop vs SVG/browser kerning behavior
  - Added examples for text_letter_spacing_offset workaround

- **Code clarity** (#276)
  - Improved comments for text justification and baseline alignment

- **Project documentation** (#247, #246)
  - Added community standards documentation
  - Improved README structure and reduced duplication

### Experimental Features

The following features remain experimental and may have limitations:

- **Text conversion** (enable_text=True, default): Requires matching fonts, may differ across renderers
- **Text wrapping** (foreignObject mode): Only supported in browsers, not ResvgRasterizer
- **Adjustment layers**: Do not work correctly with transparency in backdrop layers
- **Arc warp**: Limited to horizontal orientation

See [limitations.rst](https://psd2svg.readthedocs.io/en/latest/limitations.html) for complete details.

### Internal

- Fixed release asset exclusions (#245)

## [0.10.1] - 2025-12-19

### Security

- **CVE-2025-66034 fix** (#243)
  - Updated fonttools to 4.61.1 to address security vulnerability
- **Security improvements** (#224, #206)
  - Fixed multiple security issues (#219-223)
  - Fixed CodeQL alert for overly permissive regex range

### Added

- **ResourceLimits integration** (#231)
  - Complete DoS prevention with resource limits (Issue #221)

### Fixed

- **Gradient and effect rendering** (#211)
  - Fixed gradient color format issues
  - Fixed inner glow crashes (#209, #210)
- **Font handling** (#183, #184)
  - Fixed inconsistent font-weight values (Issue #179)
  - Added quotes around file paths in font resolution logs
- **Build and dependencies** (#207)
  - Updated uv.lock to version 0.10.0

### Changed

- **Error messages** (#241)
  - Improved resource limit error messages with actionable guidance
- **Code quality** (#213, #214, #215, #217, #218)
  - Fixed code quality violations (E501, PLC0415)
  - Converted relative imports to absolute imports in test files
  - Fixed font subsetting tests to use platform font resolution
  - Deprecated FontInfo.find() and removed unused has_postscript_font()
  - Removed unnecessary mypy overrides
- **Project structure** (#232, #208)
  - Removed unnecessary scripts directory
  - Updated copyright to CyberAgent, Inc.

### Documentation

- **Font resolution documentation** (#234)
  - Fixed font resolution documentation
  - Improved features/limitations documentation
- **Security documentation** (#233)
  - Refactored SECURITY.md to eliminate redundancy with docs/security.rst

### Internal

- **CI/CD updates**
  - Updated GitHub Actions dependencies (#225-229)
  - Bumped astral-sh/setup-uv from 3 to 7
  - Bumped actions/checkout from 4 to 6
  - Bumped github/codeql-action from 3 to 4
  - Bumped actions/upload-artifact from 4 to 6
  - Bumped actions/setup-python from 5 to 6

## [0.10.0] - 2025-12-17

### Added

- **Adjustment layer support** (#189, #191, #192, #194, #196, #198, #203, #204)
  - Posterize, HueSaturation, Exposure, BrightnessContrast, Threshold, ColorBalance, Curves, Levels
- **Morisawa font mappings** (#180)
  - 4,042 Morisawa fonts for Japanese typography
  - JSON resource files with lazy loading
  - Total: 539 default + 370 Hiragino + 4,042 Morisawa fonts

### Fixed

- **Clipping mask and layer mask combination** (#178)
  - Browser compatibility when both masks exist on same layer
- **Font weight values** (#183)
  - Use numeric "700" instead of "bold" for consistency
- **Browser optional dependency** (#177)
- **Documentation references** (#186, #187, #197)

### Changed

- **Font mapping architecture** (#180)
  - Corrected Hiragino W1-W3 weight mappings
  - Resolution order: Custom → Default → Hiragino → Morisawa
- **Adjustment layer refactoring** (#200, #201)

### Internal

- Documentation improvements and debugging tips (#182, #190, #193, #202)
- Updated release workflow (#176)

## [0.9.0] - 2025-12-15

### Added

- **Arc warp support for text layers** (#164)
  - Converts `TextPathData.ArcWarp` to SVG `<textPath>` with arc
  - Supports horizontal/vertical orientation with upper/lower placement
- **SVG optimization** (#163, #168)
  - Definition deduplication for gradients/patterns/filters
  - Unwrap attribute-less `<g>` elements to reduce nesting
- **Japanese font mappings** (#167)
  - Added comprehensive mappings from Screen website
- **Conditional whitespace preservation** (#159)
  - Only preserves whitespace when necessary for text layers

### Fixed

- **Font attribute redundancy** (#170)
  - Fixed redundant `font-weight` and `font-style` on inherited elements
- **Font-family quote handling** (#166)
  - Fixed redundant quotes in `font-family` attributes
- **Hiragino font PostScript names** (#171)
  - Fixed double-W suffix bug in PostScript name generation
- **Text property conversions** (#161, #165)
  - Fixed tsume property scaling for letter-spacing
  - Refactored text scaling to use `font-size` instead of transform

### Changed

- **SVG output** (#172, #174)
  - Wrap mask/clipPath elements in `<defs>` containers
  - Use `fill="none"` instead of `fill="transparent"`
- **Font mapping** (#171)
  - Refactored Hiragino mapping to declarative structure
- **Logging** (#173)
  - Reduced font resolution verbosity
- **Browser warnings** (#160)
  - Added warning about text scaling browser limitations

### Internal

- Split text module into `text` and `typesetting` modules (#162)
- Enhanced documentation for `consolidate_defs` and arc warp (#169)

## [0.8.0] - 2025-12-10

### Added

- **Font weight/style inference from PostScript suffixes** (#156)
  - Auto-infers weight and style from suffixes (e.g., "-Bold", "-Italic", "Mt", "Rg")
  - Supports abbreviated, medium-length, and Japanese W0-W9 notation
  - Case-insensitive parsing

### Fixed

- **Font resolution with Unicode special characters** (#157)
  - Fixed charset matching for variation selectors and combining marks
  - Filters control characters before font charset queries

### Changed

- **Font resolution architecture** (#145, #148, #149)
  - Split `FontInfo.find()` into `lookup_static()` and `resolve()` methods
  - Eliminated redundant resolution in `embed_fonts=True` flow
  - Font subsetting uses `set[int]` for codepoints
- **Charset-based font matching** (#144)
  - Added charset matching to `FontInfo.find()` API
  - Empty charset codepoints handled as `None`

### Internal

- Font Resolution Strategy documentation rewrite in CLAUDE.md
- Refactored internal helpers and validation
- Updated release workflow for PR requirements

## [0.7.1] - 2025-12-09

### Fixed

- Control character filtering in charset-based font matching
- Fontconfig API usage in charset-based font resolution

## [0.7.0] - 2025-12-08

### Added

- **Unicode codepoint-based font matching** (#135)
  - Analyzes actual Unicode characters used in text layers for better font selection
  - Platform-specific: fontconfig CharSet API (Linux/macOS), fontTools cmap (Windows)
  - Improves multilingual text support (CJK, Arabic, Devanagari, etc.)
  - Minimal overhead (~10-50ms per document)
- **file:// URL support for PlaywrightRasterizer** (#136)
  - 60-80% faster rasterization with local font references
  - 99% smaller SVG strings (no base64 encoding)
  - Automatic when PlaywrightRasterizer detected

### Changed

- **Font embedding architecture** (#136)
  - Renamed `_embed_fonts()` → `_insert_css_fontface_data_uris()`
  - Split into data URI vs file:// URL modes
  - Shared character extraction for charset matching and subsetting
- **API design** (#137)
  - Moved `copy.deepcopy()` to public methods for explicit immutability

### Internal

- Moved function-level imports to module-level in test files (#138)

## [0.6.0] - 2024-XX-XX

Previous releases - see git history for details.

[Unreleased]: https://github.com/CyberAgent/psd2svg/compare/v0.16.0...HEAD
[0.16.0]: https://github.com/CyberAgent/psd2svg/compare/v0.15.0...v0.16.0
[0.15.0]: https://github.com/CyberAgent/psd2svg/compare/v0.14.0...v0.15.0
[0.14.0]: https://github.com/CyberAgent/psd2svg/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/CyberAgent/psd2svg/compare/v0.12.1...v0.13.0
[0.12.1]: https://github.com/CyberAgent/psd2svg/compare/v0.12.0...v0.12.1
[0.12.0]: https://github.com/CyberAgent/psd2svg/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/CyberAgent/psd2svg/compare/v0.10.1...v0.11.0
[0.10.1]: https://github.com/CyberAgent/psd2svg/compare/v0.10.0...v0.10.1
[0.10.0]: https://github.com/CyberAgent/psd2svg/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/CyberAgent/psd2svg/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/CyberAgent/psd2svg/compare/v0.7.1...v0.8.0
[0.7.1]: https://github.com/CyberAgent/psd2svg/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/CyberAgent/psd2svg/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/CyberAgent/psd2svg/releases/tag/v0.6.0
