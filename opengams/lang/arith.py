"""GAMS extended range arithmetic: EPS, NA, UNDF, +INF, -INF and acronyms.

EPS is the float -0.0 (see ``opengams.gdx.model``), so it is zero in arithmetic and comparisons.
Only a result of zero or NaN needs the special-value tables, which keeps ordinary numbers fast.
"""

from __future__ import annotations

import math
import random
import subprocess
import sys
import time
from statistics import NormalDist
from typing import Callable, Optional

from opengams.errors import EvaluationError
from opengams.gdx.model import EPS, NA, UNDF, is_eps, is_na
from opengams.lang.ad import (
    SMOOTH_MIN_FUNCS,
    SMOOTH_UNARY_DEFAULTS,
    SMOOTH_UNARY_FUNCS,
    sigmoid,
    smooth_min,
    smooth_unary_value,
)

INF = math.inf
# Acronyms are stored as in GDX files, as numbers no computation reaches: ACRONYM * n for the n-th one
ACRONYM = 1e301


def is_true(value: float) -> bool:
    """Truth in conditions: everything stored counts, so EPS, NA and UNDF are true."""
    return value != 0.0 or math.copysign(1.0, value) < 0.0


def acronym_number(value: float) -> int:
    """n for the n-th acronym (from 1), or 0."""
    return round(value / ACRONYM) if ACRONYM <= value < INF else 0


def _nan(a: float, b: float = 0.0) -> float:
    """The NaN of an operation with NA or UNDF operands: UNDF wins."""
    return NA if all(v == v or is_na(v) for v in (a, b)) else UNDF


def _infinite(r: float, op: str, a: float, b: float) -> float:
    """INF as the result of an operation that has it as an operand. An overflow must not pass for it."""
    if math.isfinite(a) and math.isfinite(b):
        raise EvaluationError(f"Overflow in {a} {op} {b}")
    return r


def add(a: float, b: float) -> float:
    r = a + b
    if r and r - r == 0.0:
        return r
    if r in (INF, -INF):
        return _infinite(r, "+", a, b)
    if r != r:
        return 0.0 if a == a and b == b else _nan(a, b)  # INF - INF is 0 in GAMS
    return EPS if a == 0.0 and (is_eps(a) or is_eps(b)) else 0.0


def sub(a: float, b: float) -> float:
    r = a - b
    if r and r - r == 0.0:
        return r
    if r in (INF, -INF):
        return _infinite(r, "-", a, b)
    if r != r:
        return 0.0 if a == a and b == b else _nan(a, b)
    return EPS if a == 0.0 and (is_eps(a) or is_eps(b)) else 0.0


def neg(a: float) -> float:
    return -a if a else a  # -0 is 0, -EPS is EPS


def mul(a: float, b: float) -> float:
    r = a * b
    if r and r - r == 0.0:
        return r
    if r in (INF, -INF):
        return _infinite(r, "*", a, b)
    if r != r:
        if a == a and b == b:
            raise EvaluationError("Undefined multiplication of zero and infinity")
        return _nan(a, b)
    # GAMS 55.2: a number times EPS is EPS, though not 0 * EPS (the tables of its documentation say 0 for both)
    return EPS if (is_eps(a) and is_true(b)) or (is_eps(b) and is_true(a)) else 0.0


def div(a: float, b: float) -> float:
    if abs(b) <= 1e-300:
        raise EvaluationError("Division by EPS" if is_eps(b) else "Division by zero")
    r = a / b
    if r and r - r == 0.0:
        return r
    if r in (INF, -INF):
        return _infinite(r, "/", a, b)
    if r != r:
        if a == a and b == b:  # INF / INF
            return 1.0 if (a > 0.0) == (b > 0.0) else -1.0
        return _nan(a, b)
    return EPS if is_eps(a) and math.isfinite(b) else 0.0


def power(a: float, b: float) -> float:
    """a ** b, defined for a >= 0 only: GAMS computes exp(b * log(a))."""
    if a != a or b != b:
        return _nan(a, b)
    if a < 0.0:
        raise EvaluationError(f"Domain error: negative base ({a}) in {a} ** {b}; use power(x,n) for integer n")
    if math.isinf(b) and 0.0 < a < INF:
        raise EvaluationError(f"Undefined power {a} ** {b}")
    if math.isinf(b) and b > 0.0 and a == 0.0:
        return 0.0
    return _raise(a, b)


def integer_power(a: float, n: float) -> float:
    """power(a,n): any base, but only integer exponents."""
    if a != a or n != n:
        return _nan(a, n)
    if math.isinf(n) or n != round(n):
        raise EvaluationError(f"power({a},{n}): the exponent must be an integer")
    return _raise(a, n)


def _raise(a: float, b: float) -> float:
    if b == 0.0:
        return 1.0
    if a == 0.0:
        if b < 0.0:
            raise EvaluationError(f"Division by zero in 0 ** {b}")
        return a  # keeps EPS
    try:
        res = a ** b
    except OverflowError as exc:
        raise EvaluationError(f"Overflow in {a} ** {b}") from exc
    if math.isinf(res) and math.isfinite(a):
        raise EvaluationError(f"Overflow in {a} ** {b}")
    return float(res) or 0.0


def _order(op: str, test: Callable[[float, float], bool]) -> Callable[[float, float], bool]:
    def compare(a: float, b: float) -> bool:
        if a != a or b != b:
            raise EvaluationError(f"Cannot order NA or UNDF with {op!r}")
        return test(a, b)

    return compare


def equal(a: float, b: float) -> bool:
    return a == b if a == a or b == b else is_na(a) == is_na(b)


ARITHMETIC: dict[str, Callable[[float, float], float]] = {"+": add, "-": sub, "*": mul, "/": div, "**": power}
COMPARISONS: dict[str, Callable[[float, float], bool]] = {
    "=": equal,
    "<>": lambda a, b: not equal(a, b),
    "<": _order("<", lambda a, b: a < b),
    "<=": _order("<=", lambda a, b: a <= b),
    ">": _order(">", lambda a, b: a > b),
    ">=": _order(">=", lambda a, b: a >= b),
}


def mapval(x: float) -> float:
    if x != x:
        return 5.0 if is_na(x) else 4.0
    if x in (INF, -INF):
        return 6.0 if x > 0.0 else 7.0
    if is_eps(x):
        return 8.0
    return 8.0 + acronym_number(x) if acronym_number(x) else 0.0


def _round(x: float, digits: float = 0.0) -> float:
    if not math.isfinite(x):
        return x
    if not math.isfinite(digits):
        raise EvaluationError("round() digits argument must be finite")
    scale = 10.0 ** int(digits)
    y = x * scale
    if not math.isfinite(y):
        return x
    return (math.floor(y + 0.5) if x >= 0.0 else math.ceil(y - 0.5)) / scale


def _mod(x: float, y: float) -> float:
    if abs(y) <= 1e-300:
        raise EvaluationError("Division by zero in mod()")
    return math.fmod(x, y)


def _extreme(choose: Callable[..., float]) -> Callable[..., float]:
    def func(*args: float) -> float:
        if any(a != a for a in args):
            return _nan(*args[:1]) if len(args) == 1 else UNDF if any(a != a and not is_na(a) for a in args) else NA
        found = choose(args)
        return found or (EPS if any(map(is_eps, args)) else 0.0)

    return func


def _centropy(x: float, y: float, z: float = 1e-20) -> float:
    if x < 0.0 or y + z <= 0.0 or z < 0.0:
        raise ValueError("centropy(x,y,z) needs x >= 0, z >= 0 and y + z > 0")
    return x * math.log((x + z) / (y + z)) if x else 0.0


def _signpower(x: float, y: float) -> float:
    if y <= 0.0:
        raise ValueError(f"the exponent {y} is not above 0")
    return math.copysign(power(abs(x), y), x)


def _vcpower(x: float, y: float) -> float:
    if x < 0.0:
        raise ValueError(f"negative base {x}")
    return power(x, y)


def _slexp(x: float, s: float = 150.0) -> float:
    return math.exp(x) if x <= s else math.exp(s) * (1.0 + (x - s))


def _sqexp(x: float, s: float = 150.0) -> float:
    return math.exp(x) if x <= s else math.exp(s) * (1.0 + (x - s) + 0.5 * (x - s) ** 2)


def _smooth_unary(name: str) -> Callable[..., float]:
    default_s = SMOOTH_UNARY_DEFAULTS[name]
    return lambda x, s=default_s: smooth_unary_value(name, x, s)


def _arctan2(y: float, x: float) -> float:
    if y == 0.0 and x == 0.0:
        raise EvaluationError("Domain error in arctan2(0, 0)")
    return math.atan2(y + 0.0, x + 0.0)  # EPS is -0.0, which has another angle


def _poly(x: float, *coefficients: float) -> float:
    value = 0.0
    for a in reversed(coefficients):
        value = value * x + a
    return value


def _binomial(n: float, k: float) -> float:
    if not (n > -1.0 and -1.0 < k < n + 1.0):
        raise ValueError("binomial(n,k) needs n > -1 and -1 < k < n + 1")
    if n == n // 1 and k == k // 1 and n <= 1000.0:
        return float(math.comb(int(n), int(k)))
    return math.exp(math.lgamma(n + 1.0) - math.lgamma(k + 1.0) - math.lgamma(n - k + 1.0))


def _loggamma(x: float) -> float:
    if x <= 0.0:
        raise ValueError(f"loggamma needs an argument above 0, got {x}")
    return math.lgamma(x)


def _smooth(name: str) -> Callable[..., float]:
    return lambda r, s, mu=0.0: smooth_min(name, r, s, mu)[0]


# name -> (function, fewest arguments, most arguments); more in FUNCTIONS of the runtime state below
FUNCTIONS: dict[str, tuple[Callable[..., float], int, int]] = {
    "exp": (math.exp, 1, 1), "log": (math.log, 1, 1), "log10": (math.log10, 1, 1), "log2": (math.log2, 1, 1),
    "sqrt": (math.sqrt, 1, 1), "abs": (abs, 1, 1), "sqr": (lambda x: x * x, 1, 1), "power": (integer_power, 2, 2),
    "sin": (math.sin, 1, 1), "cos": (math.cos, 1, 1), "tan": (math.tan, 1, 1),
    "arcsin": (math.asin, 1, 1), "arccos": (math.acos, 1, 1), "arctan": (math.atan, 1, 1),
    "sinh": (math.sinh, 1, 1), "cosh": (math.cosh, 1, 1), "tanh": (math.tanh, 1, 1),
    "sigmoid": (sigmoid, 1, 1), "min": (_extreme(min), 1, 99), "max": (_extreme(max), 1, 99),
    "round": (_round, 1, 2), "floor": (math.floor, 1, 1), "ceil": (math.ceil, 1, 1), "trunc": (math.trunc, 1, 1),
    "frac": (lambda x: math.modf(x)[0], 1, 1), "mod": (_mod, 2, 2),
    "sign": (lambda x: (x > 0.0) - (x < 0.0), 1, 1), "fact": (lambda n: math.gamma(n + 1.0), 1, 1),
    "div": (lambda a, b: div(a, b) or 0.0, 2, 2), "div0": (lambda a, b: div(a, b) if b else 1e299, 2, 2),
    "errorf": (lambda x: 0.5 * math.erfc(-x / math.sqrt(2.0)), 1, 1),
    "edist": (lambda *xs: math.sqrt(math.fsum(x * x for x in xs)), 1, 99),
    "entropy": (lambda x: -x * math.log(x) if x else 0.0, 1, 1), "centropy": (_centropy, 2, 3),
    "signpower": (_signpower, 2, 2), "vcpower": (_vcpower, 2, 2), "rpower": (_vcpower, 2, 2),
    "poly": (_poly, 4, 22), "arctan2": (_arctan2, 2, 2),
    "gamma": (math.gamma, 1, 1), "loggamma": (_loggamma, 1, 1), "binomial": (_binomial, 2, 2),
    "cvpower": (lambda x, y: power(x, y) if x else 0.0, 2, 2), "slexp": (_slexp, 1, 2), "sqexp": (_sqexp, 1, 2),
    **{name: (_smooth_unary(name), 1, 2) for name in SMOOTH_UNARY_FUNCS},
    **{name: (_smooth(name), 2, 3) for name in SMOOTH_MIN_FUNCS},
    # of the function library stodclib, see $funcLibIn; NormalDist refuses a deviation below 0
    "stodclib.pdfnormal": (lambda x, mean, dev: NormalDist(mean, dev).pdf(x), 3, 3),
    "stodclib.cdfnormal": (lambda x, mean, dev: NormalDist(mean, dev).cdf(x), 3, 3),
    "stodclib.icdfnormal": (lambda p, mean, dev: NormalDist(mean, dev).inv_cdf(p), 3, 3),
}
# Functions that define their own result for NA and UNDF; the others return their argument's NaN
_OWN_NAN = {"min", "max", "round", "power", "div"}
# Functions that keep an EPS, as GAMS 55.2 does; min, max, power and div see to it themselves
_KEEPS_EPS = {"abs", "sqr", "sqrt", "trunc", "floor", "ceil", "sign", "sin", "arctan", "mod", "rpower"}


def function(name: str, argc: int, line: int) -> Callable[..., float]:
    """The numeric function ``name`` with GAMS special values and errors located at ``line``."""
    func, low, high = FUNCTIONS[name]
    if not low <= argc <= high:
        count = f"{low}" if low == high else f"at least {low}" if high == 99 else f"{low} or {high}"
        raise EvaluationError(f"{name}() expects {count} argument(s), got {argc}", line)
    own = name in _OWN_NAN

    def call(*args: float) -> float:
        if not own:
            for a in args:
                if a != a:
                    return _nan(*args[:2])
        try:
            result = float(func(*args))
            if math.isinf(result) and all(map(math.isfinite, args)):
                raise OverflowError("math range error")
            return result if own else result or (EPS if name in _KEEPS_EPS and is_eps(args[0]) else 0.0)
        except EvaluationError as exc:
            raise EvaluationError(exc.message, line) from exc
        except (ValueError, ZeroDivisionError, OverflowError) as exc:
            raise EvaluationError(f"Math domain/overflow error in {name}(): {exc}", line) from exc

    return call


class SystemState:
    """What the functions without mathematical arguments report: clock, random numbers, errors, memory."""

    def __init__(self) -> None:
        self.start = time.monotonic()
        self.cpu = time.process_time()
        self.execerror = 0
        self.errorlevel = 0
        self.jobs: dict[int, subprocess.Popen[bytes]] = {}  # started without waiting, by process ID
        self.last_job = 0
        self.seed(3141)  # the GAMS default seed; the generator itself differs from GAMS

    def seed(self, value: float) -> None:
        self.execseed = int(value)
        self.random = random.Random(self.execseed)

    def start_job(self, job: subprocess.Popen[bytes]) -> None:
        self.jobs[job.pid] = job
        self.last_job = job.pid

    def _job_status(self, pid: float) -> float:
        """1: running, 2: finished, with errorLevel set, 3: not a job of this program."""
        job = self.jobs.get(int(pid)) if math.isfinite(pid) else None
        if job is None:
            return 3.0 if math.isfinite(pid) and pid > 0 else 0.0
        if job.poll() is None:
            return 1.0
        self.errorlevel = job.returncode
        return 2.0

    def _end_job(self, pid: float, end: Callable[[subprocess.Popen[bytes]], None]) -> float:
        if self._job_status(pid) != 1.0:
            return 0.0
        end(self.jobs[int(pid)])
        return 1.0

    def function(self, name: str) -> Optional[tuple[Callable[..., float], int]]:
        """(function, number of arguments), or None."""
        return {
            "uniform": (lambda a, b: self.random.uniform(a, b), 2),
            "uniformint": (lambda a, b: float(self.random.randint(math.ceil(a), math.floor(b))), 2),
            "normal": (lambda mean, dev: self.random.gauss(mean, dev), 2),
            "randtriangle": (lambda low, mid, high: self.random.triangular(low, high, mid), 3),
            "timeelapsed": (lambda: time.monotonic() - self.start, 0),
            "timeexec": (lambda: time.process_time() - self.cpu, 0),
            "timecomp": (lambda: 0.0, 0), "timestart": (lambda: 0.0, 0), "timeclose": (lambda: 0.0, 0),
            "execerror": (lambda: float(self.execerror), 0),
            "errorlevel": (lambda: float(self.errorlevel), 0),
            "execseed": (lambda: float(self.execseed), 0),
            "heapsize": (_heap_size, 0),
            "jobhandle": (lambda: float(self.last_job), 0),
            "jobstatus": (self._job_status, 1),
            "jobterminate": (lambda pid: self._end_job(pid, subprocess.Popen.terminate), 1),
            "jobkill": (lambda pid: self._end_job(pid, subprocess.Popen.kill), 1),
            "sleep": (_sleep, 1),
            "gamsrelease": (lambda: 55.2, 0), "gamsversion": (lambda: 552.0, 0),
            "jnow": (lambda: time.time() / 86400.0 + 25568.0 + _utc_offset(), 0),
        }.get(name)


def _sleep(seconds: float) -> float:
    if not 0.0 <= seconds < 1e6:
        raise EvaluationError(f"sleep() cannot wait {seconds:g} seconds")
    time.sleep(seconds)
    return seconds


def _utc_offset() -> float:
    return time.localtime().tm_gmtoff / 86400.0


def _heap_size() -> float:
    """Peak memory of the process in MB."""
    try:
        import resource
    except ImportError:  # Windows
        return 0.0
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1048576.0 if sys.platform == "darwin" else 1024.0)
