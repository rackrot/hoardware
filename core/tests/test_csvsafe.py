import pytest

from core.csvsafe import safe_cell


@pytest.mark.parametrize("trigger", ["=", "+", "-", "@", "\t", "\r"])
def test_formula_triggers_are_prefixed(trigger: str) -> None:
    assert safe_cell(f"{trigger}SUM(A1)") == f"'{trigger}SUM(A1)"


def test_plain_values_pass_through_as_text() -> None:
    assert safe_cell("M3 screw") == "M3 screw"
    assert safe_cell(42) == "42"
