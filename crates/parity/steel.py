"""Secondary comparison with the published percentages shipped by the steel project."""

import csv
from decimal import Decimal
from pathlib import Path


def compare(source, result):
    """Match the paper's displayed precision. Do not change Python parity."""

    def key(row):
        return tuple(
            row[k].strip().lower() for k in ("scenario", "region_group", "technology")
        )

    with Path(result).open(newline="") as stream:
        values = {}
        for row in csv.DictReader(stream):
            k = key(row)
            if k in values:
                raise ValueError(f"duplicate result key {k}")
            values[k] = row
    count, close, missing = 0, 0, 0
    worst = Decimal(0)
    with Path(source).open(newline="") as stream:
        for record in csv.DictReader(stream):
            count += 1
            text = values.get(key(record), {}).get(record["metric"], "")
            if not text.strip():
                missing += 1
                continue
            printed = Decimal(record["published"])
            delta = abs(Decimal(text) - printed)
            if not delta.is_finite():
                raise ValueError("nonfinite percentage")
            unit = Decimal(1).scaleb(printed.as_tuple().exponent)
            close += 2 * delta <= unit
            worst = max(worst, delta)
    return {"count": count, "within": close, "missing": missing, "worst": str(worst)}


def note(entries):
    if len(entries) != 1 or not (metrics := entries[0].get("published")):
        return ""
    same = entries[0].get("same_csv", False)
    return (
        f"Of {metrics['count']} published steel percentages, {metrics['within']} are within half a unit of the last\n"
        f"printed digit and {metrics['missing']} are missing. The largest absolute deviation is\n"
        f"{metrics['worst']} percentage points. "
        + (
            "Both engines produced identical results CSV files.\n"
            if same
            else "These figures describe the Rust CSV file.\n"
        )
        + "This comparison is independent of the Python parity score.\n"
    )
