"""Summary statistics."""


def median(values):
    """Return the median of a list of numbers."""
    if not values:
        raise ValueError("median of empty data")
    ordered = sorted(values)
    return ordered[len(ordered) // 2]
