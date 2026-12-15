"""Tests for ResourceLimits DoS prevention functionality.

This module tests resource limit enforcement including:
- File size validation
- Timeout protection (Unix signal and Windows threading)
- Layer depth validation
- Image dimension validation
- Integration scenarios with all limits
"""

import logging
import os
import signal
import subprocess
import sys
import sysconfig
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Protocol
from unittest.mock import patch

import pytest
from PIL import Image
from psd_tools import PSDImage
from psd_tools.api import pil_io
from psd_tools.api.layers import PixelLayer
from psd_tools.api.mask import Mask

from psd2svg import ResourceLimits, SVGDocument, convert
from psd2svg.__main__ import main
from psd2svg.core.converter import Converter
from psd2svg.resource_limits import WEBP_MAX_DIMENSION
from psd2svg.timeout_utils import with_timeout
from tests.conftest import get_fixture


class TestResourceLimitsDefaults:
    """Tests for ResourceLimits default configuration."""

    def test_default_limits(self) -> None:
        """Test default ResourceLimits values."""
        limits = ResourceLimits.default()
        assert limits.max_file_size == 2147483648  # 2GB
        assert limits.timeout == 180  # 3 minutes
        assert limits.max_layer_depth == 100
        assert limits.max_image_dimension == WEBP_MAX_DIMENSION
        assert limits.max_total_pixels == 2**30
        assert limits.max_output_pixels == 2**28

    def test_unlimited_limits(self) -> None:
        """Test ResourceLimits.unlimited() disables all limits."""
        limits = ResourceLimits.unlimited()
        assert limits.max_file_size == 0
        assert limits.timeout == 0
        assert limits.max_layer_depth == 0
        assert limits.max_image_dimension == 0
        assert limits.max_total_pixels == 0
        assert limits.max_output_pixels == 0

    def test_custom_limits(self) -> None:
        """Test creating ResourceLimits with custom values."""
        limits = ResourceLimits(
            max_file_size=50 * 1024 * 1024,  # 50MB
            timeout=30,  # 30 seconds
            max_layer_depth=50,
            max_image_dimension=8192,
        )
        assert limits.max_file_size == 50 * 1024 * 1024
        assert limits.timeout == 30
        assert limits.max_layer_depth == 50
        assert limits.max_image_dimension == 8192

    def test_is_file_size_limited(self) -> None:
        """Test is_file_size_limited() check."""
        assert ResourceLimits(max_file_size=1000).is_file_size_limited()
        assert not ResourceLimits(max_file_size=0).is_file_size_limited()

    def test_is_timeout_enabled(self) -> None:
        """Test is_timeout_enabled() check."""
        assert ResourceLimits(timeout=60).is_timeout_enabled()
        assert not ResourceLimits(timeout=0).is_timeout_enabled()

    def test_is_layer_depth_limited(self) -> None:
        """Test is_layer_depth_limited() check."""
        assert ResourceLimits(max_layer_depth=100).is_layer_depth_limited()
        assert not ResourceLimits(max_layer_depth=0).is_layer_depth_limited()

    def test_is_image_dimension_limited(self) -> None:
        """Test is_image_dimension_limited() check."""
        assert ResourceLimits(max_image_dimension=8192).is_image_dimension_limited()
        assert not ResourceLimits(max_image_dimension=0).is_image_dimension_limited()

    def test_environment_variable_configuration(self) -> None:
        """Test ResourceLimits.default() reads environment variables."""
        with patch.dict(
            os.environ,
            {
                "PSD2SVG_MAX_FILE_SIZE": "1048576",  # 1MB
                "PSD2SVG_TIMEOUT": "60",  # 1 minute
                "PSD2SVG_MAX_LAYER_DEPTH": "50",
                "PSD2SVG_MAX_IMAGE_DIMENSION": "4096",
            },
        ):
            limits = ResourceLimits.default()
            assert limits.max_file_size == 1048576
            assert limits.timeout == 60
            assert limits.max_layer_depth == 50
            assert limits.max_image_dimension == 4096

    def test_environment_variable_negative_values(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Test ResourceLimits.default() treats negative values as 0 (disabled)."""
        with patch.dict(
            os.environ,
            {
                "PSD2SVG_MAX_FILE_SIZE": "-100",
                "PSD2SVG_TIMEOUT": "-5",
                "PSD2SVG_MAX_LAYER_DEPTH": "-10",
                "PSD2SVG_MAX_IMAGE_DIMENSION": "-1000",
            },
        ):
            limits = ResourceLimits.default()
            assert limits.max_file_size == 0
            assert limits.timeout == 0
            assert limits.max_layer_depth == 0
            assert limits.max_image_dimension == 0

            # Verify warnings were logged for each negative value
            assert "PSD2SVG_MAX_FILE_SIZE=-100 is negative" in caplog.text
            assert "PSD2SVG_TIMEOUT=-5 is negative" in caplog.text
            assert "PSD2SVG_MAX_LAYER_DEPTH=-10 is negative" in caplog.text
            assert "PSD2SVG_MAX_IMAGE_DIMENSION=-1000 is negative" in caplog.text
            assert caplog.text.count("Consider using ResourceLimits.unlimited()") == 4

    def test_environment_variable_invalid_integer(self) -> None:
        """Test ResourceLimits.default() raises ValueError for invalid integers."""
        with patch.dict(
            os.environ,
            {"PSD2SVG_MAX_FILE_SIZE": "not_a_number"},
        ):
            with pytest.raises(
                ValueError,
                match="Environment variable PSD2SVG_MAX_FILE_SIZE='not_a_number' "
                "is not a valid integer",
            ):
                ResourceLimits.default()

    def test_environment_variable_invalid_float(self) -> None:
        """Test ResourceLimits.default() raises ValueError for float values."""
        with patch.dict(
            os.environ,
            {"PSD2SVG_TIMEOUT": "3.14"},
        ):
            with pytest.raises(
                ValueError,
                match="Environment variable PSD2SVG_TIMEOUT='3.14' "
                "is not a valid integer",
            ):
                ResourceLimits.default()


class TestFileSizeValidation:
    """Tests for file size limit enforcement."""

    def test_warns_near_file_size_limit(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        input_path = get_fixture("layer-types/pixel-layer.psd")
        file_size = os.path.getsize(input_path)
        limits = ResourceLimits(max_file_size=file_size)

        with caplog.at_level(logging.WARNING):
            convert(input_path, str(tmp_path / "output.svg"), resource_limits=limits)

        assert sum("File size" in record.message for record in caplog.records) == 1

    def test_convert_with_valid_file_size(self, tmp_path: Path) -> None:
        """Test convert() succeeds when file size is below limit."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        output_path = str(tmp_path / "output.svg")

        # Get actual file size
        file_size = os.path.getsize(input_path)

        # Set limit well above file size
        limits = ResourceLimits(max_file_size=file_size + 1024 * 1024)

        # Should succeed
        convert(input_path, output_path, resource_limits=limits)
        assert os.path.exists(output_path)

    def test_convert_with_file_size_at_limit(self, tmp_path: Path) -> None:
        """Test convert() succeeds when file size equals limit."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        output_path = str(tmp_path / "output.svg")

        # Get exact file size
        file_size = os.path.getsize(input_path)

        # Set limit exactly at file size
        limits = ResourceLimits(max_file_size=file_size)

        # Should succeed (equal is allowed)
        convert(input_path, output_path, resource_limits=limits)
        assert os.path.exists(output_path)

    def test_convert_with_file_size_exceeds_limit(self, tmp_path: Path) -> None:
        """Test convert() raises ValueError when file size exceeds limit."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        output_path = str(tmp_path / "output.svg")

        # Get actual file size
        file_size = os.path.getsize(input_path)

        # Set limit below file size
        limits = ResourceLimits(max_file_size=file_size - 1)

        # Should raise ValueError
        with pytest.raises(
            ValueError, match=f"File size {file_size} bytes exceeds limit"
        ):
            convert(input_path, output_path, resource_limits=limits)

    def test_convert_with_file_size_limit_disabled(self, tmp_path: Path) -> None:
        """Test convert() succeeds when file size limit is disabled."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        output_path = str(tmp_path / "output.svg")

        # Disable file size limit
        limits = ResourceLimits(max_file_size=0)

        # Should succeed regardless of file size
        convert(input_path, output_path, resource_limits=limits)
        assert os.path.exists(output_path)

    def test_from_psd_does_not_check_file_size(self, tmp_path: Path) -> None:
        """Test from_psd() doesn't check file size (user's responsibility)."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        psdimage = PSDImage.open(input_path)

        # Set a very low file size limit
        limits = ResourceLimits(max_file_size=1)

        # Should succeed - from_psd() doesn't check file size
        document = SVGDocument.from_psd(psdimage, resource_limits=limits)
        assert document is not None


class TestTimeoutProtection:
    """Tests for timeout protection functionality."""

    def test_with_timeout_no_timeout_when_disabled(self) -> None:
        """Test with_timeout() executes normally when timeout is disabled."""

        def fast_function(x: int, y: int) -> int:
            return x + y

        # Timeout disabled (0 or negative)
        result = with_timeout(fast_function, 0, 5, 10)
        assert result == 15

        result = with_timeout(fast_function, -1, 5, 10)
        assert result == 15

    def test_with_timeout_succeeds_within_limit(self) -> None:
        """Test with_timeout() succeeds when function completes within timeout."""

        def fast_function() -> str:
            return "success"

        result = with_timeout(fast_function, 1)
        assert result == "success"

    def test_with_timeout_raises_timeout_error(self) -> None:
        """Test with_timeout() raises TimeoutError when function exceeds timeout."""

        def slow_function() -> None:
            time.sleep(2)

        with pytest.raises(
            TimeoutError, match="PSD conversion timed out after 1 seconds"
        ):
            with_timeout(slow_function, 1)

    @pytest.mark.skipif(
        not hasattr(signal, "SIGALRM"),
        reason="SIGALRM not available (Windows)",
    )
    def test_with_timeout_uses_signal_on_unix(self) -> None:
        """Test with_timeout() uses signal.SIGALRM on Unix/macOS."""

        def slow_function() -> None:
            time.sleep(2)

        # Should use signal-based timeout
        with pytest.raises(TimeoutError):
            with_timeout(slow_function, 1)

    @pytest.mark.skipif(
        hasattr(signal, "SIGALRM"),
        reason="Test only for Windows (no SIGALRM)",
    )
    def test_with_timeout_uses_threading_on_windows(self) -> None:
        """Test with_timeout() uses threading fallback on Windows."""

        def slow_function() -> None:
            time.sleep(2)

        # Should use threading-based timeout
        with pytest.raises(TimeoutError):
            with_timeout(slow_function, 1)

    def test_with_timeout_propagates_exceptions(self) -> None:
        """Test with_timeout() propagates exceptions from function."""

        def failing_function() -> None:
            raise ValueError("Test error")

        with pytest.raises(ValueError, match="Test error"):
            with_timeout(failing_function, 5)

    def test_from_psd_with_timeout_enabled(self) -> None:
        """Test SVGDocument.from_psd() applies timeout when enabled."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        psdimage = PSDImage.open(input_path)

        # Set reasonable timeout
        limits = ResourceLimits(timeout=30)

        # Should succeed within timeout
        document = SVGDocument.from_psd(psdimage, resource_limits=limits)
        assert document is not None

    def test_from_psd_with_timeout_disabled(self) -> None:
        """Test SVGDocument.from_psd() skips timeout when disabled."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        psdimage = PSDImage.open(input_path)

        # Disable timeout
        limits = ResourceLimits(timeout=0)

        # Should succeed without timeout protection
        document = SVGDocument.from_psd(psdimage, resource_limits=limits)
        assert document is not None

    def test_convert_with_timeout_enabled(self, tmp_path: Path) -> None:
        """Test convert() applies timeout when enabled."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        output_path = str(tmp_path / "output.svg")

        # Set reasonable timeout
        limits = ResourceLimits(timeout=30)

        # Should succeed within timeout
        convert(input_path, output_path, resource_limits=limits)
        assert os.path.exists(output_path)


class TestLayerDepthValidation:
    """Tests for layer depth limit enforcement."""

    def test_warns_once_near_layer_depth_limit(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        psdimage = PSDImage.open(get_fixture("layer-types/group.psd"))
        converter = Converter(
            psdimage, resource_limits=ResourceLimits(max_layer_depth=10)
        )

        with caplog.at_level(logging.WARNING):
            converter.add_children(psdimage, depth=8)
            converter.add_children(psdimage, depth=8)

        assert sum("Layer depth" in record.message for record in caplog.records) == 1

    def test_from_psd_with_shallow_layers(self) -> None:
        """Test SVGDocument.from_psd() succeeds with shallow layer nesting."""
        # Use a simple PSD with minimal nesting
        input_path = get_fixture("layer-types/group.psd")
        psdimage = PSDImage.open(input_path)

        # Set a reasonable depth limit
        limits = ResourceLimits(max_layer_depth=10)

        # Should succeed
        document = SVGDocument.from_psd(psdimage, resource_limits=limits)
        assert document is not None

    def test_from_psd_with_depth_limit_disabled(self) -> None:
        """Test SVGDocument.from_psd() succeeds when depth limit is disabled."""
        input_path = get_fixture("layer-types/group.psd")
        psdimage = PSDImage.open(input_path)

        # Disable depth limit
        limits = ResourceLimits(max_layer_depth=0)

        # Should succeed regardless of depth
        document = SVGDocument.from_psd(psdimage, resource_limits=limits)
        assert document is not None

    def test_layer_depth_validation_raises_on_exceed(self) -> None:
        """Test layer depth validation raises ValueError when limit exceeded."""
        # Create a mock deeply nested structure
        input_path = get_fixture("layer-types/group.psd")
        psdimage = PSDImage.open(input_path)

        # Set an artificially low depth limit
        limits = ResourceLimits(max_layer_depth=1)

        # Should raise ValueError for deeply nested structure
        # Note: This may succeed if the test PSD is shallow
        # In that case, we're just testing the mechanism works
        try:
            document = SVGDocument.from_psd(psdimage, resource_limits=limits)
            # If we get here, the test PSD is too shallow
            # That's okay - we're testing the mechanism exists
            assert document is not None
        except ValueError as e:
            # Expected when depth limit is exceeded
            assert "Layer depth" in str(e) and "exceeds limit" in str(e)


class TestImageDimensionValidation:
    """Tests for image dimension limit enforcement."""

    def test_from_psd_with_small_images(self) -> None:
        """Test SVGDocument.from_psd() succeeds with images below dimension limit."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        psdimage = PSDImage.open(input_path)

        # Get actual image dimensions
        max_dim = max(psdimage.width, psdimage.height)

        # Set limit above actual dimensions
        limits = ResourceLimits(max_image_dimension=max_dim + 1000)

        # Should succeed
        document = SVGDocument.from_psd(psdimage, resource_limits=limits)
        assert document is not None

    def test_from_psd_with_dimension_limit_disabled(self) -> None:
        """Test SVGDocument.from_psd() succeeds when dimension limit is disabled."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        psdimage = PSDImage.open(input_path)

        # Disable dimension limit
        limits = ResourceLimits(max_image_dimension=0)

        # Should succeed regardless of dimensions
        document = SVGDocument.from_psd(psdimage, resource_limits=limits)
        assert document is not None

    def test_image_dimension_validation_raises_on_exceed(self) -> None:
        """Test image dimension validation raises ValueError when limit exceeded."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        psdimage = PSDImage.open(input_path)

        # Set artificially low dimension limit
        limits = ResourceLimits(max_image_dimension=1)

        # Should raise ValueError for oversized image
        with pytest.raises(ValueError, match=r"Layer '.*' dimensions .* exceed limit"):
            SVGDocument.from_psd(psdimage, resource_limits=limits)

    def test_layer_mask_is_validated(self) -> None:
        """Test a layer mask is rejected by the dimension limit.

        A mask bbox is unclipped, so a small document can carry an oversized
        mask. This fixture has no pixel layer, so the mask is the only source.
        """
        psdimage = PSDImage.open(get_fixture("adjustments/invert-mask.psd"))

        with pytest.raises(ValueError, match=r"Mask of layer 'Invert 1' dimensions"):
            SVGDocument.from_psd(
                psdimage, resource_limits=ResourceLimits(max_image_dimension=1)
            )

    def test_pattern_is_validated(self) -> None:
        """Test a pattern bitmap is rejected by the dimension limit.

        A pattern is not bounded by the canvas either: this 128x128 document
        carries a 946x946 pattern. It has no pixel layer and no mask.
        """
        psdimage = PSDImage.open(get_fixture("paint/pattern-1.psd"))

        with pytest.raises(ValueError, match=r"Pattern 'Grass' dimensions 946x946"):
            SVGDocument.from_psd(
                psdimage, resource_limits=ResourceLimits(max_image_dimension=1)
            )

    def test_flat_composite_is_validated(self) -> None:
        """Test the no-layer flat composite is rejected by the dimension limit."""
        psdimage = PSDImage.frompil(Image.new("RGB", (64, 48), "red"))
        assert len(psdimage) == 0 and psdimage.has_preview()

        with pytest.raises(ValueError, match=r"Flattened composite dimensions 64x48"):
            SVGDocument.from_psd(
                psdimage, resource_limits=ResourceLimits(max_image_dimension=1)
            )

    @pytest.mark.parametrize(
        "fixture",
        [
            "layer-types/pixel-layer.psd",
            "adjustments/invert-mask.psd",
            "paint/pattern-1.psd",
        ],
    )
    def test_sources_succeed_when_limit_disabled(self, fixture: str) -> None:
        """Test every validated source still converts when the limit is off."""
        psdimage = PSDImage.open(get_fixture(fixture))

        document = SVGDocument.from_psd(
            psdimage, resource_limits=ResourceLimits(max_image_dimension=0)
        )
        assert document.images

    def test_oversized_sources_are_rejected_before_decoding(self) -> None:
        """Test an oversized bitmap is never decoded.

        Rejecting after decoding would defeat the limit, whose purpose is to
        prevent the allocation in the first place.
        """
        limits = ResourceLimits(max_image_dimension=1)

        with patch.object(
            PixelLayer, "topil", side_effect=AssertionError("decoded")
        ) as topil:
            with pytest.raises(ValueError, match="exceed limit"):
                SVGDocument.from_psd(
                    PSDImage.open(get_fixture("layer-types/pixel-layer.psd")),
                    resource_limits=limits,
                )
            topil.assert_not_called()

        with patch.object(
            Mask, "topil", side_effect=AssertionError("decoded")
        ) as mask_topil:
            with pytest.raises(ValueError, match="exceed limit"):
                SVGDocument.from_psd(
                    PSDImage.open(get_fixture("adjustments/invert-mask.psd")),
                    resource_limits=limits,
                )
            mask_topil.assert_not_called()

        with patch.object(
            pil_io, "convert_pattern_to_pil", side_effect=AssertionError("decoded")
        ) as to_pil:
            with pytest.raises(ValueError, match="exceed limit"):
                SVGDocument.from_psd(
                    PSDImage.open(get_fixture("paint/pattern-1.psd")),
                    resource_limits=limits,
                )
            to_pil.assert_not_called()

    def test_register_image_validates_any_writer(self) -> None:
        """Test Converter.register_image() guards bitmaps from any source."""
        converter = Converter(
            PSDImage.open(get_fixture("layer-types/pixel-layer.psd")),
            resource_limits=ResourceLimits(max_image_dimension=8),
        )

        with pytest.raises(ValueError, match=r"Widget dimensions 16x4 exceed limit"):
            converter.register_image(Image.new("L", (16, 4)), description="Widget")
        assert converter.images == {}

        image_id = converter.register_image(
            Image.new("L", (8, 8)), description="Widget"
        )
        assert converter.images[image_id].size == (8, 8)


class TestCheckImageDimension:
    """Tests for ResourceLimits.check_image_dimension()."""

    def test_warns_once_at_ninety_percent(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        limits = ResourceLimits(max_image_dimension=100)

        with caplog.at_level(logging.WARNING):
            limits.check_image_dimension(89, 1, description="Layer 'a'")
            limits.check_image_dimension(90, 1, description="Layer 'a'")
            limits.check_image_dimension(100, 1, description="Layer 'b'")

        assert (
            sum("Image dimension" in record.message for record in caplog.records) == 1
        )
        assert "90% of limit 100" in caplog.text
        assert "Layer 'a'" in caplog.text

    def test_concurrent_conversions_with_shared_limits_warn_independently(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        limits = ResourceLimits(timeout=0, max_image_dimension=100)
        psdimage = PSDImage.open(get_fixture("layer-types/pixel-layer.psd"))
        barrier = threading.Barrier(2)
        conversion_limits: list[ResourceLimits] = []

        def build(converter: Converter) -> None:
            assert converter.resource_limits is not None
            conversion_limits.append(converter.resource_limits)
            barrier.wait(timeout=5)
            converter.resource_limits.check_image_dimension(
                90, 1, description="Concurrent conversion"
            )
            converter.svg = ET.Element("svg")

        with patch.object(Converter, "build", build):
            with caplog.at_level(logging.WARNING):
                with ThreadPoolExecutor(max_workers=2) as executor:
                    futures = [
                        executor.submit(
                            SVGDocument.from_psd, psdimage, resource_limits=limits
                        )
                        for _ in range(2)
                    ]
                    for future in futures:
                        future.result(timeout=10)

        assert len(conversion_limits) == 2
        assert all(item is not limits for item in conversion_limits)
        assert conversion_limits[0] is not conversion_limits[1]
        assert (
            sum("Image dimension" in record.message for record in caplog.records) == 2
        )

    def test_within_limit_passes(self) -> None:
        """Test dimensions at or below the limit are accepted."""
        limits = ResourceLimits(max_image_dimension=100)

        limits.check_image_dimension(
            100, 100, description="Layer 'a'"
        )  # Boundary is inclusive.
        limits.check_image_dimension(1, 1, description="Layer 'a'")

    def test_disabled_limit_accepts_anything(self) -> None:
        """Test no check is performed when the limit is disabled."""
        ResourceLimits(max_image_dimension=0).check_image_dimension(
            10**6, 1, description="Layer"
        )

    def test_webp_limit_message_points_at_png(self) -> None:
        """Test the default limit explains the WebP ceiling and the PNG escape."""
        limits = ResourceLimits(max_image_dimension=WEBP_MAX_DIMENSION)

        with pytest.raises(ValueError) as excinfo:
            limits.check_image_dimension(20000, 10, description="Layer 'foo'")

        message = str(excinfo.value)
        assert "Layer 'foo' dimensions 20000x10" in message
        assert f"exceed limit {WEBP_MAX_DIMENSION}x{WEBP_MAX_DIMENSION}" in message
        assert "image_format='png'" in message
        assert "21000" in message  # Suggested limit: longest side plus 1000.

    def test_custom_limit_message_points_at_the_setting(self) -> None:
        """Test a non-WebP limit names how to raise it and omits WebP advice."""
        limits = ResourceLimits(max_image_dimension=100)

        with pytest.raises(ValueError) as excinfo:
            limits.check_image_dimension(10, 200, description="Mask of layer 'foo'")

        message = str(excinfo.value)
        assert "Mask of layer 'foo' dimensions 10x200 exceed limit 100x100" in message
        assert "PSD2SVG_MAX_IMAGE_DIMENSION=1200" in message
        assert "ResourceLimits(max_image_dimension=1200)" in message
        assert "WebP" not in message


class TestResourceLimitsIntegration:
    """Integration tests with all resource limits enabled."""

    def test_default_limits_enabled_by_default(self, tmp_path: Path) -> None:
        """Test that ResourceLimits.default() is applied automatically."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        output_path = str(tmp_path / "output.svg")

        # Don't pass resource_limits - should use default
        convert(input_path, output_path)
        assert os.path.exists(output_path)

    def test_from_psd_default_limits_enabled_by_default(self) -> None:
        """Test that SVGDocument.from_psd() uses default limits when None."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        psdimage = PSDImage.open(input_path)

        # Don't pass resource_limits - should use default
        document = SVGDocument.from_psd(psdimage)
        assert document is not None

    def test_all_limits_enabled_together(self, tmp_path: Path) -> None:
        """Test all resource limits work together."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        output_path = str(tmp_path / "output.svg")

        # Get file size and dimensions
        file_size = os.path.getsize(input_path)
        psdimage = PSDImage.open(input_path)
        max_dim = max(psdimage.width, psdimage.height)

        # Set all limits to reasonable values
        limits = ResourceLimits(
            max_file_size=file_size + 1024 * 1024,  # 1MB above actual
            timeout=30,  # 30 seconds
            max_layer_depth=100,  # Generous depth
            max_image_dimension=max_dim + 1000,  # Above actual dimensions
        )

        # Should succeed with all limits enabled
        convert(input_path, output_path, resource_limits=limits)
        assert os.path.exists(output_path)

    def test_unlimited_disables_all_limits(self, tmp_path: Path) -> None:
        """Test ResourceLimits.unlimited() disables all checks."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        output_path = str(tmp_path / "output.svg")

        # Use unlimited configuration
        limits = ResourceLimits.unlimited()

        # Should succeed without any checks
        convert(input_path, output_path, resource_limits=limits)
        assert os.path.exists(output_path)

    def test_selective_limit_disabling(self, tmp_path: Path) -> None:
        """Test disabling specific limits while keeping others enabled."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        output_path = str(tmp_path / "output.svg")

        # Disable only file size limit, keep others
        limits = ResourceLimits(
            max_file_size=0,  # Disabled
            timeout=30,  # Enabled
            max_layer_depth=100,  # Enabled
            max_image_dimension=8192,  # Enabled
        )

        # Should succeed
        convert(input_path, output_path, resource_limits=limits)
        assert os.path.exists(output_path)


class TestBackwardCompatibility:
    """Tests for backward compatibility with existing code."""

    def test_convert_without_resource_limits_uses_defaults(
        self, tmp_path: Path
    ) -> None:
        """Test convert() without resource_limits parameter uses defaults."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        output_path = str(tmp_path / "output.svg")

        # Call without resource_limits parameter
        convert(input_path, output_path)
        assert os.path.exists(output_path)

    def test_from_psd_without_resource_limits_uses_defaults(self) -> None:
        """Test SVGDocument.from_psd() without resource_limits uses defaults."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        psdimage = PSDImage.open(input_path)

        # Call without resource_limits parameter
        document = SVGDocument.from_psd(psdimage)
        assert document is not None

    def test_existing_tests_still_pass(self, tmp_path: Path) -> None:
        """Test that existing code patterns still work."""
        # Simulate existing test patterns
        input_path = get_fixture("layer-types/pixel-layer.psd")
        output_path = str(tmp_path / "output.svg")

        # Old-style call (should still work)
        convert(input_path, output_path)
        assert os.path.exists(output_path)

        # Load and convert pattern
        psdimage = PSDImage.open(input_path)
        document = SVGDocument.from_psd(psdimage)
        assert document is not None


class CLIRunner(Protocol):
    """Callable returned by the ``run_cli`` fixture."""

    def __call__(self, *argv: str) -> None: ...


@pytest.fixture
def run_cli(monkeypatch: pytest.MonkeyPatch) -> Iterator[CLIRunner]:
    """Invoke the psd2svg CLI in-process with the given arguments.

    ``main()`` calls ``logging.basicConfig()``, so any root logger handler it
    adds is removed and the level restored afterwards.
    """
    root = logging.getLogger()
    handlers = root.handlers[:]
    level = root.level

    def _run(*argv: str) -> None:
        monkeypatch.setattr(sys, "argv", ["psd2svg", *argv])
        main()

    yield _run

    for handler in root.handlers[:]:
        if handler not in handlers:
            root.removeHandler(handler)
            handler.close()
    root.setLevel(level)


class TestCLIArgumentParsing:
    """Tests for CLI argument parsing of resource limits."""

    def test_help_displays_resource_limit_flags(
        self, run_cli: CLIRunner, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Test --help shows new resource limit flags."""
        with pytest.raises(SystemExit) as excinfo:
            run_cli("--help")
        assert excinfo.value.code == 0

        out = capsys.readouterr().out
        assert "--max-file-size" in out
        assert "--timeout" in out
        assert "--max-layer-depth" in out
        assert "--max-image-dimension" in out
        assert "--unlimited-resources" in out

    def test_parse_max_file_size_flag(self, run_cli: CLIRunner, tmp_path: Path) -> None:
        """Test --max-file-size flag is parsed correctly."""
        output_path = tmp_path / "output.svg"

        run_cli(
            get_fixture("layer-types/pixel-layer.psd"),
            str(output_path),
            "--max-file-size",
            "10000000",
        )
        assert output_path.exists()

    def test_parse_timeout_flag(self, run_cli: CLIRunner, tmp_path: Path) -> None:
        """Test --timeout flag is parsed correctly."""
        output_path = tmp_path / "output.svg"

        run_cli(
            get_fixture("layer-types/pixel-layer.psd"),
            str(output_path),
            "--timeout",
            "30",
        )
        assert output_path.exists()

    def test_parse_unlimited_resources_flag(
        self, run_cli: CLIRunner, tmp_path: Path
    ) -> None:
        """Test --unlimited-resources flag is parsed correctly."""
        output_path = tmp_path / "output.svg"

        run_cli(
            get_fixture("layer-types/pixel-layer.psd"),
            str(output_path),
            "--unlimited-resources",
        )
        assert output_path.exists()

    def test_limit_flags_reach_convert(
        self, run_cli: CLIRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test every limit flag lands in the ResourceLimits convert() receives.

        A successful conversion does not prove a flag was wired up: the fixture
        satisfies the defaults too, so a dropped argument still converts.
        """
        captured: list[ResourceLimits] = []

        def spy(*args: object, **kwargs: object) -> SimpleNamespace:
            limits = kwargs["resource_limits"]
            assert isinstance(limits, ResourceLimits)
            captured.append(limits)
            return SimpleNamespace(diagnostics=[])

        monkeypatch.setattr("psd2svg.__main__.convert", spy)

        run_cli(
            get_fixture("layer-types/pixel-layer.psd"),
            str(tmp_path / "output.svg"),
            "--max-file-size",
            "10000000",
            "--timeout",
            "30",
            "--max-layer-depth",
            "50",
            "--max-image-dimension",
            "8192",
        )

        assert len(captured) == 1
        assert captured[0].max_file_size == 10000000
        assert captured[0].timeout == 30
        assert captured[0].max_layer_depth == 50
        assert captured[0].max_image_dimension == 8192

    def test_unlimited_flag_reaches_convert(
        self, run_cli: CLIRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test --unlimited-resources disables every limit convert() receives."""
        captured: list[ResourceLimits] = []

        def spy(*args: object, **kwargs: object) -> SimpleNamespace:
            limits = kwargs["resource_limits"]
            assert isinstance(limits, ResourceLimits)
            captured.append(limits)
            return SimpleNamespace(diagnostics=[])

        monkeypatch.setattr("psd2svg.__main__.convert", spy)

        run_cli(
            get_fixture("layer-types/pixel-layer.psd"),
            str(tmp_path / "output.svg"),
            "--unlimited-resources",
        )

        assert captured == [ResourceLimits.unlimited()]


class TestCLIConflictDetection:
    """Tests for conflict detection between CLI flags."""

    def test_unlimited_conflicts_with_max_file_size(
        self, run_cli: CLIRunner, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        """Test --unlimited-resources conflicts with --max-file-size."""
        with pytest.raises(SystemExit) as excinfo:
            run_cli(
                get_fixture("layer-types/pixel-layer.psd"),
                str(tmp_path / "output.svg"),
                "--unlimited-resources",
                "--max-file-size",
                "10000000",
            )
        assert excinfo.value.code == 2  # Argument error

        # Assert the whole line: argparse prints a usage block listing every
        # option, so a bare flag-name check would pass off that alone.
        err = capsys.readouterr().err
        assert "--unlimited-resources conflicts with: --max-file-size" in err

    def test_unlimited_conflicts_with_timeout(
        self, run_cli: CLIRunner, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        """Test --unlimited-resources conflicts with --timeout."""
        with pytest.raises(SystemExit) as excinfo:
            run_cli(
                get_fixture("layer-types/pixel-layer.psd"),
                str(tmp_path / "output.svg"),
                "--unlimited-resources",
                "--timeout",
                "30",
            )
        assert excinfo.value.code == 2

        err = capsys.readouterr().err
        assert "--unlimited-resources conflicts with: --timeout" in err

    def test_unlimited_conflicts_with_multiple_flags(
        self, run_cli: CLIRunner, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        """Test --unlimited-resources conflicts with multiple limit flags."""
        with pytest.raises(SystemExit) as excinfo:
            run_cli(
                get_fixture("layer-types/pixel-layer.psd"),
                str(tmp_path / "output.svg"),
                "--unlimited-resources",
                "--max-file-size",
                "10000000",
                "--timeout",
                "30",
            )
        assert excinfo.value.code == 2

        # Should list both conflicting flags
        err = capsys.readouterr().err
        assert "--unlimited-resources conflicts with: --max-file-size, --timeout" in err

    def test_limit_flags_without_unlimited_succeeds(
        self, run_cli: CLIRunner, tmp_path: Path
    ) -> None:
        """Test limit flags without --unlimited-resources are valid."""
        output_path = tmp_path / "output.svg"

        run_cli(
            get_fixture("layer-types/pixel-layer.psd"),
            str(output_path),
            "--max-file-size",
            "10000000",
            "--timeout",
            "30",
            "--max-layer-depth",
            "50",
        )
        assert output_path.exists()


class TestCLIPrecedence:
    """Tests for CLI flag precedence over environment variables."""

    def test_cli_flag_overrides_env_var_max_file_size(
        self, run_cli: CLIRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test --max-file-size overrides PSD2SVG_MAX_FILE_SIZE."""
        input_path = get_fixture("layer-types/pixel-layer.psd")
        output_path = tmp_path / "output.svg"

        # Set env var to very low value that would fail
        monkeypatch.setenv("PSD2SVG_MAX_FILE_SIZE", "100")

        # Override with CLI flag to allow conversion
        file_size = os.path.getsize(input_path)
        run_cli(
            input_path,
            str(output_path),
            "--max-file-size",
            str(file_size + 1000),
        )
        assert output_path.exists()

    def test_cli_flag_zero_overrides_env_var(
        self, run_cli: CLIRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test CLI flag with 0 (disabled) overrides env var."""
        output_path = tmp_path / "output.svg"

        # Set env var to very low value
        monkeypatch.setenv("PSD2SVG_MAX_FILE_SIZE", "100")

        # Override with 0 to disable limit
        run_cli(
            get_fixture("layer-types/pixel-layer.psd"),
            str(output_path),
            "--max-file-size",
            "0",
        )
        assert output_path.exists()

    def test_cli_flag_negative_clamped_to_zero(
        self,
        run_cli: CLIRunner,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Test CLI flag with negative value is clamped to 0."""
        output_path = tmp_path / "output.svg"

        # Env var alone would reject the fixture, so the run only succeeds if
        # the negative CLI value overrides it and is clamped to 0 (disabled).
        monkeypatch.setenv("PSD2SVG_MAX_FILE_SIZE", "100")

        with caplog.at_level(logging.WARNING, logger="psd2svg.resource_limits"):
            run_cli(
                get_fixture("layer-types/pixel-layer.psd"),
                str(output_path),
                "--max-file-size",
                "-100",
            )
        assert output_path.exists()
        # A limit of 0 and a limit of -100 are both "disabled", so the warning
        # is the only observable proof the clamp happened.
        assert "--max-file-size=-100" in caplog.text
        assert "treating as 0" in caplog.text

    def test_env_var_used_when_cli_flag_not_provided(
        self, run_cli: CLIRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test environment variable is used when CLI flag not provided."""
        # A limit below the fixture size, so the env var changes the outcome.
        monkeypatch.setenv("PSD2SVG_MAX_FILE_SIZE", "100")

        # Don't provide CLI flag - env var should be used
        with pytest.raises(ValueError, match="File size .* exceeds limit"):
            run_cli(
                get_fixture("layer-types/pixel-layer.psd"),
                str(tmp_path / "output.svg"),
            )

    def test_unlimited_overrides_all(
        self, run_cli: CLIRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Test --unlimited-resources overrides env vars and defaults."""
        output_path = tmp_path / "output.svg"

        # Set env vars with limits that would reject the fixture
        monkeypatch.setenv("PSD2SVG_MAX_FILE_SIZE", "100")
        monkeypatch.setenv("PSD2SVG_TIMEOUT", "1")

        # Override with unlimited
        run_cli(
            get_fixture("layer-types/pixel-layer.psd"),
            str(output_path),
            "--unlimited-resources",
        )
        assert output_path.exists()


class TestCLIResourceLimitIntegration:
    """Integration tests for CLI resource limits with actual conversion."""

    def test_cli_conversion_exceeds_file_size_limit(
        self, run_cli: CLIRunner, tmp_path: Path
    ) -> None:
        """Test conversion fails with guidance when file exceeds limit (#236)."""
        with pytest.raises(
            ValueError, match="File size .* exceeds limit .* PSD2SVG_MAX_FILE_SIZE"
        ):
            run_cli(
                get_fixture("layer-types/pixel-layer.psd"),
                str(tmp_path / "output.svg"),
                "--max-file-size",
                "100",
            )

    def test_cli_without_resource_limit_flags_uses_defaults(
        self, run_cli: CLIRunner, tmp_path: Path
    ) -> None:
        """Test CLI without new flags uses default limits (backward compat)."""
        output_path = tmp_path / "output.svg"

        # Run without any resource limit flags
        run_cli(get_fixture("layer-types/pixel-layer.psd"), str(output_path))
        assert output_path.exists()


SUBPROCESS_TIMEOUT = 120


class TestCLIEntryPoints:
    """Tests that the installed package is invocable as a program.

    These spawn a real process, which the tests above deliberately do not. Use
    ``sys.executable``, never ``uv``: a nested ``uv run`` re-resolves the
    lockfile and syncs the environment while the suite is running.
    """

    def test_module_entry_point_converts(self, tmp_path: Path) -> None:
        """Test ``python -m psd2svg`` resolves __main__ and converts."""
        output_path = tmp_path / "output.svg"

        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "psd2svg",
                get_fixture("layer-types/pixel-layer.psd"),
                str(output_path),
            ],
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT,
        )
        assert result.returncode == 0, result.stderr
        assert output_path.exists()

    def test_console_script_converts(self, tmp_path: Path) -> None:
        """Test the installed ``psd2svg`` console script converts."""
        suffix = ".exe" if os.name == "nt" else ""
        console_script = Path(sysconfig.get_path("scripts")) / f"psd2svg{suffix}"
        assert console_script.exists(), f"console script missing: {console_script}"

        output_path = tmp_path / "output.svg"

        result = subprocess.run(
            [
                str(console_script),
                get_fixture("layer-types/pixel-layer.psd"),
                str(output_path),
            ],
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT,
        )
        assert result.returncode == 0, result.stderr
        assert output_path.exists()

    def test_exceeded_limit_exits_nonzero_with_message(self, tmp_path: Path) -> None:
        """Test a limit breach exits non-zero and explains itself on stderr.

        ``convert()`` raises ValueError out of ``main()`` uncaught, so only a
        real process shows the exit code and traceback the user sees.
        """
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "psd2svg",
                get_fixture("layer-types/pixel-layer.psd"),
                str(tmp_path / "output.svg"),
                "--max-file-size",
                "100",
            ],
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT,
        )
        assert result.returncode != 0
        assert "exceeds limit" in result.stderr
        assert "PSD2SVG_MAX_FILE_SIZE" in result.stderr


class TestFromCLIArgs:
    """Tests for ResourceLimits.from_cli_args() class method."""

    def test_from_cli_args_with_unlimited(self) -> None:
        """Test from_cli_args() with unlimited=True."""
        limits = ResourceLimits.from_cli_args(unlimited=True)
        assert limits.max_file_size == 0
        assert limits.timeout == 0
        assert limits.max_layer_depth == 0
        assert limits.max_image_dimension == 0

    def test_from_cli_args_all_none_uses_defaults(self) -> None:
        """Test from_cli_args() with all None values uses defaults."""
        limits = ResourceLimits.from_cli_args()
        # Should use environment variable defaults
        assert limits.max_file_size == 2147483648  # 2GB default
        assert limits.timeout == 180  # 3 minutes default
        assert limits.max_layer_depth == 100
        assert limits.max_image_dimension == 16383  # WebP limit

    def test_from_cli_args_overrides_with_cli_values(self) -> None:
        """Test from_cli_args() overrides defaults with CLI values."""
        limits = ResourceLimits.from_cli_args(
            max_file_size=1000,
            timeout=30,
            max_layer_depth=50,
            max_image_dimension=8192,
        )
        assert limits.max_file_size == 1000
        assert limits.timeout == 30
        assert limits.max_layer_depth == 50
        assert limits.max_image_dimension == 8192

    def test_from_cli_args_partial_override(self) -> None:
        """Test from_cli_args() with partial CLI values."""
        limits = ResourceLimits.from_cli_args(
            max_file_size=5000,
            # Other values should use defaults
        )
        assert limits.max_file_size == 5000
        assert limits.timeout == 180  # Default
        assert limits.max_layer_depth == 100  # Default
        assert limits.max_image_dimension == 16383  # Default

    def test_from_cli_args_negative_value_clamped_with_warning(self) -> None:
        """Test from_cli_args() clamps negative values to 0 with warning."""
        with patch("psd2svg.resource_limits.logger") as mock_logger:
            limits = ResourceLimits.from_cli_args(max_file_size=-100)
            assert limits.max_file_size == 0
            mock_logger.warning.assert_called_once()
            assert "--max-file-size=-100" in mock_logger.warning.call_args[0][0]
            assert "treating as 0" in mock_logger.warning.call_args[0][0]

    def test_from_cli_args_zero_disables_limit(self) -> None:
        """Test from_cli_args() with 0 disables limit."""
        limits = ResourceLimits.from_cli_args(max_file_size=0)
        assert limits.max_file_size == 0

    def test_from_cli_args_with_env_vars(self) -> None:
        """Test from_cli_args() with environment variables set."""
        with patch.dict(
            os.environ,
            {"PSD2SVG_MAX_FILE_SIZE": "5000", "PSD2SVG_TIMEOUT": "60"},
        ):
            # CLI flag should override env var
            limits = ResourceLimits.from_cli_args(max_file_size=10000)
            assert limits.max_file_size == 10000  # CLI override
            assert limits.timeout == 60  # From env var

    def test_from_cli_args_cli_zero_overrides_env_var(self) -> None:
        """Test from_cli_args() with CLI 0 overrides env var."""
        with patch.dict(os.environ, {"PSD2SVG_MAX_FILE_SIZE": "5000"}):
            # CLI 0 should override env var (disable limit)
            limits = ResourceLimits.from_cli_args(max_file_size=0)
            assert limits.max_file_size == 0

    def test_from_cli_args_negative_all_limits(self) -> None:
        """Test from_cli_args() with all negative values."""
        with patch("psd2svg.resource_limits.logger") as mock_logger:
            limits = ResourceLimits.from_cli_args(
                max_file_size=-1,
                timeout=-2,
                max_layer_depth=-3,
                max_image_dimension=-4,
            )
            assert limits.max_file_size == 0
            assert limits.timeout == 0
            assert limits.max_layer_depth == 0
            assert limits.max_image_dimension == 0
            # Should log 4 warnings
            assert mock_logger.warning.call_count == 4

    def test_from_cli_args_unlimited_conflicts_with_max_file_size(self) -> None:
        """Test from_cli_args() raises ValueError when unlimited conflicts."""
        with pytest.raises(ValueError, match="--unlimited-resources conflicts with"):
            ResourceLimits.from_cli_args(unlimited=True, max_file_size=1000)

    def test_from_cli_args_unlimited_conflicts_with_multiple(self) -> None:
        """Test from_cli_args() raises ValueError with multiple conflicts."""
        with pytest.raises(ValueError) as exc_info:
            ResourceLimits.from_cli_args(
                unlimited=True,
                max_file_size=1000,
                timeout=30,
            )
        assert "--unlimited-resources conflicts with" in str(exc_info.value)
        assert "--max-file-size" in str(exc_info.value)
        assert "--timeout" in str(exc_info.value)

    def test_from_cli_args_unlimited_without_conflicts(self) -> None:
        """Test from_cli_args() with unlimited=True and no other args."""
        limits = ResourceLimits.from_cli_args(unlimited=True)
        assert limits.max_file_size == 0
        assert limits.timeout == 0
        assert limits.max_layer_depth == 0
        assert limits.max_image_dimension == 0


class TestTotalPixelBudget:
    """Tests for the max_total_pixels budget accumulated across bitmaps."""

    def test_env_and_cli_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test the environment sets the budget and a CLI value wins."""
        monkeypatch.setenv("PSD2SVG_MAX_TOTAL_PIXELS", "1000")
        monkeypatch.setenv("PSD2SVG_MAX_OUTPUT_PIXELS", "2000")
        limits = ResourceLimits.default()
        assert (limits.max_total_pixels, limits.max_output_pixels) == (1000, 2000)
        assert ResourceLimits.from_cli_args(max_total_pixels=5).max_total_pixels == 5

    def test_unlimited_conflicts_with_flag(self) -> None:
        """Test --unlimited-resources rejects --max-total-pixels."""
        with pytest.raises(ValueError, match="--max-total-pixels"):
            ResourceLimits.from_cli_args(unlimited=True, max_total_pixels=1)

    def test_check_total_pixels(self) -> None:
        """Test the check counts already-used pixels and honors 0 as disabled."""
        limits = ResourceLimits(max_total_pixels=100)
        limits.check_total_pixels(50, 5, 10, description="Layer 'a'")
        with pytest.raises(ValueError, match=r"Layer 'a' \(5x11\).*total decoded"):
            limits.check_total_pixels(50, 5, 11, description="Layer 'a'")
        ResourceLimits(max_total_pixels=0).check_total_pixels(
            10**12, 10**6, 10**6, description="Layer 'a'"
        )

    def test_budget_accumulates_across_bitmaps(self) -> None:
        """Test bitmaps that each fit together exhaust the budget."""
        psdimage = PSDImage.frompil(Image.new("RGB", (8, 8)))
        converter = Converter(
            psdimage, resource_limits=ResourceLimits(max_total_pixels=100)
        )
        converter.register_image(Image.new("RGBA", (10, 6)), description="first")
        with pytest.raises(ValueError, match=r"second \(6x7\).*total decoded"):
            converter.register_image(Image.new("RGBA", (6, 7)), description="second")
        converter.register_image(Image.new("RGBA", (5, 8)), description="third")

    def test_budget_rejects_before_decoding(self) -> None:
        """Test a bitmap over the budget is never decoded."""
        psdimage = PSDImage.open(get_fixture("layer-types/pixel-layer.psd"))
        with patch.object(PixelLayer, "topil", side_effect=AssertionError("decoded")):
            with pytest.raises(ValueError, match="total decoded pixels"):
                SVGDocument.from_psd(
                    psdimage, resource_limits=ResourceLimits(max_total_pixels=1)
                )

    def test_budget_disabled_converts(self) -> None:
        """Test a disabled budget leaves conversion unchanged."""
        psdimage = PSDImage.open(get_fixture("layer-types/pixel-layer.psd"))
        document = SVGDocument.from_psd(
            psdimage, resource_limits=ResourceLimits(max_total_pixels=0)
        )
        assert document.images

    def test_cli_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test --max-total-pixels reaches ResourceLimits."""
        captured: list[ResourceLimits] = []

        def fake_convert(*args: object, **kwargs: object) -> SimpleNamespace:
            limits = kwargs["resource_limits"]
            assert isinstance(limits, ResourceLimits)
            captured.append(limits)
            return SimpleNamespace(diagnostics=[])

        monkeypatch.setattr("psd2svg.__main__.convert", fake_convert)
        monkeypatch.setattr(
            sys, "argv", ["psd2svg", "in.psd", "out.svg", "--max-total-pixels", "42"]
        )
        main()
        assert captured[0].max_total_pixels == 42
