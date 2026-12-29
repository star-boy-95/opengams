//! Two calling conventions for the same native HiGHS library. The SciPy
//! interface minimizes a signed objective, puts <= rows before equalities
//! in linprog and calls milp without presolve. Never change column order.
use crate::generate::Problem;
use crate::scaling::{self, Scales};
use opengams_native::{Candidate, Limits, Linear};
use std::time::Instant;

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Interface {
    Highs,
    Scipy,
}

impl Interface {
    pub fn name(self) -> &'static str {
        match self {
            Self::Highs => "highs",
            Self::Scipy => "scipy",
        }
    }
    pub fn objective_sign(self, maximize: bool) -> f64 {
        if self == Self::Scipy && maximize {
            -1.
        } else {
            1.
        }
    }

    /// The map also restores the original position and sign of each price.
    pub fn rows(self, p: &Problem, integer: bool) -> Vec<(usize, f64)> {
        if self == Self::Highs || integer {
            return (0..p.rows.len()).map(|i| (i, 1.)).collect();
        }
        let mut map = Vec::with_capacity(p.rows.len());
        for (i, row) in p.rows.iter().enumerate() {
            match row.sense {
                "l" => map.push((i, 1.)),
                "g" => map.push((i, -1.)),
                _ => (),
            }
        }
        map.extend(
            p.rows
                .iter()
                .enumerate()
                .filter(|(_, r)| r.sense == "e")
                .map(|(i, _)| (i, 1.)),
        );
        map
    }

    /// Postsolve can recover an optimal basis but miss primal feasibility
    /// after rescaling a large equality. The C interface then has no
    /// candidate to check. Retry the same LP once without presolve, within
    /// the remaining limits. Both paths still need a full certificate.
    pub fn run(
        self,
        p: &Problem,
        integer: bool,
        lp: &Linear,
    ) -> opengams_native::Result<Candidate> {
        let start = Instant::now();
        let mut limits = self.limits(p, integer);
        let first = lp.solve(&limits)?;
        if integer || limits.disable_presolve || first.status != 7 || !first.primal.is_empty() {
            return Ok(first);
        }
        limits.time = limits.time.map(|s| s - start.elapsed().as_secs_f64());
        limits.iterations = limits
            .iterations
            .map(|n| n.saturating_sub(first.iterations.max(0)));
        if limits.time.is_some_and(|s| s <= 0.) || limits.iterations.is_some_and(|n| n <= 0) {
            return Ok(first);
        }
        limits.disable_presolve = true;
        let mut retry = lp.solve(&limits)?;
        if retry.status != 7 || retry.primal.is_empty() {
            return Ok(first);
        }
        retry.iterations = retry.iterations.saturating_add(first.iterations);
        Ok(retry)
    }

    fn limits(self, p: &Problem, integer: bool) -> Limits {
        let scipy_mip = self == Self::Scipy && integer;
        let option = |key: &str, fallback: f64| p.options.get(key).copied().unwrap_or(fallback);
        Limits {
            iterations: (!scipy_mip).then(|| option("iterlim", 100000.) as i32),
            time: Some(option("reslim", 60.)),
            nodes: p
                .options
                .get("nodlim")
                .filter(|&&v| v > 0.)
                .map(|&v| v as i32),
            relative_gap: Some(option("optcr", 1e-6)),
            absolute_gap: (!scipy_mip).then(|| option("optca", 1e-9)),
            disable_presolve: scipy_mip || p.options.contains_key("_without_presolve"),
            default_feasibility: scipy_mip,
            default_small_matrix: self == Self::Scipy,
        }
    }

    /// Retries happen before the call into HiGHS. Even a very small
    /// coefficient can be decisive, so a dropped matrix entry is a failure.
    pub fn scales(self, p: &Problem, bounds: &[(f64, f64)], integer: bool) -> Option<Scales> {
        let mut scales = scaling::equilibrate(p, bounds);
        if integer && self == Self::Scipy && !extreme(p, bounds) {
            scales.rows.fill(1.);
            scales.cols.fill(1.);
        }
        let threshold = if self == Self::Scipy { 1e-9 } else { 1e-12 };
        let usable = |s: &Scales| {
            p.rows.iter().enumerate().all(|(i, r)| {
                r.sense == "n"
                    || r.affine.as_ref().is_some_and(|a| {
                        a.terms.iter().all(|(&j, x)| {
                            let v = x / (s.rows[i] * s.cols[j]);
                            v.is_finite() && v.abs() > threshold
                        })
                    })
            })
        };
        if usable(&scales) {
            return Some(scales);
        }
        scales.cols.fill(1.);
        for (r, scale) in p.rows.iter().zip(&mut scales.rows) {
            let norm = r
                .affine
                .as_ref()?
                .terms
                .values()
                .map(|v| v.abs())
                .fold(0., f64::max);
            *scale = if r.sense != "n" && norm > 0. {
                norm
            } else {
                1.
            };
        }
        if usable(&scales) {
            return Some(scales);
        }
        scales.rows.fill(1.);
        usable(&scales).then_some(scales)
    }

    pub fn status(self, code: i32, integer: bool, feasible: bool, gap: Option<f64>) -> (u8, u8) {
        let scipy = self == Self::Scipy;
        match code {
            7 if integer && gap.is_some_and(|g| g > 1e-9) => (8, 1),
            7 => (1, 1),
            8 => (if integer { 10 } else { 4 }, 1),
            9 if !scipy => (12, 1),
            10 => (3, 1),
            13 | 14 | 16 => {
                let solver = match code {
                    _ if scipy && integer => 3,
                    13 => 3,
                    14 => 2,
                    _ => 4,
                };
                let model = if !feasible {
                    14
                } else if integer || code == 16 {
                    8
                } else {
                    7
                };
                (model, solver)
            }
            1..=5 | 15 => (7, 4),
            _ if scipy && integer && !feasible => (14, 4),
            _ if scipy => (12, 4),
            _ => (14, 1),
        }
    }
}

fn extreme(p: &Problem, bounds: &[(f64, f64)]) -> bool {
    if bounds
        .iter()
        .flat_map(|&(a, b)| [a, b])
        .any(|v| v.is_finite() && v != 0. && !(1e-5..=1e5).contains(&v.abs()))
    {
        return true;
    }
    let mut min = f64::INFINITY;
    let mut max = 0f64;
    for v in p
        .rows
        .iter()
        .filter(|r| r.sense != "n")
        .filter_map(|r| r.affine.as_ref())
        .flat_map(|a| a.terms.values())
    {
        min = min.min(v.abs());
        max = max.max(v.abs());
    }
    min < 1e-5 || max > 1e5 || max / min >= 1e5
}

#[cfg(test)]
mod tests {
    use super::Interface::*;
    #[test]
    fn gap_and_interrupt_preserve_only_an_available_incumbent() {
        assert_eq!(Scipy.status(7, true, true, Some(1e-6)), (8, 1));
        assert_eq!(Highs.status(7, true, true, Some(1e-10)), (1, 1));
        assert_eq!(Scipy.status(14, true, true, None), (8, 3));
        assert_eq!(Highs.status(14, true, false, None), (14, 2));
        assert_eq!(Highs.status(13, false, true, None), (7, 3));
    }
}
