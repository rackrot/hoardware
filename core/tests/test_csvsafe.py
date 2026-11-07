import pytest

from core.csvsafe import safe_cell


@pytest.mark.parametrize("trigger", ["=", "+", "-", "@", "\t", "\r"])
def test_formula_triggers_are_prefixed(trigger: str) -> None:
    assert safe_cell(f"{trigger}SUM(A1)") == f"'{trigger}SUM(A1)"


def test_plain_values_pass_through_as_text() -> None:
    assert safe_cell("M3 screw") == "M3 screw"
    assert safe_cell(42) == "42"


@pytest.mark.parametrize("prefix", [" ", "  ", "\n", "\u00a0", " \t"])
def test_blank_prefixed_formulas_are_prefixed(prefix: str) -> None:
    assert safe_cell(f"{prefix}=1+1") == f"'{prefix}=1+1"


def test_blank_prefixed_plain_text_passes_through() -> None:
    assert safe_cell("  M3 screw") == "  M3 screw"
