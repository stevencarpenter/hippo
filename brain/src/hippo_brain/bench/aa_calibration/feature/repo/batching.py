"""Helpers that split work into batches."""


def batch_count(total, size):
    """Return the number of batches of at most size items that hold total items."""
    if size < 1:
        raise ValueError("size must be at least 1")
    return (total + size - 1) // size
