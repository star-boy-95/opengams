"""Own optimum of a model with linear rows and a separable convex objective, as when a table is balanced.

If one row follows from the others, their prices are fixed only up to a constant, and IPOPT can return prices of 1e11. Slopes
of the objective then vanish in rounding, so that every feasible point looks stationary. The search here keeps prices small.
"""

from __future__ import annotations

import math
import time
from typing import Any, Optional

import numpy as np

from opengams.solvers.nlsystem import CompiledNLSystem

MAX_ROWS, MAX_CELLS = 1000, 5_000_000  # of the dense matrix of the rows


class Separable:
    """The model as min f(x) with cl <= A*x + c <= cu and lb <= x <= ub, where the free objective variable is left out."""

    def __init__(self, system: CompiledNLSystem, row: int, slot: int, bounds: tuple[Any, ...]) -> None:
        self.system, self.row = system, row
        self.lb, self.ub, self.cl, self.cu = bounds
        self.goal = system.obj_col
        self.weight = -system.obj_sign / system.raw_jacobian(np.zeros(system.n))[slot]
        self.others = np.arange(system.m) != row
        self.in_goal = system.jac_rows == row

    @staticmethod
    def of(system: CompiledNLSystem, bounds: tuple[Any, ...]) -> Optional["Separable"]:
        t, goal = system, system.obj_col
        slots = np.flatnonzero(t.jac_cols == goal)
        if len(slots) != 1 or t.m < 2 or np.any(t.hess_rows != t.hess_cols) or goal in t.hess_rows:
            return None
        row = int(t.jac_rows[slots[0]])
        lb, ub, cl, cu = bounds
        if (cl[row] != cu[row] or np.isfinite(lb[goal]) or np.isfinite(ub[goal])
                or any(i != row and not eq.is_linear for i, eq in enumerate(t.rows))):
            return None
        return Separable(system, row, int(slots[0]), bounds)

    def prices(self, y: Any) -> Any:
        """Multipliers of all rows. That of the objective row is known."""
        lam = np.zeros(self.system.m)
        lam[self.others] = y
        lam[self.row] = self.weight
        return lam

    def value(self, x: Any) -> float:
        point = x.copy()
        point[self.goal] = 0.0
        return float(self.weight * self.system.constraints(point)[self.row])

    def slope(self, x: Any) -> Any:
        g = np.zeros(self.system.n)
        g[self.system.jac_cols[self.in_goal]] = self.weight * self.system.raw_jacobian(x)[self.in_goal]
        g[self.goal] = 0.0
        return g

    def curvature(self, x: Any) -> Any:
        """Second derivatives of f, or None where f is not shown to be convex."""
        t = self.system
        h = np.zeros(t.n)
        h[t.hess_rows] = t.raw_hessian(x, self.prices(np.zeros(t.m - 1)))
        if not np.all(np.isfinite(h)) or np.any(h < 0) or not t.is_quadratic and np.any(h[t.hess_rows] == 0):
            return None
        return h

    def search(self, x: Any, deadline: float) -> Optional[tuple[Any, Any]]:
        """The optimum near x and the prices of all rows, by quadratic models that are solved through their dual."""
        t = self.system
        if t.m > MAX_ROWS or t.m * t.n > MAX_CELLS:
            return None
        x = np.clip(x, self.lb, self.ub)
        x[self.goal] = 0.0
        a = np.zeros((t.m, t.n))
        a[t.jac_rows, t.jac_cols] = t.raw_jacobian(x)
        a = a[self.others]
        a[:, self.lb == self.ub] = 0.0  # what is fixed is part of the constant
        cl, cu = self.cl[self.others], self.cu[self.others]
        y = np.zeros(len(a))
        shift = 1e-2
        value = self.value(x)
        for _ in range(60):
            g, h = self.slope(x), self.curvature(x)
            if h is None or not np.all(np.isfinite(g)):
                return None
            size = np.maximum(1.0, np.abs(x))
            # Where f is linear, stay near x: the optimum is a point that this no longer moves
            near = np.where(h == 0, shift * max(np.abs(g * size).max(), 1e-12) / size**2, 0.0)
            miss = t.constraints(x)[self.others]
            step = _step(a, miss, cl, cu, g, h + near, self.lb - x, self.ub - x, y, deadline)
            if step is None:
                return None
            d, y = step
            d[self.goal] = 0.0
            slack = 1e-9 * (np.abs(a) @ size)
            feasible = bool(np.all((miss <= cu + slack) & (miss >= cl - slack)))
            for halving in range(40):
                new = np.clip(x + d * 0.5**halving, self.lb, self.ub)
                after = self.value(new)
                if math.isfinite(after) and self.curvature(new) is not None and (
                        t.is_quadratic or not feasible or after <= value + 1e-14 * abs(value)):
                    break
            else:
                return None
            moved = np.abs(new - x) / size
            x, value = new, after
            shift = max(shift * 0.1, 1e-8)
            if moved.max() <= 1e-10 or t.is_quadratic and not near.any():
                break
        # The prices are only as exact as the largest cells. The step onto the rows that costs least removes the rest.
        h = self.curvature(x)
        if h is None:
            return None
        size = np.where(h > 0, 1.0 / np.sqrt(np.where(h > 0, h, 1.0)), np.maximum(1.0, np.abs(x)))
        for _ in range(5):
            miss = t.constraints(x)[self.others]
            miss = np.where(miss > 0, np.where(np.isinf(cu), 0.0, miss), np.where(np.isinf(cl), 0.0, miss))
            free, off = (x > self.lb) & (x < self.ub), miss != 0
            free[self.goal] = False
            if not off.any() or not free.any():
                break
            try:
                x[free] -= np.linalg.lstsq((a * size)[np.ix_(off, free)], miss[off], rcond=1e-13)[0] * size[free]
            except np.linalg.LinAlgError:
                return None
            x = np.clip(x, self.lb, self.ub)
        point = x.copy()
        point[self.goal] = t.obj_sign * self.value(x)
        return point, self.prices(y)


def _step(a: Any, miss: Any, cl: Any, cu: Any, g: Any, h: Any, lo: Any, up: Any, y: Any,
          deadline: float) -> Optional[tuple[Any, Any]]:
    """min g*d + h*d**2/2 with cl <= miss + a*d <= cu and lo <= d <= up: Newton's method on its dual, from the prices y."""
    used = h > 0
    inverse = np.where(used, 1.0 / np.where(used, h, 1.0), 0.0)
    low, high = np.where(np.isinf(cl), 0.0, -math.inf), np.where(np.isinf(cu), 0.0, math.inf)
    y = np.clip(y, low, high)
    width = np.abs(a)

    def at(prices: Any) -> tuple[Any, Any]:
        d = np.clip(-(g + a.T @ prices) * inverse, lo, up)
        return d, miss + a @ d

    d, left = at(y)
    full = (width**2) @ inverse
    full[full == 0] = 1.0
    damping, best, idle = 1e-12, math.inf, 0
    close: Any = None
    for _ in range(200):
        if time.perf_counter() >= deadline:
            return None
        held = ((y <= low) & (left < 0)) | ((y >= high) & (left > 0))
        error = np.where(held, 0.0, left)
        worst = float(np.max(np.abs(error) / (np.abs(miss) + width @ np.abs(d) + np.finfo(float).tiny), initial=0.0))
        idle = 0 if worst < 0.5 * best else idle + 1
        best = min(best, worst)
        largest = float(np.abs(y).max(initial=0.0))
        # Rows can contradict each other in the last digit of their constants. More steps only let the prices grow.
        if close and (worst > 0.1 * close[0] or largest > 1e3 * close[1] > 0):
            return close[2:]
        if worst <= 1e-14:
            close = worst, largest, d, y
        if worst <= 16 * np.finfo(float).eps or worst <= 1e-9 and idle >= 5:
            return d, y
        part = a[~held]
        matrix = (part * np.where((d > lo) & (d < up), inverse, 0.0)) @ part.T
        while damping < 1e8:
            whole = matrix + np.diag(damping * full[~held])
            scale = 1.0 / np.sqrt(np.diag(whole))
            whole = whole * scale * scale[:, None] + 1e-15 * np.eye(len(part))
            try:
                move = np.linalg.solve(whole, error[~held] * scale) * scale
            except np.linalg.LinAlgError:
                damping = max(damping, 1e-20) * 100
                continue
            trial = y.copy()
            trial[~held] += move
            trial = np.clip(trial, low, high)
            new = at(trial)
            # The dual is concave, and ``left`` is its slope: rounding does not hide a step that is far too long
            rise = left @ (trial - y)
            if rise > 0 and new[1] @ (trial - y) >= -0.9 * rise:
                break
            damping *= 100
        else:
            return d, y  # as exact as rounding allows
        y, (d, left) = trial, new
        damping = max(damping * 1e-3, 1e-24)
    return d, y
