//! Checked interfaces to optional native libraries. Only the FFI modules
//! may dereference a raw pointer or invoke a foreign function.
#![deny(unsafe_op_in_unsafe_fn)]
pub mod clock;
pub mod conic;
pub mod dense;
pub mod files;
#[cfg(has_highs)]
mod highs;
#[cfg(any(unix, windows))]
mod ipopt;
#[cfg(any(unix, windows))]
mod library;
pub mod memory;
pub mod nonlinear;
#[cfg(target_family = "wasm")]
pub use opengams_precise as precise;
#[cfg(not(target_family = "wasm"))]
pub mod precise;
pub mod turn;
pub mod vector_math;
pub mod zlib;

/// The library distribution uses erf, while errorf uses erfc. Subtracting
/// one from the other would lose low bits, especially near zero.
#[cfg(any(unix, windows))]
pub fn erf(x: f64) -> Option<f64> {
    #[cfg_attr(unix, link(name = "m"))]
    unsafe extern "C" {
        #[link_name = "erf"]
        fn c_erf(x: f64) -> f64;
    }
    // SAFETY: C99 erf takes and returns a double by value, with no pointers.
    Some(unsafe { c_erf(x) })
}

#[cfg(not(any(unix, windows)))]
pub fn erf(_x: f64) -> Option<f64> {
    None
}

/// Use the host math library for the scalar Gaussian CDF, just as
/// the reference does. Directed verification has a separate MPFR path.
#[cfg(any(unix, windows))]
pub fn erfc(x: f64) -> Option<f64> {
    #[cfg_attr(unix, link(name = "m"))]
    unsafe extern "C" {
        #[link_name = "erfc"]
        fn c_erfc(x: f64) -> f64;
    }
    // SAFETY: C99 erfc takes one double by value and returns a double.
    // It neither receives pointers nor retains any Rust-owned state.
    Some(unsafe { c_erfc(x) })
}

#[cfg(not(any(unix, windows)))]
pub fn erfc(_x: f64) -> Option<f64> {
    None
}

pub const HAS_HIGHS: bool = cfg!(has_highs);

#[derive(Default, Debug)]
pub struct Linear {
    pub maximize: bool,
    pub cost: Vec<f64>,
    pub lower: Vec<f64>,
    pub upper: Vec<f64>,
    pub integer: Vec<i32>,
    pub row_lower: Vec<f64>,
    pub row_upper: Vec<f64>,
    /// CSR offsets include the terminal offset, even for an empty matrix.
    pub starts: Vec<i32>,
    pub indices: Vec<i32>,
    pub values: Vec<f64>,
}

#[derive(Default, Debug)]
pub struct Limits {
    /// None selects one worker. Zero requests the library's automatic
    /// scheduler on builds that own a scheduler per calling thread.
    pub threads: Option<i32>,
    pub time: Option<f64>,
    pub iterations: Option<i32>,
    pub nodes: Option<i32>,
    pub relative_gap: Option<f64>,
    pub absolute_gap: Option<f64>,
    pub disable_presolve: bool,
    /// Leave all three feasibility tolerances at the library defaults.
    pub default_feasibility: bool,
    /// Retain the native 1e-9 matrix entry cutoff.
    pub default_small_matrix: bool,
}

#[derive(Debug)]
pub struct Candidate {
    pub status: i32,
    pub primal: Vec<f64>,
    pub reduced: Vec<f64>,
    pub levels: Vec<f64>,
    pub duals: Vec<f64>,
    pub objective: f64,
    pub bound: Option<f64>,
    pub gap: Option<f64>,
    pub iterations: i32,
    pub nodes: i64,
}

pub type Result<T> = std::result::Result<T, &'static str>;

impl Limits {
    /// The library accepts a NaN and then runs without that limit.
    fn validate(&self) -> Result<()> {
        let reals = [self.time, self.relative_gap, self.absolute_gap];
        if reals.into_iter().flatten().any(|v| v.is_nan() || v < 0.0)
            || [self.iterations, self.nodes]
                .into_iter()
                .flatten()
                .any(|v| v < 0)
        {
            return Err("invalid LP limit");
        }
        Ok(())
    }
}

impl Linear {
    fn validate(&self) -> Result<()> {
        let n = self.cost.len();
        let m = self.row_lower.len();
        let nnz = self.values.len();
        if n == 0
            || n > i32::MAX as usize
            || m > i32::MAX as usize
            || nnz > i32::MAX as usize
            // The library numbers columns and rows together.
            || n + m > i32::MAX as usize
            || self.lower.len() != n
            || self.upper.len() != n
            || self.integer.len() != n
            || self.row_upper.len() != m
            || self.indices.len() != nnz
            || self.starts.len() != m + 1
        {
            return Err("invalid LP dimensions");
        }
        if self.starts.first() != Some(&0)
            || self.starts.last() != Some(&(nnz as i32))
            || !self.starts.is_sorted()
            || self.indices.iter().any(|&i| i < 0 || i as usize >= n)
            || self.integer.iter().any(|&i| !(0..=1).contains(&i))
        {
            return Err("invalid sparse LP index");
        }
        if self.values.iter().chain(&self.cost).any(|x| !x.is_finite())
            || self
                .lower
                .iter()
                .chain(&self.upper)
                .chain(&self.row_lower)
                .chain(&self.row_upper)
                .any(|x| x.is_nan())
        {
            return Err("invalid LP coefficient or bound");
        }
        let mut ranges =
            (self.lower.iter().zip(&self.upper)).chain(self.row_lower.iter().zip(&self.row_upper));
        if ranges.any(|(&lo, &up)| lo > up || lo == f64::INFINITY || up == f64::NEG_INFINITY) {
            return Err("contradictory LP bounds");
        }
        Ok(())
    }

    /// The candidate has not been verified. In particular no native status
    /// suffices on its own to accept a solution in the model's original units.
    pub fn solve(&self, limits: &Limits) -> Result<Candidate> {
        self.validate()?;
        limits.validate()?;
        #[cfg(has_highs)]
        {
            highs::run(self, limits)
        }
        #[cfg(not(has_highs))]
        {
            let _ = limits;
            Err("HiGHS is unavailable in this build")
        }
    }
}

/// A linear model that is solved again and again with other bounds.
pub struct Session {
    columns: usize,
    #[cfg(has_highs)]
    model: highs::Loaded,
}

impl Session {
    pub fn new(p: &Linear, limits: &Limits) -> Result<Self> {
        p.validate()?;
        limits.validate()?;
        #[cfg(has_highs)]
        {
            Ok(Self {
                columns: p.cost.len(),
                model: highs::Loaded::new(p, limits)?,
            })
        }
        #[cfg(not(has_highs))]
        Err("HiGHS is unavailable in this build")
    }

    /// As for Linear::solve, the candidate has not been verified.
    pub fn solve(&mut self, lower: &[f64], upper: &[f64]) -> Result<Candidate> {
        if lower.len() != self.columns || upper.len() != self.columns {
            return Err("invalid LP dimensions");
        }
        let ordered =
            |(&lo, &up): (&f64, &f64)| lo <= up && lo < f64::INFINITY && up > f64::NEG_INFINITY;
        if !lower.iter().zip(upper).all(ordered) {
            return Err("contradictory LP bounds");
        }
        #[cfg(has_highs)]
        return self.model.solve(lower, upper);
        #[cfg(not(has_highs))]
        Err("HiGHS is unavailable in this build")
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn lp() -> Linear {
        Linear {
            maximize: true,
            cost: vec![1.0],
            lower: vec![0.0],
            upper: vec![2.0],
            integer: vec![0],
            row_lower: vec![f64::NEG_INFINITY],
            row_upper: vec![3.0],
            starts: vec![0, 1],
            indices: vec![0],
            values: vec![2.0],
        }
    }
    #[test]
    fn csr_checks_before_foreign_calls() {
        for offset in [-1, 0, 2] {
            let mut p = lp();
            p.starts[1] = offset;
            assert!(p.solve(&Limits::default()).is_err());
        }
        let mut p = lp();
        p.indices[0] = 1;
        assert!(p.validate().is_err());
        let mut p = lp();
        p.lower.clear();
        assert!(p.validate().is_err());
    }
    #[test]
    fn contradictory_bounds_and_limits_stop_before_foreign_calls() {
        for (lower, upper) in [
            (1.0, 0.0),
            (f64::INFINITY, f64::INFINITY),
            (f64::NEG_INFINITY, f64::NEG_INFINITY),
        ] {
            let mut p = lp();
            (p.lower[0], p.upper[0]) = (lower, upper);
            assert!(p.validate().is_err());
            let mut p = lp();
            (p.row_lower[0], p.row_upper[0]) = (lower, upper);
            assert!(p.validate().is_err());
        }
        for (time, nodes, valid) in [
            (Some(f64::NAN), None, false),
            (Some(-1.0), None, false),
            (None, Some(-1), false),
            (Some(f64::INFINITY), Some(0), true),
            (None, None, true),
        ] {
            let l = Limits {
                time,
                nodes,
                ..Limits::default()
            };
            assert_eq!(l.validate().is_ok(), valid);
        }
    }
    /// HiGHS 1.16.1 as published ends the process with a memory error here.
    #[cfg(has_highs_corrections)]
    #[test]
    fn large_entries_reach_the_lp_of_an_integer_model() {
        let free = f64::INFINITY;
        let p = Linear {
            maximize: false,
            cost: vec![1.0, 0.0, 0.0, 0.0],
            lower: vec![-free, 0.0, -1.4285714285728571e17, 0.0],
            upper: vec![free, 1.0, 2.5, 1.0],
            integer: vec![0, 1, 0, 1],
            row_lower: vec![0.0, 0.0058333333333333345],
            row_upper: vec![0.0, 0.0058333333333333345],
            starts: vec![0, 4, 6],
            indices: vec![0, 1, 2, 3, 2, 3],
            values: vec![
                1.0,
                -2.00001,
                2.0,
                -49.0 / 9.0,
                0.0023333333333333335,
                1e15 / 3.0,
            ],
        };
        let limits = Limits {
            relative_gap: Some(0.0),
            absolute_gap: Some(0.0),
            disable_presolve: true,
            ..Limits::default()
        };
        let out = p.solve(&limits).unwrap();
        assert_eq!(out.status, 7);
        assert!((out.objective + 5.0).abs() < 1e-6, "{}", out.objective);
    }
    /// Scaling turns the row side into 2e20 here, which HiGHS 1.16.1 takes
    /// for infinite. As published it ends with a memory error.
    #[cfg(has_highs_corrections)]
    #[test]
    fn a_large_row_side_reaches_the_lp_of_an_integer_model() {
        let p = Linear {
            maximize: true,
            cost: vec![0.0, 1.0, -1.0],
            lower: vec![0.0; 3],
            upper: vec![1.0, 10.0, 1.0],
            integer: vec![1, 0, 1],
            row_lower: vec![2e13],
            row_upper: vec![f64::INFINITY],
            starts: vec![0, 2],
            indices: vec![0, 1],
            values: vec![2e13, 1e-7],
        };
        let out = p.solve(&Limits::default()).unwrap();
        assert_eq!(out.status, 7);
        assert!((out.objective - 10.0).abs() < 1e-6, "{}", out.objective);
    }
    /// HiGHS 1.16.1 as published never ends here, whatever its time limit.
    #[cfg(has_highs_corrections)]
    #[test]
    fn a_row_that_rounding_keeps_as_it_is_ends_its_presolve() {
        let free = f64::INFINITY;
        let p = Linear {
            maximize: true,
            cost: vec![-3e9, 7e-6, 12e-9, 7e3],
            lower: vec![0.0; 4],
            upper: vec![4.0, 1.0, 4.0, 2.0],
            integer: vec![1; 4],
            row_lower: vec![-free, -0.000004114],
            row_upper: vec![-17999999999.999974, free],
            starts: vec![0, 4, 8],
            indices: vec![0, 1, 2, 3, 0, 1, 2, 3],
            values: vec![-18e-9, 7e-6, 13e-6, -18e9, 8.0, -9e-3, -7e-9, -4e-6],
        };
        p.solve(&Limits::default()).unwrap();
    }
    #[cfg(has_highs)]
    #[test]
    fn a_session_solves_the_same_model_with_other_bounds() {
        let mut session = Session::new(&lp(), &Limits::default()).unwrap();
        for (lower, upper, status, z) in [
            (0., 2., 7, Some(1.5)),
            (0., 1., 7, Some(1.)),
            (2., 3., 8, None),
            (0., 2., 7, Some(1.5)),
        ] {
            let out = session.solve(&[lower], &[upper]).unwrap();
            assert_eq!((out.status, z.map(|_| out.objective)), (status, z));
        }
        assert!(session.solve(&[1.], &[0.]).is_err());
        assert!(session.solve(&[f64::NAN], &[0.]).is_err());
        assert!(session.solve(&[], &[]).is_err());
    }
    #[cfg(has_highs)]
    #[test]
    fn problems_without_rows_pass_no_dangling_pointers() {
        let mut p = lp();
        p.row_lower.clear();
        p.row_upper.clear();
        p.indices.clear();
        p.values.clear();
        p.starts = vec![0];
        let out = p.solve(&Limits::default()).unwrap();
        assert_eq!((out.status, out.primal), (7, vec![2.0]));
        assert!(out.duals.is_empty());
    }
    #[cfg(has_highs_thread_scheduler)]
    #[test]
    fn successive_solves_can_switch_scheduler_sizes_on_the_same_thread() {
        let mut p = lp();
        assert!(
            p.solve(&Limits {
                threads: Some(-1),
                ..Limits::default()
            })
            .is_err()
        );
        assert!(
            p.solve(&Limits {
                threads: Some(i32::MAX),
                ..Limits::default()
            })
            .is_err()
        );
        for workers in [Some(1), Some(0), Some(1), Some(0), None] {
            p.integer[0] = i32::from(workers == Some(0));
            let out = p
                .solve(&Limits {
                    threads: workers,
                    ..Limits::default()
                })
                .unwrap();
            assert_eq!(out.status, 7);
            assert_eq!(out.primal, [if p.integer[0] == 1 { 1. } else { 1.5 }]);
        }
    }

    #[cfg(has_highs)]
    #[test]
    fn relaxation_and_integer() {
        let mut p = lp();
        let l = Limits::default();
        let a = p.solve(&l).unwrap();
        assert_eq!(a.status, 7);
        assert_eq!(a.primal, [1.5]);
        assert_eq!(a.duals, [0.5]);
        p.integer[0] = 1;
        let b = p.solve(&l).unwrap();
        assert_eq!(b.primal, [1.0]);
        assert_eq!(b.bound, Some(1.0));
    }
}
