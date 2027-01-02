//! Recover a cost lost to cancellation without changing an integer or
//! solving unrelated continuous balances. Only equality rows with one
//! remaining unknown can define a column.
use super::{Certificate, Q, decimal, rational, small, violates};
use num_traits::{One, Signed, ToPrimitive, Zero};
use std::collections::VecDeque;

impl Certificate {
    /// If rounding has put the reported objective beyond a provable
    /// endpoint, look for a witness attaining it. Propagate from the
    /// original box, without an objective cutoff. Keep every integer,
    /// project continuous values into the box, and check all original
    /// rows exactly. Proximity to the solver point is no proof.
    pub(super) fn attained_bound(&self, primal: &[f64]) -> Option<Vec<Q>> {
        let mut bounds = self.bounds.clone();
        self.tighten(&mut bounds, 5)?;
        let end = bounds.first()?.end(self.sign.is_negative())?;
        if &self.sign * (decimal(*primal.first()?)? - end) >= Q::zero() {
            return None;
        }
        let mut x = primal
            .iter()
            .map(|&v| decimal(v))
            .collect::<Option<Vec<_>>>()?;
        for (r, v) in bounds.iter().zip(&mut x) {
            if r.integer {
                if !r.contains(v) {
                    return None;
                }
            } else if let Some(lo) = &r.lower
                && &*v < lo
            {
                *v = lo.clone();
            } else if let Some(hi) = &r.upper
                && &*v > hi
            {
                *v = hi.clone();
            }
        }
        (x.first()? == end && self.feasible(&x)).then_some(x)
    }

    pub(super) fn defined_cost(&self, primal: &[f64]) -> Option<(Vec<Q>, Vec<bool>)> {
        if self.bounds.len() != primal.len()
            || self.bounds.first()?.integer
            || self.bounds.first()?.fixed()
            || !self
                .bounds
                .iter()
                .zip(primal)
                .all(|(r, v)| v.is_finite() && (!r.integer || v.fract() == 0.))
        {
            return None;
        }

        let mut known: Vec<_> = self.bounds.iter().map(|r| r.fixed() || r.integer).collect();
        let mut users = vec![vec![]; primal.len()];
        let mut missing = vec![0usize; self.rows.len()];
        let mut ready = VecDeque::new();
        for (i, row) in self.rows.iter().enumerate() {
            if row.sense != "e" {
                continue;
            }
            for &j in row.form.coefficients.keys() {
                if !known[j] {
                    users[j].push(i);
                    missing[i] += 1;
                }
            }
            if missing[i] == 1 {
                ready.push_back(i);
            }
        }
        let mut definitions = vec![];
        while !known[0] {
            let i = ready.pop_front()?;
            if missing[i] != 1 {
                continue;
            }
            let &j = self.rows[i]
                .form
                .coefficients
                .keys()
                .find(|&&j| !known[j])?;
            definitions.push((j, i));
            known[j] = true;
            for &k in &users[j] {
                missing[k] -= 1;
                if missing[k] == 1 {
                    ready.push_back(k);
                }
            }
        }

        // Definitions form an acyclic graph. Select the predecessors of
        // the objective, then evaluate them once in dependency order.
        let mut linked = vec![false; primal.len()];
        linked[0] = true;
        for &(j, i) in definitions.iter().rev() {
            if linked[j] {
                for &k in self.rows[i].form.coefficients.keys() {
                    linked[k] = true;
                }
            }
        }
        let mut x = primal
            .iter()
            .map(|&v| decimal(v))
            .collect::<Option<Vec<_>>>()?;
        if self
            .bounds
            .iter()
            .zip(&x)
            .any(|(r, v)| (r.fixed() || r.integer) && !r.contains(v))
        {
            return None;
        }
        let old = x[0].clone();
        let mut changed = vec![false; primal.len()];
        let max_change = rational(1e-6)?;
        for (j, i) in definitions {
            if linked[j] {
                let row = &self.rows[i];
                let a = row.form.coefficients.get(&j).filter(|c| !c.is_zero())?;
                let delta = row.value(&x)? / a;
                // Keep the same movement limit as a basis repair. A larger
                // discrepancy belongs to the independent integer search.
                if delta.abs() > &max_change * x[j].abs().max(Q::one()) {
                    return None;
                }
                x[j] -= delta;
                if !small(&x[j]) || !self.bounds[j].contains(&x[j]) {
                    return None;
                }
                changed[j] = true;
            }
        }
        if (&x[0] - old).abs() <= decimal(1e-9)? || x[0].to_f64()? == primal[0] {
            return None;
        }
        let mut affected = Vec::with_capacity(self.rows.len());
        for row in &self.rows {
            let touches_cost = row.form.coefficients.keys().any(|&j| changed[j]);
            if touches_cost && violates(row.sense, &row.value(&x)?, &Q::zero()) {
                return None;
            }
            affected.push(touches_cost);
        }
        Some((x, affected))
    }
}

#[cfg(test)]
mod tests {
    use super::super::{Cut, Exact, IntegerVerdict, Range, Solution};
    use super::*;
    use crate::generate::Problem;

    fn q(n: i64) -> Q {
        Q::from_integer(n.into())
    }

    fn row(offset: i64, terms: &[(usize, i64)]) -> Cut {
        Cut {
            sense: "e",
            form: Exact {
                offset: q(offset),
                coefficients: terms.iter().map(|&(j, a)| (j, q(a))).collect(),
            },
        }
    }

    fn model() -> Certificate {
        let mut bounds = vec![Range::default(); 5];
        bounds[1].integer = true;
        bounds[1].upper = Some(q(100_000_000));
        bounds[4].lower = Some(q(1));
        bounds[4].upper = Some(q(1));
        Certificate {
            rows: vec![
                row(0, &[(0, 1), (2, -1)]),
                row(-1, &[(3, 3)]),
                row(0, &[(2, 1), (1, -6), (4, -20)]),
            ],
            bounds,
            sign: Q::one(),
            strict: false,
            tolerance: decimal(1e-6).unwrap(),
            excess: Q::zero(),
            unit: None,
            small_problem: true,
        }
    }

    #[test]
    fn attainable_endpoint_requires_unchanged_integers_and_all_original_rows() {
        // t >= 300000 and y <= 1 imply v = t - 300000*y >= 0.
        // Scaling v by a billion magnifies a residual into a false gain.
        let mut bounds = vec![Range::default(); 5];
        bounds[1].lower = Some(q(300_000));
        bounds[2] = Range {
            integer: true,
            lower: Some(q(0)),
            upper: Some(q(1)),
        };
        bounds[4].lower = Some(q(0));
        for sign in [1, -1] {
            let cert = Certificate {
                rows: vec![
                    row(0, &[(0, sign), (3, -1_000_000_000), (4, -1)]),
                    row(0, &[(3, 1), (1, -1), (2, 300_000)]),
                ],
                bounds: bounds.clone(),
                sign: q(sign),
                strict: false,
                tolerance: Q::zero(),
                excess: Q::zero(),
                unit: None,
                small_problem: false,
            };
            let mut raw = [-0.1 * sign as f64, 300_000., 1., -1e-10, 0.];
            let witness = cert.attained_bound(&raw).unwrap();
            assert_eq!(witness, [q(0), q(300_000), q(1), q(0), q(0)]);
            raw[4] = 1.;
            assert!(cert.attained_bound(&raw).is_none());
            raw[4] = 0.;
            raw[2] = 0.9999999;
            assert!(cert.attained_bound(&raw).is_none());
        }
    }

    #[test]
    fn only_cost_definitions_are_recovered_and_all_affected_rows_are_checked() {
        let mut c = model();
        let mut p = [67.999992, 8., 67.999992, 1. / 3., 1.];
        let (x, affected) = c.defined_cost(&p).unwrap();
        assert_eq!(affected, [true, false, true]);
        assert_eq!(x[0], q(68));
        assert_eq!(x[2], q(68));
        assert_eq!(x[3], decimal(p[3]).unwrap());
        p[1] = 8.00000001;
        assert!(c.defined_cost(&p).is_none());
        p[1] = 8.;
        p[4] = 1.00000001;
        assert!(c.defined_cost(&p).is_none());
        p[4] = 1.;
        c.rows.push(Cut {
            sense: "l",
            ..row(-67, &[(2, 1)])
        });
        assert!(c.defined_cost(&p).is_none());
    }

    #[test]
    fn recovery_needs_independent_proof_and_rejection_preserves_the_solver_point() {
        let c = model();
        let initial = vec![67.999992, 8., 67.999992, 1. / 3., 1.];
        let (x, _) = c.defined_cost(&initial).unwrap();
        let verdict = c.integer_verdict(
            &Problem::default(),
            (&x, &c.bounds),
            true,
            |_| Some(q(67)),
            |_, _| None,
            |_, _| None,
        );
        assert!(matches!(verdict, Some(IntegerVerdict::Open(Some(v))) if v == q(67)));
        let mut out = Solution {
            objective: Some(initial[0]),
            bound: Some(initial[0]),
            primal: initial.clone(),
            ..Solution::default()
        };
        let better = Solution {
            primal: vec![62., 7., 62., 1. / 3., 1.],
            model_status: 1,
            ..Solution::default()
        };
        assert!(
            c.mip(
                &Problem::default(),
                &mut out,
                |_| Some(q(62)),
                |_, _| None,
                |_, _| Some(better)
            )
            .is_none()
        );
        assert_eq!(out.primal, initial);
        assert_eq!(out.objective, Some(initial[0]));
        assert_eq!(out.bound, out.objective);
    }
}
