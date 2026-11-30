"""Structural checks for numeric GS1 keys. Allocation is checked outside ERP."""


def valid_mod10(value: str) -> bool:
    if not value.isascii() or not value.isdecimal() or not value.strip("0"):
        return False
    return sum(int(digit) * (3 if index % 2 else 1) for index, digit in enumerate(reversed(value))) % 10 == 0


def is_gln(value: object) -> bool:
    return isinstance(value, str) and len(value) == 13 and valid_mod10(value)
