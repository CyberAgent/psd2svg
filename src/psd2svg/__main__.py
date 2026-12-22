import argparse
import collections
import json
import logging
import math
import sys
from collections.abc import Sequence
from typing import Any

from psd2svg import Diagnostic, Severity, convert
from psd2svg.core.typesetting import TextWrappingMode
from psd2svg.diagnostics import CATEGORIES
from psd2svg.resource_limits import ResourceLimits

# Exit code when the output is written but layers are missing from it.
EXIT_LAYERS_SKIPPED = 3


def parse_args() -> tuple[argparse.Namespace, argparse.ArgumentParser]:
    """Parse command line arguments.

    Returns:
        Tuple of (parsed arguments, parser instance) for error handling.
    """
    parser = argparse.ArgumentParser(description="Convert PSD file to SVG")
    parser.add_argument(
        "input", metavar="INPUT", type=str, help="Input PSD file path or URL"
    )
    parser.add_argument(
        "output",
        metavar="PATH",
        type=str,
        nargs="?",
        default=".",
        help="Output file.",
    )
    parser.add_argument(
        "--image-prefix",
        metavar="PATH",
        type=str,
        default=None,
        help="Path prefix for saving extracted images relative to output.",
    )
    parser.add_argument(
        "--no-text",
        dest="enable_text",
        action="store_false",
        help="Disable text layer conversion (rasterize text instead).",
    )
    parser.add_argument(
        "--no-live-shapes",
        dest="enable_live_shapes",
        action="store_false",
        help="Disable live shape conversion (use paths instead of shape primitives).",
    )
    parser.add_argument(
        "--enable-title",
        dest="enable_title",
        action="store_true",
        help="Enable insertion of <title> elements with layer names.",
    )
    parser.add_argument(
        "--enable-class",
        dest="enable_class",
        action="store_true",
        help="Enable insertion of class attributes on SVG elements for debugging.",
    )
    parser.add_argument(
        "--emit-diagnostics",
        action="store_true",
        help="Set data-psd2svg-diagnostics on SVG elements with diagnostics.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help=(
            "Fail when a layer cannot be converted. By default the layer is "
            f"skipped and the exit code is {EXIT_LAYERS_SKIPPED}."
        ),
    )
    parser.add_argument(
        "--include-hidden-layers",
        action="store_true",
        help="Include layers hidden in Photoshop in the SVG output.",
    )
    parser.add_argument(
        "--crop-layers-to-canvas",
        action="store_true",
        help=(
            "Crop each layer's rasterized image to the canvas before embedding "
            "it, reducing memory use for layers (e.g. Smart Objects) whose "
            "bounding box extends far beyond the canvas. May shift rendering "
            "for layers using a non-normal blend mode."
        ),
    )
    parser.add_argument(
        "--image-format",
        metavar="FORMAT",
        type=str,
        choices=["webp", "png", "jpeg"],
        default="webp",
        help="Image format for rasterized layers (webp, png, jpeg). Default: webp",
    )
    parser.add_argument(
        "--text-letter-spacing-offset",
        metavar="OFFSET",
        type=float,
        default=0.0,
        help="Global offset (in pixels) to add to letter-spacing values. Default: 0.0",
    )
    parser.add_argument(
        "--embed-fonts",
        dest="embed_fonts",
        action="store_true",
        help=(
            "Embed fonts in SVG using @font-face rules. "
            "Requires fontconfig on Linux/macOS."
        ),
    )
    parser.add_argument(
        "--font-format",
        metavar="FORMAT",
        type=str,
        choices=["woff2", "woff", "ttf", "otf"],
        default="woff2",
        help="Font format for embedding (woff2, woff, ttf, otf). Default: woff2",
    )
    parser.add_argument(
        "--text-wrapping-mode",
        metavar="MODE",
        type=str,
        choices=["none", "foreignobject"],
        default="none",
        help=(
            "Text wrapping mode for bounding box text: 'none' (native SVG "
            "text, default) or 'foreignobject' (XHTML wrapping). Only affects "
            "bounding box text; point text always uses native SVG <text> elements."
        ),
    )
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="Increase logging detail: -v for INFO, -vv for DEBUG",
    )
    verbosity.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Log errors only (ERROR level)",
    )
    parser.add_argument(
        "--loglevel",
        metavar="LEVEL",
        default=None,
        help="Logging level; overrides -v and -q. Default WARNING",
    )
    parser.add_argument(
        "--report",
        metavar="FORMAT",
        choices=["text", "json"],
        default=None,
        help=(
            "Write every conversion diagnostic in this format (text, json) "
            "instead of the one-line summary."
        ),
    )
    parser.add_argument(
        "--report-category",
        metavar="CATEGORY",
        action="append",
        default=None,
        help=(
            "Only report diagnostics of this category (the code prefix, such as "
            "font or text); repeatable. Requires --report."
        ),
    )
    parser.add_argument(
        "--report-file",
        metavar="PATH",
        default=None,
        help="Where --report writes; '-' is stdout. Requires --report. Default: -",
    )
    # Resource limit arguments
    parser.add_argument(
        "--max-file-size",
        metavar="BYTES",
        type=int,
        default=None,
        help=(
            "Maximum file size in bytes. Default: 2147483648 (2GB). "
            "Set to 0 to disable. Overrides PSD2SVG_MAX_FILE_SIZE environment variable."
        ),
    )
    parser.add_argument(
        "--timeout",
        metavar="SECONDS",
        type=int,
        default=None,
        help=(
            "Conversion timeout in seconds. Default: 180 (3 minutes). "
            "Set to 0 to disable. Overrides PSD2SVG_TIMEOUT environment variable."
        ),
    )
    parser.add_argument(
        "--max-layer-depth",
        metavar="DEPTH",
        type=int,
        default=None,
        help=(
            "Maximum layer nesting depth. Default: 100. "
            "Set to 0 to disable. "
            "Overrides PSD2SVG_MAX_LAYER_DEPTH environment variable."
        ),
    )
    parser.add_argument(
        "--max-image-dimension",
        metavar="PIXELS",
        type=int,
        default=None,
        help=(
            "Maximum image dimension in pixels. Default: 16383 (WebP limit). "
            "Set to 0 to disable. "
            "Overrides PSD2SVG_MAX_IMAGE_DIMENSION environment variable."
        ),
    )
    parser.add_argument(
        "--max-total-pixels",
        metavar="PIXELS",
        type=int,
        default=None,
        help=(
            "Maximum pixels summed over all decoded bitmaps. "
            "Default: 1073741824 (2**30). Set to 0 to disable. "
            "Overrides PSD2SVG_MAX_TOTAL_PIXELS environment variable."
        ),
    )
    parser.add_argument(
        "--unlimited-resources",
        dest="unlimited_resources",
        action="store_true",
        help=(
            "Disable all resource limits. Use only for trusted input files. "
            "Conflicts with other limit flags."
        ),
    )
    return parser.parse_args(), parser


def resolve_log_level(args: argparse.Namespace) -> int:
    """Resolve the logging level; an explicit ``--loglevel`` wins over -v/-q."""
    if args.loglevel is not None:
        level = getattr(logging, args.loglevel.upper(), logging.WARNING)
        return level if isinstance(level, int) else logging.WARNING
    if args.quiet:
        return logging.ERROR
    if args.verbose >= 2:
        return logging.DEBUG
    if args.verbose == 1:
        return logging.INFO
    return logging.WARNING


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def format_summary(output: str, diagnostics: Sequence[Diagnostic]) -> str:
    """One-line count of diagnostics by severity, or an empty string if none."""
    tally = collections.Counter(d.severity for d in diagnostics)
    counts = [
        _plural(tally[severity], severity.name.lower())
        for severity in Severity
        if tally[severity]
    ]
    if not counts:
        return ""
    return f"{output}: {', '.join(counts)} (use --report for details)"


def _json_safe(value: Any) -> Any:
    """Replace non-finite floats, which are not valid JSON, with ``None``."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def format_report(diagnostics: Sequence[Diagnostic], report_format: str) -> str:
    """Render the full diagnostic list as ``text`` or ``json``."""
    if report_format == "json":
        return json.dumps(
            [
                {
                    "code": d.code,
                    "category": d.category,
                    "severity": d.severity.name.lower(),
                    "message": d.message,
                    "layer": d.layer,
                    "layer_path": None if d.layer_path is None else list(d.layer_path),
                    "detail": _json_safe(dict(d.detail)),
                }
                for d in diagnostics
            ],
            indent=2,
            allow_nan=False,
        )
    lines = []
    for d in diagnostics:
        where = ""
        if d.layer_path is not None:
            where = f" [layer {'/'.join(map(str, d.layer_path))} '{d.layer}']"
        lines.append(f"{d.severity.name.lower()} {d.code}{where}: {d.message}")
    return "\n".join(lines)


def main() -> None:
    """Main function to convert PSD to SVG or raster image."""
    args, parser = parse_args()
    logging.basicConfig(level=resolve_log_level(args))

    if args.report_file is not None and args.report is None:
        parser.error("--report-file requires --report")
    if args.report_category is not None and args.report is None:
        parser.error("--report-category requires --report")

    # Create ResourceLimits from CLI args with proper precedence
    try:
        resource_limits = ResourceLimits.from_cli_args(
            max_file_size=args.max_file_size,
            timeout=args.timeout,
            max_layer_depth=args.max_layer_depth,
            max_image_dimension=args.max_image_dimension,
            max_total_pixels=args.max_total_pixels,
            unlimited=args.unlimited_resources,
        )
    except ValueError as e:
        # Convert ValueError to CLI error with proper exit code
        parser.error(str(e))

    # Map text wrapping mode to enum value
    text_wrapping_mode_map = {
        "none": TextWrappingMode.NONE,
        "foreignobject": TextWrappingMode.FOREIGN_OBJECT,
    }
    text_wrapping_mode = text_wrapping_mode_map[args.text_wrapping_mode]

    document = convert(
        args.input,
        args.output,
        image_prefix=args.image_prefix,
        enable_text=args.enable_text,
        enable_live_shapes=args.enable_live_shapes,
        enable_title=args.enable_title,
        enable_class=args.enable_class,
        emit_diagnostics=args.emit_diagnostics,
        strict=args.strict,
        include_hidden_layers=args.include_hidden_layers,
        crop_layers_to_canvas=args.crop_layers_to_canvas,
        image_format=args.image_format,
        text_letter_spacing_offset=args.text_letter_spacing_offset,
        embed_fonts=args.embed_fonts,
        font_format=args.font_format,
        text_wrapping_mode=text_wrapping_mode,
        resource_limits=resource_limits,
    )

    if args.report is not None:
        diagnostics = document.diagnostics
        if args.report_category:
            for category in sorted(set(args.report_category) - CATEGORIES):
                print(
                    f"warning: unknown --report-category '{category}' "
                    f"(known: {', '.join(sorted(CATEGORIES))})",
                    file=sys.stderr,
                )
            diagnostics = [d for d in diagnostics if d.category in args.report_category]
        report = format_report(diagnostics, args.report)
        text = report + "\n" if report else ""
        report_file = args.report_file or "-"
        if report_file == "-":
            encoding = sys.stdout.encoding or "utf-8"
            sys.stdout.write(text.encode(encoding, "backslashreplace").decode(encoding))
        else:
            with open(report_file, "w", encoding="utf-8") as f:
                f.write(text)
    elif not args.quiet:
        summary = format_summary(args.output, document.diagnostics)
        if summary:
            print(summary, file=sys.stderr)

    if any(d.code == "layer-failed" for d in document.diagnostics):
        sys.exit(EXIT_LAYERS_SKIPPED)


if __name__ == "__main__":
    main()
