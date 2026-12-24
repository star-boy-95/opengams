"""Latin hypercube samples from an input file of Sandia's LHS, in place of the Windows program lhs.exe.

Written from the public manual, SAND2004-2439. The random numbers differ from those of lhs.exe; the
stratification, the distributions and the pairing are the documented ones. The sample is written as GAMS
source, which lhs.exe does for ``LHSOUT name.gms``.
"""

from __future__ import annotations

import logging
import math
import os
import random
import re
from dataclasses import dataclass, field
from statistics import NormalDist, fmean, median
from typing import Callable, Iterable, Optional

from opengams.errors import NotSupportedError, OpenGAMSError

logger = logging.getLogger(__name__)

_NORMAL = NormalDist()
_ALMOST_ONE = 1.0 - 2.0 ** -53
_NUMBER = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)([EeDd][+-]?\d+)?\Z")
_IGNORED = {"lhstitl", "lhsrpts", "lhsscol", "lhswcol", "lhspost"}  # titles, reports and layout

Quantile = Callable[[float], float]  # maps a probability in (0, 1) to a value


@dataclass
class _Variable:
    name: str
    point: Optional[float]
    quantile: Quantile


@dataclass
class _Input:
    options: dict[str, str] = field(default_factory=dict)
    variables: list[_Variable] = field(default_factory=list)
    correlations: list[tuple[str, str, float]] = field(default_factory=list)


# --- distributions ---------------------------------------------------------------------------


def _between(low: float, high: float, message: str) -> None:
    if not low < high:
        raise OpenGAMSError(f"{message}: {low:g} is not below {high:g}")


def _positive(value: float, what: str) -> None:
    if not value > 0.0:
        raise OpenGAMSError(f"{what} must be positive, not {value:g}")


def _uniform(low: float, high: float) -> Quantile:
    _between(low, high, "bounds")
    return lambda q: min(max(low * (1.0 - q) + high * q, low), high)  # high - low may overflow


def _loguniform(low: float, high: float) -> Quantile:
    _positive(low, "lower bound")
    _between(low, high, "bounds")
    if math.log(low) == math.log(high):
        return _uniform(low, high)  # the bounds are neighbours
    inner = _uniform(math.log(low), math.log(high))
    return lambda q: _exp(inner(q), low, high)


def _exp(x: float, low: float, high: float) -> float:
    """exp(x) within bounds, which rounding may miss or which may be the largest float."""
    try:
        return min(max(math.exp(x), low), high)
    except OverflowError:
        return high


def _triangular(low: float, mode: float, high: float) -> Quantile:
    _between(low, high, "bounds")
    if not low <= mode <= high:
        raise OpenGAMSError(f"mode {mode:g} lies outside {low:g} to {high:g}")
    size = max(abs(low), abs(high))  # differences and products of the bounds may overflow
    a, m, b = low / size, mode / size, high / size

    def quantile(q: float) -> float:
        if q * (b - a) < m - a:
            unit = a + math.sqrt(q * (b - a) * (m - a))
        else:
            unit = b - math.sqrt((1.0 - q) * (b - a) * (b - m))
        return min(max(size * unit, low), high)

    return quantile


def _truncated_normal(mean: float, deviation: float, low: float = 0.0, high: float = 1.0) -> Quantile:
    """``low`` and ``high`` are quantiles, as the manual defines TRUNCATED NORMAL."""
    _positive(deviation, "standard deviation")
    _between(low, high, "quantiles")
    if low < 0.0 or high > 1.0:
        raise OpenGAMSError("quantiles must lie between 0 and 1")
    return lambda q: mean + deviation * _NORMAL.inv_cdf(min(max(low + q * (high - low), 5e-324), _ALMOST_ONE))


def _bounded_normal(mean: float, deviation: float, low: float, high: float) -> Quantile:
    """``low`` and ``high`` are values."""
    _positive(deviation, "standard deviation")
    _between(low, high, "bounds")
    a, b = (low - mean) / deviation, (high - mean) / deviation
    sign = 1.0
    if a > 0.0:  # quantiles near 1 lose digits, those near 0 do not
        a, b, sign = -b, -a, -1.0
    start, end = (0.5 * math.erfc(-x / math.sqrt(2.0)) for x in (a, b))  # NormalDist.cdf is 0 below -8.3
    if not start < end:
        raise OpenGAMSError(f"the normal distribution has no mass between {low:g} and {high:g}")
    inner = _truncated_normal(0.0, 1.0, start, end)
    return lambda q: min(max(mean + sign * deviation * inner(q if sign > 0.0 else 1.0 - q), low), high)


def _log_of(normal: Callable[..., Quantile], error_factor: bool, log_bounds: bool = False) -> Callable[..., Quantile]:
    """The lognormal form of a normal distribution, from mean and error factor or from mu and sigma."""

    def build(mean: float, spread: float, *limits: float) -> Quantile:
        if error_factor:
            _positive(mean, "mean")
            if not spread > 1.0:
                raise OpenGAMSError(f"the error factor must be greater than 1, not {spread:g}")
            spread = math.log(spread) / 1.645
            mean = math.log(mean) - spread * spread / 2.0
        if log_bounds:
            low, high = limits
            _positive(low, "lower bound")
            _between(low, high, "bounds")
            inner = normal(mean, spread, math.log(low), math.log(high))
            return lambda q: _exp(inner(q), low, high)
        inner = normal(mean, spread, *limits)
        return lambda q: math.exp(inner(q))

    return build


def _exponential(rate: float) -> Quantile:
    _positive(rate, "lambda")
    return lambda q: -math.log1p(-q) / rate


# name -> (number of parameters, constructor)
_DISTRIBUTIONS: dict[str, tuple[int, Callable[..., Quantile]]] = {
    "uniform": (2, _uniform),
    "loguniform": (2, _loguniform),
    "triangular": (3, _triangular),
    "normal": (2, _truncated_normal),
    "truncated normal": (4, _truncated_normal),
    "bounded normal": (4, _bounded_normal),
    "lognormal": (2, _log_of(_truncated_normal, True)),
    "lognormal-n": (2, _log_of(_truncated_normal, False)),
    "truncated lognormal": (4, _log_of(_truncated_normal, True)),
    "truncated lognormal-n": (4, _log_of(_truncated_normal, False)),
    "bounded lognormal": (4, _log_of(_bounded_normal, True, log_bounds=True)),
    "bounded lognormal-n": (4, _log_of(_bounded_normal, False, log_bounds=True)),
    "exponential": (1, _exponential),
}


# --- the input file ----------------------------------------------------------------------------


def _number(text: str) -> float:
    value = float(text.lower().replace("d", "e")) if _NUMBER.match(text) else math.inf
    if not math.isfinite(value):
        raise OpenGAMSError(f"{text!r} is not a number")
    return value


def _whole(options: dict[str, str], key: str, default: Optional[int] = None) -> int:
    words = options.get(key, "").split()
    if not words:
        if default is None:
            raise OpenGAMSError(f"the required keyword {key.upper()} is missing")
        return default
    value = _number(words[0])
    if value < 0.0 or (key != "lhsseed" and value != int(value)):
        raise OpenGAMSError(f"{key.upper()} {words[0]} is not a whole number")
    return int(value)  # MANAGE-WB derives its seed from the clock, with decimals


def _variable(words: list[str]) -> _Variable:
    name, rest = words[0], words[1:]
    point = _number(rest.pop(0)) if rest and _NUMBER.match(rest[0]) else None
    count = next((i for i, word in enumerate(rest) if _NUMBER.match(word)), len(rest))
    kind = " ".join(rest[:count]).lower()
    if kind not in _DISTRIBUTIONS:
        raise NotSupportedError(f"distribution {kind.upper() or '(none)'!r} of {name} is not supported")
    expected, build = _DISTRIBUTIONS[kind]
    values = [_number(word) for word in rest[count:]]
    if len(values) != expected:
        raise OpenGAMSError(f"{kind.upper()} takes {expected} parameter(s), got {len(values)}")
    return _Variable(name, point, build(*values))


def parse_input(text: str) -> _Input:
    result = _Input()
    in_dataset = False
    for number, line in enumerate(text.splitlines(), 1):
        line = re.sub(r"(^|(?<=[\s,]))\$.*", "", line).replace(",", " ")
        words = line.split()
        if not words:
            continue
        key = words[0].lower()
        try:
            if words[-1] in ("%", "#"):
                raise NotSupportedError("continuation lines are not supported")
            if key == "dataset:":
                in_dataset, words = True, words[1:]
            elif key == "data:":
                words = words[1:]
            elif not in_dataset:
                if key == "pretrin":
                    raise NotSupportedError("PRETRIN (a second input file) is not supported")
                if key == "correlate":
                    raise OpenGAMSError("CORRELATE belongs behind DATASET:")
                key = "lhsseed" if key == "lhsrseed" else key
                if key not in _IGNORED | {"lhsobs", "lhsseed", "lhsreps", "lhspval", "lhsopts", "lhsout", "lhsmsg"}:
                    logger.warning("lhs: line %d: unknown keyword %s ignored", number, words[0])
                if key in result.options and key not in _IGNORED:
                    raise OpenGAMSError(f"keyword {words[0]} is given twice")
                result.options[key] = " ".join(line.split(None, 1)[1:]).strip()
                continue
            if words and words[0].lower() == "correlate":
                if len(words) != 4:
                    raise OpenGAMSError("CORRELATE takes two variables and a coefficient")
                result.correlations.append((words[1].lower(), words[2].lower(), _number(words[3])))
            elif words:
                result.variables.append(_variable(words))
        except NotSupportedError as exc:
            raise NotSupportedError(f"lhs: line {number}: {exc.message}") from exc
        except OpenGAMSError as exc:
            raise OpenGAMSError(f"lhs: line {number}: {exc}") from exc
        except (ArithmeticError, ValueError) as exc:
            raise OpenGAMSError(f"lhs: line {number}: parameters out of range ({exc})") from exc
    names = [v.name.lower() for v in result.variables]
    if not names:
        raise OpenGAMSError("lhs: the input file defines no variables (DATASET: is missing or empty)")
    for name in names:
        if names.count(name) > 1:
            raise OpenGAMSError(f"lhs: variable {name} is defined twice")
    return result


# --- sampling ----------------------------------------------------------------------------------


def _cholesky(matrix: list[list[float]]) -> list[list[float]]:
    """The lower triangular factor; ArithmeticError if the matrix is not positive definite."""
    lower: list[list[float]] = []
    for i, row in enumerate(matrix):
        out: list[float] = []
        for j in range(i + 1):
            rest = row[j] - math.fsum(a * b for a, b in zip(out, lower[j] if j < i else out))
            if j < i:
                out.append(rest / lower[j][j])
            elif rest <= 1e-12:
                raise ArithmeticError("not positive definite")
            else:
                out.append(math.sqrt(rest))
        lower.append(out)
    return lower


def _pair(columns: list[list[float]], target: list[list[float]], rng: random.Random) -> None:
    """Reorder the columns in place so that their rank correlations come close to ``target``.

    The restricted pairing of Iman and Conover (1982).
    """
    n, k = len(columns[0]), len(columns)
    base = [_NORMAL.inv_cdf((i + 1) / (n + 1)) for i in range(n)]
    size = math.fsum(s * s for s in base)
    scores = [rng.sample(base, n) for _ in range(k)]
    actual = [[math.fsum(map(float.__mul__, a, b)) / size for b in scores] for a in scores]
    have, want = _cholesky(actual), _cholesky(target)
    # new = want * inverse(have) * scores, one observation at a time
    mixed: list[list[float]] = [[] for _ in range(k)]
    for row in zip(*scores):
        solved: list[float] = []
        for i in range(k):
            solved.append((row[i] - math.fsum(a * b for a, b in zip(have[i], solved))) / have[i][i])
        for i in range(k):
            mixed[i].append(math.fsum(a * b for a, b in zip(want[i], solved)))
    for column, order in zip(columns, mixed):
        column.sort()
        ranked = sorted(range(n), key=order.__getitem__)
        values = list(column)
        for value, place in zip(values, ranked):
            column[place] = value


def sample(data: _Input, rng: random.Random) -> list[list[float]]:
    """One sample: a list of observations for each variable."""
    n = _whole(data.options, "lhsobs")
    if n < 1:
        raise OpenGAMSError("lhs: LHSOBS must be at least 1")
    words = data.options.get("lhsopts", "").lower().split()
    options = {" ".join(words[i:i + 2]) for i in range(0, len(words), 2)}
    if unknown := options - {"random sample", "random pairing", "restricted pairing"}:
        raise NotSupportedError(f"lhs: unknown LHSOPTS {', '.join(sorted(unknown))}")
    columns = []
    for variable in data.variables:
        # one draw in each of n strata of equal probability, in random order
        strata = [None] * n if "random sample" in options else rng.sample(range(n), n)
        column = []
        for stratum in strata:
            draw = rng.random() or 0.5
            probability = min(draw if stratum is None else (stratum + draw) / n, _ALMOST_ONE)
            try:
                column.append(variable.quantile(probability))
            except OverflowError:
                column.append(math.inf)
        if not all(map(math.isfinite, column)):
            raise OpenGAMSError(f"lhs: a draw of {variable.name} is too large for a floating point number")
        columns.append(column)
    k = len(columns)
    if "random pairing" in options:
        if data.correlations:
            raise OpenGAMSError("lhs: CORRELATE has no effect with RANDOM PAIRING")
        return columns
    target = [[float(i == j) for j in range(k)] for i in range(k)]
    names = [v.name.lower() for v in data.variables]
    for one, two, value in data.correlations:
        if one not in names or two not in names or one == two or not -1.0 < value < 1.0:
            raise OpenGAMSError(f"lhs: invalid CORRELATE {one} {two} {value:g}")
        i, j = names.index(one), names.index(two)
        target[i][j] = target[j][i] = value
    try:
        _cholesky(target)
    except ArithmeticError:
        raise OpenGAMSError("lhs: no variables can have the correlations that CORRELATE asks for") from None
    if k > 1:
        try:
            if n <= k:
                raise ArithmeticError
            _pair(columns, target, rng)
        except ArithmeticError:
            if data.correlations:
                raise OpenGAMSError(f"lhs: {n} observations are too few to correlate {k} variables") from None
            logger.warning("lhs: %d observations are too few for restricted pairing of %d variables, "
                           "which are paired at random", n, k)
    return columns


# --- the output file -----------------------------------------------------------------------------


def _middle(column: list[float], statistic: Callable[[list[float]], float]) -> float:
    """Mean or median, where the sum of two values may overflow."""
    size = max(map(abs, column)) or 1.0
    return size * statistic([value / size for value in column])


def _gams_source(data: _Input, samples: list[list[list[float]]]) -> Iterable[str]:
    n = len(samples[0][0])
    title = " ".join(data.options.get("lhstitl", "").split())
    yield f"* {title}" if title else "* Latin hypercube sample"
    yield f"set rep / 1*{len(samples)} / ;"
    yield f"set obs / 1*{n} / ;"
    yield "set var /"
    for variable in data.variables:
        yield f"  '{variable.name}'"
    yield "/ ;"
    kind = _whole(data.options, "lhspval", 1)
    if kind not in (0, 1, 2):
        raise OpenGAMSError(f"lhs: LHSPVAL {kind} is not 0, 1 or 2")
    yield "Parameter pValue(var) /"
    for number, variable in enumerate(data.variables):
        if kind == 0 and variable.point is None:
            raise OpenGAMSError(f"lhs: LHSPVAL 0 needs a point value for {variable.name}")
        value = variable.point if kind == 0 else _middle(samples[0][number], fmean if kind == 1 else median)
        yield f"  '{variable.name}' {value!r}"
    yield "/ ;"
    yield "Parameter LHSample(rep,var,obs) /"
    for rep, columns in enumerate(samples, 1):
        for variable, column in zip(data.variables, columns):
            for obs, value in enumerate(column, 1):
                yield f"  {rep}.'{variable.name}'.{obs} {value!r}"
    yield "/ ;"


def run_lhs(source: str, work_dir: str) -> str:
    """Carry out the LHS input file ``source``; return a short log."""
    with open(source, encoding="utf-8", errors="replace") as handle:
        data = parse_input(handle.read())
    rng = random.Random(_whole(data.options, "lhsseed"))
    samples = [sample(data, rng) for _ in range(_whole(data.options, "lhsreps", 1) or 1)]
    outputs = {key: data.options.get(key, "").strip().strip("\"'") for key in ("lhsout", "lhsmsg")}
    if not outputs["lhsout"]:
        raise OpenGAMSError("lhs: the required keyword LHSOUT is missing")
    if os.path.splitext(outputs["lhsout"])[1].lower() != ".gms":
        raise NotSupportedError(f"lhs: LHSOUT {outputs['lhsout']}: only GAMS source (.gms) can be written")
    lines = "\n".join(_gams_source(data, samples)) + "\n"  # complete before anything is written
    log = (f"lhs: {len(samples[0][0])} observations of {len(data.variables)} variable(s) written to "
           f"{outputs['lhsout']}; reports are not written")
    for name, content in ((outputs["lhsmsg"], log + "\n"), (outputs["lhsout"], lines)):
        if name:
            path = os.path.join(work_dir, name.replace("\\", "/") if os.sep == "/" else name)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(content)
    return log
