"""Decode large observations without holding equal parts more than once.

A MANAGE observation repeats most symbols before and after its solves and
again in the reference. Parts are shared only when their encoding is
identical, so a comparison may skip two references to the same object.
"""

from __future__ import annotations

import marshal
from json.decoder import JSONDecoder, scanstring

# observation, snapshot, kind, symbol, field
DEPTH = 5


def identical(a, b):
    """Bitwise equality. Unlike ==, this separates -0.0 and 0.0, or 1 and 1.0."""
    # Version 0 spells out every float and string and has no references.
    return a == b and marshal.dumps(a, 0) == marshal.dumps(b, 0)


def loads(text, like=None):
    """Decode JSON, reusing equal parts of the text and of a decoded twin."""
    decode = JSONDecoder().raw_decode
    seen = {}

    def blank(i):
        while text[i] in " \n\r\t":
            i += 1
        return i

    def value(i, twin, path):
        if text[i] == "[" and not path:
            # The outer pair of an observation and its duration.
            items = []
            i = blank(i + 1)
            while text[i] != "]":
                other = twin[len(items)] if twin is not None else None
                item, i = value(i, other, (str(len(items)),))
                items.append(item)
                i = blank(i)
                if text[i] == ",":
                    i = blank(i + 1)
            return items, i + 1
        if text[i] != "{" or len(path) > DEPTH:
            # Both snapshots of one observation have the same symbols.
            place = path[2:]
            if place in seen:
                first, last, item = seen[place]
                end = i + last - first
                if (
                    text.startswith(text[first:last], i)
                    and text[end : end + 1] in ",}] \n"
                ):
                    return item, end
            item, end = decode(text, i)
            if twin is not None and identical(item, twin):
                item = twin
            if place and place not in seen:
                seen[place] = i, end, item
            return item, end
        fields = {}
        i = blank(i + 1)
        while text[i] != "}":
            key, i = scanstring(text, i + 1)
            i = blank(i)
            i = blank(i + 1)
            other = twin.get(key) if isinstance(twin, dict) else None
            fields[key], i = value(i, other, (*path, key))
            i = blank(i)
            if text[i] == ",":
                i = blank(i + 1)
        return fields, i + 1

    start = blank(0)
    result, end = value(start, like, ())
    if text[end:].strip():
        raise ValueError("Trailing data after an observation")
    return result
