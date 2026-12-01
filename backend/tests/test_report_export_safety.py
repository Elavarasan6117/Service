"""Exports must not let typed names run as spreadsheet formulas."""

from __future__ import annotations

import pytest

from app.api.v1.reports import _neutralise_formula


@pytest.mark.parametrize(
    "value",
    ["=HYPERLINK(\"http://x\")", "+1+1", "-2+3", "@SUM(A1)", "\tcmd", "\rcmd"],
)
def test_formula_like_text_is_prefixed(value):
    assert _neutralise_formula(value) == "'" + value


@pytest.mark.parametrize("value", ["Anna Nagar", "12.9", 2000, None, ""])
def test_ordinary_values_are_unchanged(value):
    assert _neutralise_formula(value) == value
