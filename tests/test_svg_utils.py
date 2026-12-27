"""Tests for SVG utility functions."""

import io
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import SupportsFloat

import numpy
import pytest
from psd_tools.psd.descriptor import Bool, Double, Integer, LargeInteger, UnitFloat
from psd_tools.terminology import Unit

from psd2svg import svg_utils


class TestNum2Str:
    """Test the num2str function for number formatting."""

    def test_boolean_true(self) -> None:
        """Test that boolean True converts to 'true'."""
        assert svg_utils.num2str(True) == "true"

    def test_boolean_false(self) -> None:
        """Test that boolean False converts to 'false'."""
        assert svg_utils.num2str(False) == "false"

    def test_integer(self) -> None:
        """Test that integers are converted to strings."""
        assert svg_utils.num2str(42) == "42"
        assert svg_utils.num2str(0) == "0"
        assert svg_utils.num2str(-100) == "-100"

    def test_integer_like_float(self) -> None:
        """Test that floats with integer values are formatted as integers."""
        assert svg_utils.num2str(1.0) == "1"
        assert svg_utils.num2str(100.0) == "100"
        assert svg_utils.num2str(-5.0) == "-5"

    def test_float_default_precision(self) -> None:
        """Test float formatting with default precision (2 digits)."""
        assert svg_utils.num2str(0.5) == "0.5"
        assert svg_utils.num2str(0.12) == "0.12"
        assert svg_utils.num2str(0.123) == "0.12"  # Rounded to 2 digits

    def test_float_trailing_zeros_removed(self) -> None:
        """Test that trailing zeros are removed."""
        assert svg_utils.num2str(0.10) == "0.1"
        assert svg_utils.num2str(1.50) == "1.5"
        assert svg_utils.num2str(0.100) == "0.1"

    def test_float_custom_precision(self) -> None:
        """Test float formatting with custom digit precision."""
        assert svg_utils.num2str(0.123456, digit=4) == "0.1235"  # Rounded
        assert svg_utils.num2str(0.123456, digit=6) == "0.123456"
        assert svg_utils.num2str(0.123456, digit=1) == "0.1"

    def test_no_scientific_notation_very_small(self) -> None:
        """Test that very small numbers don't use scientific notation."""
        # These would be 1e-05, 1e-06, etc. with 'g' format
        assert svg_utils.num2str(0.00001, digit=5) == "0.00001"
        assert svg_utils.num2str(0.000001, digit=6) == "0.000001"
        assert svg_utils.num2str(0.0000001, digit=7) == "0.0000001"

    def test_no_scientific_notation_very_large(self) -> None:
        """Test that large numbers don't use scientific notation."""
        assert svg_utils.num2str(1000000.0, digit=2) == "1000000"
        assert svg_utils.num2str(999999.99, digit=2) == "999999.99"
        assert svg_utils.num2str(123456.789, digit=3) == "123456.789"

    def test_negative_numbers(self) -> None:
        """Test formatting of negative numbers."""
        assert svg_utils.num2str(-0.5) == "-0.5"
        assert svg_utils.num2str(-0.123, digit=2) == "-0.12"
        assert svg_utils.num2str(-1.0) == "-1"

    def test_zero_variations(self) -> None:
        """Test various representations of zero."""
        assert svg_utils.num2str(0) == "0"
        assert svg_utils.num2str(0.0) == "0"
        assert svg_utils.num2str(-0.0) == "0"
        assert svg_utils.num2str(0.00, digit=4) == "0"

    def test_sign_preservation_on_small_negative(self) -> None:
        """Test that negative sign is preserved, even for very small values."""
        result = svg_utils.num2str(-0.00001, digit=5)
        assert result == "-0.00001"
        assert result[0] == "-"

    def test_rounding_behavior(self) -> None:
        """Test that rounding works correctly at boundaries."""
        assert svg_utils.num2str(0.125, digit=2) == "0.12"  # Rounds down
        assert svg_utils.num2str(0.126, digit=2) == "0.13"  # Rounds up
        assert svg_utils.num2str(0.995, digit=2) == "0.99"  # Truncated at 2 digits
        assert svg_utils.num2str(0.999, digit=2) == "1"  # Rounds to integer

    def test_invalid_type_raises_error(self) -> None:
        """Test that unsupported types raise ValueError."""
        with pytest.raises(ValueError, match="Unsupported type"):
            svg_utils.num2str("string")  # type: ignore
        with pytest.raises(ValueError, match="Unsupported type"):
            svg_utils.num2str([1, 2, 3])  # type: ignore

    def test_numeric_string_is_still_rejected(self) -> None:
        """A string that happens to be numeric is not a number."""
        with pytest.raises(ValueError, match="Unsupported type"):
            svg_utils.num2str("1.5")  # type: ignore

    @pytest.mark.parametrize(
        "value, expected",
        [
            (Double(12.0), "12"),
            (Double(12.3456789), "12.35"),
            (Double(-0.5), "-0.5"),
            (Integer(3), "3"),
            (UnitFloat(unit=Unit.Percent, value=50.0), "50"),
            # No converter path passes a wrapper to num2str today; this
            # guards the documented __float__ contract, not a live shape.
            (UnitFloat(unit=Unit.Points, value=1.0 / 3.0), "0.33"),
        ],
    )
    def test_psd_tools_wrappers(self, value: SupportsFloat, expected: str) -> None:
        """psd-tools wraps descriptor numbers in types that subclass no primitive."""
        assert svg_utils.num2str(value) == expected

    def test_wrapper_honors_digit(self) -> None:
        """The digit argument applies to wrappers as it does to floats."""
        value = Double(0.123456)
        assert svg_utils.num2str(value, digit=4) == "0.1235"
        assert svg_utils.num2str(value, digit=1) == "0.1"

    def test_large_integer_wrapper_keeps_precision(self) -> None:
        """Integer wrappers format through int, so large values stay exact."""
        value = 2**60 + 1
        assert svg_utils.num2str(LargeInteger(value)) == str(value)

    def test_wrapper_with_unit(self) -> None:
        """The unit comes from the caller, never from a UnitFloat."""
        value = UnitFloat(unit=Unit.Percent, value=50.0)
        assert svg_utils.num2str_with_unit(value, "px") == "50px"

    def test_boolean_wrapper_formats_as_a_number(self) -> None:
        """psd-tools Bool is a NumericElement, so it formats as 1 rather than true.

        Nothing passes one today. This pins the behavior, which is still better
        than the "True" that string formatting produced before.
        """
        assert svg_utils.num2str(Bool(True)) == "1"
        assert svg_utils.num2str(Bool(False)) == "0"

    def test_unconvertible_number_raises_value_error(self) -> None:
        """A value that claims __float__ but fails to convert still raises."""

        class Bad:
            def __float__(self) -> float:
                raise TypeError("not really a number")

        with pytest.raises(ValueError, match="Unsupported type"):
            svg_utils.num2str(Bad())

    def test_unindexable_number_raises_value_error(self) -> None:
        """The __index__ fast path translates its errors too.

        A multi-element array exposes both protocols but can satisfy neither.
        """
        with pytest.raises(ValueError, match="Unsupported type"):
            svg_utils.num2str(numpy.array([1.5, 2.5]))


class TestSeq2Str:
    """Test the seq2str function for sequence formatting."""

    def test_empty_sequence(self) -> None:
        """Test that empty sequences produce empty strings."""
        assert svg_utils.seq2str([]) == ""

    def test_single_element(self) -> None:
        """Test formatting of single-element sequences."""
        assert svg_utils.seq2str([42]) == "42"
        assert svg_utils.seq2str([0.5]) == "0.5"
        assert svg_utils.seq2str([True]) == "true"

    def test_multiple_integers(self) -> None:
        """Test formatting of integer sequences."""
        assert svg_utils.seq2str([1, 2, 3]) == "1,2,3"
        assert svg_utils.seq2str([10, 20, 30, 40]) == "10,20,30,40"

    def test_multiple_floats(self) -> None:
        """Test formatting of float sequences."""
        assert svg_utils.seq2str([0.5, 1.5, 2.5]) == "0.5,1.5,2.5"
        assert svg_utils.seq2str([0.1, 0.2, 0.3]) == "0.1,0.2,0.3"

    def test_mixed_types(self) -> None:
        """Test formatting of sequences with mixed types."""
        assert svg_utils.seq2str([1, 0.5, 2]) == "1,0.5,2"
        assert svg_utils.seq2str([True, 0, 1.0]) == "true,0,1"

    def test_custom_separator(self) -> None:
        """Test formatting with custom separators."""
        assert svg_utils.seq2str([1, 2, 3], sep=" ") == "1 2 3"
        assert svg_utils.seq2str([0.5, 1.5], sep=";") == "0.5;1.5"
        assert svg_utils.seq2str([10, 20], sep=" , ") == "10 , 20"

    def test_custom_precision(self) -> None:
        """Test formatting with custom digit precision."""
        assert svg_utils.seq2str([0.123456, 0.789012], digit=4) == "0.1235,0.789"
        assert svg_utils.seq2str([0.1, 0.2, 0.3], digit=3) == "0.1,0.2,0.3"

    def test_custom_separator_and_precision(self) -> None:
        """Test formatting with both custom separator and precision."""
        assert svg_utils.seq2str([0.123, 0.456], sep=" ", digit=2) == "0.12 0.46"
        assert (
            svg_utils.seq2str([1.111, 2.222, 3.333], sep=",", digit=1) == "1.1,2.2,3.3"
        )

    def test_no_scientific_notation_in_sequence(self) -> None:
        """Test that no element in sequence uses scientific notation."""
        result = svg_utils.seq2str([0.00001, 0.00002, 0.00003], digit=5)
        assert result == "0.00001,0.00002,0.00003"
        assert "e" not in result.lower()  # No exponential notation

    def test_trailing_zeros_removed_in_sequence(self) -> None:
        """Test that trailing zeros are removed in sequences."""
        assert svg_utils.seq2str([1.0, 2.0, 3.0]) == "1,2,3"
        assert svg_utils.seq2str([0.10, 0.20, 0.30]) == "0.1,0.2,0.3"

    def test_matrix_transform_values(self) -> None:
        """Test formatting typical SVG matrix transform values."""
        # Typical matrix transform: a, b, c, d, e, f
        matrix = [1.0, 0.0, 0.0, 1.0, 100.5, 200.75]
        assert svg_utils.seq2str(matrix, sep=" ", digit=4) == "1 0 0 1 100.5 200.75"

    def test_coordinate_pairs(self) -> None:
        """Test formatting coordinate pairs as used in SVG."""
        coords = [10.5, 20.75, 30.25, 40.125]
        assert svg_utils.seq2str(coords, sep=" ", digit=3) == "10.5 20.75 30.25 40.125"

    def test_tuple_input(self) -> None:
        """Test that tuples work as well as lists."""
        assert svg_utils.seq2str((1, 2, 3)) == "1,2,3"
        assert svg_utils.seq2str((0.5, 1.5), sep=" ") == "0.5 1.5"

    def test_psd_tools_wrappers(self) -> None:
        """Wrappers format the same as the plain numbers they wrap."""
        values: list[SupportsFloat] = [
            Double(1.0),
            Integer(2),
            UnitFloat(unit=Unit.Pixels, value=3.5),
        ]
        assert svg_utils.seq2str(values) == "1,2,3.5"
        assert svg_utils.seq2str([Double(0.123456), 1]) == "0.12,1"


class TestSetAttribute:
    """Test the set_attribute function for attribute formatting."""

    def test_plain_numbers(self) -> None:
        """Numbers are formatted by num2str."""
        node = ET.Element("rect")
        svg_utils.set_attribute(node, "x", 12.0)
        svg_utils.set_attribute(node, "y", 12.3456789)
        svg_utils.set_attribute(node, "width", 5)
        assert node.get("x") == "12"
        assert node.get("y") == "12.35"
        assert node.get("width") == "5"

    @pytest.mark.parametrize(
        "wrapped, plain",
        [
            (Double(12.0), 12.0),
            (Double(12.3456789), 12.3456789),
            (Integer(3), 3.0),
            (UnitFloat(unit=Unit.Points, value=1.0 / 3.0), 1.0 / 3.0),
        ],
    )
    def test_wrapper_matches_plain_float(
        self, wrapped: SupportsFloat, plain: float
    ) -> None:
        """A wrapper is formatted identically to the float it wraps.

        Wrappers used to miss the numeric branch and fall through to str(),
        which skipped both the integer collapse and the digit rounding.
        """
        node = ET.Element("rect")
        svg_utils.set_attribute(node, "wrapped", wrapped)
        svg_utils.set_attribute(node, "plain", plain)
        assert node.get("wrapped") == node.get("plain")

    def test_list_of_wrappers(self) -> None:
        """A list of wrappers takes the sequence branch."""
        node = ET.Element("path")
        svg_utils.set_attribute(node, "stroke-dasharray", [Double(4.0), Double(2.5)])
        assert node.get("stroke-dasharray") == "4,2.5"

    def test_strings_and_lists_are_unchanged(self) -> None:
        """Non-numeric values keep going through str()."""
        node = ET.Element("rect")
        svg_utils.set_attribute(node, "fill", "none")
        svg_utils.set_attribute(node, "class", ["a", "b"])
        svg_utils.set_attribute(node, "missing", None)
        assert node.get("fill") == "none"
        assert node.get("class") == "['a', 'b']"
        assert node.get("missing") == "None"

    def test_booleans(self) -> None:
        """Python bools still format as SVG keywords."""
        node = ET.Element("rect")
        svg_utils.set_attribute(node, "flag", True)
        assert node.get("flag") == "true"


class TestStyleDeclarations:
    """Test set_style/remove_style and the presentation-property dispatch."""

    def test_set_style_creates_and_replaces(self) -> None:
        """A property is created once and then replaced in place."""
        node = ET.Element("span")
        svg_utils.set_style(node, "font-weight", 700)
        assert node.get("style") == "font-weight: 700"
        svg_utils.set_style(node, "font-style", "italic")
        assert node.get("style") == "font-weight: 700; font-style: italic"
        svg_utils.set_style(node, "font-weight", 900)
        assert node.get("style") == "font-weight: 900; font-style: italic"

    def test_set_style_keeps_similar_property_names(self) -> None:
        """A property is matched whole, not as a prefix of another one."""
        node = ET.Element("span")
        node.set("style", "font: 12px serif; font-weight: 700")
        svg_utils.set_style(node, "font", "16px serif")
        assert node.get("style") == "font: 16px serif; font-weight: 700"

    def test_remove_style_drops_the_emptied_attribute(self) -> None:
        """Removing the last declaration removes the style attribute itself."""
        node = ET.Element("span")
        node.set("style", "font-family: 'Arial'; font-weight: 700")
        svg_utils.remove_style(node, "font-weight")
        assert node.get("style") == "font-family: 'Arial'"
        svg_utils.remove_style(node, "font-family")
        assert "style" not in node.attrib

    def test_set_style_drops_overriding_duplicates(self) -> None:
        """A later duplicate would override the value being set, so it goes."""
        node = ET.Element("span")
        node.set("style", "font-weight: 400; color: red; font-weight: 900")
        svg_utils.set_style(node, "font-weight", 700)
        assert node.get("style") == "font-weight: 700; color: red"

    def test_remove_style_drops_every_duplicate(self) -> None:
        """Removal leaves no declaration of the property behind."""
        node = ET.Element("span")
        node.set("style", "font-weight: 400; color: red; font-weight: 900")
        svg_utils.remove_style(node, "font-weight")
        assert node.get("style") == "color: red"

    def test_property_names_are_case_insensitive(self) -> None:
        """CSS property names do not carry case, so neither does the matching."""
        node = ET.Element("span")
        node.set("style", "FONT-WEIGHT: 400")
        svg_utils.set_style(node, "font-weight", 700)
        assert node.get("style") == "font-weight: 700"
        svg_utils.remove_style(node, "Font-Weight")
        assert "style" not in node.attrib

    def test_remove_style_ignores_absent_property(self) -> None:
        """An unrelated style attribute is left untouched."""
        node = ET.Element("span")
        node.set("style", "font-family: 'Arial'")
        svg_utils.remove_style(node, "font-weight")
        assert node.get("style") == "font-family: 'Arial'"

    def test_presentation_property_dispatches_on_namespace(self) -> None:
        """SVG nodes take attributes, XHTML nodes take CSS (issue #376)."""
        tspan = ET.Element("tspan")
        span = svg_utils.create_xhtml_node("span")

        svg_utils.set_presentation_property(tspan, "font-weight", 700)
        svg_utils.set_presentation_property(span, "font-weight", 700)
        assert tspan.get("font-weight") == "700"
        assert "font-weight" not in span.attrib
        assert span.get("style") == "font-weight: 700"

        svg_utils.remove_presentation_property(tspan, "font-weight")
        svg_utils.remove_presentation_property(span, "font-weight")
        assert "font-weight" not in tspan.attrib
        assert "style" not in span.attrib

    def test_set_presentation_property_drops_competing_svg_style(self) -> None:
        """A style declaration would outrank the attribute on SVG (issue #382)."""
        tspan = ET.Element("tspan")
        tspan.set("style", "font-weight: 900; fill: red")
        svg_utils.set_presentation_property(tspan, "font-weight", 700)
        assert tspan.get("font-weight") == "700"
        assert tspan.get("style") == "fill: red"

    def test_remove_presentation_property_clears_svg_style(self) -> None:
        """Removal on SVG covers both the attribute and the style (issue #382)."""
        tspan = ET.Element("tspan")
        tspan.set("font-weight", "700")
        tspan.set("style", "font-weight: 900; fill: red")
        svg_utils.remove_presentation_property(tspan, "font-weight")
        assert "font-weight" not in tspan.attrib
        assert tspan.get("style") == "fill: red"

        tspan.set("style", "font-weight: 900")
        svg_utils.remove_presentation_property(tspan, "font-weight")
        assert "style" not in tspan.attrib


class TestSvgFormatting:
    """Integration tests for SVG-specific formatting scenarios."""

    def test_transform_translate(self) -> None:
        """Test formatting for SVG translate transform."""
        # translate(x, y)
        coords = (100.5, 200.75)
        assert svg_utils.seq2str(coords, sep=" ", digit=4) == "100.5 200.75"

    def test_transform_scale(self) -> None:
        """Test formatting for SVG scale transform."""
        # scale(sx, sy) - common case for gradient transforms
        scale = [0.5, 1.0]
        assert svg_utils.seq2str(scale, sep=" ", digit=4) == "0.5 1"

    def test_transform_matrix(self) -> None:
        """Test formatting for SVG matrix transform."""
        # matrix(a b c d e f)
        matrix = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
        result = svg_utils.seq2str(matrix, sep=" ", digit=4)
        assert result == "1 0 0 1 0 0"
        # Ensure no scientific notation
        assert "e" not in result.lower()

    def test_opacity_values(self) -> None:
        """Test formatting for SVG opacity values."""
        # Opacity should be between 0 and 1
        assert svg_utils.num2str(0.5) == "0.5"
        assert svg_utils.num2str(0.75) == "0.75"
        assert svg_utils.num2str(1.0) == "1"
        assert svg_utils.num2str(0.0) == "0"

    def test_gradient_transform_with_very_small_scale(self) -> None:
        """Test that very small scale values don't produce scientific notation."""
        # This was the original bug - small values producing 1e-05
        small_scale = 0.00001
        result = svg_utils.num2str(small_scale, digit=5)
        assert result == "0.00001"
        assert "e" not in result.lower()
        assert "E" not in result

    def test_reference_point_coordinates(self) -> None:
        """Test formatting reference points for gradient transforms."""
        reference = (0.5, 0.5)
        assert svg_utils.seq2str(reference, sep=" ", digit=4) == "0.5 0.5"

        negative_reference = (-100.5, -200.75)
        assert (
            svg_utils.seq2str(negative_reference, sep=" ", digit=4) == "-100.5 -200.75"
        )


class TestMergeAttributeLessChildren:
    """Test the merge_attribute_less_children function."""

    def test_simple_attribute_less_children(self) -> None:
        """Test merging simple children without attributes."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(text, "tspan")
        tspan1.text = "Hello"
        tspan2 = ET.SubElement(text, "tspan")  # No attributes
        tspan2.text = " World"

        svg_utils.merge_attribute_less_children(text)

        # Both tspans should be merged into parent text
        assert len(text) == 0
        assert text.text == "Hello World"

    def test_preserve_order_with_styled_elements(self) -> None:
        """Test that text order is preserved when merging around styled elements."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(text, "tspan", attrib={"font-weight": "700"})
        tspan1.text = "Bold"
        tspan2 = ET.SubElement(text, "tspan")  # No attributes
        tspan2.text = " Regular"

        svg_utils.merge_attribute_less_children(text)

        # Should have one child (the bold tspan) with text after it
        assert len(text) == 1
        assert text[0].attrib.get("font-weight") == "700"
        assert text[0].text == "Bold"
        assert text[0].tail == " Regular"

    def test_nested_attribute_less_children(self) -> None:
        """Test merging nested children without attributes."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(text, "tspan", attrib={"x": "10"})
        tspan2 = ET.SubElement(tspan1, "tspan")  # No attributes, nested
        tspan2.text = "Nested text"

        svg_utils.merge_attribute_less_children(text)

        # Nested tspan should be merged into parent tspan
        assert len(text) == 1
        assert text[0].attrib.get("x") == "10"
        assert len(text[0]) == 0  # No children
        assert text[0].text == "Nested text"

    def test_multiple_attribute_less_between_styled(self) -> None:
        """Test multiple attribute-less children between styled elements."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(text, "tspan", attrib={"font-weight": "700"})
        tspan1.text = "Bold"
        tspan2 = ET.SubElement(text, "tspan")  # No attributes
        tspan2.text = " and "
        tspan3 = ET.SubElement(text, "tspan", attrib={"font-style": "italic"})
        tspan3.text = "italic"

        svg_utils.merge_attribute_less_children(text)

        # Should have two children (bold and italic) with text between them
        assert len(text) == 2
        assert text[0].attrib.get("font-weight") == "700"
        assert text[0].text == "Bold"
        assert text[0].tail == " and "
        assert text[1].attrib.get("font-style") == "italic"
        assert text[1].text == "italic"

    def test_all_children_have_attributes(self) -> None:
        """Test that nothing changes when all children have attributes."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(text, "tspan", attrib={"font-weight": "700"})
        tspan1.text = "Bold"
        tspan2 = ET.SubElement(text, "tspan", attrib={"font-style": "italic"})
        tspan2.text = "Italic"

        svg_utils.merge_attribute_less_children(text)

        # Nothing should change
        assert len(text) == 2
        assert text[0].attrib.get("font-weight") == "700"
        assert text[0].text == "Bold"
        assert text[1].attrib.get("font-style") == "italic"
        assert text[1].text == "Italic"

    def test_first_child_without_attributes(self) -> None:
        """Test merging when first child has no attributes."""

        text = ET.Element("text")
        text.text = "Start "
        tspan1 = ET.SubElement(text, "tspan")  # No attributes
        tspan1.text = "Middle"
        tspan2 = ET.SubElement(text, "tspan", attrib={"font-weight": "700"})
        tspan2.text = "End"

        svg_utils.merge_attribute_less_children(text)

        # First tspan should merge into parent text
        assert len(text) == 1
        assert text.text == "Start Middle"
        assert text[0].attrib.get("font-weight") == "700"
        assert text[0].text == "End"

    def test_tail_handling(self) -> None:
        """Test that tail text is properly preserved."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(text, "tspan", attrib={"font-weight": "700"})
        tspan1.text = "Bold"
        tspan2 = ET.SubElement(text, "tspan")  # No attributes
        tspan2.text = "Regular"
        tspan2.tail = " after"

        svg_utils.merge_attribute_less_children(text)

        # The tail should be preserved
        assert len(text) == 1
        assert text[0].tail == "Regular after"

    def test_empty_attribute_less_children(self) -> None:
        """Test merging children with no text content."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(text, "tspan", attrib={"x": "10"})
        tspan1.text = "Text"
        ET.SubElement(text, "tspan")  # No attributes, no text - will be removed
        tspan3 = ET.SubElement(text, "tspan", attrib={"y": "20"})
        tspan3.text = "More"

        svg_utils.merge_attribute_less_children(text)

        # Empty tspan should be removed
        assert len(text) == 2
        assert text[0].attrib.get("x") == "10"
        assert text[1].attrib.get("y") == "20"

    def test_deeply_nested_structure(self) -> None:
        """Test merging in deeply nested structures."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(text, "tspan", attrib={"x": "10"})
        tspan2 = ET.SubElement(tspan1, "tspan", attrib={"font-weight": "700"})
        tspan3 = ET.SubElement(tspan2, "tspan")  # No attributes
        tspan3.text = "Deep text"

        svg_utils.merge_attribute_less_children(text)

        # Should recursively merge from innermost to outermost
        assert len(text) == 1
        assert len(text[0]) == 1
        assert len(text[0][0]) == 0
        assert text[0][0].text == "Deep text"

    def test_complex_real_world_scenario(self) -> None:
        """Test a complex real-world SVG text structure."""

        # Simulate: <text>First <tspan font-weight="700">bold</tspan> then
        # <tspan>normal</tspan> end</text>
        text = ET.Element("text")
        text.text = "First "
        tspan1 = ET.SubElement(text, "tspan", attrib={"font-weight": "700"})
        tspan1.text = "bold"
        tspan1.tail = " then "
        tspan2 = ET.SubElement(text, "tspan")  # No attributes
        tspan2.text = "normal"
        tspan2.tail = " end"

        svg_utils.merge_attribute_less_children(text)

        # tspan2 should be merged, preserving all text
        assert len(text) == 1
        assert text.text == "First "
        assert text[0].text == "bold"
        assert text[0].tail == " then normal end"

    def test_attribute_less_child_with_nested_children(self) -> None:
        """Test that attribute-less children with nested elements are unwrapped.

        This is a regression test for a bug where attribute-less children
        would be merged even if they contained nested elements, causing
        those nested elements to be lost.

        Now it unwraps them: moves the nested children up to the parent level.
        """
        # Create: <text><tspan><tspan font-size="18">A</tspan><tspan
        # font-size="20">B</tspan></tspan></text>
        text = ET.Element("text")
        outer_tspan = ET.SubElement(text, "tspan")  # No attributes

        inner1 = ET.SubElement(outer_tspan, "tspan", attrib={"font-size": "18"})
        inner1.text = "A"

        inner2 = ET.SubElement(outer_tspan, "tspan", attrib={"font-size": "20"})
        inner2.text = "B"

        svg_utils.merge_attribute_less_children(text)

        # outer_tspan should be unwrapped - its children moved up to text
        assert len(text) == 2
        assert text[0].attrib.get("font-size") == "18"
        assert text[0].text == "A"
        assert text[1].attrib.get("font-size") == "20"
        assert text[1].text == "B"

    def test_mixed_attribute_less_with_nested(self) -> None:
        """Test mixed scenario: attribute-less children with nested elements."""
        # <text><tspan font-weight="700">Bold</tspan><tspan><tspan
        # font-size="18">Nested</tspan></tspan></text>
        text = ET.Element("text")

        tspan1 = ET.SubElement(text, "tspan", attrib={"font-weight": "700"})
        tspan1.text = "Bold"

        tspan2 = ET.SubElement(text, "tspan")  # No attributes
        inner = ET.SubElement(tspan2, "tspan", attrib={"font-size": "18"})
        inner.text = "Nested"

        svg_utils.merge_attribute_less_children(text)

        # tspan2 should be unwrapped - inner moved up to text level
        assert len(text) == 2
        assert text[0].text == "Bold"
        assert text[1].attrib.get("font-size") == "18"
        assert text[1].text == "Nested"


class TestMergeCommonChildAttributes:
    """Tests for merge_common_child_attributes utility function."""

    def test_simple_common_attributes(self) -> None:
        """Test merging common attributes from all children."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(text, "tspan", attrib={"fill": "red", "font-size": "12"})
        tspan1.text = "A"
        tspan2 = ET.SubElement(text, "tspan", attrib={"fill": "red", "font-size": "12"})
        tspan2.text = "B"

        svg_utils.merge_common_child_attributes(text)

        # Common attributes should be hoisted to parent
        assert text.attrib.get("fill") == "red"
        assert text.attrib.get("font-size") == "12"
        # Children should have attributes removed
        assert "fill" not in tspan1.attrib
        assert "font-size" not in tspan1.attrib
        assert "fill" not in tspan2.attrib
        assert "font-size" not in tspan2.attrib

    def test_partial_common_attributes(self) -> None:
        """Test that only truly common attributes are hoisted."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(text, "tspan", attrib={"fill": "red", "font-size": "12"})
        tspan1.text = "A"
        tspan2 = ET.SubElement(text, "tspan", attrib={"fill": "red", "font-size": "14"})
        tspan2.text = "B"

        svg_utils.merge_common_child_attributes(text)

        # Only fill is common, font-size differs
        assert text.attrib.get("fill") == "red"
        assert "font-size" not in text.attrib
        # Children should keep differing attributes
        assert "fill" not in tspan1.attrib
        assert tspan1.attrib.get("font-size") == "12"
        assert "fill" not in tspan2.attrib
        assert tspan2.attrib.get("font-size") == "14"

    def test_no_common_attributes(self) -> None:
        """Test when no attributes are common."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(text, "tspan", attrib={"fill": "red"})
        tspan1.text = "A"
        tspan2 = ET.SubElement(text, "tspan", attrib={"font-size": "12"})
        tspan2.text = "B"

        svg_utils.merge_common_child_attributes(text)

        # No common attributes, parent should be unchanged
        assert "fill" not in text.attrib
        assert "font-size" not in text.attrib
        # Children should keep their attributes
        assert tspan1.attrib.get("fill") == "red"
        assert tspan2.attrib.get("font-size") == "12"

    def test_excludes_parameter(self) -> None:
        """Test that excluded attributes are not hoisted."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(
            text, "tspan", attrib={"x": "10", "y": "20", "fill": "red"}
        )
        tspan1.text = "A"
        tspan2 = ET.SubElement(
            text, "tspan", attrib={"x": "30", "y": "20", "fill": "red"}
        )
        tspan2.text = "B"

        svg_utils.merge_common_child_attributes(text, excludes={"x", "y"})

        # fill should be hoisted, x and y should not
        assert text.attrib.get("fill") == "red"
        assert "x" not in text.attrib
        assert "y" not in text.attrib
        # Children should keep excluded attributes
        assert tspan1.attrib.get("x") == "10"
        assert tspan1.attrib.get("y") == "20"
        assert tspan2.attrib.get("x") == "30"
        assert tspan2.attrib.get("y") == "20"
        assert "fill" not in tspan1.attrib
        assert "fill" not in tspan2.attrib

    def test_recursive_processing(self) -> None:
        """Test that function processes nested children recursively."""

        text = ET.Element("text")
        g1 = ET.SubElement(text, "g")
        tspan1 = ET.SubElement(g1, "tspan", attrib={"fill": "red"})
        tspan1.text = "A"
        tspan2 = ET.SubElement(g1, "tspan", attrib={"fill": "red"})
        tspan2.text = "B"
        g2 = ET.SubElement(text, "g")
        tspan3 = ET.SubElement(g2, "tspan", attrib={"fill": "red"})
        tspan3.text = "C"

        svg_utils.merge_common_child_attributes(text)

        # Common attribute should be hoisted all the way to text
        # since all nested tspans have fill="red"
        assert text.attrib.get("fill") == "red"
        assert "fill" not in g1.attrib
        assert "fill" not in g2.attrib
        assert "fill" not in tspan1.attrib
        assert "fill" not in tspan2.attrib
        assert "fill" not in tspan3.attrib

    def test_empty_element(self) -> None:
        """Test with element that has no children."""

        text = ET.Element("text")
        text.text = "No children"

        # Should not raise an error
        svg_utils.merge_common_child_attributes(text)

        assert text.text == "No children"
        assert len(text.attrib) == 0

    def test_single_child(self) -> None:
        """Test with element that has only one child."""

        text = ET.Element("text")
        tspan = ET.SubElement(text, "tspan", attrib={"fill": "red"})
        tspan.text = "Only child"

        svg_utils.merge_common_child_attributes(text)

        # Single child's attributes should be hoisted
        assert text.attrib.get("fill") == "red"
        assert "fill" not in tspan.attrib


class TestMergeConsecutiveSiblings:
    """Tests for merge_consecutive_siblings utility function."""

    @pytest.mark.parametrize("attribute", ["x", "y", "dx", "dy"])
    @pytest.mark.parametrize("value", ["-10", "0", "10", "10 20"])
    def test_preserve_positioned_siblings(self, attribute: str, value: str) -> None:
        """Identical positions apply at each span boundary, not just once."""
        text = ET.fromstring(
            f'<text><tspan {attribute}="{value}">AB</tspan>'
            f'<tspan {attribute}="{value}">CD</tspan></text>'
        )
        original = ET.tostring(text)

        svg_utils.merge_consecutive_siblings(text)

        assert ET.tostring(text) == original

    @pytest.mark.parametrize("attribute", ["x", "y", "dx", "dy"])
    def test_positioned_siblings_survive_merge_pipeline(self, attribute: str) -> None:
        """The position-aware pass must receive both original adjustments."""
        text = ET.fromstring(
            f'<text><tspan {attribute}="-3.92">0</tspan>'
            f'<tspan {attribute}="-3.92">0</tspan></text>'
        )

        svg_utils.merge_consecutive_siblings(text)
        svg_utils.merge_offset_siblings(text)

        assert len(text) == 1
        assert text[0].text == "00"
        assert text[0].get(attribute) == "-3.92 -3.92"

    @pytest.mark.parametrize("attribute", ["x", "y", "dx", "dy"])
    @pytest.mark.parametrize("value", ["10 20", "10,20", "10, 20"])
    @pytest.mark.parametrize("second_value", ["10 20", "30"])
    def test_coordinate_lists_survive_merge_pipeline(
        self, attribute: str, value: str, second_value: str
    ) -> None:
        """Existing coordinate lists must stay intact through both merge passes."""
        text = ET.fromstring(
            f'<text><tspan {attribute}="{value}">AB</tspan>'
            f'<tspan {attribute}="{second_value}">CD</tspan></text>'
        )
        original = ET.tostring(text)

        svg_utils.merge_consecutive_siblings(text)
        svg_utils.merge_offset_siblings(text)

        assert ET.tostring(text) == original

    def test_merge_identical_consecutive_tspans(self) -> None:
        """Test merging consecutive tspans with identical attributes."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(
            text, "tspan", attrib={"font-size": "18", "letter-spacing": "0.72"}
        )
        tspan1.text = "す"
        tspan2 = ET.SubElement(
            text, "tspan", attrib={"font-size": "18", "letter-spacing": "0.72"}
        )
        tspan2.text = "だ"
        tspan3 = ET.SubElement(
            text, "tspan", attrib={"font-size": "18", "letter-spacing": "0.72"}
        )
        tspan3.text = "け"

        svg_utils.merge_consecutive_siblings(text)

        # Should merge into single tspan
        assert len(text) == 1
        assert text[0].text == "すだけ"
        assert text[0].attrib["font-size"] == "18"
        assert text[0].attrib["letter-spacing"] == "0.72"

    def test_merge_stops_at_different_attributes(self) -> None:
        """Test that merging stops when attributes differ."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(
            text,
            "tspan",
            attrib={
                "font-size": "18",
                "baseline-shift": "-0.36",
                "letter-spacing": "0.72",
            },
        )
        tspan1.text = "さ"
        tspan2 = ET.SubElement(
            text, "tspan", attrib={"font-size": "18", "letter-spacing": "0.72"}
        )
        tspan2.text = "す"
        tspan3 = ET.SubElement(
            text, "tspan", attrib={"font-size": "18", "letter-spacing": "0.72"}
        )
        tspan3.text = "だ"
        tspan4 = ET.SubElement(
            text,
            "tspan",
            attrib={
                "font-size": "20.85",
                "baseline-shift": "-0.36",
                "letter-spacing": "0.83",
            },
        )
        tspan4.text = "！"

        svg_utils.merge_consecutive_siblings(text)

        # Should have 3 tspans: "さ", "すだ", "！"
        assert len(text) == 3
        assert text[0].text == "さ"
        assert text[0].attrib["baseline-shift"] == "-0.36"
        assert text[1].text == "すだ"
        assert "baseline-shift" not in text[1].attrib
        assert text[2].text == "！"
        assert text[2].attrib["font-size"] == "20.85"

    def test_merge_removes_empty_tspans(self) -> None:
        """Test that empty tspans (no text or tail) are removed."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(
            text, "tspan", attrib={"font-size": "18", "letter-spacing": "0.72"}
        )
        tspan1.text = "text"
        tspan2 = ET.SubElement(
            text, "tspan", attrib={"font-size": "18", "letter-spacing": "0.72"}
        )
        tspan2.text = None  # Empty
        tspan3 = ET.SubElement(
            text, "tspan", attrib={"font-size": "18", "letter-spacing": "0.72"}
        )
        tspan3.text = None  # Empty

        svg_utils.merge_consecutive_siblings(text)

        # All should merge, and since only first has text, result is just "text"
        assert len(text) == 1
        assert text[0].text == "text"

    def test_merge_preserves_tail(self) -> None:
        """Test that the tail of the last element is preserved."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(text, "tspan", attrib={"font-size": "18"})
        tspan1.text = "A"
        tspan2 = ET.SubElement(text, "tspan", attrib={"font-size": "18"})
        tspan2.text = "B"
        tspan2.tail = " after"

        svg_utils.merge_consecutive_siblings(text)

        # Should merge and preserve tail
        assert len(text) == 1
        assert text[0].text == "AB"
        assert text[0].tail == " after"

    def test_no_merge_with_children(self) -> None:
        """Test that elements with children are not merged."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(text, "tspan", attrib={"font-size": "18"})
        tspan1.text = "A"
        tspan2 = ET.SubElement(text, "tspan", attrib={"font-size": "18"})
        # tspan2 has a child
        child = ET.SubElement(tspan2, "tspan")
        child.text = "B"
        tspan3 = ET.SubElement(text, "tspan", attrib={"font-size": "18"})
        tspan3.text = "C"

        svg_utils.merge_consecutive_siblings(text)

        # tspan1 should not merge with tspan2 (has children)
        # tspan2 should not merge with tspan3 (has children)
        assert len(text) == 3

    def test_merge_different_tags(self) -> None:
        """Test that elements with different tags are not merged."""

        g = ET.Element("g")
        ET.SubElement(g, "rect", attrib={"fill": "red"})
        ET.SubElement(g, "circle", attrib={"fill": "red"})
        ET.SubElement(g, "rect", attrib={"fill": "red"})

        svg_utils.merge_consecutive_siblings(g)

        # Different tags should not merge
        assert len(g) == 3

    def test_recursive_processing(self) -> None:
        """Test that function processes nested children recursively."""

        text = ET.Element("text")
        g = ET.SubElement(text, "g")
        tspan1 = ET.SubElement(g, "tspan", attrib={"fill": "red"})
        tspan1.text = "A"
        tspan2 = ET.SubElement(g, "tspan", attrib={"fill": "red"})
        tspan2.text = "B"

        svg_utils.merge_consecutive_siblings(text)

        # Should merge nested tspans
        assert len(text) == 1  # g
        assert len(g) == 1  # merged tspan
        assert g[0].text == "AB"

    def test_empty_element(self) -> None:
        """Test with element that has no children."""

        text = ET.Element("text")
        text.text = "No children"

        # Should not raise an error
        svg_utils.merge_consecutive_siblings(text)

        assert text.text == "No children"
        assert len(text) == 0

    def test_single_child(self) -> None:
        """Test with element that has only one child."""

        text = ET.Element("text")
        tspan = ET.SubElement(text, "tspan", attrib={"fill": "red"})
        tspan.text = "Only child"

        svg_utils.merge_consecutive_siblings(text)

        # Single child should not be modified
        assert len(text) == 1
        assert text[0].text == "Only child"


class TestMergeOffsetSiblings:
    """Tests for merge_offset_siblings utility function."""

    def test_merge_dx_into_list(self) -> None:
        """Consecutive tspans differing only in dx merge into a dx list."""
        text = ET.fromstring(
            '<text><tspan>a</tspan><tspan dx="0.1">b</tspan><tspan>c</tspan></text>'
        )

        svg_utils.merge_offset_siblings(text)

        assert len(text) == 1
        assert text[0].text == "abc"
        # Trailing zero for 'c' is trimmed (dx defaults to 0 past the list end).
        assert text[0].attrib["dx"] == "0 0.1"

    def test_merge_dy_into_list(self) -> None:
        """dy offsets are merged the same way as dx."""
        text = ET.fromstring(
            '<text><tspan>a</tspan><tspan dy="2">b</tspan>'
            '<tspan dy="3">c</tspan></text>'
        )

        svg_utils.merge_offset_siblings(text)

        assert len(text) == 1
        assert text[0].text == "abc"
        assert text[0].attrib["dy"] == "0 2 3"

    def test_multi_character_spans(self) -> None:
        """A dx applies only to the first char of a multi-character span."""
        text = ET.fromstring('<text><tspan>ab</tspan><tspan dx="-1">cd</tspan></text>')

        svg_utils.merge_offset_siblings(text)

        assert len(text) == 1
        assert text[0].text == "abcd"
        # Chars: a=0, b=0, c=-1, d=0(trimmed) -> "0 0 -1".
        assert text[0].attrib["dx"] == "0 0 -1"

    def test_first_span_keeps_absolute_position(self) -> None:
        """x/y on the first char and dx on the rest merge together."""
        text = ET.fromstring(
            '<text><tspan x="10" y="20">L</tspan>'
            '<tspan dx="-0.8">o</tspan><tspan dx="-3.2">r</tspan></text>'
        )

        svg_utils.merge_offset_siblings(text)

        assert len(text) == 1
        merged = text[0]
        assert merged.text == "Lor"
        assert merged.attrib["x"] == "10"
        assert merged.attrib["y"] == "20"
        assert merged.attrib["dx"] == "0 -0.8 -3.2"

    def test_no_merge_on_absolute_gap(self) -> None:
        """An internal unset x cannot be expressed as a list, so no merge."""
        text = ET.fromstring(
            '<text><tspan x="10">ab</tspan><tspan x="50">c</tspan></text>'
        )

        svg_utils.merge_offset_siblings(text)

        # 'b' would need an unset (natural-advance) x between the two set
        # values, which an SVG coordinate list cannot express.
        assert len(text) == 2

    def test_no_merge_different_style(self) -> None:
        """Spans differing in a non-positional attribute are not merged."""
        text = ET.fromstring(
            '<text><tspan fill="red" dx="1">a</tspan>'
            '<tspan fill="blue" dx="2">b</tspan></text>'
        )

        svg_utils.merge_offset_siblings(text)

        assert len(text) == 2

    def test_all_zero_dx_omitted(self) -> None:
        """Merging identical spans produces no positional attribute."""
        text = ET.fromstring("<text><tspan>a</tspan><tspan>b</tspan></text>")

        svg_utils.merge_offset_siblings(text)

        assert len(text) == 1
        assert text[0].text == "ab"
        assert "dx" not in text[0].attrib
        assert "dy" not in text[0].attrib

    def test_empty_span_with_offset_blocks_merge(self) -> None:
        """An empty span carrying a positional attribute is ambiguous."""
        text = ET.fromstring(
            '<text><tspan>a</tspan><tspan dx="1" /><tspan>b</tspan></text>'
        )

        svg_utils.merge_offset_siblings(text)

        # The empty span hosts no character, so the group cannot be merged.
        assert len(text) == 3

    def test_empty_span_without_offset_dropped(self) -> None:
        """An empty span without a positional attribute is merged away."""
        text = ET.fromstring(
            '<text><tspan dx="1">a</tspan><tspan /><tspan>b</tspan></text>'
        )

        svg_utils.merge_offset_siblings(text)

        assert len(text) == 1
        assert text[0].text == "ab"
        assert text[0].attrib["dx"] == "1"

    def test_combining_marks_block_merge(self) -> None:
        """Combining marks make len(text) diverge from addressable chars."""
        text = ET.Element("text")
        tspan1 = ET.SubElement(text, "tspan")
        # 'e' + U+0301 COMBINING ACUTE ACCENT: two code points, one glyph.
        tspan1.text = "e\u0301"
        tspan2 = ET.SubElement(text, "tspan", attrib={"dx": "1"})
        tspan2.text = "a"

        svg_utils.merge_offset_siblings(text)

        assert len(text) == 2

    def test_no_merge_across_tail(self) -> None:
        """A non-empty tail on a non-last member stops the run."""
        text = ET.Element("text")
        tspan1 = ET.SubElement(text, "tspan", attrib={"dx": "1"})
        tspan1.text = "a"
        tspan1.tail = " gap"
        tspan2 = ET.SubElement(text, "tspan", attrib={"dx": "2"})
        tspan2.text = "b"

        svg_utils.merge_offset_siblings(text)

        # The tail between them is real content, so they are not merged.
        assert len(text) == 2
        assert text[0].tail == " gap"

    def test_recursive_processing(self) -> None:
        """Nested children are processed recursively."""
        text = ET.fromstring(
            '<text><tspan x="1" dy="2"><tspan>L</tspan>'
            '<tspan dx="-1">o</tspan></tspan></text>'
        )

        svg_utils.merge_offset_siblings(text)

        paragraph = text[0]
        assert len(paragraph) == 1
        assert paragraph[0].text == "Lo"
        assert paragraph[0].attrib["dx"] == "0 -1"
        # The paragraph wrapper's own position is untouched.
        assert paragraph.attrib["x"] == "1"
        assert paragraph.attrib["dy"] == "2"


class TestMergeSingletonChildren:
    """Tests for merge_singleton_children utility function."""

    def test_simple_singleton_merge(self) -> None:
        """Test merging a simple singleton child."""

        text = ET.Element("text")
        tspan = ET.SubElement(text, "tspan")
        tspan.text = "Hello"

        svg_utils.merge_singleton_children(text)

        # Singleton child should be merged into parent
        assert len(text) == 0
        assert text.text == "Hello"

    def test_singleton_with_attributes(self) -> None:
        """Test merging singleton child with attributes."""

        text = ET.Element("text", attrib={"x": "10"})
        tspan = ET.SubElement(text, "tspan", attrib={"font-weight": "700"})
        tspan.text = "Bold"

        svg_utils.merge_singleton_children(text)

        # Child's attributes should be moved to parent
        assert len(text) == 0
        assert text.text == "Bold"
        assert text.attrib.get("x") == "10"
        assert text.attrib.get("font-weight") == "700"

    def test_conflicting_attributes_no_merge(self) -> None:
        """Test that singleton with conflicting attributes is not merged."""

        text = ET.Element("text", attrib={"x": "10"})
        tspan = ET.SubElement(text, "tspan", attrib={"x": "20"})
        tspan.text = "Text"

        svg_utils.merge_singleton_children(text)

        # Should not merge due to conflicting 'x' attribute
        assert len(text) == 1
        assert text[0] is tspan
        assert text.attrib.get("x") == "10"
        assert tspan.attrib.get("x") == "20"

    def test_singleton_with_tail(self) -> None:
        """Test that singleton's tail is properly handled."""

        # Create: <g><text>Hello</text> World</g>
        g = ET.Element("g")
        text = ET.SubElement(g, "text")
        text.text = "Hello"
        text.tail = " World"

        svg_utils.merge_singleton_children(g)

        # The tail should become part of parent's text
        assert len(g) == 0
        assert g.text == "Hello World"

    def test_multiple_children_no_merge(self) -> None:
        """Test that element with multiple children is not merged."""

        text = ET.Element("text")
        tspan1 = ET.SubElement(text, "tspan")
        tspan1.text = "A"
        tspan2 = ET.SubElement(text, "tspan")
        tspan2.text = "B"

        svg_utils.merge_singleton_children(text)

        # Should not merge, still has two children
        assert len(text) == 2
        assert text[0] is tspan1
        assert text[1] is tspan2

    def test_recursive_processing(self) -> None:
        """Test that function processes nested singletons recursively."""

        # Create: <text><g><tspan>Hello</tspan></g></text>
        text = ET.Element("text")
        g = ET.SubElement(text, "g")
        tspan = ET.SubElement(g, "tspan")
        tspan.text = "Hello"

        svg_utils.merge_singleton_children(text)

        # Should merge both levels: tspan into g, then g into text
        assert len(text) == 0
        assert text.text == "Hello"

    def test_parent_with_existing_text(self) -> None:
        """Test merging when parent already has text."""

        text = ET.Element("text")
        text.text = "Start "
        tspan = ET.SubElement(text, "tspan")
        tspan.text = "End"

        svg_utils.merge_singleton_children(text)

        # Child's text should be appended to parent's text
        assert len(text) == 0
        assert text.text == "Start End"

    def test_parent_with_text_and_child_with_tail(self) -> None:
        """Test complex case with both parent text and child tail."""

        # This is unusual but possible: <text>Before<tspan>Middle</tspan>After</text>
        text = ET.Element("text")
        text.text = "Before"
        tspan = ET.SubElement(text, "tspan")
        tspan.text = "Middle"
        tspan.tail = "After"

        svg_utils.merge_singleton_children(text)

        # All text should be merged in document order
        assert len(text) == 0
        assert text.text == "BeforeMiddleAfter"

    def test_empty_singleton_child(self) -> None:
        """Test merging an empty singleton child."""

        text = ET.Element("text")
        ET.SubElement(text, "tspan", attrib={"font-weight": "700"})
        # No text in tspan

        svg_utils.merge_singleton_children(text)

        # Empty child should still be merged, attributes moved
        assert len(text) == 0
        assert text.text is None
        assert text.attrib.get("font-weight") == "700"

    def test_multi_child_parent_with_nested_singletons(
        self,
    ) -> None:
        """Test parent with multiple children is not merged.

        Even when nested children are singletons. This is a regression test for
        a bug where recursive processing would merge nested singletons first,
        reducing the parent's child count and causing it to be incorrectly
        merged.
        """
        # Create structure: <text><tspan><tspan>A</tspan><tspan>B</tspan></tspan></text>
        # The outer tspan has 2 children initially, so it shouldn't be merged
        # But if we process recursively first, both inner tspans might disappear
        text = ET.Element(
            "text",
            attrib={
                "transform": "matrix(3.36,0,-0.68,3.35,253.68,244.16)",
                "font-family": "Kozuka Gothic Pr6N",
                "font-weight": "700",
                "fill": "#0000ff",
            },
        )
        outer_tspan = ET.SubElement(text, "tspan")

        # Add multiple inner tspans
        tspan1 = ET.SubElement(
            outer_tspan,
            "tspan",
            attrib={
                "font-size": "18",
                "baseline-shift": "-0.36",
                "letter-spacing": "0.72",
            },
        )
        tspan1.text = "さ"

        tspan2 = ET.SubElement(
            outer_tspan, "tspan", attrib={"font-size": "18", "letter-spacing": "0.72"}
        )
        tspan2.text = "す"

        tspan3 = ET.SubElement(
            outer_tspan, "tspan", attrib={"font-size": "18", "letter-spacing": "0.72"}
        )
        tspan3.text = "だ"

        tspan4 = ET.SubElement(
            outer_tspan, "tspan", attrib={"font-size": "18", "letter-spacing": "0.72"}
        )
        tspan4.text = "け"

        tspan5 = ET.SubElement(
            outer_tspan,
            "tspan",
            attrib={
                "font-size": "20.85",
                "baseline-shift": "-0.36",
                "letter-spacing": "0.83",
            },
        )
        tspan5.text = "！"

        ET.SubElement(
            outer_tspan,
            "tspan",
            attrib={
                "font-size": "20.85",
                "baseline-shift": "-0.36",
                "letter-spacing": "0.83",
            },
        )
        # Last tspan has no text (empty)

        svg_utils.merge_singleton_children(text)

        # The outer tspan wrapper should be unwrapped, moving its children
        # directly under text
        assert len(text) == 6  # Now has 6 direct children (the inner tspans)

        # The inner tspans should be direct children of text now
        assert text[0].text == "さ"
        assert text[1].text == "す"
        assert text[2].text == "だ"
        assert text[3].text == "け"
        assert text[4].text == "！"
        assert text[5].text is None  # Empty tspan

    def test_unwrap_singleton_with_nested_children(self) -> None:
        """Test that singleton wrappers without attributes are unwrapped."""
        # <text><tspan><tspan baseline-shift="-0.36">A</tspan><tspan
        # letter-spacing="0.72">B</tspan></tspan></text>
        text = ET.Element("text")
        outer_tspan = ET.SubElement(text, "tspan")  # No attributes, no text
        inner1 = ET.SubElement(outer_tspan, "tspan", attrib={"baseline-shift": "-0.36"})
        inner1.text = "A"
        inner2 = ET.SubElement(outer_tspan, "tspan", attrib={"letter-spacing": "0.72"})
        inner2.text = "B"

        svg_utils.merge_singleton_children(text)

        # outer_tspan should be unwrapped - its children moved up to text
        assert len(text) == 2
        assert text[0].attrib.get("baseline-shift") == "-0.36"
        assert text[0].text == "A"
        assert text[1].attrib.get("letter-spacing") == "0.72"
        assert text[1].text == "B"

    def test_unwrap_singleton_with_attributes(self) -> None:
        """Test that singleton wrappers with attributes are unwrapped.

        Attributes should be moved to parent.
        """
        # <text><tspan fill="red"><tspan>A</tspan><tspan>B</tspan></tspan></text>
        text = ET.Element("text")
        outer_tspan = ET.SubElement(text, "tspan", attrib={"fill": "red"})
        inner1 = ET.SubElement(outer_tspan, "tspan")
        inner1.text = "A"
        inner2 = ET.SubElement(outer_tspan, "tspan")
        inner2.text = "B"

        svg_utils.merge_singleton_children(text)

        # outer_tspan should be unwrapped, fill moved to text
        assert len(text) == 2
        assert text.attrib.get("fill") == "red"
        assert text[0].text == "A"
        assert text[1].text == "B"

    def test_excluded_attribute_blocks_merge_into_another_tag(self) -> None:
        """Test that a child owning an excluded attribute is left in place."""
        # <text><tspan baseline-shift="16" x="10">Text</tspan></text>
        text = ET.Element("text")
        tspan = ET.SubElement(text, "tspan", attrib={"baseline-shift": "16", "x": "10"})
        tspan.text = "Text"

        svg_utils.merge_singleton_children(text, pinned_attributes={"baseline-shift"})

        assert len(text) == 1
        assert text[0] is tspan
        assert "baseline-shift" not in text.attrib
        assert "x" not in text.attrib

    def test_excluded_attribute_blocks_unwrap(self) -> None:
        """Test that the unwrap branch also honors excludes."""
        # <text><tspan baseline-shift="16"><tspan>A</tspan><tspan>B</tspan></tspan>
        # </text>
        text = ET.Element("text")
        outer_tspan = ET.SubElement(text, "tspan", attrib={"baseline-shift": "16"})
        inner1 = ET.SubElement(outer_tspan, "tspan")
        inner1.text = "A"
        inner2 = ET.SubElement(outer_tspan, "tspan")
        inner2.text = "B"

        svg_utils.merge_singleton_children(text, pinned_attributes={"baseline-shift"})

        assert len(text) == 1
        assert text[0] is outer_tspan
        assert "baseline-shift" not in text.attrib

    def test_excludes_do_not_block_other_attributes(self) -> None:
        """Test that a child without an excluded attribute still merges."""
        # <text><tspan font-size="32">Text</tspan></text>
        text = ET.Element("text")
        tspan = ET.SubElement(text, "tspan", attrib={"font-size": "32"})
        tspan.text = "Text"

        svg_utils.merge_singleton_children(text, pinned_attributes={"baseline-shift"})

        assert len(text) == 0
        assert text.text == "Text"
        assert text.attrib.get("font-size") == "32"

    def test_excluded_attribute_merges_into_the_same_tag(self) -> None:
        """Test that an excluded attribute still merges into a parent of its tag.

        A <tspan> holds what a <tspan> holds, so a lone run merges into the
        <tspan> that wraps its paragraph; only a parent of another tag stops it.
        """
        # <text><tspan x="10"><tspan baseline-shift="16">A</tspan></tspan>
        # <tspan x="20">B</tspan></text>
        text = ET.Element("text")
        paragraph = ET.SubElement(text, "tspan", attrib={"x": "10"})
        run = ET.SubElement(paragraph, "tspan", attrib={"baseline-shift": "16"})
        run.text = "A"
        sibling = ET.SubElement(text, "tspan", attrib={"x": "20"})
        sibling.text = "B"

        svg_utils.merge_singleton_children(text, pinned_attributes={"baseline-shift"})

        # The run merged into the paragraph <tspan>, which keeps the shift.
        assert len(text) == 2
        assert text[0] is paragraph
        assert len(paragraph) == 0
        assert paragraph.text == "A"
        assert paragraph.attrib.get("baseline-shift") == "16"
        assert paragraph.attrib.get("x") == "10"

    def test_excluded_attribute_stops_at_the_outermost_tag(self) -> None:
        """Test that a shift absorbed by a wrapper is not passed on to <text>.

        The run merges into its paragraph <tspan>; the <tspan> then stays put
        because it now owns the excluded attribute itself.
        """
        # <text><tspan x="10"><tspan baseline-shift="16">A</tspan></tspan></text>
        text = ET.Element("text")
        paragraph = ET.SubElement(text, "tspan", attrib={"x": "10"})
        run = ET.SubElement(paragraph, "tspan", attrib={"baseline-shift": "16"})
        run.text = "A"

        svg_utils.merge_singleton_children(text, pinned_attributes={"baseline-shift"})

        assert len(text) == 1
        assert text[0] is paragraph
        assert paragraph.text == "A"
        assert paragraph.attrib.get("baseline-shift") == "16"
        assert "baseline-shift" not in text.attrib


class TestExtractTextCharacters:
    """Tests for extract_text_characters utility function."""

    def test_simple_text_extraction(self) -> None:
        """Test extracting plain text from element."""
        elem = ET.fromstring("<text>Hello World</text>")
        result = svg_utils.extract_text_characters(elem)
        assert result == "Hello World"

    def test_html_entity_decoding(self) -> None:
        """Test that HTML entities are properly decoded."""
        elem = ET.fromstring("<text>Hello &amp; world &#x4E00;</text>")
        result = svg_utils.extract_text_characters(elem)
        assert result == "Hello & world 一"

    def test_filters_control_characters(self) -> None:
        """Test that control characters (Cc) are filtered out."""
        elem = ET.fromstring("<text>Hello\nWorld\tTest\r\n</text>")
        result = svg_utils.extract_text_characters(elem)
        assert result == "HelloWorldTest"
        assert "\n" not in result
        assert "\t" not in result
        assert "\r" not in result

    def test_filters_variation_selectors(self) -> None:
        """Test that variation selectors (Mn) are filtered out."""
        # U+FE0E is VARIATION SELECTOR-15 (text presentation)
        # U+FE0F is VARIATION SELECTOR-16 (emoji presentation)
        elem = ET.Element("text")
        # Copyright with text selector, registered with emoji selector
        elem.text = "©\ufe0e®\ufe0f"
        result = svg_utils.extract_text_characters(elem)
        assert result == "©®"
        assert "\ufe0e" not in result
        assert "\ufe0f" not in result

    def test_filters_combining_marks(self) -> None:
        """Test that combining marks (Mn, Mc, Me) are filtered out."""
        # Combining diacritical marks
        elem = ET.Element("text")
        elem.text = "e\u0301"  # e + combining acute accent
        result = svg_utils.extract_text_characters(elem)
        assert result == "e"
        assert "\u0301" not in result

    def test_filters_format_characters(self) -> None:
        """Test that format characters (Cf) are filtered out."""
        # U+200B is ZERO WIDTH SPACE
        # U+200C is ZERO WIDTH NON-JOINER
        # U+200D is ZERO WIDTH JOINER
        elem = ET.Element("text")
        elem.text = "Hello\u200bWorld\u200c\u200d"
        result = svg_utils.extract_text_characters(elem)
        assert result == "HelloWorld"

    def test_preserves_normal_unicode_characters(self) -> None:
        """Test that normal Unicode characters are preserved."""
        # Test various Unicode categories that should be preserved
        elem = ET.Element("text")
        elem.text = "Hello 世界 مرحبا שלום"  # Latin, CJK, Arabic, Hebrew
        result = svg_utils.extract_text_characters(elem)
        assert result == "Hello 世界 مرحبا שלום"

    def test_preserves_symbols_and_punctuation(self) -> None:
        """Test that symbols and punctuation are preserved."""
        elem = ET.Element("text")
        elem.text = "©®™«»×÷"
        result = svg_utils.extract_text_characters(elem)
        assert result == "©®™«»×÷"

    def test_tail_belongs_to_parent(self) -> None:
        """A tail is painted with the parent's font, not the element's."""
        root = ET.fromstring("<text>a<tspan>b</tspan>c</text>")

        assert svg_utils.extract_text_characters(root) == "ac"
        assert svg_utils.extract_text_characters(root[0]) == "b"

    def test_tail_with_control_characters_filtered(self) -> None:
        """Test that control characters in tail are also filtered."""
        root = ET.fromstring("<text><tspan>A</tspan>B\nC</text>")
        assert svg_utils.extract_text_characters(root) == "BC"

    def test_regression_copyright_with_variation_selector(self) -> None:
        """Regression test: copyright sign with variation selector.

        This is the actual case that caused .LastResort font substitution.
        U+FE0E (VARIATION SELECTOR-15) should be filtered out.
        """
        elem = ET.Element("text")
        elem.text = "©\ufe0e"  # Copyright with text presentation selector
        result = svg_utils.extract_text_characters(elem)
        assert result == "©"
        assert len(result) == 1
        assert ord(result[0]) == 0x00A9  # COPYRIGHT SIGN

    def test_cjk_text_with_variation_selectors(self) -> None:
        """Test CJK text with variation selectors."""
        # Japanese text with variation selector
        elem = ET.Element("text")
        elem.text = "少\ufe0e年\ufe0e社\ufe0e"
        result = svg_utils.extract_text_characters(elem)
        assert result == "少年社"
        assert "\ufe0e" not in result

    def test_empty_text(self) -> None:
        """Test with element containing no text."""
        elem = ET.Element("text")
        result = svg_utils.extract_text_characters(elem)
        assert result == ""

    def test_real_world_mixed_content(self) -> None:
        """Test real-world scenario with mixed content."""
        # Simulate actual PSD text: Japanese with copyright, variation selectors, spaces
        elem = ET.Element("text")
        elem.text = "画像肥谷©\ufe0e/報介僕×年／少社『」「"
        result = svg_utils.extract_text_characters(elem)
        # Variation selector should be removed, everything else preserved
        assert "画像肥谷" in result
        assert "©" in result
        assert "\ufe0e" not in result
        assert "/" in result
        assert "×" in result


def _get_local_tag(element: ET.Element) -> str:
    """Get local tag name without namespace prefix.

    Helper function to strip namespace from element tags for testing.
    """
    tag = element.tag
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def test_find_elements_with_font_family_foreignobject() -> None:
    """Test finding XHTML elements with specific font-family in foreignObject."""
    svg = ET.fromstring(
        """<svg xmlns="http://www.w3.org/2000/svg">
            <foreignObject>
                <div xmlns="http://www.w3.org/1999/xhtml">
                    <p style="font-family: 'Times-Roman'">Test text</p>
                    <span style="font-family: 'Arial-Bold'">More text</span>
                </div>
            </foreignObject>
        </svg>"""
    )

    # Test finding p element with Times-Roman
    elements = svg_utils.find_elements_with_font_family(svg, "Times-Roman")
    assert len(elements) == 1
    assert _get_local_tag(elements[0]) == "p"

    # Test finding span element with Arial-Bold
    elements = svg_utils.find_elements_with_font_family(svg, "Arial-Bold")
    assert len(elements) == 1
    assert _get_local_tag(elements[0]) == "span"


def test_find_elements_with_font_family_mixed_content() -> None:
    """Test finding elements in SVG with both text and foreignObject."""
    svg = ET.fromstring(
        """<svg xmlns="http://www.w3.org/2000/svg">
            <text font-family="Helvetica">Traditional text</text>
            <foreignObject>
                <p xmlns="http://www.w3.org/1999/xhtml" style="font-family: Arial">
                    Foreign text
                </p>
            </foreignObject>
        </svg>"""
    )

    # Test finding traditional text element
    elements = svg_utils.find_elements_with_font_family(svg, "Helvetica")
    assert len(elements) == 1
    assert _get_local_tag(elements[0]) == "text"

    # Test finding foreignObject p element
    elements = svg_utils.find_elements_with_font_family(svg, "Arial")
    assert len(elements) == 1
    assert _get_local_tag(elements[0]) == "p"


def test_strip_text_element_whitespace_with_xml_space() -> None:
    """Test that xml:space='preserve' is compatible with indentation stripping.

    The _strip_text_element_whitespace function should remove whitespace-only
    text/tail (from pretty-printing indentation) while preserving actual content
    whitespace in elements with xml:space='preserve'.
    """
    # Create SVG with xml:space and pretty-printing indentation
    svg_string = """<svg xmlns="http://www.w3.org/2000/svg">
  <text xml:space="preserve">
    <tspan> Lorem </tspan>
    <tspan>  Test  </tspan>
  </text>
</svg>"""

    svg = ET.fromstring(svg_string)

    # Before stripping: text element has whitespace-only text (indentation)
    text = svg.find(".//{http://www.w3.org/2000/svg}text")
    assert text is not None

    # Verify indentation exists before stripping
    assert text.text is not None
    assert text.text.strip() == ""  # It's whitespace-only

    # Apply whitespace stripping
    svg_utils._strip_text_element_whitespace(svg)

    # After stripping: verify correct behavior
    text = svg.find(".//{http://www.w3.org/2000/svg}text")
    assert text is not None

    # xml:space attribute should still be present (not touched)
    assert (
        text.attrib.get("{http://www.w3.org/XML/1998/namespace}space") == "preserve"
    ), "xml:space attribute should be preserved"

    # Indentation whitespace should be removed (whitespace-only text)
    assert text.text is None or text.text.strip() == "", (
        "Whitespace-only text (indentation) should be stripped"
    )

    # Content whitespace should be preserved (actual text with spaces)
    tspans = text.findall(".//{http://www.w3.org/2000/svg}tspan")
    assert len(tspans) == 2
    assert tspans[0].text == " Lorem ", (
        f"Content whitespace should be preserved, got: {repr(tspans[0].text)}"
    )
    assert tspans[1].text == "  Test  ", (
        f"Content whitespace should be preserved, got: {repr(tspans[1].text)}"
    )

    # Tails (whitespace between elements) should be removed
    assert tspans[0].tail is None or tspans[0].tail.strip() == "", (
        "Whitespace-only tail should be stripped"
    )


def _xhtml_tree() -> tuple[ET.Element, ET.Element]:
    """Build an <svg> holding a <foreignObject> with a two-span paragraph."""
    svg = ET.Element("svg")
    ET.SubElement(svg, "g")
    foreign_object = ET.SubElement(svg, "foreignObject")
    div = svg_utils.create_xhtml_node("div", parent=foreign_object)
    paragraph = svg_utils.create_xhtml_node("p", parent=div)
    svg_utils.create_xhtml_node("span", parent=paragraph, text="Lo", style="color: red")
    svg_utils.create_xhtml_node(
        "span", parent=paragraph, text="rem", style="color: blue"
    )
    return svg, paragraph


# Tolerates a namespace prefix so the check still bites if one ever returns.
_ADJACENT_SPANS = re.compile(r"</(?:\w+:)?span>\s+<(?:\w+:)?span")


@pytest.mark.parametrize("indent", ["  ", ""])
def test_tostring_keeps_xhtml_spans_adjacent(indent: str) -> None:
    """Indentation never lands between two spans of a <foreignObject>.

    Whitespace between XHTML inline elements renders as a space, so a word
    split across two style runs would come out as "Lo rem". An indent of ""
    is the rasterizer's own call, and it still inserts newlines.
    """
    svg, _ = _xhtml_tree()

    result = svg_utils.tostring(svg, indent=indent)

    assert _ADJACENT_SPANS.search(result) is None, result


def test_write_keeps_xhtml_spans_adjacent() -> None:
    """Saving to a file goes through the same indentation."""
    svg, _ = _xhtml_tree()

    stream = io.StringIO()
    svg_utils.write(svg, stream)

    assert _ADJACENT_SPANS.search(stream.getvalue()) is None, stream.getvalue()


def test_write_matches_tostring() -> None:
    """A written file holds exactly the markup tostring() returns.

    Both go through the same XHTML prefix removal, so a <foreignObject> is
    written unprefixed. Chromium ignores margin-block-start on an
    html:-prefixed element, which drops the paragraph strut compensation.
    See GitHub issue #433.
    """
    expected = svg_utils.tostring(_xhtml_tree()[0])

    stream = io.StringIO()
    svg_utils.write(_xhtml_tree()[0], stream)

    assert stream.getvalue() == expected
    assert "html:" not in expected, expected
    assert f'<div xmlns="{svg_utils.XHTML_NAMESPACE}">' in expected, expected


def test_xhtml_prefix_fixup_only_rewrites_foreign_objects() -> None:
    namespace = svg_utils.XHTML_NAMESPACE
    payload = "a" * 100_000
    serialized = (
        "<!-- leading comment with > -->"
        f'<svg xmlns:html="{namespace}">'
        f'<image href="data:image/png;base64,{payload}" />'
        "<foreignObject><html:div><html:p><html:span>one</html:span>"
        "</html:p></html:div></foreignObject>"
        '<foreignObject><html:div class="second">two</html:div></foreignObject>'
        "</svg>"
    )

    result = svg_utils._fix_xhtml_namespace_prefixes(serialized)

    assert f'<image href="data:image/png;base64,{payload}" />' in result
    assert result.startswith("<!-- leading comment with > --><svg>")
    assert result.count(f'xmlns="{namespace}"') == 2
    assert '<div xmlns="http://www.w3.org/1999/xhtml"><p><span>one' in result
    assert '<div xmlns="http://www.w3.org/1999/xhtml" class="second">two' in result
    assert "html:" not in result


def test_xhtml_prefix_fixup_without_xhtml_returns_original() -> None:
    serialized = '<svg><image href="data:image/png;base64,abc" /></svg>'

    assert svg_utils._fix_xhtml_namespace_prefixes(serialized) is serialized


def test_xhtml_prefix_fixup_with_declaration_on_foreign_object() -> None:
    serialized = (
        '<svg><foreignObject xmlns:ns0="http://www.w3.org/1999/xhtml">'
        "<ns0:div><ns0:p>text</ns0:p></ns0:div>"
        "</foreignObject></svg>"
    )

    assert svg_utils._fix_xhtml_namespace_prefixes(serialized) == (
        '<svg><foreignObject><div xmlns="http://www.w3.org/1999/xhtml">'
        "<p>text</p></div></foreignObject></svg>"
    )


def test_xhtml_prefix_fixup_keeps_declaration_used_outside_foreign_object() -> None:
    namespace = svg_utils.XHTML_NAMESPACE
    serialized = (
        f'<svg xmlns:html="{namespace}">'
        "<html:div>outside</html:div>"
        "<foreignObject><html:div>inside</html:div></foreignObject>"
        "</svg>"
    )

    result = svg_utils._fix_xhtml_namespace_prefixes(serialized)

    assert result == (
        f'<svg xmlns:html="{namespace}">'
        "<html:div>outside</html:div>"
        f'<foreignObject><div xmlns="{namespace}">inside</div></foreignObject>'
        "</svg>"
    )
    ET.fromstring(result)


def test_xhtml_prefix_fixup_keeps_declaration_used_by_outside_attribute() -> None:
    namespace = svg_utils.XHTML_NAMESPACE
    serialized = (
        f'<svg xmlns:html="{namespace}">'
        '<g html:data="outside" />'
        "<foreignObject><html:div>inside</html:div></foreignObject>"
        "</svg>"
    )

    result = svg_utils._fix_xhtml_namespace_prefixes(serialized)

    assert f'xmlns:html="{namespace}"' in result
    ET.fromstring(result)


@pytest.mark.parametrize(
    "foreign_object",
    [
        '<foreignObject ns0:data="1"><ns0:div>text</ns0:div></foreignObject>',
        "<foreignObject><ns0:div><ns0:a>link</ns0:a><ns0:br/>"
        "</ns0:div></foreignObject>",
        '<foreignObject><ns0:div>text</ns0:div><svg ns0:data="1" /></foreignObject>',
    ],
)
def test_xhtml_prefix_fixup_keeps_declaration_for_unrevised_names(
    foreign_object: str,
) -> None:
    namespace = svg_utils.XHTML_NAMESPACE
    serialized = f'<svg xmlns:ns0="{namespace}">{foreign_object}</svg>'

    result = svg_utils._fix_xhtml_namespace_prefixes(serialized)

    assert f'xmlns:ns0="{namespace}"' in result
    assert f'<div xmlns="{namespace}"' in result
    ET.fromstring(result)


@pytest.mark.parametrize("tag_name", ["pre", "param", "span2", "div2"])
def test_xhtml_prefix_fixup_does_not_rewrite_partial_tag_name(
    tag_name: str,
) -> None:
    namespace = svg_utils.XHTML_NAMESPACE
    serialized = (
        f'<svg xmlns:ns0="{namespace}"><foreignObject>'
        f"<ns0:div><ns0:{tag_name}>text</ns0:{tag_name}></ns0:div>"
        "</foreignObject></svg>"
    )

    result = svg_utils._fix_xhtml_namespace_prefixes(serialized)

    assert f"<ns0:{tag_name}>text</ns0:{tag_name}>" in result
    ET.fromstring(result)


def test_xhtml_prefix_fixup_keeps_local_declaration_for_unrevised_name() -> None:
    namespace = svg_utils.XHTML_NAMESPACE
    serialized = (
        '<svg><foreignObject xmlns:ns0="http://www.w3.org/1999/xhtml" '
        'ns0:data="1"><ns0:div>text</ns0:div></foreignObject></svg>'
    )

    result = svg_utils._fix_xhtml_namespace_prefixes(serialized)

    assert f'<foreignObject xmlns:ns0="{namespace}" ns0:data="1">' in result
    ET.fromstring(result)


@pytest.mark.parametrize("name_location", ["tag", "attribute"])
def test_xhtml_prefix_fixup_keeps_declaration_for_unicode_name(
    name_location: str,
) -> None:
    namespace = svg_utils.XHTML_NAMESPACE
    svg = ET.Element("svg")
    foreign_object = ET.SubElement(svg, "foreignObject")
    div = ET.SubElement(foreign_object, f"{{{namespace}}}div")
    if name_location == "tag":
        ET.SubElement(div, f"{{{namespace}}}é").text = "text"
    else:
        div.set(f"{{{namespace}}}é", "1")

    result = svg_utils.tostring(svg)

    assert ":é" in result
    parsed = ET.fromstring(result)
    parsed_div = parsed.find(f".//{{{namespace}}}div")
    assert parsed_div is not None
    if name_location == "tag":
        assert parsed_div.find(f"{{{namespace}}}é") is not None
    else:
        assert parsed_div.get(f"{{{namespace}}}é") == "1"


def test_xhtml_prefix_fixup_ignores_self_closing_foreign_object() -> None:
    namespace = svg_utils.XHTML_NAMESPACE
    serialized = (
        f'<svg xmlns:html="{namespace}">'
        '<foreignObject x="0" />'
        '<g html:data="outside" />'
        "<foreignObject><html:div>inside</html:div></foreignObject>"
        "</svg>"
    )

    result = svg_utils._fix_xhtml_namespace_prefixes(serialized)

    assert result == (
        f'<svg xmlns:html="{namespace}">'
        '<foreignObject x="0" />'
        '<g html:data="outside" />'
        f'<foreignObject><div xmlns="{namespace}">inside</div></foreignObject>'
        "</svg>"
    )
    ET.fromstring(result)


def test_write_accepts_a_path(tmp_path: Path) -> None:
    """A filename is opened as UTF-8 text, as an open file object would be."""
    svg, paragraph = _xhtml_tree()
    paragraph[0].text = "\u00e9\u3042"
    destination = tmp_path / "out.svg"

    svg_utils.write(svg, destination)

    assert destination.read_text(encoding="utf-8") == svg_utils.tostring(svg)


@pytest.mark.parametrize("content", [" ", "   ", "\t", "\xa0\xa0"])
def test_tostring_keeps_whitespace_only_xhtml_content(content: str) -> None:
    """Whitespace that is content survives exactly as it was written.

    An unstyled run is written into the previous sibling's tail, or into the
    paragraph's own text when it comes first, so either can hold nothing but
    whitespace.
    """
    svg, paragraph = _xhtml_tree()
    paragraph.text = content
    paragraph[0].tail = content

    result = svg_utils.tostring(svg)

    assert f"<p>{content}<span" in result, result
    assert f"</span>{content}<span" in result, result


def test_tostring_keeps_whitespace_after_an_svg_in_a_paragraph() -> None:
    """A tail belongs to its parent, whatever the child's own namespace is.

    An inline <svg> inside a paragraph sits in XHTML content, so the space
    following it renders, and indentation put there would render too.
    """
    svg, paragraph = _xhtml_tree()
    inline = ET.SubElement(paragraph, "svg")
    inline.tail = "\xa0"
    svg_utils.create_xhtml_node("span", parent=paragraph, text="ipsum")

    result = svg_utils.tostring(svg)

    assert "</span><svg" in result, result
    assert "\xa0<span" in result, result


def test_tostring_still_indents_svg_elements() -> None:
    """Only the XHTML is exempt; the surrounding SVG is still pretty-printed."""
    svg, _ = _xhtml_tree()

    result = svg_utils.tostring(svg)

    assert "\n  <g" in result, result


class TestSafeUtf8:
    """Tests for safe_utf8 utility function.

    The safe_utf8 function removes illegal and problematic XML characters
    by replacing them with spaces. This is critical for XML sanitization
    and addresses CodeQL security alert for overly permissive regex.
    """

    def test_filters_nel_character(self) -> None:
        """Test that U+0085 (NEL - Next Line) is filtered.

        This is the specific character that was excluded due to the gap
        in the regex pattern (\x7f-\x84\x86-\x9f). This test ensures
        the security fix properly filters U+0085.
        """
        text = "Hello\x85World"
        result = svg_utils.safe_utf8(text)
        assert result == "Hello World"
        assert "\x85" not in result

    def test_preserves_legal_xml_whitespace(self) -> None:
        """Test that legal XML whitespace characters (TAB, LF) are preserved.

        TAB (0x09) and LF (0x0A) are explicitly allowed in XML 1.0.
        Note: CR (0x0D) is also technically legal in XML 1.0, but the
        regex pattern intentionally filters it (part of \x0b-\x1f range).
        This is a conservative design choice for XML sanitization.
        """
        text = "Hello\tWorld\nTest"
        result = svg_utils.safe_utf8(text)
        assert "\t" in result  # TAB (0x09) preserved
        assert "\n" in result  # LF (0x0A) preserved
        assert result == "Hello\tWorld\nTest"

    def test_filters_cr_character(self) -> None:
        """Test that CR (0x0D) is filtered.

        While CR is technically legal in XML 1.0, the regex pattern
        intentionally filters it as part of the \x0b-\x1f range.
        This is a conservative sanitization choice.
        """
        text = "Hello\rWorld"
        result = svg_utils.safe_utf8(text)
        assert "\r" not in result
        assert result == "Hello World"

    def test_filters_all_c1_controls(self) -> None:
        """Test that all C1 control characters (0x7F-0x9F) are filtered.

        The regex should now properly filter the entire C1 control block
        including 0x85 (NEL) which was previously excluded.
        """
        # Test boundary and middle characters from C1 range
        for code in [0x7F, 0x80, 0x84, 0x85, 0x86, 0x90, 0x9F]:
            text = f"Before{chr(code)}After"
            result = svg_utils.safe_utf8(text)
            assert chr(code) not in result, f"Character 0x{code:02X} should be filtered"
            assert result == "Before After"

    def test_filters_c0_controls(self) -> None:
        """Test that C0 control characters are filtered (except TAB, LF, CR)."""
        # Test NULL and other C0 controls (excluding TAB, LF, CR)
        for code in [0x00, 0x01, 0x02, 0x08, 0x0B, 0x0C, 0x0E, 0x1F]:
            text = f"Before{chr(code)}After"
            result = svg_utils.safe_utf8(text)
            assert chr(code) not in result, f"Character 0x{code:02X} should be filtered"
            assert result == "Before After"

    def test_filters_surrogates(self) -> None:
        """Test that UTF-16 surrogate pairs (0xD800-0xDFFF) are filtered.

        Surrogate pairs are illegal in XML documents.
        """
        # Test surrogate range boundaries
        text = "Before\ud800After"  # High surrogate
        result = svg_utils.safe_utf8(text)
        assert "\ud800" not in result

        text = "Before\udfff After"  # Low surrogate
        result = svg_utils.safe_utf8(text)
        assert "\udfff" not in result

    def test_filters_non_characters(self) -> None:
        """Test that non-characters (0xFDD0-0xFDEF, 0xFFFE-0xFFFF) are filtered."""
        # Test non-character range
        text = "Before\ufdd0After"  # Start of non-character range
        result = svg_utils.safe_utf8(text)
        assert "\ufdd0" not in result
        assert svg_utils.safe_utf8("\ufdef\ufdf0") == " \ufdf0"

        text = "Before\ufffe After"  # U+FFFE
        result = svg_utils.safe_utf8(text)
        assert "\ufffe" not in result

        text = "Before\uffff After"  # U+FFFF
        result = svg_utils.safe_utf8(text)
        assert "\uffff" not in result

    def test_preserves_normal_text(self) -> None:
        """Test that normal text is preserved unchanged."""
        text = "Hello World! This is normal text."
        result = svg_utils.safe_utf8(text)
        assert result == text

    def test_preserves_unicode_text(self) -> None:
        """Test that normal Unicode characters are preserved."""
        # Various Unicode scripts
        text = "Hello 世界 مرحبا שלום Здравствуй"
        result = svg_utils.safe_utf8(text)
        assert result == text

    def test_preserves_special_characters(self) -> None:
        """Test that symbols and punctuation are preserved."""
        text = "©®™«»×÷±≠≤≥"
        result = svg_utils.safe_utf8(text)
        assert result == text

    def test_multiple_illegal_characters(self) -> None:
        """Test filtering multiple illegal characters in one string."""
        text = "Start\x00Middle\x85End\ud800Final"
        result = svg_utils.safe_utf8(text)
        assert "\x00" not in result
        assert "\x85" not in result
        assert "\ud800" not in result
        assert "Start" in result
        assert "Middle" in result
        assert "End" in result
        assert "Final" in result

    def test_empty_string(self) -> None:
        """Test that empty strings are handled correctly."""
        text = ""
        result = svg_utils.safe_utf8(text)
        assert result == ""

    def test_only_illegal_characters(self) -> None:
        """Test string containing only illegal characters."""
        text = "\x00\x85\ud800"
        result = svg_utils.safe_utf8(text)
        # All illegal characters replaced with spaces
        assert result == "   "
        assert len(result) == 3

    def test_real_world_xml_text(self) -> None:
        """Test real-world SVG text scenario."""
        # Simulate text that might come from a PSD file
        text = "Hello World\x85Copyright © 2024\ufffe"
        result = svg_utils.safe_utf8(text)
        # NEL and non-character should be replaced
        assert "\x85" not in result
        assert "\ufffe" not in result
        # Normal text and copyright symbol should be preserved
        assert "Hello World" in result
        assert "Copyright © 2024" in result

    def test_preserves_space_character(self) -> None:
        """Test that normal space character (0x20) is preserved."""
        text = "Hello World"
        result = svg_utils.safe_utf8(text)
        assert result == "Hello World"
        assert " " in result

    def test_regex_pattern_consistency(self) -> None:
        """Test that the regex pattern is applied consistently.

        This test verifies that the fix for CodeQL alert properly
        includes U+0085 without breaking other character ranges.
        """
        # Before fix: 0x85 was excluded (gap in \x7f-\x84\x86-\x9f)
        # After fix: 0x85 is included (continuous range \x7f-\x9f)

        # Test characters around the gap
        assert "\x84" not in svg_utils.safe_utf8("Test\x84")  # Should be filtered
        assert "\x85" not in svg_utils.safe_utf8(
            "Test\x85"
        )  # Should NOW be filtered (was the gap)
        assert "\x86" not in svg_utils.safe_utf8("Test\x86")  # Should be filtered

        # Verify legal characters around the range are preserved
        assert "\x09" in svg_utils.safe_utf8("Test\x09")  # TAB
        assert "\x0a" in svg_utils.safe_utf8("Test\x0a")  # LF
        assert "\x20" in svg_utils.safe_utf8("Test\x20")  # Space


def test_extract_subset_characters_includes_child_tails() -> None:
    """A child's tail is painted with the parent's font."""
    element = svg_utils.fromstring("<text>a<tspan>b</tspan>c</text>")

    assert svg_utils.extract_subset_characters(element) == set("aAcC")


def test_add_shaped_forms_does_not_recombine_hangul() -> None:
    """Jamo from different syllables do not add the syllables they could spell."""
    added = svg_utils.add_shaped_forms(set("한글"))

    assert {char for char in added if "\uac00" <= char <= "\ud7a3"} == set("하한그글")


@pytest.mark.parametrize(
    "families, expected",
    [
        (["Source Sans 3"], "'Source Sans 3'"),
        (["Exo 2", "sans-serif"], "'Exo 2', sans-serif"),
        (["Bob's Font"], '"Bob\'s Font"'),
        (["A, B"], "'A, B'"),
        (["Both ' and \""], '"Both \' and \\""'),
    ],
)
def test_font_family_list_round_trip(families: list[str], expected: str) -> None:
    value = svg_utils.format_font_family_list(families)
    assert value == expected
    assert svg_utils.parse_font_family_list(value) == families


@pytest.mark.parametrize(
    "value, expected",
    [
        (r"Probe\ \!important", ["Probe !important"]),
        ("'a !important'", ["a !important"]),
        (r"Probe\d800", ["Probe\ufffd"]),
        ("Probe /* preferred */ Font", ["Probe Font"]),
        ("Probe\\ ", ["Probe "]),
        ("Bob's Font", ["Bob's Font"]),
        ("3270Narrow, A-OTF 3", ["3270Narrow", "A-OTF 3"]),
        ("'Arial', Bob's", ["Arial", "Bob's"]),
        ("'Bob's'", ["Bob's"]),
        (r"3270\ Narrow", ["3270 Narrow"]),
        (r"Probe\,Font, serif", ["Probe,Font", "serif"]),
        ("Probe  \t Font", ["Probe Font"]),
        ("'Probe  Font'", ["Probe  Font"]),
        ("Probe\u00a0Font", ["Probe\u00a0Font"]),
        ("\u00a0Probe", ["\u00a0Probe"]),
        ("\\41\u00a0B", ["A\u00a0B"]),
        ("\\41\r\nB", ["AB"]),
    ],
)
def test_parse_font_family_list(value: str, expected: list[str]) -> None:
    assert svg_utils.parse_font_family_list(value) == expected


def test_replace_font_family_quotes_a_keyword_family_name() -> None:
    element = ET.Element("text", {"font-family": "SerifPS, serif"})

    svg_utils.replace_font_family(element, "SerifPS", "serif")

    assert element.get("font-family") == "'serif', serif"


def test_parse_font_family_list_decodes_escapes() -> None:
    value = r"'\41 rial', Times\ New"

    assert svg_utils.parse_font_family_list(value) == ["Arial", "Times New"]


@pytest.mark.parametrize(
    "value, expected",
    [
        ("'inherit'", "'inherit'"),
        (r"'\41 rial', serif", r"'\41 rial', serif"),
        ("Probe 3 !important", "'Probe 3' !important"),
    ],
)
def test_replace_font_family_keeps_meaning(value: str, expected: str) -> None:
    element = ET.Element("text", {"style": f"font-family: {value}"})
    listed = svg_utils.get_font_family_value(f"font-family: {value}")
    assert listed is not None
    name = svg_utils.parse_font_family_list(listed)[0]

    svg_utils.replace_font_family(element, name, name)

    assert element.get("style") == f"font-family: {expected}"


@pytest.mark.parametrize(
    "style, expected",
    [
        (
            "font-family: 'No;Such'; font-size: 12px",
            "font-family: 'No;Such'; font-size: 12px",
        ),
        (
            "fill: url('a;b'); FONT-FAMILY:Probe\\a Font ! important",
            "fill: url('a;b'); font-family: 'Probe\\a Font' !important",
        ),
    ],
)
def test_replace_font_family_in_style_declarations(style: str, expected: str) -> None:
    element = ET.Element("text", {"style": style})
    value = svg_utils.get_font_family_value(style)
    assert value is not None
    name = svg_utils.parse_font_family_list(value)[0]

    svg_utils.replace_font_family(element, name, name)

    assert element.get("style") == expected


@pytest.mark.parametrize(
    "value, expected",
    [
        ("var(--face)", "var(--face)"),
        ("ArialMT, var(--a, Times), serif", "'Arial', var(--a, Times), serif"),
        ("env(face), ArialMT", "env(face), 'Arial'"),
    ],
)
def test_replace_font_family_keeps_css_functions(value: str, expected: str) -> None:
    element = ET.Element("text", {"style": f"font-family: {value}"})

    svg_utils.replace_font_family(element, "ArialMT", "Arial")

    assert element.get("style") == f"font-family: {expected}"


def test_parse_font_family_list_skips_css_functions() -> None:
    value = "var(--a, Times), ArialMT"

    assert svg_utils.parse_font_family_list(value) == ["ArialMT"]


@pytest.mark.parametrize(
    "attributes",
    [
        {"style": "font-family: var(--face), Arial"},
        {"font-family": "var(--face), Arial"},
    ],
)
def test_fallback_after_a_css_function_is_not_primary(
    attributes: dict[str, str],
) -> None:
    svg = ET.Element("svg")
    ET.SubElement(svg, "text", attributes)

    assert svg_utils.find_elements_with_font_family(svg, "Arial") == []


def test_set_style_after_an_apostrophe() -> None:
    element = ET.Element("text", {"style": "font-family: Bob's; font-size: 12px"})

    svg_utils.set_style(element, "font-size", "20px")

    assert element.get("style") == "font-family: Bob's; font-size: 20px"


@pytest.mark.parametrize("value", [r"\'Arial\'", "\"'Arial'\", Bob's"])
def test_replace_font_family_keeps_literal_apostrophes(value: str) -> None:
    element = ET.Element("text", {"font-family": value})

    svg_utils.replace_font_family(element, "'Arial'", "'Arial'")

    families = svg_utils.parse_font_family_list(element.get("font-family", ""))
    assert families[0] == "'Arial'"


@pytest.mark.parametrize("fill", [")", "]", "}", "url(a b)"])
def test_set_style_after_a_recoverable_error(fill: str) -> None:
    style = f"fill: {fill}; font-family: 'No;Such'; font-size: 12px"
    element = ET.Element("text", {"style": style})

    svg_utils.set_style(element, "font-size", "20px")

    assert element.get("style") == style.replace("12px", "20px")


@pytest.mark.parametrize("code", [0x1, 0xB, 0x1F, 0xFFFE, 0xFFFF])
def test_replace_font_family_emits_well_formed_xml(code: int) -> None:
    element = ET.Element("text", {"font-family": rf"Zz\{code:x} q"})

    name = f"Zz{chr(code)}q"

    svg_utils.replace_font_family(element, name, name)

    parsed = ET.fromstring(ET.tostring(element, encoding="unicode"))
    families = svg_utils.parse_font_family_list(parsed.get("font-family", ""))
    assert families == [name]
