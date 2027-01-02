//! Two calling conventions for the same native HiGHS library. The SciPy
//! interface minimizes a signed objective, puts <= rows before equalities
//! in linprog and calls milp without presolve. Never change column order.
use crate::clock::Instant;
use crate::generate::Problem;
use crate::scaling::{self, Scales};
use opengams_native::{Candidate, Limits, Linear};

#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum Interface {
    Highs,
    Scipy,
    /// The conic interface compiles the model for this one.
    Clarabel,
}

/// Positive counts request workers. Negative counts leave that many
/// processors unused. Only a MIP defaults to the native scheduler.
fn worker_count(request: i32, integer: bool, available: i32) -> i32 {
    match request {
        0 => i32::from(!integer),
        n if n > 0 => n.min(available),
        n => (available + n).max(1),
    }
}

impl Interface {
    pub fn name(self) -> &'static str {
        match self {
            Self::Highs => "highs",
            Self::Scipy => "scipy",
            Self::Clarabel => "clarabel",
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

    /// Postsolve may lose an LP point entirely. In a scaled MIP the
    /// default feasibility tolerance may also allow a switch that violates
    /// the original row. Retry once within the remaining budgets, leaving
    /// a feasible but unproven point to the ordinary proof process.
    pub fn run(
        self,
        p: &Problem,
        integer: bool,
        lp: &Linear,
        scales: &Scales,
    ) -> opengams_native::Result<Candidate> {
        let start = Instant::now();
        let mut limits = self.limits(p, integer);
        let first = lp.solve(&limits)?;
        if first.status != 7 {
            return Ok(first);
        }
        let feasible = |c: &Candidate| {
            let x = super::restore_primal(&c.primal, scales, 1.);
            super::simplex::feasible(p, &x, 1e-7, true)
        };
        if !integer && !limits.disable_presolve && first.primal.is_empty() {
            limits.disable_presolve = true;
        } else if integer
            && limits.default_feasibility
            && crate::proof::certificate::strict_gap(p)
            && !first.primal.is_empty()
            && first.gap.is_none_or(|g| g <= 1e-9)
            && feasible(&first) == Some(false)
        {
            limits.default_feasibility = false;
        } else {
            return Ok(first);
        }
        limits.time = limits.time.map(|s| s - start.elapsed().as_secs_f64());
        limits.iterations = limits
            .iterations
            .map(|n| n.saturating_sub(first.iterations.max(0)));
        limits.nodes = limits
            .nodes
            .map(|n| n.saturating_sub(i32::try_from(first.nodes.max(0)).unwrap_or(i32::MAX)));
        if limits.time.is_some_and(|s| s <= 0.)
            || limits.iterations.is_some_and(|n| n <= 0)
            || limits.nodes.is_some_and(|n| n <= 0)
        {
            return Ok(first);
        }
        let Ok(mut retry) = lp.solve(&limits) else {
            return Ok(first);
        };
        if retry.status != 7 || retry.primal.is_empty() || integer && feasible(&retry) != Some(true)
        {
            return Ok(first);
        }
        retry.iterations = retry.iterations.saturating_add(first.iterations);
        retry.nodes = retry.nodes.saturating_add(first.nodes.max(0));
        Ok(retry)
    }

    pub fn limits(self, p: &Problem, integer: bool) -> Limits {
        let scipy_mip = self == Self::Scipy && integer;
        let option = |key: &str, fallback: f64| p.options.get(key).copied().unwrap_or(fallback);
        let threads = (self == Self::Highs).then(|| {
            let request = option("threads", 0.) as i32;
            let available = if request == 0 {
                1
            } else {
                std::thread::available_parallelism()
                    .ok()
                    .and_then(|n| i32::try_from(n.get()).ok())
                    .unwrap_or(1)
            };
            worker_count(request, integer, available)
        });
        Limits {
            threads,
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
            // It stopped without a status.
            _ => (14, 4),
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
    fn only_a_native_mip_requests_automatic_workers() {
        use super::{Problem, worker_count};
        let p = Problem::default();
        assert_eq!(Highs.limits(&p, true).threads, Some(0));
        assert_eq!(Highs.limits(&p, false).threads, Some(1));
        assert_eq!(Scipy.limits(&p, true).threads, None);
        for (request, expected) in [(12, 8), (3, 3), (-2, 6), (-10, 1), (i32::MIN, 1)] {
            assert_eq!(worker_count(request, true, 8), expected);
        }
    }

    #[test]
    fn gap_and_interrupt_preserve_only_an_available_incumbent() {
        assert_eq!(Scipy.status(7, true, true, Some(1e-6)), (8, 1));
        assert_eq!(Highs.status(7, true, true, Some(1e-10)), (1, 1));
        assert_eq!(Scipy.status(14, true, true, None), (8, 3));
        assert_eq!(Highs.status(14, true, false, None), (14, 2));
        assert_eq!(Highs.status(13, false, true, None), (7, 3));
    }
}
