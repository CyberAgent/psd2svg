"""Playwright-based rasterizer module.

This module provides SVG rasterization using headless browser automation via
Playwright, offering accurate rendering of SVG 2.0 features and vertical text
that may not be supported by other rasterizers.
"""

import asyncio
import concurrent.futures
import logging
import math
import xml.etree.ElementTree as ET
from collections.abc import Iterator, Sequence
from io import BytesIO
from typing import TYPE_CHECKING, Any, Literal, Union

from PIL import Image

from .base_rasterizer import BaseRasterizer
from .chromium_font_check import check_fonts as find_font_fallbacks

if TYPE_CHECKING:
    from playwright.sync_api import Browser, Playwright, ViewportSize

logger = logging.getLogger(__name__)


class PlaywrightRasterizer(BaseRasterizer):
    """Browser-based SVG rasterizer using Playwright.

    This rasterizer uses Playwright's headless Chromium to render SVG documents,
    providing accurate support for advanced SVG features including vertical text,
    text-orientation, dominant-baseline, and other SVG 2.0 features that may not
    be supported by native rasterizers.

    Pages render with scripts disabled and the network offline, so the SVG
    cannot run active content or fetch external resources; ``data:`` URIs load.
    Service workers are blocked and downloads are refused.

    Note:
        Requires Playwright to be installed: `uv sync --group browser`
        After installation, run: `uv run playwright install chromium`

    Advantages:
        - Full SVG 2.0 feature support
        - Accurate vertical text rendering
        - Matches browser rendering exactly

    Disadvantages:
        - Slower than native rasterizers (browser startup overhead)
        - Requires Chromium binary (~300MB)
        - More resource intensive

    Example:
        >>> rasterizer = PlaywrightRasterizer(dpi=96)
        >>> image = rasterizer.from_file('input.svg')
        >>> image.save('output.png')

        >>> # Use as context manager for automatic cleanup
        >>> with PlaywrightRasterizer(dpi=96) as rasterizer:
        ...     image = rasterizer.from_string('<svg>...</svg>')
        ...     image.save('output.png')
    """

    @classmethod
    def is_available(cls) -> bool:
        """Check if Playwright is available.

        Returns:
            True if Playwright is installed and can be used, False otherwise.

        Example:
            >>> if PlaywrightRasterizer.is_available():
            ...     rasterizer = PlaywrightRasterizer()
            ... else:
            ...     print("Playwright not available")
        """
        try:
            import playwright.sync_api  # noqa: F401, PLC0415

            return True
        except ImportError:
            return False

    @staticmethod
    def _style_declarations(style: str) -> Iterator[str]:
        """Split CSS declarations outside strings, comments, and functions."""
        declaration: list[str] = []
        quote: str | None = None
        depth = 0
        index = 0
        while index < len(style):
            char = style[index]
            if quote is None and style.startswith("/*", index):
                end = style.find("*/", index + 2)
                if end < 0:
                    break
                index = end + 2
                continue
            if char == "\\" and index + 1 < len(style):
                declaration.extend((char, style[index + 1]))
                index += 2
                continue
            if quote is not None:
                if char == quote:
                    quote = None
            elif char in ("'", '"'):
                quote = char
            elif char == "(":
                depth += 1
            elif char == ")":
                depth = max(depth - 1, 0)
            elif char == ";" and depth == 0:
                yield "".join(declaration)
                declaration.clear()
                index += 1
                continue
            declaration.append(char)
            index += 1
        if declaration:
            yield "".join(declaration)

    @classmethod
    def _apply_inline_root_size(cls, root: ET.Element) -> None:
        """Copy supported inline sizes over the root presentation attributes."""
        inline_sizes: dict[str, tuple[str, bool]] = {}
        for declaration in cls._style_declarations(root.get("style", "")):
            name, separator, value = declaration.partition(":")
            name = name.strip().lower()
            if not separator or name not in ("width", "height"):
                continue
            head, bang, tail = value.rpartition("!")
            important = bool(bang) and tail.strip().lower() == "important"
            value = (head if important else value).strip()
            length = cls._parse_length(value)
            # Chromium ignores a negative SVG width or height. Relative CSS
            # lengths and expressions are left to the browser; only sizes that
            # can be resolved before rendering are copied here.
            if length is None or length < 0:
                continue
            previous = inline_sizes.get(name)
            # A later declaration wins unless an earlier important one does.
            if previous is None or important or not previous[1]:
                inline_sizes[name] = (value, important)
        for name, (value, _) in inline_sizes.items():
            root.set(name, value)

    def __init__(
        self,
        dpi: int = 96,
        browser_type: Literal["chromium", "firefox", "webkit"] = "chromium",
        launch_args: Sequence[str] | None = None,
        launch_kwargs: dict[str, Any] | None = None,
        timeout: float | None = None,
        max_output_pixels: int | None = None,
        check_fonts: bool = False,
    ) -> None:
        """Initialize the Playwright rasterizer.

        Args:
            dpi: Dots per inch for rendering. Higher values produce larger,
                higher resolution images (e.g., 300 DPI for print quality).
                Default is 96 DPI (standard screen resolution); 0 also means
                96 DPI.
            browser_type: Browser engine to use. Options are:
                - "chromium": Best SVG support (recommended)
                - "firefox": Good compatibility
                - "webkit": Safari engine
                Default is "chromium".
            launch_args: Extra command-line arguments for the browser, for
                example ``["--disable-dev-shm-usage", "--disable-gpu"]``.
            launch_kwargs: Extra keyword arguments for Playwright's
                ``launch()``, for example ``timeout`` or ``env``. ``args`` is
                set by ``launch_args``, and ``headless`` is always True.
            timeout: Timeout in milliseconds for loading and screenshotting a
                page. ``None`` keeps Playwright's default (30 s). The
                ``check_fonts`` queries are not bounded by it.
            max_output_pixels: Largest output, in pixels, that a document may
                render to at ``dpi``; larger ones raise ``ValueError``. 0
                disables the cap. ``None`` uses ``PSD2SVG_MAX_OUTPUT_PIXELS``
                (default 2**28).
            check_fonts: Report text painted with a fallback face as
                ``font-fallback`` entries in ``diagnostics``. Chromium only.

        Raises:
            ValueError: If ``launch_kwargs`` contains ``args`` or ``headless``, or
                ``check_fonts`` is set for a browser other than Chromium.
        """
        self.dpi = dpi
        self.browser_type = browser_type
        self.launch_args = list(launch_args) if launch_args else []
        self.launch_kwargs = dict(launch_kwargs or {})
        self.timeout = timeout
        self.max_output_pixels = self._resolve_max_output_pixels(max_output_pixels)
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._executor: Any = None  # ThreadPoolExecutor if running in event loop
        self._in_event_loop = False
        self.check_fonts = check_fonts
        if check_fonts and browser_type != "chromium":
            raise ValueError("check_fonts requires browser_type='chromium'")
        if launch_kwargs and {"args", "headless"} & launch_kwargs.keys():
            raise ValueError(
                "launch_kwargs must not contain 'args' or 'headless'; "
                "use launch_args for args"
            )

    def _ensure_browser(self) -> None:
        """Lazily initialize the browser instance.

        This method starts Playwright and launches the browser only when needed,
        avoiding startup overhead if the rasterizer is created but not used.

        Raises:
            ImportError: If Playwright is not installed.
            RuntimeError: If browser launch fails.
        """
        if self._browser is not None:
            return

        try:
            # Optional dependency - only available when installed
            from playwright.sync_api import sync_playwright  # noqa: F401, PLC0415
        except ImportError as e:
            raise ImportError(
                "Playwright is required for PlaywrightRasterizer. "
                "Install with: uv sync --group browser && "
                "uv run playwright install chromium"
            ) from e

        # Check if we're in an asyncio event loop (e.g., Jupyter notebook)
        try:
            asyncio.get_running_loop()
            in_loop = True
        except RuntimeError:
            in_loop = False

        self._in_event_loop = in_loop
        if in_loop:
            # Run sync code in a dedicated thread
            logger.debug(
                f"Starting Playwright with {self.browser_type} browser "
                "(running in dedicated thread due to existing event loop)"
            )
            if self._executor is None:
                self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            self._executor.submit(self._start_browser_sync).result()
        else:
            logger.debug(f"Starting Playwright with {self.browser_type} browser")
            self._start_browser_sync()

    def _start_browser_sync(self) -> None:
        """Start the browser using sync API (helper for thread execution)."""
        # Optional dependency - only available when installed
        from playwright.sync_api import sync_playwright  # noqa: PLC0415

        self._playwright = sync_playwright().start()
        try:
            browser_launcher = getattr(self._playwright, self.browser_type)
            self._browser = browser_launcher.launch(
                headless=True, args=self.launch_args, **self.launch_kwargs
            )
        except BaseException:
            self._discard_browser_sync()
            raise

    def from_file(self, filepath: str) -> Image.Image:
        """Rasterize an SVG file to a PIL Image.

        Args:
            filepath: Path to the SVG file to rasterize.

        Returns:
            PIL Image object in RGBA mode containing the rasterized SVG.

        Raises:
            FileNotFoundError: If the SVG file does not exist.
            ImportError: If Playwright is not installed.
        """
        with open(filepath, "rb") as f:
            svg_content = f.read()
        return self.from_string(svg_content)

    def from_string(self, svg_content: Union[str, bytes]) -> Image.Image:
        """Rasterize SVG content from a string to a PIL Image.

        This method renders the SVG by loading it into a headless browser page
        and taking a screenshot.

        Args:
            svg_content: SVG content as string or bytes.

        Returns:
            PIL Image object in RGBA mode containing the rasterized SVG.

        Raises:
            ImportError: If Playwright is not installed.
            ValueError: If the SVG content is invalid.
        """
        self._diagnostics = []
        self._ensure_browser()

        # If running in event loop, delegate to thread executor
        if self._in_event_loop and self._executor is not None:
            future = self._executor.submit(self._rasterize_sync, svg_content)
            return future.result()

        # Otherwise run directly
        return self._rasterize_sync(svg_content)

    def _rasterize_sync(self, svg_content: Union[str, bytes]) -> Image.Image:
        """Internal synchronous rasterization method (runs in thread if needed)."""
        # Convert bytes to string if necessary
        svg_str = (
            svg_content.decode("utf-8")
            if isinstance(svg_content, bytes)
            else svg_content
        )

        # Parse SVG to get dimensions
        root = self._svg_root(svg_str)
        if root is not None:
            # Inline CSS takes precedence over the width/height presentation
            # attributes. Use the same sizes for the screenshot viewport.
            self._apply_inline_root_size(root)
        dimensions = None if root is None else self._root_dimensions(root)
        if root is None or dimensions is None:
            raise ValueError("Could not determine SVG dimensions")
        css_width, css_height = dimensions
        scale = self._dpi_scale(self.dpi)
        self._check_output_pixels(
            math.ceil(css_width) * scale, math.ceil(css_height) * scale
        )

        # A root that sizes itself keeps that size, so an explicit zero still
        # renders nothing. Only a relative or missing size is resolved here,
        # where the page would otherwise resolve it a second time.
        root_size_css = (
            ""
            if self._root_keeps_own_size(root)
            else f"width: {css_width}px; height: {css_height}px;"
        )

        # The viewport holds the document's CSS size, rounded up so a
        # fractional document is not clipped; DPI scaling comes from
        # device_scale_factor, which multiplies the screenshot's device pixels.
        # Both are passed to new_page(): set_viewport_size() takes no timeout
        # and can hang, and device_scale_factor is creation-only.
        viewport: ViewportSize = {
            "width": math.ceil(css_width),
            "height": math.ceil(css_height),
        }

        # A crashed or disconnected browser never recovers; relaunch it.
        if self._browser is None or not self._browser.is_connected():
            self._discard_browser_sync()
            self._start_browser_sync()
        assert self._browser is not None

        # Create page and set content
        try:
            page = self._browser.new_page(
                viewport=viewport,
                device_scale_factor=self._dpi_scale(self.dpi),
                java_script_enabled=False,
                offline=True,
                service_workers="block",
                accept_downloads=False,
            )
            if self.timeout is not None:
                page.set_default_timeout(self.timeout)
        except Exception:
            self._discard_browser_sync()
            raise

        failed = True
        try:
            # Embed SVG in minimal HTML
            html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <style>
        body {{
            margin: 0;
            padding: 0;
            width: {css_width}px;
            height: {css_height}px;
        }}
        /* Only the root: a nested <svg> is sized by the document. */
        body > svg {{
            display: block;
            {root_size_css}
        }}
    </style>
</head>
<body>
{svg_str}
</body>
</html>"""

            page.set_content(html, wait_until="networkidle")

            # Take screenshot with transparency
            screenshot_bytes = page.screenshot(type="png", omit_background=True)

            # Convert to PIL Image
            pil_image: Image.Image = Image.open(BytesIO(screenshot_bytes))

            # Ensure image is in RGBA mode (sometimes PNG can be RGB)
            if pil_image.mode != "RGBA":
                pil_image = pil_image.convert("RGBA")

            result = self._composite_background(pil_image)

            if self.check_fonts:
                try:
                    self._diagnostics = find_font_fallbacks(page)
                except Exception:
                    logger.warning("Font check failed", exc_info=True)

            failed = False
            return result

        finally:
            # A wedged browser can block page.close() forever, so after a
            # failure drop the whole browser instead; the next call relaunches.
            if failed:
                self._discard_browser_sync()
            else:
                try:
                    page.close()
                except Exception:
                    logger.warning("page.close() failed; discarding browser")
                    self._discard_browser_sync()

    def restart(self) -> None:
        """Discard the browser; the next rasterization launches a fresh one.

        Call it between rasterizations; calling it while another call is in
        flight is unsupported.
        """
        if self._in_event_loop and self._executor is not None:
            self._executor.submit(self._discard_browser_sync).result()
        else:
            self._discard_browser_sync()

    def close(self) -> None:
        """Close the browser and cleanup resources.

        This method should be called when the rasterizer is no longer needed
        to free browser resources. Alternatively, use the context manager
        interface (with statement) for automatic cleanup.
        """
        # If running in event loop, cleanup must happen in the same thread
        try:
            if self._in_event_loop and self._executor is not None:
                self._executor.submit(self._close_sync).result()
            else:
                self._close_sync()
        finally:
            if self._executor is not None:
                self._executor.shutdown(wait=True)
                self._executor = None

    def _close_sync(self) -> None:
        """Internal synchronous cleanup method (runs in thread if needed)."""
        try:
            if self._browser is not None:
                logger.debug("Closing Playwright browser")
                self._browser.close()
        finally:
            self._browser = None
            if self._playwright is not None:
                self._playwright.stop()
                self._playwright = None

    def _discard_browser_sync(self) -> None:
        """Best-effort teardown of a possibly dead browser.

        Stopping the driver reaps a browser that no longer answers, where
        ``browser.close()`` would block on it.
        """
        self._browser = None
        playwright, self._playwright = self._playwright, None
        logger.debug("Discarding Playwright browser")
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                logger.debug("Ignoring error during driver stop", exc_info=True)

    def __enter__(self) -> "PlaywrightRasterizer":
        """Enter context manager."""
        return self

    def __exit__(self, *args: object) -> None:
        """Exit context manager and cleanup resources."""
        self.close()

    def __del__(self) -> None:
        """Destructor to ensure cleanup."""
        self.close()
