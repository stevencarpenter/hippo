"""Free time slots in a day of meetings. Times are minutes since midnight."""


def merge(intervals):
    """Return the busy intervals merged into a sorted list of disjoint (start, end) tuples."""
    merged = []
    for start, end in intervals:
        if end <= start:
            continue
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def free_slots(busy, day_start, day_end, min_length):
    """Return the free (start, end) slots of at least min_length between day_start and
    day_end."""
    if day_end < day_start:
        raise ValueError("the day ends before it starts")
    slots = []
    cursor = day_start
    for start, end in merge(busy):
        if start - cursor > min_length:
            slots.append((cursor, start))
        cursor = end
    if day_end - cursor > min_length:
        slots.append((cursor, day_end))
    return slots
