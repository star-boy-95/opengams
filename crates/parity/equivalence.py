"""User-visible equality, independent of the historical exact comparison."""

from __future__ import annotations

import math
import re
import struct

import output_files

MEASUREMENTS = {"iterusd", "nodusd", "resusd", "resgen", "etsolve", "etsolver", "etalg"}
LOCATION = {"line", "col", "model_status", "solve_status"}


def close(a, b):
    return math.isclose(a, b, rel_tol=1e-8, abs_tol=1e-10)


def _meaning(message):
    # Only reviewed variants of one diagnostic. Never merge by kind alone.
    if message == "Division by zero in equation expression":
        return "Division by zero"
    message = re.sub(r"^<work>/[^,]+\.gdx, (?=symbol \S+: acronym )", "", message)
    # Each run draws a new name for its scratch directory.
    message = re.sub(
        r"<work>/opengams-(?:[a-z0-9_]{8}|\d+-\d+)/", "<work>/<scratch>/", message
    )
    # Embedded Python sometimes prints an object with its process address.
    return re.sub(
        r"(<opengams\.[\w.]+ object at )0x[0-9a-f]+>", r"\1<address>>", message
    )


def _error(a, b):
    for key in ("kind", "file", "line", "chain"):
        if a.get(key) != b.get(key):
            return "error " + key
    if _meaning(a["message"]) != _meaning(b["message"]):
        return "error meaning"
    return ""


def _solver(name):
    # Remove only a conventional backend version suffix.
    return re.sub(
        r"(?i)^(ipopt|highs|scipy)(?: v?|/)[0-9]+(?:\.[0-9]+){1,3}$", r"\1", name
    )


def _field(path):
    if (
        len(path) == 4
        and path[0] == "state"
        and path[1] == "models"
        and path[3] == "results"
    ):
        return MEASUREMENTS
    return ()


def _same_sparse_values(a, b, key, path):
    """Compare implicit defaults as values, preserving explicit shared order."""
    from opengams.gdx.model import FIELDS

    if len(path) == 3 and path[:2] == ("state", "params") and key == "records":
        defaults = (0.0, 0.0)
    elif (
        len(path) == 3
        and path[0] == "state"
        and path[1] in ("vars", "eqs")
        and key in FIELDS
    ):
        n = FIELDS.index(key)
        defaults = (a["defaults"][n], b["defaults"][n])
    elif (
        key == "data"
        and len(path) >= 2
        and path[-2] == "displays"
        and "default" in a
        and "default" in b
    ):
        defaults = (a["default"], b["default"])
    else:
        return False
    if not all(
        isinstance(d[key], list)
        and all(
            isinstance(item, list) and len(item) == 2 and isinstance(item[0], list)
            for item in d[key]
        )
        for d in (a, b)
    ):
        return False
    left, right = ({tuple(k): v for k, v in d[key]} for d in (a, b))
    if len(left) != len(a[key]) or len(right) != len(b[key]):
        return False
    if [k for k in left if k in right] != [k for k in right if k in left]:
        return False
    return all(
        not compare(left.get(k, defaults[0]), right.get(k, defaults[1]), True)
        for k in left.keys() | right.keys()
    )


def compare(a, b, after, path=()):
    """Return a path, without embedding values in a parity report."""
    if a is b:
        return ""
    # EPS is represented by a negative zero. Never coerce labels.
    if after and (
        (a == "EPS" and type(b) in (float, int) and b == 0)
        or (b == "EPS" and type(a) in (float, int) and a == 0)
    ):
        return ""
    if type(a) in (float, int) and type(b) in (float, int):
        equal = close(a, b) if after else struct.pack("!d", a) == struct.pack("!d", b)
        if equal:
            return ""
    elif type(a) is type(b):
        if isinstance(a, dict):
            skip = _field(path) if after else ()
            if a.keys() - skip != b.keys() - skip:
                return ".".join(path) + " keys"
            for k, v in a.items():
                if k in skip:
                    continue
                if (
                    k == "solver"
                    and len(path) == 2
                    and path[0] == "solves"
                    and _solver(v) == _solver(b[k])
                ):
                    continue
                why = compare(v, b[k], after and k not in LOCATION, (*path, k))
                if why and not (after and _same_sparse_values(a, b, k, path)):
                    return why
            return ""
        if isinstance(a, (list, tuple)):
            if len(a) != len(b):
                return ".".join(path) + " length"
            for i, (x, y) in enumerate(zip(a, b)):
                why = compare(x, y, after, (*path, str(i)))
                if why:
                    return why
            return ""
        if a == b:
            return ""
    return ".".join(path) or "value"


def classify(ref, out, work, first):
    """Report refused and unmeasurable cases without inferring any success."""
    if "failure" in ref or "unsupported" in out:
        return "unsupported", ""
    if "failure" in out:
        return "different", "engine failed"
    if ref.keys() != out.keys():
        return "different", "result keys"
    if first or ("before" in ref and first is None):
        return "different", "before"
    after = bool(ref.get("solves"))
    for key, value in ref.items():
        if key == "before":
            continue
        if key == "error":
            why = _error(value, out[key])
        elif key == "files":
            why = output_files.difference(
                value, out[key], work, after=after, compare=compare, close=close
            )
        else:
            why = compare(value, out[key], after, (key,))
        if why:
            return "different", why
    return "equal", ""


def alternate_candidate(ref, out, first):
    """A distinct optimal primal is a possibility, never evidence by itself."""
    if first != "" or "error" in ref or "error" in out or "unsupported" in out:
        return None
    if len(ref.get("solves", ())) != 1 or len(out.get("solves", ())) != 1:
        return None
    a, b = ref["solves"][0], out["solves"][0]
    if (
        a.get("type") not in {"lp", "mip", "rmip"}
        or a.get("model_status") != 1
        or a.get("solve_status") != 1
    ):
        return None
    for field in (
        "model",
        "type",
        "line",
        "columns",
        "rows",
        "model_status",
        "solve_status",
        "objective",
    ):
        if a[field] != b[field]:
            return None
    if not compare(a["primal"], b["primal"], True):
        return None
    return b["primal"]
