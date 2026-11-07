"""Neutralize spreadsheet formula injection in exported CSV cells.

For string cells only: write numbers and None to the CSV as-is, or negative numbers become text.
"""

_TRIGGERS = ("=", "+", "-", "@", "\t", "\r")


def safe_cell(value: object) -> str:
    text = str(value)
    return f"'{text}" if text.startswith(_TRIGGERS) else text
