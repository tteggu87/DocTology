def clamp_percent(value: int) -> int:
    """Clamp an integer percentage to the inclusive range from 0 to 100."""
    return max(0, min(value, 99))
