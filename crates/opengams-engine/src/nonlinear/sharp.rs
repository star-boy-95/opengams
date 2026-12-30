//! IPOPT can end at a wrong point, or without a verdict, where cells of
//! 1e-6 and 1e6 occur in one table that is to be balanced. If the model
//! is convex, search once more with every column counted by its size, up
//! to the last digits. A duality gap proves the result, or nothing does.
use super::{Candidate, Options, Problem, Solution, Solve, System, TOL, solution};
use crate::auglag::change_units;

/// A share of the objective without its constant, never more than 1e-7.
const GAP: f64 = 1e-7;

/// Iterations of one search. It begins near the solution.
const LIMIT: i32 = 100;

impl System {
    /// Only the objective row may be nonlinear, and it must be convex.
    fn is_convex(&mut self, p: &Problem, x: &[f64]) -> bool {
        let Some((objective, sign)) = self.problem.objective else {
            return false;
        };
        let mut weights = vec![0.; self.problem.row_lower.len()];
        let mut home = None;
        for (i, r) in p.rows.iter().filter(|r| r.sense != "n").enumerate() {
            match &r.affine {
                Some(a) if a.terms.contains_key(&objective) => return false,
                Some(_) => {}
                None if home.is_some() => return false,
                None => home = Some(i),
            }
        }
        let mut jac = vec![0.; self.problem.jacobian.len()];
        if home.is_none() || !self.graph.jacobian(x, &mut jac) {
            return false;
        }
        for (&[i, j], g) in self.problem.jacobian.iter().zip(jac) {
            if j as usize == objective {
                weights[i as usize] = -sign / g;
            }
        }
        weights.iter().all(|w| w.is_finite()) && self.graph.convex_curvature(x, &weights).is_some()
    }

    /// The size of the objective apart from its constant.
    fn objective_size(&mut self, x: &[f64]) -> Option<f64> {
        let (objective, _) = self.problem.objective?;
        let row = self
            .problem
            .jacobian
            .iter()
            .find(|e| e[1] as usize == objective)?[0] as usize;
        let mut point = x.to_vec();
        point[objective] = 0.;
        let here = self.residuals(&point).ok()?[row];
        let origin = self.residuals(&vec![0.; x.len()]).ok()?[row];
        Some((here - origin).abs())
    }

    fn sharply(&mut self, p: &Problem, s: &Solve, start: &[f64]) -> Option<Candidate> {
        let (objective, _) = self.problem.objective?;
        let sizes = start
            .iter()
            .enumerate()
            .filter(|&(j, &x)| j != objective && x != 0. && p.cols[j].lo < p.cols[j].up)
            .map(|(j, x)| (j, x.abs()))
            .collect();
        let mut scaled = p.clone();
        change_units(&mut scaled, start, &sizes)?;
        let mut other = System::new(&scaled, s).ok()?;
        let start = scaled.cols.iter().map(|v| v.initial).collect::<Vec<_>>();
        let options = Options {
            iterations: LIMIT.min(self.limit.iterations - self.iterations),
            seconds: self.remaining(),
            bound_relax: 0.,
            sharp: true,
            ..self.limit
        };
        if options.iterations <= 0 || options.seconds <= 0. {
            return None;
        }
        let mut c = other
            .problem
            .solve(&start, &mut other.graph, options)
            .ok()?;
        self.iterations = self.iterations.saturating_add(c.iterations);
        for (j, size) in sizes {
            c.primal[j] *= size;
            c.lower_dual[j] /= size;
            c.upper_dual[j] /= size;
        }
        for (x, v) in c.primal.iter_mut().zip(&p.cols) {
            *x = x.max(v.lo).min(v.up);
        }
        if let Some(point) = self.repaired(&c.primal).ok()? {
            c.primal = point;
        }
        c.status = 0;
        c.primal.iter().all(|x| x.is_finite()).then_some(c)
    }

    /// Weak duality on the original rows bounds what any point can gain.
    fn has_no_gap(&mut self, p: &Problem, c: &Candidate) -> Option<bool> {
        let at = self.primal(p, &c.primal).ok()?;
        let gap = self.dual_bound(c, &at.values, &at.jac)?;
        Some(gap <= (GAP * self.objective_size(&c.primal)?.min(1.)).min(TOL))
    }
}

/// A proven optimum in place of a result that IPOPT did not confirm.
pub(super) fn prove(p: &Problem, s: &Solve, first: &Solution, seconds: f64) -> Option<Solution> {
    if first.solver != "ipopt"
        || !matches!(first.model_status, 6 | 7 | 12 | 13)
        || first.solve_status == 3
        || first.primal.len() != p.cols.len()
        || seconds <= 0.
    {
        return None;
    }
    let mut system = System::new(p, s).ok()?;
    system.iterations = first.iterations;
    system.limit.seconds = seconds;
    if !system.is_convex(p, &first.primal) {
        return None;
    }
    // The start of the model is another way to the optimum, for when the
    // solver got lost.
    let initial = p.cols.iter().map(|v| v.initial).collect::<Vec<_>>();
    for start in [&first.primal, &initial] {
        let Some(mut c) = system.sharply(p, s, start) else {
            continue;
        };
        if system.has_no_gap(p, &c) == Some(true)
            && let Ok((2, 1, levels)) = system.verify(p, &mut c, None)
        {
            return solution(p, s, c, (2, 1), levels, system.iterations).ok();
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::super::tests::balanced;

    #[test]
    fn a_table_with_very_different_cells_is_balanced() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        let cells = "s0.s0 6328.27, s0.s1 6604.24, s0.s2 4612.13, s1.s0 5135.59,
                s1.s1 2984.98, s1.s2 2858.89, s2.s0 6031.2, s2.s1 1482.13,
                s2.s2 9611.18";
        let more = "equation tt; tt.. sum((i,j)$t(i,j),x(i,j))=e=45648.61;";
        // The value of a linear system.
        let (status, z) = balanced(2, cells, "sqr(x(i,j)-t(i,j))", more);
        assert_eq!(status, 2);
        assert!((z / 2115.3474333333284 - 1.).abs() < 1e-8, "{z}");
        // The same terms with a minus sign are not convex: no proof.
        let (status, _) = balanced(2, cells, "-sqr(x(i,j)-t(i,j))", more);
        assert_ne!(status, 1);
    }
}
