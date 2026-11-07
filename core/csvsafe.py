"""Neutralize spreadsheet formula injection in exported CSV cells.

For string cells only: write numbers and None to the CSV as-is, or negative numbers become text.
"""

_TRIGGERS = ("=", "+", "-", "@", "\t", "\r")
_LEADING_BLANKS = " \t\r\n\x0b\x0c\u00a0"


def safe_cell(value: object) -> str:
    text = str(value)
    # Some spreadsheets ignore leading blanks before a formula, so test the stripped text too.
    dangerous = text.startswith(_TRIGGERS) or text.lstrip(_LEADING_BLANKS).startswith(
        _TRIGGERS
    )
    return f"'{text}" if dangerous else text
