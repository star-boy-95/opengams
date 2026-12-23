"""Built-in OpenGAMS Model Library (inspired by GAMS Model Library)."""

from __future__ import annotations

from pathlib import Path


MODELS_DIR = Path(__file__).parent

MODEL_METADATA: dict[str, dict[str, str]] = {
    "trnsport": {
        "name": "trnsport",
        "title": "Dantzig Transportation Problem",
        "type": "LP",
        "category": "Supply Chain",
        "description": "Classic least-cost shipping schedule from canning plants to markets.",
    },
    "diet": {
        "name": "diet",
        "title": "Stigler Nutrition Diet Problem",
        "type": "LP",
        "category": "Operations Research",
        "description": "Minimum-cost daily diet satisfying energy, protein, and calcium requirements.",
    },
    "production": {
        "name": "production",
        "title": "Multi-Period Production & Inventory",
        "type": "LP",
        "category": "Manufacturing",
        "description": "Quarterly production scheduling with lead/lag indexing (t-1) and dollar conditionals.",
    },
    "knapsack": {
        "name": "knapsack",
        "title": "0-1 Capital Budgeting Knapsack",
        "type": "MIP",
        "category": "Finance",
        "description": "Binary project selection maximizing NPV under budget and staffing limits.",
    },
    "facility": {
        "name": "facility",
        "title": "Capacitated Facility Location",
        "type": "MIP",
        "category": "Supply Chain",
        "description": "Mixed-integer warehouse opening and shipping network optimization.",
    },
    "portfolio": {
        "name": "portfolio",
        "title": "Markowitz Mean-Variance Portfolio",
        "type": "NLP",
        "category": "Finance",
        "description": "Quadratic variance minimization subject to expected return target using Alias(i,j).",
    },
    "cobb_douglas": {
        "name": "cobb_douglas",
        "title": "Cobb-Douglas Utility Maximization",
        "type": "NLP",
        "category": "Economics",
        "description": "Nonlinear logarithmic utility maximization under a linear consumer budget.",
    },
}


def list_library_models() -> list[dict[str, str]]:
    out = []
    for key, meta in MODEL_METADATA.items():
        p = MODELS_DIR / f"{key}.gms"
        if p.exists():
            out.append(dict(meta))
    return out


def get_library_model_source(name: str) -> str:
    avail = ", ".join(sorted(MODEL_METADATA.keys()))
    if (
        not isinstance(name, str)
        or not name
        or "/" in name
        or "\\" in name
        or ".." in name
        or "\x00" in name
    ):
        raise FileNotFoundError(f"Model {name!r} not found in library. Available: {avail}")
    key = name.lower().removesuffix(".gms")
    if key not in MODEL_METADATA:
        raise FileNotFoundError(f"Model {name!r} not found in library. Available: {avail}")
    models_root = MODELS_DIR.resolve()
    p = (MODELS_DIR / f"{key}.gms").resolve()
    if p.parent != models_root or not p.is_file():
        raise FileNotFoundError(f"Model {name!r} not found in library. Available: {avail}")
    return p.read_text(encoding="utf-8")
