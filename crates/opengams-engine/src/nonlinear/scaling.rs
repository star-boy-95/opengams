//! Reversible power-of-2 scaling, 12-pass symmetric Ruiz l_inf matrix balancing,
//! and structural GAMS objective-chain extraction with bounded objective scaling.
//!
//! Used for candidate generation only; every final solution is unscaled and
//! verified on the original, unreduced problem.
use super::{
    Attempt, Candidate, Claim, Diagnostic, Problem, Result, Solution, Solve, System, quadratic,
};
use crate::IpoptTolerances;
use crate::algebra::{Step, activity};
use crate::arithmetic::Op;
use crate::auglag::{ObjectiveScale, Offsets, linear_term};
use crate::clock::Instant;
use crate::error::decided;
use crate::generate::Row;
use crate::generate::residual::ulp;
use std::collections::{BTreeMap, BTreeSet};

pub(crate) const RUIZ_PASSES: usize = 12;
pub(crate) const MAX_SCALE_EXP: i32 = 300;
pub(crate) const MAX_OBJ_EXP: i32 = 60;
/// Cap on scaled constant offset (`2^30 ≈ 1.07e9`), keeping `ulp(offset * factor) < TOL`.
const MAX_SCALED_OFFSET: f64 = 1_073_741_824.0;
const SQRT2_MANTISSA: u64 = 0x0006_a09e_667f_3bcd;

pub(crate) fn pow2(exp: i32) -> Option<f64> {
    (-1022..=1023)
        .contains(&exp)
        .then(|| f64::from_bits(((exp + 1023) as u64) << 52))
}

pub(crate) fn is_power_of_two(v: f64) -> bool {
    v.is_normal() && v > 0. && (v.to_bits() & ((1u64 << 52) - 1)) == 0
}

fn radix2_exp(v: f64, max_exp: i32, round: bool) -> Option<f64> {
    if !v.is_normal() {
        return None;
    }
    let bits = v.abs().to_bits();
    let exp = ((bits >> 52) & 0x7ff) as i32 - 1023
        + i32::from(round && (bits & ((1u64 << 52) - 1)) >= SQRT2_MANTISSA);
    let b = max_exp.clamp(0, 1022);
    pow2(exp.clamp(-b, b))
}

pub(crate) fn radix2_clamped(v: f64, max_exp: i32) -> Option<f64> {
    radix2_exp(v, max_exp, true)
}

pub(crate) fn radix2_floor(v: f64, max_exp: i32) -> Option<f64> {
    radix2_exp(v, max_exp, false)
}

pub(crate) fn radix2(v: f64) -> Option<f64> {
    radix2_exp(v, MAX_SCALE_EXP, true)
}

/// Bounded exact power-of-2 objective scaling factor preventing rounding blowup
/// on objectives like `1e6 + 1e-18 * q(x)` with zero/non-finite fallback to `1.0`.
pub(crate) fn bounded_objective_factor(slope: f64, offset: f64) -> f64 {
    if !slope.is_normal() || slope <= 0. {
        return 1.;
    }
    let target = radix2_clamped(1. / slope, MAX_OBJ_EXP).unwrap_or(1.);
    if target <= 1. || !offset.is_finite() || offset <= 0. {
        return target;
    }
    if offset >= 1e3 && slope <= 64. * ulp(offset) {
        return 1.;
    }
    target.min(
        radix2_floor(MAX_SCALED_OFFSET / offset, MAX_OBJ_EXP)
            .unwrap_or(1.)
            .max(1.),
    )
}

/// Symmetric `passes`-pass Ruiz l_inf matrix balancing.
pub(crate) fn ruiz_balance(
    mut scale: Vec<f64>,
    entries: &[(usize, usize, f64)],
    passes: usize,
) -> Vec<f64> {
    let size = scale.len();
    for _ in 0..passes {
        let mut largest = vec![0f64; size];
        for &(i, j, v) in entries {
            if i < size && j < size {
                let v = v.abs() * scale[i] * scale[j];
                largest[i] = largest[i].max(v);
                largest[j] = largest[j].max(v);
            }
        }
        for (s, v) in scale.iter_mut().zip(largest).filter(|(_, v)| *v > 0.) {
            *s /= v.sqrt();
        }
    }
    scale
}

/// Equilibrate an `m x n` Jacobian via 12-pass symmetric Ruiz l_inf balancing
/// on `[0, J^T; J, 0]`, snapped to exact power-of-2 `(row_scales, col_units)`.
pub(crate) fn ruiz_equilibrate_jacobian(
    m: usize,
    n: usize,
    entries: &[(usize, usize, f64)],
    passes: usize,
) -> (Vec<f64>, Vec<f64>) {
    let sym: Vec<_> = entries
        .iter()
        .filter_map(|&(i, j, v)| {
            (i < m && j < n && v != 0. && v.is_finite()).then_some((n + i, j, v))
        })
        .collect();
    let bal: Vec<_> = ruiz_balance(vec![1.; n + m], &sym, passes)
        .into_iter()
        .map(|s| radix2(s).unwrap_or(1.))
        .collect();
    (bal[n..].to_vec(), bal[..n].to_vec())
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub(crate) struct ObjectiveLink {
    pub row: usize,
    pub col: usize,
    pub coef: f64,
}

/// Structural GAMS objective-chain extraction (`z =e= f(x)` or chained through
/// free linear intermediate variables).
#[derive(Clone, Debug)]
pub(crate) struct ObjectiveChain {
    pub links: Vec<ObjectiveLink>,
}

pub(crate) fn row_linear_coef(r: &Row, col: usize) -> Option<f64> {
    if r.sense != "e" || r.pair.is_some() {
        return None;
    }
    let coef = match &r.affine {
        Some(a) => *a.terms.get(&col)?,
        None => linear_term(&r.folded, col)?,
    };
    if !coef.is_finite() || coef.abs() <= 1e-12 {
        return None;
    }
    if !r.expression.is_empty() {
        let ec = linear_term(&r.expression, col)?;
        if !ec.is_finite() || (ec - coef).abs() > 1e-12 * coef.abs().max(1.) {
            return None;
        }
    }
    Some(coef)
}

pub(crate) fn blocked_sets(p: &Problem) -> (BTreeSet<usize>, BTreeSet<usize>) {
    let mut b_rows = BTreeSet::new();
    let mut b_cols = BTreeSet::new();
    for (i, cs) in &p.branches {
        b_rows.insert(*i);
        b_cols.extend(cs.iter().copied());
    }
    b_cols.extend(p.rows.iter().filter_map(|r| r.pair));
    (b_rows, b_cols)
}

pub(crate) fn row_all_cols(r: &Row) -> BTreeSet<usize> {
    let mut cols: BTreeSet<_> = r.columns().collect();
    for &op in &r.expression {
        if let Step::Column(j) = op {
            cols.insert(j);
        }
    }
    cols
}

pub(crate) fn col_incidence(p: &Problem) -> Vec<Vec<usize>> {
    let mut col_rows = vec![Vec::new(); p.cols.len()];
    for (i, r) in p.rows.iter().enumerate() {
        for j in row_all_cols(r) {
            if let Some(s) = col_rows.get_mut(j) {
                s.push(i);
            }
        }
    }
    col_rows
}

impl ObjectiveChain {
    pub(crate) fn extract(p: &Problem, require_free_root: bool) -> Option<Self> {
        let root = p.cols.first()?;
        let (b_rows, blocked) = blocked_sets(p);
        if root.integer
            || blocked.contains(&0)
            || (require_free_root && (root.lo.is_finite() || root.up.is_finite()))
        {
            return None;
        }
        let col_rows = col_incidence(p);
        let &[root_row] = col_rows[0].as_slice() else {
            return None;
        };
        if b_rows.contains(&root_row) {
            return None;
        }
        let mut links = vec![ObjectiveLink {
            row: root_row,
            col: 0,
            coef: row_linear_coef(&p.rows[root_row], 0)?,
        }];
        let (mut seen_r, mut seen_c, mut stack) = (
            BTreeSet::from([root_row]),
            BTreeSet::from([0]),
            vec![root_row],
        );
        while let Some(ri) = stack.pop() {
            for j in row_all_cols(&p.rows[ri]) {
                let c = &p.cols[j];
                if seen_c.contains(&j)
                    || c.lo.is_finite()
                    || c.up.is_finite()
                    || c.integer
                    || blocked.contains(&j)
                    || row_linear_coef(&p.rows[ri], j).is_none()
                {
                    continue;
                }
                let mut rem = col_rows[j].iter().copied().filter(|i| !seen_r.contains(i));
                if let (Some(dr), None) = (rem.next(), rem.next())
                    && !b_rows.contains(&dr)
                    && let Some(coef) = row_linear_coef(&p.rows[dr], j)
                {
                    seen_r.insert(dr);
                    seen_c.insert(j);
                    links.push(ObjectiveLink {
                        row: dr,
                        col: j,
                        coef,
                    });
                    stack.push(dr);
                }
            }
        }
        Some(Self { links })
    }

    pub(crate) fn bounded_factor(&self, p: &Problem, x: &[f64]) -> f64 {
        if x.len() != p.cols.len() {
            return 1.;
        }
        let (mut col_w, mut row_w) = (BTreeMap::from([(0usize, 1.0_f64)]), BTreeMap::new());
        for l in &self.links {
            let Some(&wc) = col_w.get(&l.col) else {
                continue;
            };
            let wr = -wc / l.coef;
            if !wr.is_finite() {
                return 1.;
            }
            row_w.insert(l.row, wr);
            for o in self.links.iter().filter(|o| o.col != l.col) {
                if let Some(c) = row_linear_coef(&p.rows[l.row], o.col) {
                    *col_w.entry(o.col).or_default() += wr * c;
                }
            }
        }
        let near: Vec<_> = p
            .cols
            .iter()
            .zip(x)
            .map(|(v, &a)| (a + 0.01 * a.abs().max(1.)).clamp(v.lo, v.up))
            .collect();
        let (mut slope, mut offset) = (0.0_f64, x[0].abs());
        for l in &self.links {
            let (r, Some(&wr)) = (&p.rows[l.row], row_w.get(&l.row)) else {
                continue;
            };
            let sh = r.affine.as_ref().map_or_else(
                || activity::shift(&r.folded, r.rhs, r.line).unwrap_or(0.),
                |a| a.constant,
            );
            offset = offset.max((wr * r.rhs.abs().max(r.level_shift.abs()).max(sh.abs())).abs());
            for pt in [x, &near] {
                if let Some(at) = r.with_all_slopes(pt, |_| {}) {
                    offset = offset.max((wr * (at.value - l.coef * pt[l.col])).abs());
                    for (&j, &g) in at.gradient.iter() {
                        if p.cols[j].lo < p.cols[j].up && self.links.iter().all(|k| k.col != j) {
                            let s = (wr * g).abs() * pt[j].abs().max(1.);
                            if s.is_finite() {
                                slope = slope.max(s);
                            }
                        }
                    }
                }
            }
        }
        bounded_objective_factor(slope, offset)
    }
}

pub(crate) fn scale_row_steps(ops: &[Step], factor: f64) -> Vec<Step> {
    if factor == 1. {
        return ops.to_vec();
    }
    let mut out = vec![Step::Number(factor)];
    out.extend_from_slice(ops);
    out.push(Step::Binary(Op::Mul));
    out
}

fn scale_col_steps(ops: &[Step], u: &[f64]) -> Vec<Step> {
    let mut out = Vec::with_capacity(ops.len());
    for &op in ops {
        if let Step::Column(j) = op
            && u.get(j).is_some_and(|&s| s != 1.)
        {
            out.extend([Step::Number(u[j]), op, Step::Binary(Op::Mul)]);
        } else {
            out.push(op);
        }
    }
    out
}

/// A value in other units, if it can be taken back without the loss of a bit.
/// Near the ends of the range even a power of two rounds, or gives 0. An
/// infinite bound stays one.
fn exactly(v: f64, factor: f64) -> Option<f64> {
    let y = v * factor;
    (!y.is_nan() && y.is_finite() == v.is_finite() && (y / factor).to_bits() == v.to_bits())
        .then_some(y)
}

/// The same for a number that has to be finite.
fn finitely(v: f64, factor: f64) -> Option<f64> {
    exactly(v, factor).filter(|y| y.is_finite())
}

/// Strictly reversible exact power-of-2 NLP scaling transform (`x = u * x_s`,
/// `r_s(x_s) = r * row(x)`, `f_s = s_f * f`).
#[derive(Clone, Debug)]
pub(crate) struct ProblemScale {
    pub col_units: Vec<f64>,
    pub row_scales: Vec<f64>,
    pub obj_scale: f64,
}

impl ProblemScale {
    pub(crate) fn is_identity(&self) -> bool {
        self.obj_scale == 1.
            && self
                .col_units
                .iter()
                .chain(&self.row_scales)
                .all(|&v| v == 1.)
    }

    pub(crate) fn from_units(
        p: &Problem,
        mut u: Vec<f64>,
        mut rs: Vec<f64>,
        obj: f64,
        chain: Option<&ObjectiveChain>,
        has_obj: bool,
    ) -> Option<Self> {
        if u.len() != p.cols.len() || rs.len() != p.rows.len() || !is_power_of_two(obj) {
            return None;
        }
        for (v, x) in p.cols.iter().zip(&mut u) {
            if v.integer {
                *x = 1.;
            }
        }
        for (r, s) in p.rows.iter().zip(&mut rs) {
            if r.sense == "n" {
                *s = 1.;
            }
        }
        if has_obj && obj != 1. {
            let inv = 1. / obj;
            if !is_power_of_two(inv) {
                return None;
            }
            for l in &chain?.links {
                (u[l.col], rs[l.row]) = (inv, obj);
            }
        } else if has_obj && !u.is_empty() {
            u[0] = 1.;
        }
        if !u.iter().chain(&rs).all(|&v| is_power_of_two(v)) {
            return None;
        }
        let units = Self {
            col_units: u,
            row_scales: rs,
            obj_scale: if has_obj { obj } else { 1. },
        };
        let start: Vec<_> = p.cols.iter().map(|v| v.initial).collect();
        units.scale(p, &start).is_some().then_some(units)
    }

    pub(crate) fn from_large_units(p: &Problem, x: &[f64], has_objective: bool) -> Option<Self> {
        if x.len() != p.cols.len() {
            return None;
        }
        let mut u = vec![1.; p.cols.len()];
        for j in usize::from(has_objective)..p.cols.len() {
            let m = x[j].abs().max(p.cols[j].initial.abs());
            if !p.cols[j].integer && m > 100. && m.is_finite() {
                u[j] = radix2(m).unwrap_or(1.);
            }
        }
        Self::from_units(p, u, vec![1.; p.rows.len()], 1., None, has_objective)
    }

    pub(crate) fn from_jacobian_ruiz(
        p: &Problem,
        x: &[f64],
        entries: &[(usize, usize, f64)],
        has_objective: bool,
    ) -> Option<Self> {
        if x.len() != p.cols.len() {
            return None;
        }
        let (rs, cs) = ruiz_equilibrate_jacobian(p.rows.len(), p.cols.len(), entries, RUIZ_PASSES);
        let chain = has_objective
            .then(|| ObjectiveChain::extract(p, false))
            .flatten();
        let obj = chain.as_ref().map_or(1., |c| c.bounded_factor(p, x));
        Self::from_units(p, cs, rs, obj, chain.as_ref(), has_objective)
    }

    pub(crate) fn scale(&self, p: &Problem, start: &[f64]) -> Option<Problem> {
        let scaled_start = self.scale_primal(start)?;
        if self.row_scales.len() != p.rows.len() {
            return None;
        }
        let mut q = p.clone();
        for ((v, &u), &init) in q.cols.iter_mut().zip(&self.col_units).zip(&scaled_start) {
            v.initial = init;
            (v.lo, v.up) = (exactly(v.lo, 1. / u)?, exactly(v.up, 1. / u)?);
        }
        for (r, &rs) in q.rows.iter_mut().zip(&self.row_scales) {
            r.expression = scale_row_steps(&scale_col_steps(&r.expression, &self.col_units), rs);
            (r.rhs, r.level_shift) = (finitely(r.rhs, rs)?, finitely(r.level_shift, rs)?);
            if let Some(a) = &mut r.affine {
                for (&j, c) in &mut a.terms {
                    *c = finitely(*c, self.col_units[j] * rs)?;
                }
                a.constant = finitely(a.constant, rs)?;
            } else {
                r.folded = scale_row_steps(&scale_col_steps(&r.folded, &self.col_units), rs);
            }
        }
        Some(q)
    }

    /// Every value in the units `f`, or none if one of them cannot go back.
    fn map_vec(xs: &[f64], fs: &[f64], f: impl Fn(f64) -> f64) -> Option<Vec<f64>> {
        if xs.len() != fs.len() {
            return None;
        }
        let each = xs.iter().zip(fs);
        each.map(|(&x, &s)| finitely(x, f(s))).collect()
    }

    pub(crate) fn scale_primal(&self, x: &[f64]) -> Option<Vec<f64>> {
        Self::map_vec(x, &self.col_units, |u| 1. / u)
    }

    pub(crate) fn unscale_primal(&self, x: &[f64]) -> Option<Vec<f64>> {
        Self::map_vec(x, &self.col_units, |u| u)
    }

    #[cfg_attr(not(test), allow(dead_code))]
    pub(crate) fn scale_duals(&self, d: &[f64], r: &[f64]) -> Option<(Vec<f64>, Vec<f64>)> {
        let s = self.obj_scale;
        Some((
            Self::map_vec(d, &self.row_scales, |rs| s / rs)?,
            Self::map_vec(r, &self.col_units, |u| s * u)?,
        ))
    }

    #[cfg_attr(not(test), allow(dead_code))]
    pub(crate) fn unscale(
        &self,
        p: &[f64],
        d: &[f64],
        r: &[f64],
    ) -> Option<(Vec<f64>, Vec<f64>, Vec<f64>)> {
        let s = self.obj_scale;
        Some((
            self.unscale_primal(p)?,
            Self::map_vec(d, &self.row_scales, |rs| rs / s)?,
            Self::map_vec(r, &self.col_units, |u| 1. / (s * u))?,
        ))
    }

    pub(crate) fn unscale_candidate(&self, p: &Problem, c: &Candidate) -> Option<Candidate> {
        let s = self.obj_scale;
        let act: Vec<_> = p
            .rows
            .iter()
            .zip(&self.row_scales)
            .filter_map(|(r, &rs)| (r.sense != "n").then_some(rs))
            .collect();
        Some(Candidate {
            primal: self.unscale_primal(&c.primal)?,
            lower_dual: Self::map_vec(&c.lower_dual, &self.col_units, |u| 1. / (s * u))?,
            upper_dual: Self::map_vec(&c.upper_dual, &self.col_units, |u| 1. / (s * u))?,
            multipliers: Self::map_vec(&c.multipliers, &act, |rs| rs / s)?,
            ..*c
        })
    }
}

pub(super) struct Decision {
    pub result: Solution,
    pub flat: bool,
    pub disputed: bool,
}

impl Decision {
    fn new(result: Solution) -> Self {
        Self {
            result,
            flat: false,
            disputed: false,
        }
    }

    fn from_attempt(attempt: Attempt) -> Self {
        match attempt {
            Attempt::Final(result) => Self::new(result),
            Attempt::Flat(result) => Self {
                flat: true,
                ..Self::new(result)
            },
            Attempt::Disputed(result) => Self {
                disputed: true,
                ..Self::new(result)
            },
            // Only one change of units is permitted. A second request
            // gives no evidence that the stopping tolerance is adequate.
            Attempt::Rescale { first, .. } => Self::refuse(first),
        }
    }

    fn refuse(mut first: Solution) -> Self {
        if first.model_status == 2 {
            first.model_status = 7;
            if first.solve_status == 1 {
                first.solve_status = 4;
            }
        }
        Self::new(first)
    }
}

pub(super) fn in_units(p: &Problem, x: &[f64], scale: ObjectiveScale) -> Result<Problem> {
    let mut next = p.clone();
    for (col, &value) in next.cols.iter_mut().zip(x) {
        col.initial = value;
    }
    scale.apply(&mut next);
    let z = &next.cols[0];
    if !z.initial.is_finite()
        || p.cols[0].lo.is_finite() && !z.lo.is_finite()
        || p.cols[0].up.is_finite() && !z.up.is_finite()
    {
        return Err(Diagnostic::gap(
            p.rows[scale.row].line,
            "objective units exceed floating point range",
        ));
    }
    Ok(next)
}

fn restore(
    p: &Problem,
    s: &Solve,
    unit: ObjectiveScale,
    out: &mut Solution,
    seconds: f64,
) -> Result<()> {
    out.primal[0] /= unit.factor;
    out.objective = Some(out.primal[0]);
    for (i, d) in out.duals.iter_mut().enumerate() {
        if i != unit.row {
            *d /= unit.factor;
        }
    }
    for cost in out.reduced.iter_mut().skip(1) {
        *cost /= unit.factor;
    }
    let mut system = System::new(p, s)?;
    system.limit.seconds = seconds;
    let claim = if out.model_status == 2 {
        let at = system.primal(p, &out.primal)?;
        out.levels = at.levels;
        let left = system.remaining();
        quadratic::unchanged_within(
            p,
            &mut system.graph,
            &out.primal,
            Claim::Minimum(&at.tolerances),
            left,
        )
    } else {
        out.levels = p
            .rows
            .iter()
            .map(|r| {
                r.residual(&out.primal)
                    .map_or(crate::arithmetic::UNDF, |v| v + r.rhs)
            })
            .collect();
        let left = system.remaining();
        quadratic::unchanged_within(p, &mut system.graph, &out.primal, Claim::Infeasible, left)
    };
    if claim != Some(true) {
        out.model_status = 7;
        out.solve_status = 4;
    }
    Ok(())
}

pub(super) fn decide(
    p: &Problem,
    s: &Solve,
    automatic: bool,
    targets: Option<IpoptTolerances>,
    near_bound: bool,
) -> Result<Decision> {
    let started = Instant::now();
    if s.kind != "cns"
        && let Some(offsets) = Offsets::new(p)?
        && crate::proof::constant_objective(p).is_none()
    {
        let mut decision = in_coordinates(&offsets.p, s, automatic, targets, near_bound)?;
        let before = decision.result.model_status;
        let steps = decision.result.iterations;
        if offsets.restore(p, &mut decision.result, s.line).is_ok() {
            decision.disputed |= before != decision.result.model_status;
            return Ok(decision);
        }
        // What this check cannot decide is no reason to lose the solve.
        let mut rest = p.clone();
        let left = |name: &str, used: f64, default: f64| {
            let limit = p.options.get(name).copied().unwrap_or(default);
            (limit - used).max(1.)
        };
        let steps = left("iterlim", f64::from(steps), 100_000.);
        let seconds = left("reslim", started.elapsed().as_secs_f64(), 60.);
        rest.options.insert("iterlim".into(), steps);
        rest.options.insert("reslim".into(), seconds);
        return in_coordinates(&rest, s, automatic, targets, near_bound);
    }
    in_coordinates(p, s, automatic, targets, near_bound)
}

fn in_coordinates(
    p: &Problem,
    s: &Solve,
    automatic: bool,
    targets: Option<IpoptTolerances>,
    near_bound: bool,
) -> Result<Decision> {
    let started = Instant::now();
    let attempt = super::solve_from(p, s, automatic, targets, near_bound, None)?;
    let Attempt::Rescale {
        mut first,
        scale,
        held,
        limit,
        brief,
    } = attempt
    else {
        return Ok(Decision::from_attempt(attempt));
    };
    let steps = limit.saturating_sub(first.iterations);
    let left = || p.options.get("reslim").copied().unwrap_or(60.) - started.elapsed().as_secs_f64();
    let seconds = left();
    if steps <= 0 || seconds <= 0. {
        first.solve_status = if steps <= 0 { 2 } else { 3 };
        return Ok(Decision::refuse(first));
    }
    let Some(mut next) = decided(in_units(p, &first.primal, scale))? else {
        return Ok(Decision::refuse(first));
    };
    next.options.insert("iterlim".into(), f64::from(steps));
    next.options.insert("reslim".into(), seconds);
    let Some(second) = decided(super::solve_from(
        &next, s, false, targets, near_bound, held,
    ))?
    else {
        return Ok(Decision::refuse(first));
    };
    let mut second = Decision::from_attempt(second);
    let out = &mut second.result;
    first.iterations = first.iterations.saturating_add(out.iterations);
    if out.solve_status == 3 || out.solve_status == 2 && !brief {
        first.solve_status = out.solve_status;
    }
    if !matches!(out.model_status, 2 | 3) || out.primal.is_empty() {
        return Ok(Decision::refuse(first));
    }
    out.iterations = first.iterations;
    if decided(restore(p, s, scale, out, left()))?.is_none() {
        return Ok(Decision::refuse(first));
    }
    second.disputed = out.model_status == 7;
    Ok(second)
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::Value;

    fn solve(objective: &str, data: &str) -> Value {
        run(&Job {
            source: format!(
                "variables x,y,z; equation f; f.. z=e={objective}; {data}
                model m/all/; option nlp=ipopt; solve m using nlp min z;"
            ),
            ..Job::default()
        })
    }

    fn available() -> bool {
        opengams_native::nonlinear::available() && opengams_native::precise::available()
    }

    #[test]
    fn large_fixed_terms_do_not_round_away_the_free_variable() {
        if !available() {
            return;
        }
        let source = "Positive variable x; Variables y,z; y.fx=1e16; Equations c,f;
                      c..y-x=e=1e16-1; f..z=e=x; Model m/all/; m.holdfixed=0;
                      option nlp=ipopt; Solve m using nlp minimizing z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let solved = &out["solves"][0];
        assert_eq!(solved["model_status"], 2, "{out}");
        assert_eq!(solved["primal"], serde_json::json!([1., 1e16, 1.]));
        assert_eq!(solved["equation_levels"][0], 1e16);
    }

    #[test]
    fn a_flat_start_must_not_hide_the_entire_objective() {
        if !available() {
            return;
        }
        let out = solve(
            "0.01*(sqr(x)*(sqr(0.3*y-x)-0.05*sqr(x))+power(x,8)+0.01*power(y,8))",
            "",
        );
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 2, "{out}");
        assert!((r["objective"].as_f64().unwrap() + 6.039489861267809e-8).abs() < 1e-12);
        assert!(r["primal"][1].as_f64().unwrap().abs() > 0.1);
        assert_eq!(r["duals"][0], 1.);
    }

    #[test]
    fn restored_bounds_and_marginals_use_the_original_units() {
        if !available() {
            return;
        }
        let out = solve("1e-6*x", "x.lo=-2;x.up=4;");
        let r = &out["solves"][0];
        assert_eq!(r["model_status"], 2, "{out}");
        assert!((r["objective"].as_f64().unwrap() + 2e-6).abs() < 1e-12);
        assert!((r["reduced_costs"][1].as_f64().unwrap() - 1e-6).abs() < 1e-14);
        assert_eq!(r["duals"][0], 1.);
        let bounded = solve("1e-6*sqr(x)", "z.lo=-1; z.up=1;");
        assert_eq!(bounded["solves"][0]["model_status"], 2, "{bounded}");
        assert_eq!(bounded["solves"][0]["objective"], 0.);
    }

    #[test]
    fn a_rounded_plateau_is_left_along_its_slope_in_one_variable() {
        if !available() {
            return;
        }
        let out = solve(
            "1e-6*(1-exp(-sqr((x-10)/5)))",
            "x.l=100; x.lo=1e-5; x.up=200;",
        );
        let solve = &out["solves"][0];
        assert_eq!(solve["model_status"], 2, "{out}");
        assert_eq!(solve["solve_status"], 1);
        let x = solve["primal"][1].as_f64().unwrap();
        assert!((x - 10.).abs() < 1e-6, "{x}");
    }

    #[test]
    fn a_rounded_plateau_in_two_variables_is_not_called_a_minimum() {
        if !available() {
            return;
        }
        let out = solve(
            "1e-6*(1-exp(-sqr((x-10)/5)-sqr((y-10)/5)))",
            "x.l=100; x.lo=1e-5; x.up=200; y.l=100; y.lo=1e-5; y.up=200;",
        );
        let solve = &out["solves"][0];
        assert_eq!(solve["model_status"], 7, "{out}");
        assert_eq!(solve["solve_status"], 4);
    }

    #[test]
    fn power_of_two_scaling_round_trips_bits_without_mantissa_distortion() {
        use super::{ObjectiveChain, ProblemScale, is_power_of_two, pow2, radix2};
        assert!(
            [0., f64::NAN, f64::INFINITY, 1e-320]
                .into_iter()
                .all(|v| radix2(v).is_none())
        );
        assert!([-40, -13, 0, 17, 40].into_iter().all(|e| {
            let p2 = pow2(e).unwrap();
            is_power_of_two(p2) && radix2(p2) == Some(p2)
        }));
        let (p, _) = crate::nonlinear::tests::generated(
            "variables z,x,y; x.lo=-3.125; x.up=7.75; x.l=1.3; y.l=-2.7; equations o,c1,c2;
             o.. z=e=sqr(x-1.5)+0.375*y; c1.. 3.141592653589793*x+2.718281828459045*y=e=1.4142135623730951;
             c2.. x-0.3*y=l=5.2;",
        );
        let chain = ObjectiveChain::extract(&p, true).unwrap();
        let u = vec![1., pow2(19).unwrap(), pow2(-17).unwrap()];
        let r = vec![1., pow2(-11).unwrap(), pow2(13).unwrap()];
        let sc = ProblemScale::from_units(&p, u, r, pow2(20).unwrap(), Some(&chain), true).unwrap();
        let primal = [-12.345678901234567, 1.3333333333333333, -0.7777777777777778];
        let duals = [1., -std::f64::consts::PI, 0.00012345678901234567];
        let red = [0., std::f64::consts::E, -9.876543210987654];
        let q = sc.scale(&p, &primal).unwrap();
        let mask = (1u64 << 52) - 1;
        let t0 = &p.rows[1].affine.as_ref().unwrap().terms;
        let t1 = &q.rows[1].affine.as_ref().unwrap().terms;
        assert!(
            t0.iter()
                .all(|(&j, &c)| (c.to_bits() & mask) == (t1[&j].to_bits() & mask))
        );
        let ps = sc.scale_primal(&primal).unwrap();
        let (ds, rs) = sc.scale_duals(&duals, &red).unwrap();
        let (pb, db, rb) = sc.unscale(&ps, &ds, &rs).unwrap();
        for (a, b) in primal
            .iter()
            .chain(&duals)
            .chain(&red)
            .zip(pb.iter().chain(&db).chain(&rb))
        {
            assert_eq!(a.to_bits(), b.to_bits());
        }
    }

    #[test]
    fn ruiz_balancing_equilibrates_ill_conditioned_matrix_and_snaps_to_pow2() {
        use super::{RUIZ_PASSES, is_power_of_two, ruiz_balance, ruiz_equilibrate_jacobian};
        let entries = [(0, 0, 1e-8), (0, 1, 1e4), (1, 0, 1e-4), (1, 1, 1e8)];
        let (rs, cs) = ruiz_equilibrate_jacobian(2, 2, &entries, RUIZ_PASSES);
        assert!(rs.iter().chain(&cs).all(|&v| is_power_of_two(v)));
        let (mut rmax, mut cmax) = ([0f64; 2], [0f64; 2]);
        for &(i, j, v) in &entries {
            let s = (rs[i] * v * cs[j]).abs();
            (rmax[i], cmax[j]) = (rmax[i].max(s), cmax[j].max(s));
        }
        assert!(
            rmax.into_iter()
                .chain(cmax)
                .all(|m| (0.25..=4.).contains(&m))
        );
        let sym = [(0, 0, 1e-10), (0, 1, 1e2), (1, 1, 1e10)];
        let s = ruiz_balance(vec![1., 1.], &sym, RUIZ_PASSES);
        let max_e = sym
            .iter()
            .fold(0f64, |m, &(i, j, v)| m.max((v * s[i] * s[j]).abs()));
        assert!((max_e - 1.).abs() < 1e-6, "{max_e}");
    }

    #[test]
    fn objective_chain_extraction_and_bounded_scaling_prevent_rounding_blowup() {
        use super::{MAX_OBJ_EXP, ObjectiveChain, bounded_objective_factor, is_power_of_two, pow2};
        for bad in [0., -1., f64::NAN, f64::INFINITY, 1e-320] {
            assert_eq!(bounded_objective_factor(bad, 0.), 1.);
        }
        assert_eq!(
            (
                bounded_objective_factor(1e-40, 0.),
                bounded_objective_factor(1e40, 0.),
                bounded_objective_factor(1e-18, 1e6)
            ),
            (pow2(MAX_OBJ_EXP).unwrap(), pow2(-MAX_OBJ_EXP).unwrap(), 1.)
        );
        let f_mod = bounded_objective_factor(1e-6, 1e6);
        assert!(is_power_of_two(f_mod) && 1e6 * f_mod <= 1_073_741_824.0);
        let (p, _) = crate::nonlinear::tests::generated(
            "variables z,w,x; x.l=1; equations f,h; f.. z=e=w; h.. w=e=1e6+1e-18*sqr(x);",
        );
        let chain = ObjectiveChain::extract(&p, true).unwrap();
        let x: Vec<_> = p.cols.iter().map(|c| c.initial).collect();
        assert_eq!((chain.links.len(), chain.links[0].col), (2, 0));
        assert_eq!(chain.bounded_factor(&p, &x), 1.);
        let bad =
            crate::nonlinear::tests::generated("variables z,x; equation f; f.. sqr(z)=e=x;").0;
        assert!(ObjectiveChain::extract(&bad, true).is_none());
    }

    #[test]
    fn power_of_two_rescaling_metamorphic_invariants() {
        if !available() {
            return;
        }
        let go = |source: String| {
            run(&Job {
                source,
                ..Default::default()
            })["solves"][0]
                .clone()
        };
        for (sx, sr, so) in [
            (1., 1., 1.),
            (64., 1. / 64., 64.),
            (1. / 64., 64., 1. / 64.),
            (4096., 1. / 4096., 1. / 1024.),
            (1. / 4096., 4096., 1024.),
        ] {
            let s = go(format!(
                "variables z,x,y; x.lo=0; x.up={}; x.l={}; y.l={}; equations o,c;
                 o.. z=e={so}*(sqr({sx}*x-2)+0.5*sqr({sx}*y-1)); c.. {sr}*({sx}*x+{sx}*y)=e={sr}*4;
                 model m/all/; solve m using nlp min z;",
                10. / sx,
                1. / sx,
                1. / sx
            ));
            let (x, y) = (
                s["primal"][1].as_f64().unwrap() * sx,
                s["primal"][2].as_f64().unwrap() * sx,
            );
            assert!(
                s["model_status"] == 2 && (x - 7. / 3.).abs() < 1e-6 && (y - 5. / 3.).abs() < 1e-6,
                "{s}"
            );
        }
        for sc in [1. / 4096., 1. / 64., 1., 64., 4096.] {
            let st = go(format!(
                "variables z,x; x.lo=0; x.up=1; equations o,c1,c2; o.. z=e={sc}*sqr(x);
                 c1.. {sc}*x=g={sc}*2; c2.. {sc}*x=l={sc}*1; model m/all/; solve m using nlp min z;"
            ))["model_status"]
                .as_i64()
                .unwrap();
            assert!(
                !matches!(st, 1 | 2 | 16),
                "promoted infeasible at {sc}: {st}"
            );
            let s = go(format!(
                "variables z,x,y; x.lo=-1; x.up=1; y.lo=-1; y.up=1; x.l=0; y.l=0;
                 equation o; o.. z=e={sc}*(sqr(x)-sqr(y)); model m/all/; solve m using nlp min z;"
            ));
            assert!(
                s["model_status"] != 2 || s["primal"][2].as_f64().unwrap().abs() > 0.5,
                "{sc}: {s}"
            );
        }
    }

    #[test]
    fn tiny_unit_quadratic_plan_and_ill_scaled_cases_stay_exact() {
        if !available() {
            return;
        }
        let go = |s: &str| {
            run(&Job {
                source: s.into(),
                ..Default::default()
            })["solves"][0]
                .clone()
        };
        let s = go(
            "set t/1*10/; variables loss,x(t),u(t),rep(t); equations o,e(t),r(t);
             o.. loss =e= sum(t, sqr(x(t)) + 0.5*sqr(u(t)));
             e(t).. x(t) =e= 0.8*x(t-1) - 0.5*u(t) + 5e-5$(ord(t)=1);
             r(t).. rep(t) =e= 2*x(t) + u(t); u.lo(t) = -1; u.up(t) = 1.5e-5;
             model m/all/; solve m using nlp min loss;",
        );
        assert!(
            s["model_status"] == 2 && s["objective"].as_f64().unwrap() < 1e-8,
            "{s}"
        );
        let ill = go("variables z,x; x.l=1; x.lo=-10; x.up=10; equation o;
             o.. z =e= 1e6 + 1e-18*sqr(x - 3); model m/all/; solve m using nlp min z;");
        assert!(
            ill["model_status"] != 2 || (ill["primal"][1].as_f64().unwrap() - 3.).abs() < 1e-3,
            "{ill}"
        );
    }

    #[test]
    fn units_that_lose_a_bit_or_the_range_are_refused() {
        use super::{ProblemScale, pow2};
        let two = |e: i32| 2f64.powi(e);
        let above = |v: f64| f64::from_bits(v.to_bits() + 1);
        let p = crate::nonlinear::tests::generated(
            "variables z,x,y; equations o,c; o.. z=e=sqr(x)+y; c.. 3*x+y=l=5;",
        )
        .0;
        let units = |u: i32, r: i32| (vec![1., pow2(u).unwrap(), 1.], vec![1., pow2(r).unwrap()]);
        let make = |p: &_, u, r| {
            let (u, r) = units(u, r);
            ProblemScale::from_units(p, u, r, 1., None, true)
        };
        let start = [0., 1., 1.];
        assert!(make(&p, 300, 0).unwrap().scale(&p, &start).is_some());
        // Bounds: 2^-800 becomes 0, and 2^-750 loses its last bit.
        for (lo, kept) in [
            (two(-800), false),
            (above(two(-750)), false),
            (two(-750), true),
            (0., true),
            (f64::NEG_INFINITY, true),
        ] {
            let mut q = p.clone();
            q.cols[1].lo = lo;
            assert_eq!(make(&q, 300, 0).is_some(), kept, "{lo}");
            // The fields are open, so the transform checks its data itself.
            let (col_units, row_scales) = units(300, 0);
            let scale = ProblemScale {
                col_units,
                row_scales,
                obj_scale: 1.,
            };
            assert_eq!(scale.scale(&q, &start).is_some(), kept, "{lo}");
        }
        // Coefficients and right-hand sides, in both directions.
        for (coef, u, r, kept) in [
            (two(800), 300, 0, false),
            (two(-800), -300, 0, false),
            (two(800), 300, -300, true),
            (two(-1000), -300, 300, true),
        ] {
            let mut q = p.clone();
            let terms = &mut q.rows[1].affine.as_mut().unwrap().terms;
            *terms.get_mut(&1).unwrap() = coef;
            assert_eq!(make(&q, u, r).is_some(), kept, "{coef}");
        }
        for (rhs, r) in [(above(two(-750)), -300), (two(800), 300)] {
            let mut q = p.clone();
            q.rows[1].rhs = rhs;
            assert!(make(&q, 0, r).is_none(), "{rhs}");
        }
        // Levels and prices on both ways.
        let scale = make(&p, 300, -300).unwrap();
        let tiny = above(two(-750));
        assert!(scale.scale_primal(&[0., tiny, 0.]).is_none());
        assert!(scale.scale_duals(&[0., tiny], &[0.; 3]).is_some());
        assert!(scale.scale_duals(&[0., two(800)], &[0.; 3]).is_none());
        assert!(scale.unscale(&[0.; 3], &[0., tiny], &[0.; 3]).is_none());
        assert!(scale.unscale(&[0.; 3], &[0.; 2], &[0., tiny, 0.]).is_none());
        let back = make(&p, -300, 0).unwrap();
        assert!(back.unscale_primal(&[0., tiny, 0.]).is_none());
    }
}
