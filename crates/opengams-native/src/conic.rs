//! Clarabel, an interior point solver for convex conic models. It returns
//! points and multipliers only. The caller proves every claim.
use crate::{Limits, Result};
use clarabel::algebra::CscMatrix;
use clarabel::solver::{
    DefaultSettings, DefaultSolver, IPSolver, SolverStatus, SupportedConeT as Set,
};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Cone {
    Zero(usize),
    Nonnegative(usize),
    SecondOrder(usize),
}

/// Minimize x'Px/2 + q'x subject to b - Ax in the product of the cones.
#[derive(Clone, Default, Debug)]
pub struct Conic {
    /// The upper triangle of P.
    pub quadratic: Vec<([usize; 2], f64)>,
    pub cost: Vec<f64>,
    pub rows: Vec<Vec<(usize, f64)>>,
    pub rhs: Vec<f64>,
    pub cones: Vec<Cone>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum End {
    Solved,
    Infeasible,
    Unbounded,
    Iterations,
    Time,
    Failed,
}

#[derive(Clone, Debug)]
pub struct Point {
    pub end: End,
    /// Clarabel's own name for the way it ended.
    pub status: &'static str,
    pub primal: Vec<f64>,
    /// One price per row, in the dual cone.
    pub prices: Vec<f64>,
    pub iterations: i32,
}

fn interpret(status: SolverStatus) -> (End, &'static str) {
    use SolverStatus as S;
    match status {
        S::Solved => (End::Solved, "Solved"),
        S::AlmostSolved => (End::Solved, "AlmostSolved"),
        S::PrimalInfeasible => (End::Infeasible, "PrimalInfeasible"),
        S::AlmostPrimalInfeasible => (End::Infeasible, "AlmostPrimalInfeasible"),
        S::DualInfeasible => (End::Unbounded, "DualInfeasible"),
        S::AlmostDualInfeasible => (End::Unbounded, "AlmostDualInfeasible"),
        S::MaxIterations => (End::Iterations, "MaxIterations"),
        S::MaxTime => (End::Time, "MaxTime"),
        S::NumericalError => (End::Failed, "NumericalError"),
        S::InsufficientProgress => (End::Failed, "InsufficientProgress"),
        S::CallbackTerminated => (End::Failed, "CallbackTerminated"),
        S::Unsolved => (End::Failed, "Unsolved"),
    }
}

impl Conic {
    /// The library checks its input with assertions.
    fn validate(&self) -> Result<()> {
        let n = self.cost.len();
        let size: usize = self
            .cones
            .iter()
            .map(|c| match *c {
                Cone::Zero(k) | Cone::Nonnegative(k) | Cone::SecondOrder(k) => k,
            })
            .sum();
        let entries = || self.rows.iter().flatten();
        if n == 0 || self.rhs.len() != self.rows.len() || size != self.rows.len() {
            return Err("inconsistent conic model");
        }
        if entries().any(|&(j, _)| j >= n)
            || self.quadratic.iter().any(|&([i, j], _)| i > j || j >= n)
        {
            return Err("invalid conic column");
        }
        if !entries()
            .map(|&(_, v)| v)
            .chain(self.quadratic.iter().map(|&(_, v)| v))
            .chain(self.cost.iter().copied())
            .chain(self.rhs.iter().copied())
            .all(f64::is_finite)
        {
            return Err("non-finite conic coefficient");
        }
        Ok(())
    }

    pub fn solve(&self, limits: &Limits) -> Result<Point> {
        self.validate()?;
        limits.validate()?;
        let n = self.cost.len();
        let columns = |entries: Vec<([usize; 2], f64)>, rows: usize| {
            let (at, values): (Vec<_>, Vec<_>) = entries.into_iter().unzip();
            let (i, j) = at.into_iter().map(|[i, j]| (i, j)).unzip();
            CscMatrix::new_from_triplets(rows, n, i, j, values)
        };
        let quadratic = columns(self.quadratic.clone(), n);
        let rows = columns(
            self.rows
                .iter()
                .enumerate()
                .flat_map(|(i, row)| row.iter().map(move |&(j, v)| ([i, j], v)))
                .collect(),
            self.rows.len(),
        );
        let cones: Vec<_> = self
            .cones
            .iter()
            .map(|c| match *c {
                Cone::Zero(k) => Set::ZeroConeT(k),
                Cone::Nonnegative(k) => Set::NonnegativeConeT(k),
                Cone::SecondOrder(k) => Set::SecondOrderConeT(k),
            })
            .collect();
        let mut settings = DefaultSettings {
            verbose: false,
            tol_gap_abs: 1e-10,
            tol_gap_rel: 1e-10,
            tol_feas: 1e-10,
            tol_infeas_abs: 1e-10,
            tol_infeas_rel: 1e-10,
            ..DefaultSettings::default()
        };
        if let Some(seconds) = limits.time {
            settings.time_limit = seconds;
        }
        if let Some(steps) = limits.iterations.filter(|&n| n >= 0) {
            settings.max_iter = steps as u32;
        }
        let mut solver =
            DefaultSolver::new(&quadratic, &self.cost, &rows, &self.rhs, &cones, settings)
                .map_err(|_| "Clarabel rejected the model")?;
        solver.solve();
        let found = solver.solution;
        let (end, status) = interpret(found.status);
        Ok(Point {
            end,
            status,
            primal: found.x,
            prices: found.z,
            iterations: i32::try_from(found.iterations).unwrap_or(i32::MAX),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_point_on_the_circle() {
        // Minimize -x-y with |(x, y)| <= 1.
        let model = Conic {
            cost: vec![-1., -1.],
            rows: vec![vec![], vec![(0, -1.)], vec![(1, -1.)]],
            rhs: vec![1., 0., 0.],
            cones: vec![Cone::SecondOrder(3)],
            ..Conic::default()
        };
        let point = model.solve(&Limits::default()).unwrap();
        assert_eq!((point.end, point.status), (End::Solved, "Solved"));
        for x in &point.primal {
            assert!((x - 0.5f64.sqrt()).abs() < 1e-8, "{point:?}");
        }
        assert!((point.prices[0] - 2f64.sqrt()).abs() < 1e-8);
        let broken = Conic {
            cones: vec![Cone::Nonnegative(2)],
            ..model
        };
        assert!(broken.solve(&Limits::default()).is_err());
    }
}
