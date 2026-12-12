"""Path measurements shared by storage implementations."""


def utf16_units(text: str, *, errors: str = "strict") -> int:
    """Count Windows path units without imposing a caller-specific limit."""
    return len(text.encode("utf-16-le", errors)) // 2
