"""Collected on Python 3.14 and newer only (tests/conftest.py): t-strings do not parse before."""

from string.templatelib import Interpolation, Template


def test_template_strings_parse() -> None:
    table = "invoice"
    template = t"SELECT id FROM {table:i}"
    assert isinstance(template, Template)
    assert template.strings == ("SELECT id FROM ", "")
    [interpolation] = template.interpolations
    assert isinstance(interpolation, Interpolation)
    assert (interpolation.value, interpolation.format_spec) == ("invoice", "i")
