//! Checked problem layout and a solver-independent callback interface.
//! Bounds and derivatives refer to the unscaled rows given to IPOPT.
use crate::Result;
use std::ffi::CString;

#[derive(Default, Debug)]
pub struct Problem {
    pub lower: Vec<f64>,
    pub upper: Vec<f64>,
    pub row_lower: Vec<f64>,
    pub row_upper: Vec<f64>,
    /// Linear cost (column, coefficient), or use the evaluator for the cost.
    pub objective: Option<(usize, f64)>,
    pub jacobian: Vec<[i32; 2]>,
    /// Lower triangle only. Repeated entries are summed by IPOPT.
    pub hessian: Vec<[i32; 2]>,
    /// The caller's own options. They come after the usual ones.
    pub settings: Vec<(CString, Setting)>,
}

/// IPOPT wants the type that belongs to an option.
#[derive(Clone, Debug, PartialEq)]
pub enum Setting {
    Text(CString),
    Integer(i32),
    Number(f64),
}

/// The status of a search that has ended at the rounding of its levels.
/// IPOPT would go on, and can leave the solution again for good.
pub const AT_ROUNDING: i32 = 100;

pub trait Evaluate {
    fn constraints(&mut self, x: &[f64], values: &mut [f64]) -> bool;
    fn jacobian(&mut self, x: &[f64], values: &mut [f64]) -> bool;
    /// When no linear objective is given the problem is a feasibility
    /// search, unless this evaluator supplies the objective directly.
    fn cost(&mut self, _x: &[f64]) -> Option<f64> {
        Some(0.)
    }
    fn gradient(&mut self, _x: &[f64], _out: &mut [f64]) -> bool {
        true // the caller starts with zeros
    }
    /// IPOPT scales the objective separately from the rows.
    fn lagrangian(
        &mut self,
        x: &[f64],
        _factor: f64,
        multipliers: &[f64],
        values: &mut [f64],
    ) -> bool {
        self.hessian(x, multipliers, values)
    }
    fn hessian(&mut self, x: &[f64], multipliers: &[f64], values: &mut [f64]) -> bool;
}

#[derive(Clone, Copy, Debug)]
pub struct Options {
    pub iterations: i32,
    pub seconds: f64,
    pub bound_relax: f64,
    /// Preserve a near-bound point during independent confirmation.
    pub near_bound: bool,
    /// End a feasibility retry if IPOPT stays in restoration without progress.
    pub stop_stalled_restoration: bool,
    pub local: bool,
    pub strict: bool,
    /// End with [`AT_ROUNDING`] where only rounding keeps the rows from
    /// their absolute tolerance.
    pub hand_over: bool,
    pub tol: f64,
    pub constr_viol_tol: f64,
}
impl Default for Options {
    fn default() -> Self {
        Self {
            iterations: 100_000,
            seconds: 60.,
            bound_relax: 1e-10,
            near_bound: false,
            stop_stalled_restoration: false,
            local: false,
            strict: false,
            hand_over: false,
            tol: 1e-9,
            constr_viol_tol: 1e-7,
        }
    }
}

#[derive(Debug)]
pub struct Candidate {
    pub status: i32,
    pub primal: Vec<f64>,
    pub lower_dual: Vec<f64>,
    pub upper_dual: Vec<f64>,
    pub multipliers: Vec<f64>,
    pub iterations: i32,
    pub regularization: f64,
}

pub fn available() -> bool {
    ready().is_ok()
}

/// Why IPOPT cannot be used, if so.
pub fn ready() -> Result<()> {
    #[cfg(any(unix, windows))]
    {
        crate::ipopt::ready()
    }
    #[cfg(not(any(unix, windows)))]
    {
        Err("IPOPT is not supported on this system")
    }
}

/// Whether IPOPT takes an option of the caller.
pub fn accepts(name: CString, value: Setting) -> Result<bool> {
    #[cfg(any(unix, windows))]
    {
        crate::ipopt::accepts((name, value))
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (name, value);
        ready().map(|_| false)
    }
}

impl Problem {
    fn validate(&self, x: &[f64], options: Options) -> Result<()> {
        let n = self.lower.len();
        let m = self.row_lower.len();
        if n == 0
            || x.len() != n
            || self.upper.len() != n
            || self.row_upper.len() != m
            || [n, m, self.jacobian.len(), self.hessian.len()]
                .iter()
                .any(|&v| v > i32::MAX as usize)
        {
            return Err("invalid nonlinear problem dimensions");
        }
        if self
            .objective
            .is_some_and(|(j, c)| j >= n || !c.is_finite())
            || self
                .jacobian
                .iter()
                .any(|&[i, j]| i as usize >= m || j as usize >= n)
            || self
                .hessian
                .iter()
                .any(|&[i, j]| i as usize >= n || j < 0 || j > i)
        {
            return Err("invalid nonlinear sparsity pattern");
        }
        if self
            .lower
            .iter()
            .zip(&self.upper)
            .chain(self.row_lower.iter().zip(&self.row_upper))
            .any(|(&l, &u)| {
                l.is_nan() || u.is_nan() || l > u || l == f64::INFINITY || u == f64::NEG_INFINITY
            })
            || x.iter().any(|v| !v.is_finite())
        {
            return Err("invalid nonlinear bounds or starting point");
        }
        if options.seconds.is_nan()
            || options.seconds < 0.
            || options.iterations < 0
            || !options.bound_relax.is_finite()
            || options.bound_relax < 0.
            || [options.tol, options.constr_viol_tol]
                .iter()
                .any(|&v| !v.is_finite() || v <= 0.)
        {
            return Err("invalid nonlinear solver limits");
        }
        Ok(())
    }

    /// The caller must independently verify a successful candidate.
    pub fn solve(&self, x: &[f64], eval: &mut dyn Evaluate, options: Options) -> Result<Candidate> {
        self.validate(x, options)?;
        #[cfg(any(unix, windows))]
        {
            crate::ipopt::run(self, x, eval, options)
        }
        #[cfg(not(any(unix, windows)))]
        {
            let _ = eval;
            Err("IPOPT is unavailable on this host")
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    struct Square;
    impl Evaluate for Square {
        fn constraints(&mut self, x: &[f64], v: &mut [f64]) -> bool {
            v[0] = x[0] * x[0] - x[1];
            true
        }
        fn jacobian(&mut self, x: &[f64], v: &mut [f64]) -> bool {
            v.copy_from_slice(&[2. * x[0], -1.]);
            true
        }
        fn hessian(&mut self, _: &[f64], lambda: &[f64], v: &mut [f64]) -> bool {
            v[0] = 2. * lambda[0];
            true
        }
    }
    fn square() -> Problem {
        Problem {
            lower: vec![2., f64::NEG_INFINITY],
            upper: vec![f64::INFINITY; 2],
            objective: Some((1, 1.)),
            row_lower: vec![0.],
            row_upper: vec![0.],
            jacobian: vec![[0, 0], [0, 1]],
            hessian: vec![[0, 0]],
            settings: vec![],
        }
    }

    #[test]
    fn rejects_bad_indices_and_lengths_before_loading() {
        let mut p = square();
        let opts = Options::default();
        for bad in [0., f64::INFINITY, f64::NAN, -1.] {
            assert!(p.validate(&[1., 2.], Options { tol: bad, ..opts }).is_err());
            assert!(
                p.validate(
                    &[1., 2.],
                    Options {
                        constr_viol_tol: bad,
                        ..opts
                    }
                )
                .is_err()
            );
        }
        assert!(p.validate(&[1.], opts).is_err());
        p.hessian[0] = [0, 1];
        assert!(p.validate(&[1., 2.], opts).is_err());
        p.hessian.clear();
        p.jacobian[1] = [-1, 0];
        assert!(p.validate(&[1., 2.], opts).is_err());
    }
    #[test]
    #[cfg(any(unix, windows))]
    fn rows_without_columns_hold_everywhere_or_nowhere() {
        struct Fixed;
        impl Evaluate for Fixed {
            fn constraints(&mut self, _: &[f64], v: &mut [f64]) -> bool {
                v[0] = 1.;
                true
            }
            fn jacobian(&mut self, _: &[f64], _: &mut [f64]) -> bool {
                true
            }
            fn hessian(&mut self, _: &[f64], _: &[f64], _: &mut [f64]) -> bool {
                true
            }
        }
        if std::env::var_os("OPENGAMS_IPOPT_LIB").is_none() {
            return;
        }
        for (bound, status) in [(1., 0), (2., 2)] {
            let p = Problem {
                lower: vec![0.],
                upper: vec![1.],
                row_lower: vec![bound],
                row_upper: vec![f64::INFINITY],
                objective: Some((0, 1.)),
                ..Problem::default()
            };
            let out = p.solve(&[0.5], &mut Fixed, Options::default()).unwrap();
            assert_eq!(out.status, status);
            assert_eq!(out.multipliers, [0.]);
            if status == 0 {
                assert!(out.primal[0].abs() < 1e-6);
            }
        }
    }
    #[test]
    #[cfg(any(unix, windows))]
    fn square_minimum_and_iteration_stop() {
        if std::env::var_os("OPENGAMS_IPOPT_LIB").is_none() {
            return;
        }
        let p = square();
        let result = p.solve(&[3., 8.], &mut Square, Options::default()).unwrap();
        assert_eq!(result.status, 0, "{result:?}");
        assert!((result.primal[1] - 4.).abs() < 1e-7);
        assert!((result.multipliers[0] - 1.).abs() < 1e-6);
        assert!((result.lower_dual[0] - 4.).abs() < 1e-6);
        assert!(result.iterations > 0);
        let stopped = p
            .solve(
                &[3., 8.],
                &mut Square,
                Options {
                    iterations: 0,
                    ..Default::default()
                },
            )
            .unwrap();
        assert_eq!(stopped.status, -1, "{stopped:?}");
    }
}
