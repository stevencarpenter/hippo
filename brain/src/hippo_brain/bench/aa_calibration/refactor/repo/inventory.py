"""Fixed-width text rows for an inventory report."""

NAME_WIDTH = 12
COUNT_WIDTH = 6


def format_row(name, count):
    """Return one report row: the name and the count in fixed-width cells."""
    name = str(name)
    if len(name) > NAME_WIDTH:
        name = name[:NAME_WIDTH]
    name = name + " " * (NAME_WIDTH - len(name))
    number = str(count)
    if len(number) > COUNT_WIDTH:
        number = number[:COUNT_WIDTH]
    number = number + " " * (COUNT_WIDTH - len(number))
    return name + "|" + number


def format_total(rows):
    """Return the total row for a list of (name, count) pairs."""
    total = sum(count for _, count in rows)
    label = "TOTAL"
    if len(label) > NAME_WIDTH:
        label = label[:NAME_WIDTH]
    label = label + " " * (NAME_WIDTH - len(label))
    number = str(total)
    if len(number) > COUNT_WIDTH:
        number = number[:COUNT_WIDTH]
    number = number + " " * (COUNT_WIDTH - len(number))
    return label + "|" + number
