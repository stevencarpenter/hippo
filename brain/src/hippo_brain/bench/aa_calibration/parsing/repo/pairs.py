"""Parse settings written as comma-separated key=value pairs."""


def parse_pairs(text):
    """Return a dict of strings from text such as "a=1, b=2"."""
    if not text.strip():
        return {}
    result = {}
    for part in text.split(","):
        key, value = part.split("=")
        result[key.strip()] = value.strip()
    return result
