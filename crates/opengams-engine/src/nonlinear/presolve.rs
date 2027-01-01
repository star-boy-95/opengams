//! Structurally proven, strictly reversible NLP presolve (candidate generation
//! only; original-space verification always runs on the unreduced problem).
use super::scaling::{blocked_sets, col_incidence, row_all_cols, row_linear_coef};
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::generate::{Problem, Row};
use crate::rational::Q;
use crate::results::Solution;
use num_traits::{One, ToPrimitive, Zero};
use std::collections::{BTreeMap, BTreeSet};

const MAX_COMPONENT: usize = 64;
const MAX_PIN_MAG: f64 = 1e4;
type LinForm = BTreeMap<usize, Q>;

#[derive(Clone, Debug)]
pub(crate) struct PeeledReport {
    pub row: usize,
    pub col: usize,
    pub coef: f64,
}

#[derive(Clone, Debug)]
pub(crate) struct InvariantPin {
    pub pinned_col: usize,
    pub direction: Vec<(usize, f64)>,
}

#[derive(Clone, Debug)]
pub(crate) struct Presolve {
    pub reduced: Problem,
    pub peeled: Vec<PeeledReport>,
    pub pins: Vec<InvariantPin>,
    col_map: Vec<usize>,
    row_map: Vec<usize>,
    orig_cols: usize,
    orig_rows: usize,
}

/// True when `ops` is a total polynomial (no partial domains, no division by
/// non-constant or zero, no `Absent` steps).
fn is_total_polynomial(ops: &[Step]) -> bool {
    let mut nz_const = Vec::new();
    for &op in ops {
        let is_nz = match op {
            Step::Number(x) if x.is_finite() => x.abs() > 1e-300,
            Step::Column(_) => false,
            Step::Neg | Step::Function("sqr") if !nz_const.is_empty() => {
                nz_const.pop();
                false
            }
            Step::Binary(Op::Add | Op::Sub | Op::Mul) if nz_const.len() >= 2 => {
                nz_const.truncate(nz_const.len() - 2);
                false
            }
            Step::Binary(Op::Div) if nz_const.len() >= 2 && nz_const.pop() == Some(true) => {
                nz_const.pop();
                false
            }
            _ => return false,
        };
        nz_const.push(is_nz);
    }
    nz_const.len() == 1
}

/// The exact coefficient of a column that the steps contain only linearly.
fn exact_coef(ops: &[Step], col: usize, number: fn(f64) -> Option<Q>) -> Option<Q> {
    let mut mask = vec![false; col + 1];
    mask[col] = true;
    let mut forms = Vec::new();
    let mut whole = linear_form(ops, &mask, number, &mut forms)?;
    // Any other form is an argument, a factor or a divisor.
    if forms.is_empty() {
        whole.remove(&col)
    } else {
        None
    }
}

/// Whether the written row defines the column with the coefficient that its
/// collected form has. What rounding leaves of 0 does not: with
/// 1234567.1*y - 1234567*y - 0.1*y the row says nothing about y. Neither the
/// numbers as written in decimals nor their binary values may cancel.
fn defines(r: &Row, col: usize, coef: f64) -> bool {
    r.expression.is_empty()
        || [crate::proof::decimal, Q::from_float]
            .into_iter()
            .all(|number| {
                exact_coef(&r.expression, col, number)
                    .and_then(|c| c.to_f64())
                    .is_some_and(|c| c != 0. && (c - coef).abs() <= 1e-9 * coef.abs())
            })
}

fn eligible_free(p: &Problem, has_obj: bool) -> (Vec<bool>, BTreeSet<usize>) {
    let (b_rows, blocked) = blocked_sets(p);
    let first = usize::from(has_obj);
    let el = (0..p.cols.len())
        .map(|j| {
            let v = &p.cols[j];
            j >= first
                && v.lo == f64::NEG_INFINITY
                && v.up == f64::INFINITY
                && !v.integer
                && !blocked.contains(&j)
        })
        .collect();
    (el, b_rows)
}

fn extract_reports(
    p: &Problem,
    el: &[bool],
    b_rows: &BTreeSet<usize>,
) -> (Vec<PeeledReport>, Vec<bool>, Vec<bool>) {
    let (n, m) = (p.cols.len(), p.rows.len());
    let col_rows = col_incidence(p);
    let mut active: Vec<_> = col_rows.iter().map(Vec::len).collect();
    let (mut p_row, mut p_col) = (vec![false; m], vec![false; n]);
    let mut q: Vec<_> = (0..n).filter(|&j| el[j] && active[j] == 1).collect();
    let mut peeled = Vec::new();
    while let Some(j) = q.pop() {
        if p_col[j] || !el[j] || active[j] != 1 {
            continue;
        }
        let Some(&i) = col_rows[j].iter().find(|&&r| !p_row[r]) else {
            continue;
        };
        let r = &p.rows[i];
        // Folding can cancel a term that has a domain, as the logarithm in
        // log(1e16*x+x-1e16*x+1). So what is written has to be total itself.
        let written = r.expression.is_empty() || is_total_polynomial(&r.expression);
        let collected = r.affine.is_some() || is_total_polynomial(&r.folded);
        if b_rows.contains(&i)
            || !written
            || !collected
            || r.expression
                .iter()
                .chain(&r.folded)
                .any(|s| matches!(s, Step::Absent(_)))
        {
            continue;
        }
        let Some(coef) = row_linear_coef(r, j).filter(|&c| defines(r, j, c)) else {
            continue;
        };
        (p_row[i], p_col[j]) = (true, true);
        peeled.push(PeeledReport {
            row: i,
            col: j,
            coef,
        });
        for k in row_all_cols(r) {
            if k < n && !p_col[k] {
                active[k] = active[k].saturating_sub(1);
                if el[k] && active[k] == 1 {
                    q.push(k);
                }
            }
        }
    }
    (peeled, p_col, p_row)
}

fn lin_axpy(mut a: LinForm, b: &LinForm, c: &Q) -> LinForm {
    if c.is_zero() {
        return a;
    }
    for (&k, v) in b {
        let e = a.entry(k).or_insert_with(Q::zero);
        *e = e.clone() + v.clone() * c.clone();
        if e.is_zero() {
            a.remove(&k);
        }
    }
    a
}

/// Collect exact rational linear forms in `eligible` variables across `ops`.
fn collect_forms_steps(ops: &[Step], eligible: &[bool], forms: &mut Vec<LinForm>) -> bool {
    let whole = linear_form(ops, eligible, Q::from_float, forms);
    whole.is_some_and(|m| {
        if !m.is_empty() {
            forms.push(m);
        }
        true
    })
}

/// The linear part of the whole of `ops` in the `eligible` variables. The
/// forms on which its other parts depend are added to `forms`.
fn linear_form(
    ops: &[Step],
    eligible: &[bool],
    number: fn(f64) -> Option<Q>,
    forms: &mut Vec<LinForm>,
) -> Option<LinForm> {
    enum V {
        Num(Q),
        Lin(LinForm),
        Bad,
    }
    use V::*;
    let mut emit = |v: V| match v {
        Num(_) => true,
        Lin(m) => {
            if !m.is_empty() {
                forms.push(m);
            }
            true
        }
        Bad => false,
    };
    let (one, neg) = (Q::one(), -Q::one());
    let mut s = Vec::new();
    for &op in ops {
        let next = match op {
            Step::Number(x) => number(x).map_or(Bad, Num),
            Step::Column(j) => Lin(if eligible.get(j) == Some(&true) {
                BTreeMap::from([(j, one.clone())])
            } else {
                LinForm::new()
            }),
            Step::Absent(_) => Bad,
            Step::Neg => match s.pop() {
                Some(Num(c)) => Num(-c),
                Some(Lin(m)) => Lin(lin_axpy(LinForm::new(), &m, &neg)),
                _ => Bad,
            },
            Step::Binary(bop @ (Op::Add | Op::Sub | Op::Mul | Op::Div)) => {
                let (b, a) = (s.pop()?, s.pop()?);
                match (bop, a, b) {
                    (Op::Add, Num(x), Num(y)) => Num(x + y),
                    (Op::Sub, Num(x), Num(y)) => Num(x - y),
                    (Op::Mul, Num(x), Num(y)) => Num(x * y),
                    (Op::Div, Num(x), Num(y)) if !y.is_zero() => Num(x / y),
                    (Op::Add | Op::Sub, Lin(m), Num(_)) | (Op::Add, Num(_), Lin(m)) => Lin(m),
                    (Op::Sub, Num(_), Lin(m)) => Lin(lin_axpy(LinForm::new(), &m, &neg)),
                    (Op::Add, Lin(m), Lin(n)) => Lin(lin_axpy(m, &n, &one)),
                    (Op::Sub, Lin(m), Lin(n)) => Lin(lin_axpy(m, &n, &neg)),
                    (Op::Mul, Num(c), Lin(m)) | (Op::Mul, Lin(m), Num(c)) => {
                        Lin(lin_axpy(LinForm::new(), &m, &c))
                    }
                    (Op::Div, Lin(m), Num(y)) if !y.is_zero() => {
                        Lin(lin_axpy(LinForm::new(), &m, &(one.clone() / y)))
                    }
                    (Op::Mul | Op::Div, a @ (Lin(_) | Num(_)), b @ Lin(_)) => {
                        if emit(a) && emit(b) {
                            Lin(LinForm::new())
                        } else {
                            Bad
                        }
                    }
                    _ => Bad,
                }
            }
            _ => {
                let a = op.arity();
                if s.len() < a {
                    return None;
                }
                let ok = s.drain(s.len() - a..).fold(true, |acc, v| acc & emit(v));
                if ok { Lin(LinForm::new()) } else { Bad }
            }
        };
        s.push(next);
    }
    match (s.pop()?, s.is_empty()) {
        (Num(_), true) => Some(LinForm::new()),
        (Lin(m), true) => Some(m),
        _ => None,
    }
}

fn collect_row_forms(r: &Row, eligible: &[bool], forms: &mut Vec<LinForm>) -> bool {
    let ok = if let Some(a) = &r.affine {
        let mut f = LinForm::new();
        for (&j, &c) in a.terms.iter().filter(|&(&j, _)| eligible[j]) {
            let Some(q) = Q::from_float(c) else {
                return false;
            };
            if !q.is_zero() {
                f.insert(j, q);
            }
        }
        if !f.is_empty() {
            forms.push(f);
        }
        true
    } else {
        collect_forms_steps(&r.folded, eligible, forms)
    };
    ok && (r.expression.is_empty() || collect_forms_steps(&r.expression, eligible, forms))
}

/// Independently verify syntactically in exact rational arithmetic that `v` is
/// invariant across bounds, objective, all rows, domains, and `ifthen` branches.
pub(crate) fn verify_invariant_direction(p: &Problem, has_obj: bool, v: &LinForm) -> bool {
    let (el, _) = eligible_free(p, has_obj);
    if v.is_empty() || v.values().any(Q::is_zero) || !v.keys().all(|&j| el.get(j) == Some(&true)) {
        return false;
    }
    let mut mask = vec![false; p.cols.len()];
    for &j in v.keys() {
        mask[j] = true;
    }
    let mut forms = Vec::new();
    for r in &p.rows {
        if r.pair.is_some_and(|j| v.contains_key(&j)) || !collect_row_forms(r, &mask, &mut forms) {
            return false;
        }
    }
    forms.iter().all(|f| {
        f.iter()
            .filter_map(|(&j, c)| v.get(&j).map(|vj| c.clone() * vj.clone()))
            .fold(Q::zero(), |a, b| a + b)
            .is_zero()
    })
}

fn exact_null_space(cols: &[usize], forms: &[LinForm]) -> Vec<(usize, LinForm)> {
    let k = cols.len();
    let pos: BTreeMap<_, _> = cols.iter().enumerate().map(|(i, &c)| (c, i)).collect();
    let mut mat = vec![vec![Q::zero(); k]; forms.len()];
    for (row, f) in mat.iter_mut().zip(forms) {
        for (&c, val) in f {
            if let Some(&i) = pos.get(&c) {
                row[i] = val.clone();
            }
        }
    }
    let (m, mut pivs, mut r) = (mat.len(), Vec::new(), 0);
    for c in 0..k {
        let Some(p) = (r..m).find(|&i| !mat[i][c].is_zero()) else {
            continue;
        };
        mat.swap(r, p);
        let inv = Q::one() / mat[r][c].clone();
        for x in &mut mat[r][c..] {
            *x = x.clone() * inv.clone();
        }
        let pr = mat[r].clone();
        for (i, row) in mat.iter_mut().enumerate() {
            if i != r && !row[c].is_zero() {
                let f = row[c].clone();
                for (d, s) in row[c..].iter_mut().zip(&pr[c..]) {
                    *d = d.clone() - f.clone() * s.clone();
                }
            }
        }
        pivs.push((r, c));
        r += 1;
        if r == m {
            break;
        }
    }
    let is_piv: BTreeSet<_> = pivs.iter().map(|&(_, c)| c).collect();
    (0..k)
        .filter(|c| !is_piv.contains(c))
        .map(|fi| {
            let mut dir = BTreeMap::from([(cols[fi], Q::one())]);
            for &(ri, pi) in &pivs {
                if !mat[ri][fi].is_zero() {
                    dir.insert(cols[pi], -mat[ri][fi].clone());
                }
            }
            (cols[fi], dir)
        })
        .collect()
}

fn extract_invariant_pins(p: &Problem, has_obj: bool) -> Vec<(InvariantPin, f64)> {
    let n = p.cols.len();
    let (mut el, _) = eligible_free(p, has_obj);
    if !el.iter().any(|&e| e) {
        return Vec::new();
    }
    let mut forms = Vec::new();
    for r in &p.rows {
        if !collect_row_forms(r, &el, &mut forms) {
            for j in row_all_cols(r) {
                if let Some(s) = el.get_mut(j) {
                    *s = false;
                }
            }
        }
    }
    let mut changed = true;
    while std::mem::take(&mut changed) {
        for f in &mut forms {
            f.retain(|j, _| el[*j]);
            if f.len() == 1 && std::mem::replace(&mut el[*f.keys().next().unwrap()], false) {
                changed = true;
            }
        }
        forms.retain(|f| !f.is_empty());
    }
    let mut par: Vec<_> = (0..n).collect();
    let root = |p: &mut [usize], mut x: usize| {
        while p[x] != x {
            (p[x], x) = (p[p[x]], p[x]);
        }
        x
    };
    for f in &forms {
        let mut ks = f.keys().copied();
        if let Some(r0) = ks.next().map(|k| root(&mut par, k)) {
            ks.for_each(|k| {
                let rk = root(&mut par, k);
                par[rk] = r0;
            });
        }
    }
    let mut comps: BTreeMap<usize, (Vec<usize>, Vec<LinForm>)> = BTreeMap::new();
    for (j, &ok) in el.iter().enumerate() {
        if ok {
            comps.entry(root(&mut par, j)).or_default().0.push(j);
        }
    }
    for f in forms {
        if let Some(&k) = f.keys().next() {
            comps.entry(root(&mut par, k)).or_default().1.push(f);
        }
    }
    let mut pins = Vec::new();
    for (_, (comp, cforms)) in comps {
        if comp.len() > MAX_COMPONENT {
            continue;
        }
        for (fc, dir_q) in exact_null_space(&comp, &cforms) {
            if !verify_invariant_direction(p, has_obj, &dir_q) {
                continue;
            }
            let dir: Option<Vec<_>> = dir_q
                .iter()
                .map(|(&j, q)| {
                    let f = q.to_f64()?;
                    (f.is_finite() && f != 0. && Q::from_float(f).as_ref() == Some(q))
                        .then_some((j, f))
                })
                .collect();
            if let Some(direction) = dir {
                let init = p.cols[fc].initial;
                let pv = if init.is_finite() && init.abs() <= MAX_PIN_MAG {
                    init
                } else {
                    0.
                };
                pins.push((
                    InvariantPin {
                        pinned_col: fc,
                        direction,
                    },
                    pv,
                ));
            }
        }
    }
    pins
}

fn remap_steps(ops: &[Step], map: &[Option<usize>]) -> Option<Vec<Step>> {
    ops.iter()
        .map(|&op| match op {
            Step::Column(j) => Some(Step::Column((*map.get(j)?)?)),
            other => Some(other),
        })
        .collect()
}

/// The point `x + t * direction`, if floats hold every level of it. A rounded
/// one is another point: 1 is lost in x + y if both go from 1e0 to 5e17.
fn moved_exactly(x: &[f64], direction: &[(usize, f64)], t: f64) -> Option<Vec<f64>> {
    let mut to = x.to_vec();
    for &(j, v) in direction {
        to[j] = x[j] + t * v;
        let step = Q::from_float(t)? * Q::from_float(v)?;
        if Q::from_float(to[j])? != Q::from_float(x[j])? + step {
            return None;
        }
    }
    Some(to)
}

impl Presolve {
    pub(crate) fn extract(p: &Problem, has_obj: bool) -> Self {
        let (orig_cols, orig_rows) = (p.cols.len(), p.rows.len());
        let (el, b_rows) = eligible_free(p, has_obj);
        let (mut peeled, p_col, p_row) = extract_reports(p, &el, &b_rows);
        let (mut reduced, mut col_map, mut row_map): (_, Vec<_>, Vec<_>) = (
            p.clone(),
            (0..orig_cols).collect(),
            (0..orig_rows).collect(),
        );
        if !peeled.is_empty() {
            let (mut o2n_c, mut o2n_r) = (vec![None; orig_cols], vec![None; orig_rows]);
            let cols: Vec<_> = p
                .cols
                .iter()
                .enumerate()
                .filter(|&(j, _)| !p_col[j])
                .enumerate()
                .map(|(nj, (j, c))| {
                    o2n_c[j] = Some(nj);
                    c.clone()
                })
                .collect();
            let rows: Option<Vec<_>> = p
                .rows
                .iter()
                .enumerate()
                .filter(|&(i, _)| !p_row[i])
                .enumerate()
                .map(|(ni, (i, row))| {
                    let mut r = row.clone();
                    if let Some(a) = &mut r.affine {
                        a.remap(&o2n_c);
                    }
                    r.expression = remap_steps(&r.expression, &o2n_c)?;
                    r.folded = remap_steps(&r.folded, &o2n_c)?;
                    r.pair = r.pair.and_then(|j| o2n_c[j]);
                    o2n_r[i] = Some(ni);
                    Some(r)
                })
                .collect();
            if let Some(rows) = rows {
                col_map = (0..orig_cols).filter(|&j| !p_col[j]).collect();
                row_map = (0..orig_rows).filter(|&i| !p_row[i]).collect();
                (reduced.cols, reduced.rows) = (cols, rows);
                reduced.branches = p
                    .branches
                    .iter()
                    .filter_map(|(i, cs)| {
                        Some((
                            o2n_r[*i]?,
                            cs.iter().map(|&j| o2n_c[j]).collect::<Option<_>>()?,
                        ))
                    })
                    .collect();
                reduced.left_out = p.left_out.iter().filter_map(|&i| o2n_r[i]).collect();
                reduced.known = p.known.iter().filter_map(|&i| o2n_r[i]).collect();
                reduced.mcp_columns = p.mcp_columns.iter().filter_map(|&j| o2n_c[j]).collect();
            } else {
                peeled.clear();
            }
        }
        let mut pins = Vec::new();
        for (mut pin, val) in extract_invariant_pins(&reduced, has_obj) {
            let v = &mut reduced.cols[pin.pinned_col];
            (v.lo, v.up, v.initial) = (val, val, val);
            pin.pinned_col = col_map[pin.pinned_col];
            pin.direction.iter_mut().for_each(|(j, _)| *j = col_map[*j]);
            pins.push(pin);
        }
        Self {
            reduced,
            peeled,
            pins,
            col_map,
            row_map,
            orig_cols,
            orig_rows,
        }
    }

    pub(crate) fn is_empty(&self) -> bool {
        self.peeled.is_empty() && self.pins.is_empty()
    }

    pub(crate) fn postsolve_primal(&self, orig: &Problem, rx: &[f64]) -> Option<Vec<f64>> {
        if rx.len() != self.col_map.len()
            || orig.cols.len() != self.orig_cols
            || orig.rows.len() != self.orig_rows
            || !rx.iter().all(|v| v.is_finite())
        {
            return None;
        }
        let mut x = vec![0.; self.orig_cols];
        for (&oj, &val) in self.col_map.iter().zip(rx) {
            x[oj] = val;
        }
        for pin in &self.pins {
            let n2: f64 = pin.direction.iter().map(|(_, v)| v * v).sum();
            let t = pin
                .direction
                .iter()
                .map(|&(j, v)| v * (orig.cols[j].initial - x[j]))
                .sum::<f64>()
                / n2;
            if pin.direction.len() < 2 || !(n2 > 0. && t.is_finite() && t != 0.) {
                continue;
            }
            // A step with half of the digits leaves room to add it exactly.
            // Only then are the forms, and with them the optimum, the same.
            let Some(sh) = moved_exactly(&x, &pin.direction, f64::from(t as f32)) else {
                continue;
            };
            let supp: BTreeSet<_> = pin.direction.iter().map(|&(j, _)| j).collect();
            let res = |pt: &[f64]| {
                self.row_map
                    .iter()
                    .map(|&i| &orig.rows[i])
                    .filter(|r| r.sense != "n" && r.columns().any(|j| supp.contains(&j)))
                    .try_fold(0f64, |acc, r| {
                        let v = r.residual(pt).ok()?;
                        Some(acc.max(match r.sense {
                            "l" => v.max(0.),
                            "g" => (-v).max(0.),
                            _ => v.abs(),
                        }))
                    })
            };
            if let (Some(b), Some(a)) = (res(&x), res(&sh))
                && a <= b.max(1e-12)
            {
                x = sh;
            }
        }
        for peel in self.peeled.iter().rev() {
            let row = &orig.rows[peel.row];
            x[peel.col] = 0.;
            let val = -row.residual(&x).ok()? / peel.coef;
            if !val.is_finite() {
                return None;
            }
            x[peel.col] = val;
            if let Ok(r) = row.residual(&x)
                && (val - r / peel.coef).is_finite()
            {
                x[peel.col] = val - r / peel.coef;
            }
        }
        x.iter().all(|v| v.is_finite()).then_some(x)
    }

    pub(crate) fn postsolve_solution(&self, orig: &Problem, sol: &Solution) -> Option<Solution> {
        let primal = self.postsolve_primal(orig, &sol.primal)?;
        let scatter = |n, map: &[usize], vals: &[f64]| {
            let mut out = if vals.len() == map.len() {
                vec![0.; n]
            } else {
                return Vec::new();
            };
            map.iter().zip(vals).for_each(|(&i, &v)| out[i] = v);
            out
        };
        let duals = scatter(self.orig_rows, &self.row_map, &sol.duals);
        let mut reduced = scatter(self.orig_cols, &self.col_map, &sol.reduced);
        if !reduced.is_empty() {
            self.pins.iter().for_each(|p| reduced[p.pinned_col] = 0.);
        }
        Some(Solution {
            levels: super::levels(orig, &primal),
            objective: sol.objective.map(|_| primal[0]),
            primal,
            duals,
            reduced,
            ..sol.clone()
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, run};

    fn build(source: &str) -> Problem {
        crate::nonlinear::tests::generated(source).0
    }

    #[test]
    fn peels_chained_free_affine_and_polynomial_reports_with_exact_postsolve() {
        let p = build(
            "variables z,x,r1,r2,r3; equations o,e1,e2,e3;
             o.. z=e=sqr(x-3); e1.. r1=e=2*x+5; e2.. r2=e=3*r1-x+1; e3.. r3=e=sqr(x)+r1;",
        );
        let pr = Presolve::extract(&p, true);
        assert_eq!((pr.peeled.len(), pr.pins.len()), (3, 0));
        assert_eq!((pr.reduced.cols.len(), pr.reduced.rows.len()), (2, 1));
        let red_sol = Solution {
            model_status: 2,
            solve_status: 1,
            primal: vec![0., 3.],
            duals: vec![1.],
            reduced: vec![0., 0.],
            objective: Some(0.),
            ..Default::default()
        };
        let sol = pr.postsolve_solution(&p, &red_sol).unwrap();
        let at = |n: &str| sol.primal[p.cols.iter().position(|c| c.name == n).unwrap()];
        assert!((at("r1") - 11.).abs() < 1e-14 && (at("r2") - 31.).abs() < 1e-14);
        assert!((at("r3") - 20.).abs() < 1e-14);
        assert!(
            pr.peeled
                .iter()
                .all(|r| sol.duals[r.row] == 0. && sol.reduced[r.col] == 0.)
        );
    }

    #[test]
    fn pins_exact_affine_invariant_subspace_and_reconstructs_representative() {
        let p = build("variables z,x1,x2; x1.l=1; x2.l=2; equations o; o.. z=e=sqr(x1+x2-7);");
        let pr = Presolve::extract(&p, true);
        assert!(pr.peeled.is_empty() && pr.pins.len() == 1 && pr.pins[0].direction.len() == 2);
        let mut rx = vec![0.; pr.reduced.cols.len()];
        let idx = |n: &str| pr.reduced.cols.iter().position(|c| c.name == n).unwrap();
        let (i1, i2) = (idx("x1"), idx("x2"));
        let (fix, free) = if pr.reduced.cols[i2].lo == pr.reduced.cols[i2].up {
            (i2, i1)
        } else {
            (i1, i2)
        };
        (rx[fix], rx[free]) = (pr.reduced.cols[fix].lo, 7. - pr.reduced.cols[fix].lo);
        let ox = pr.postsolve_primal(&p, &rx).unwrap();
        let at = |n: &str| ox[p.cols.iter().position(|c| c.name == n).unwrap()];
        assert!((at("x1") - 3.).abs() < 1e-12 && (at("x2") - 4.).abs() < 1e-12);
    }

    #[test]
    fn never_peels_or_pins_forbidden_structures() {
        for src in [
            "variables z,x,y; y.lo=0; equations o,e; o.. z=e=sqr(x-2); e.. y=e=2*x+1;",
            "variables z,x,y; y.up=10; equations o,e; o.. z=e=sqr(x-2); e.. y=e=2*x+1;",
            "variables z,x,y; y.lo=-5; y.up=5; equations o,e; o.. z=e=sqr(x-2); e.. y=e=2*x+1;",
            "variables z,x,y; equations o,e; o.. z=e=sqr(x-1); e.. sqr(y)=e=4;",
            "variables z,x,y; x.l=2; equations o,e; o.. z=e=sqr(x-2); e.. y=e=log(x);",
            "variables z,x,y; x.l=2; equations o,e; o.. z=e=sqr(x-2); e.. y=e=1/x;",
            "variables z,x,y; x.l=2; equations o,e; o.. z=e=sqr(x-2); e.. y=e=sqrt(x);",
        ] {
            let pr = Presolve::extract(&build(src), true);
            assert!(pr.peeled.is_empty(), "{src}");
        }
        for src in [
            "variables z,c,a,d; a.lo=0; d.lo=0; equations o,e; o.. z=e=sqr(c-3); e.. a-d=e=c;",
            "variables z,c,a,d; a.lo=0; equations o,e,f; o.. z=e=sqr(c-3); e.. a+d=l=c; f.. a+d=g=c-1;",
            "variables z,c,a,d; a.up=10; equations o,e; o.. z=e=sqr(c-3); e.. a+d=l=c;",
            "variables z,x1,x2; equations o,e1,e2; o.. z=e=sqr(x1+x2-2); e1.. x1+x2=l=5; e2.. x1+(1+1e-12)*x2=g=1;",
            "variables z,p1,p2,x; p1.l=1; p2.l=1; x.l=1; equations o,e1,e2; o.. z=e=sqr(x-1); e1.. p1/p2=e=2; e2.. x*p1=e=p2;",
        ] {
            assert!(
                Presolve::extract(&build(src), true).pins.is_empty(),
                "{src}"
            );
        }
        let mcp = crate::nonlinear::newton::tests::problem(
            "variables x,y; equations e1,e2; e1.. x=e=1; e2.. y=e=2*x; model test /e1.x, e2.y/;",
            "mcp",
        );
        assert!(Presolve::extract(&mcp, false).is_empty());
        let mut br =
            build("variables z,x1,x2,y; equations o,e; o.. z=e=sqr(x1+x2-2); e.. y=e=x1+x2;");
        let col = |n: &str| br.cols.iter().position(|c| c.name == n).unwrap();
        br.branches.push((1, vec![col("y"), col("x1")]));
        assert!(Presolve::extract(&br, true).is_empty());
    }

    #[test]
    fn solves_nlp_with_reports_and_invariant_pairs_verified_in_original_space() {
        if !opengams_native::precise::available() {
            return;
        }
        let out = run(&Job {
            source: "variables z,x,a,b,r1,r2; a.l=1; b.l=1; equations o,e1,e2,e3,e4;
                o.. z=e=sqr(x-4)+sqr(a+b-6); e1.. a+b=l=10; e2.. a+b=g=2;
                e3.. r1=e=2*x+a+b; e4.. r2=e=3*r1-5; model m/all/; solve m using nlp min z;"
                .into(),
            ..Default::default()
        });
        let s = &out["solves"][0];
        assert_eq!(s["model_status"], 2, "{out}");
        assert!(s["objective"].as_f64().unwrap().abs() < 1e-10, "{s}");
        let cols = s["columns"].as_array().unwrap();
        let val = |n: &str| {
            s["primal"][cols.iter().position(|c| c[0] == n).unwrap()]
                .as_f64()
                .unwrap()
        };
        assert!((val("x") - 4.).abs() < 1e-7 && (val("a") + val("b") - 6.).abs() < 1e-7);
        assert!((val("r1") - 14.).abs() < 1e-7 && (val("r2") - 37.).abs() < 1e-7);
    }

    /// The model status, the objective and the levels of z, x and y.
    fn solved(source: &str, solver: &str) -> (i64, f64, Vec<f64>) {
        let out = run(&Job {
            source: format!("option nlp={solver}; {source} model m/all/; solve m using nlp min z;"),
            ..Default::default()
        });
        let s = &out["solves"][0];
        let x = s["primal"].as_array().unwrap();
        (
            s["model_status"].as_i64().unwrap(),
            s["objective"].as_f64().unwrap(),
            x.iter().map(|v| v.as_f64().unwrap()).collect(),
        )
    }

    /// t*(t-1)**2 for t = x + y, with its minimum at 1 and a slope of 1 at 0.
    const CUBIC: &str = "variables z,x,y; equations o,c; x.l=1;
        o.. z=e=(x+y)*sqr(x+y-1); c.. x+y=g=-1e-3;";

    #[test]
    fn a_start_far_away_does_not_round_the_invariant_sum_away() {
        for start in ["y.l=0;", "y.l=1e18;", "y.l=-1e18;", "x.l=1e17; y.l=3;"] {
            let source = format!("{CUBIC} {start}");
            let p = build(&source);
            let pr = Presolve::extract(&p, true);
            assert_eq!(pr.pins.len(), 1);
            let held = pr.pins[0].pinned_col;
            let mut rx = vec![0., 1., 1.];
            rx[held] = pr.reduced.cols[held].lo;
            rx[3 - held] = 1. - rx[held];
            let x = pr.postsolve_primal(&p, &rx).unwrap();
            assert_eq!(x[1] + x[2], 1., "{start} {x:?}");
            if !opengams_native::precise::available() {
                continue;
            }
            for solver in ["auglag", "ipopt"] {
                if solver == "ipopt" && !opengams_native::nonlinear::available() {
                    continue;
                }
                let (status, z, x) = solved(&source, solver);
                let t = x[1] + x[2];
                assert!(
                    status != 2 || (t - 1.).abs() < 1e-6 || (t + 1e-3).abs() < 1e-6,
                    "{solver} {start} {z} {x:?}"
                );
                assert!(status == 2 || start != "y.l=0;", "{solver} {status}");
            }
        }
    }

    /// None of these has a minimum. Without the reports and pins the search
    /// ends far out, where rounding hides the slope or the first value is 0.
    #[test]
    fn an_asymptote_of_the_reduced_model_is_no_optimum() {
        if !opengams_native::precise::available() {
            return;
        }
        let both = ["ipopt", "auglag"].as_slice();
        // From here IPOPT stops at such a point of the model itself, as with
        // exp(-x) alone. That is no matter of the presolve.
        let builtin = ["auglag"].as_slice();
        let pinned =
            |c: &str| format!("variables z,x,y; equation o; x.l={c}; o.. z=e=exp(-(x+y-{c}));");
        let cases = [
            (
                "variables z,x,r; equations o,e; o.. z=e=exp(-x); e.. r=e=sqr(x);".into(),
                both,
            ),
            (
                "variables z,x,r; equations o,e; o.. z=e=exp(-x); e.. r=e=sqr(x);
                 x.l=21; r.l=441;"
                    .into(),
                both,
            ),
            (
                "variables z,x,y,r; equations o,e; o.. z=e=exp(-x)+exp(-y); e.. r=e=x*y;".into(),
                both,
            ),
            (
                "variables z,x0,x2,x3,r; equations o,e; x0.l=2.5; x2.l=2.5; x3.l=1;
                 o.. z=e=0.5*sqr(x0+2*x2-1)+exp(0.5*x3+0.5*x0); e.. r=e=1-x3;"
                    .into(),
                builtin,
            ),
            (
                "variables z,x0,x1,r0,r1; equations o,e0,e1; x0.l=-1; x1.l=-1;
                 o.. z=e=0.5*exp(-3*x0)+3*exp(-3*x0+x1+2);
                 e0.. r0=e=sqr(x1)-x0; e1.. r1=e=x0*x0;"
                    .into(),
                both,
            ),
            (
                "variables z,x0,x1,r0,r1,w; equations o,d,e0,e1; x0.l=-1; x1.l=-1;
                 o.. z=e=w; d.. w=e=0.5*exp(-3*x0)+3*exp(-3*x0+x1+2);
                 e0.. r0=e=sqr(x1)-x0; e1.. r1=e=x0*x0;"
                    .into(),
                both,
            ),
            (
                "variables z,x,y,c; equation o; c.l=1;
                 o.. z=e=1/(1+exp(2*x+y))+sqr(c*c-1);"
                    .into(),
                builtin,
            ),
            (pinned("1e4"), builtin),
            (pinned("1e5"), builtin),
            (pinned("1e6"), builtin),
            (pinned("1e8"), builtin),
        ];
        for (source, solvers) in cases {
            for solver in solvers {
                if *solver == "ipopt" && !opengams_native::nonlinear::available() {
                    continue;
                }
                let (status, z, x) = solved(&source, solver);
                assert_ne!(status, 2, "{solver}: {source} {z} {x:?}");
            }
        }
    }

    #[test]
    fn a_failed_attempt_counts_in_the_limits_of_the_solve() {
        if !opengams_native::precise::available() {
            return;
        }
        let source = "variables z,x,y; equation o; x.l=1e4; o.. z=e=exp(-(x+y-1e4));";
        let (mut p, s) = crate::nonlinear::tests::generated(source);
        let alone = crate::nonlinear::solve_auglag_core(&p, &s).unwrap();
        let all = crate::nonlinear::solve_auglag(&p, &s).unwrap();
        assert_eq!(
            (all.model_status, &all.primal),
            (alone.model_status, &alone.primal)
        );
        assert!(
            all.iterations > alone.iterations,
            "{} {}",
            all.iterations,
            alone.iterations
        );
        let limit = alone.iterations + 2;
        p.options.insert("iterlim".into(), f64::from(limit));
        let all = crate::nonlinear::solve_auglag(&p, &s).unwrap();
        assert!(all.iterations <= limit, "{} {limit}", all.iterations);
    }

    #[test]
    fn a_report_needs_a_total_definition_as_written() {
        for (row, peeled) in [
            // Both sides collect to a multiple of y alone.
            ("y=e=log(1e16*x+x-1e16*x+1)", 0),
            ("y=e=1/(1e16*x+x-1e16*x+1)", 0),
            // In decimals y has no coefficient, in binary numbers 9e-11.
            ("1234567.1*y-1234567*y-0.1*y=e=x-5", 0),
            ("1e16*y+y-1e16*y=e=x-5", 0),
            ("0.3*y-0.1*y=e=2*x-5", 1),
            ("y=e=sqr(x)+x/3-5", 1),
        ] {
            let p = build(&format!(
                "variables z,x,y; equations o,e; o.. z=e=sqr(x-3); e.. {row};"
            ));
            assert_eq!(Presolve::extract(&p, true).peeled.len(), peeled, "{row}");
        }
    }
}
