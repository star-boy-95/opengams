//! Trace a feasible path through a trial point. Work in scaled
//! coordinates, correcting equalities and binding constraints before
//! solving an explicit objective row for its free objective variable.
use super::{Candidate, Face, Primal, Result, System, geometry::add_to};
use opengams_native::dense;

/// Newton steps back to the equations.
const STEPS: usize = 8;
/// Beside a root of an equation such as `sqr(x-y) =e= 0` each step only
/// halves the distance. More steps are worth it as long as they do so.
const HALVINGS: usize = 40;

/// How to go back to the equations.
#[derive(Clone, Copy, PartialEq)]
pub(super) enum Care {
    Ordinary,
    /// Rows that are repeated in other words are parallel up to rounding.
    /// What little remains between them would push the point along the very
    /// direction that is tried. So correct only within the rank that also
    /// defines the tangent directions, and take more steps.
    Parallel,
}

pub(super) struct Path<'a> {
    pub active: &'a [bool],
    pub pinned: &'a [bool],
}

/// Cached base-point pseudoinverse for chord-Newton restoration along a path.
pub(super) struct BaseRestore {
    rows: Vec<usize>,
    matrix: Vec<f64>,
    pinv: dense::PseudoInverse,
}

impl System {
    pub(super) fn prepare_restore(
        &self,
        at: &Primal,
        face: &Face,
        path: &Path<'_>,
        objective: Option<(usize, usize, f64)>,
        care: Care,
    ) -> Option<BaseRestore> {
        let n = face.scale.len();
        let mut rows = Vec::new();
        let mut slots = vec![None; at.values.len()];
        for (i, slot) in slots.iter_mut().enumerate() {
            if objective.is_some_and(|(r, _, _)| i == r) {
                continue;
            }
            if path.active[i] {
                *slot = Some(rows.len());
                rows.push(i);
            }
        }
        if rows.is_empty()
            || rows.len().max(n) > super::DENSE
            || rows.len().saturating_mul(n) > super::DENSE * super::DENSE
        {
            return None;
        }
        let mut matrix = vec![0.; n * rows.len()];
        for (&[i, j], &d) in self.problem.jacobian.iter().zip(&at.jac) {
            let j = j as usize;
            if let Some(r) = slots[i as usize]
                && !path.pinned[j]
            {
                let v = d * face.scale[j];
                if !v.is_finite() {
                    return None;
                }
                matrix[r * n + j] = v;
            }
        }
        for row in matrix.chunks_mut(n) {
            let magnitude = row.iter().map(|x| x.abs()).fold(0., f64::max);
            if magnitude != 0. {
                for v in row.iter_mut() {
                    *v /= magnitude;
                }
            }
        }
        let eps = f64::EPSILON * n.max(face.active.len()) as f64;
        let rcond = match care {
            Care::Ordinary => f64::EPSILON * rows.len().max(n) as f64,
            Care::Parallel => eps.sqrt(),
        };
        let pinv = dense::PseudoInverse::new(matrix.clone(), rows.len(), n, rcond).ok()?;
        Some(BaseRestore { rows, matrix, pinv })
    }
    pub(super) fn explicit_objective(&self, at: &Primal) -> Option<(usize, usize, f64)> {
        let row @ (_, j, _) = self.objective_equation(at)?;
        (!self.problem.lower[j].is_finite() && !self.problem.upper[j].is_finite()).then_some(row)
    }

    // Scaling can also use an equation defining a bounded objective.
    // Restoration can solve that row directly only for a free column.
    pub(super) fn objective_equation(&self, at: &Primal) -> Option<(usize, usize, f64)> {
        let p = &self.problem;
        let (j, _) = p.objective?;
        if p.hessian.iter().any(|pair| pair.contains(&(j as i32))) {
            return None;
        }
        let mut slots = p
            .jacobian
            .iter()
            .zip(&at.jac)
            .filter(|(pos, _)| pos[1] as usize == j);
        let (&[i, _], &k) = slots.next()?;
        let i = i as usize;
        (slots.next().is_none() && p.row_lower[i] == p.row_upper[i] && k != 0.).then_some((i, j, k))
    }

    pub(super) fn restore(
        &mut self,
        mut x: Vec<f64>,
        (face, path, base): (&Face, &Path<'_>, Option<&BaseRestore>),
        objective: Option<(usize, usize, f64)>,
        c: &Candidate,
        care: Care,
    ) -> Result<Option<Vec<f64>>> {
        self.clip(&mut x);
        let n = x.len();
        let eps = f64::EPSILON * n.max(face.active.len()) as f64;
        let mut last = f64::INFINITY;
        for round in 0..if care == Care::Parallel {
            HALVINGS
        } else {
            STEPS
        } {
            self.time_left()?;
            let Ok(values) = self.residuals(&x) else {
                return Ok(None);
            };
            let mut rows = Vec::new();
            let mut slots = vec![None; values.len()];
            for (i, &v) in values.iter().enumerate() {
                if objective.is_some_and(|(r, _, _)| i == r) {
                    continue;
                }
                if path.active[i] || v < self.problem.row_lower[i] || v > self.problem.row_upper[i]
                {
                    slots[i] = Some(rows.len());
                    rows.push(i);
                }
            }
            let finish = |mut point: Vec<f64>| {
                if let Some((i, j, k)) = objective {
                    point[j] -= values[i] / k;
                }
                Ok(point.iter().all(|v| v.is_finite()).then_some(point))
            };
            if rows.iter().all(|&i| values[i] == 0.) {
                return finish(x);
            }
            if rows.len().max(n) > super::DENSE
                || rows.len().saturating_mul(n) > super::DENSE * super::DENSE
            {
                return Ok(None);
            }
            let mut matrix = vec![0.; n * rows.len()];
            let mut jac = vec![0.; self.problem.jacobian.len()];
            if !self.graph.jacobian(&x, &mut jac) {
                return Ok(None);
            }
            for (&[i, j], &d) in self.problem.jacobian.iter().zip(&jac) {
                let j = j as usize;
                if let Some(r) = slots[i as usize]
                    && !path.pinned[j]
                {
                    let v = d * face.scale[j];
                    if !v.is_finite() {
                        return Ok(None);
                    }
                    matrix[r * n + j] = v;
                }
            }
            let mut norm = vec![1.; rows.len()];
            let mut worst = None;
            let mut largest = 0.;
            for (k, (&i, row)) in rows.iter().zip(matrix.chunks(n)).enumerate() {
                let magnitude = row.iter().map(|x| x.abs()).fold(0., f64::max);
                if magnitude == 0. && values[i] != 0. {
                    return Ok(None);
                }
                if magnitude != 0. {
                    norm[k] = magnitude;
                }
                let distance = (values[i] / norm[k]).abs();
                if !path.active[i] && distance > largest {
                    worst = Some(i);
                    largest = distance;
                }
            }
            // Projecting all loose inequalities simultaneously can undo
            // an entire step. Correct only the largest violation first.
            let mut error = Vec::with_capacity(rows.len());
            let mut priced = 0.;
            for k in 0..rows.len() {
                let i = rows[k];
                if path.active[i] || Some(i) == worst {
                    let dest = error.len();
                    for j in 0..n {
                        matrix[dest * n + j] = matrix[k * n + j] / norm[k];
                    }
                    rows[dest] = i;
                    norm[dest] = norm[k];
                    error.push(values[i] / norm[k]);
                    priced += (c.multipliers[i] * values[i]).abs();
                }
            }
            let distance = error.iter().map(|x| x.abs()).fold(0., f64::max);
            if distance <= 8. * f64::EPSILON || distance < 1e-12 && priced < 1e-10 {
                return finish(x);
            }
            rows.truncate(error.len());
            matrix.truncate(n * error.len());
            let old = error.iter().map(|v| v * v).sum::<f64>();
            if round >= STEPS && old > 0.3 * last {
                return Ok(None);
            }
            last = old;
            if let Some(cached) = base
                && rows == cached.rows
                && matrix
                    .iter()
                    .zip(&cached.matrix)
                    .all(|(&a, &b)| (a - b).abs() <= 1e-3)
            {
                let mut delta = cached.pinv.apply(&error);
                for (d, s) in delta.iter_mut().zip(&face.scale) {
                    *d *= s;
                }
                let mut accepted = false;
                for step in [1., 0.5, 0.25] {
                    let mut y = x.clone();
                    add_to(&mut y, &delta, -step);
                    self.clip(&mut y);
                    if let Ok(trial) = self.residuals(&y) {
                        let next = rows
                            .iter()
                            .zip(&norm)
                            .map(|(&i, &s)| (trial[i] / s).powi(2))
                            .sum::<f64>();
                        if next < 0.25 * old {
                            x = y;
                            accepted = true;
                            break;
                        }
                    }
                }
                if accepted {
                    continue;
                }
            }
            let delta = match care {
                Care::Ordinary => dense::least_squares(matrix, error, n),
                Care::Parallel => dense::least_squares_within(matrix, error, n, eps.sqrt()),
            };
            let mut delta = delta.map_err(|why| self.dense(why))?;
            for (d, s) in delta.iter_mut().zip(&face.scale) {
                *d *= s;
            }
            let mut accepted = false;
            for step in [1., 0.5, 0.25] {
                let mut y = x.clone();
                add_to(&mut y, &delta, -step);
                self.clip(&mut y);
                if let Ok(trial) = self.residuals(&y) {
                    let next = rows
                        .iter()
                        .zip(&norm)
                        .map(|(&i, &s)| (trial[i] / s).powi(2))
                        .sum::<f64>();
                    if next < old {
                        x = y;
                        accepted = true;
                        break;
                    }
                }
            }
            if !accepted {
                return Ok(None);
            }
        }
        Ok(None)
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};

    #[test]
    fn a_wide_model_keeps_its_solve_and_the_program_goes_on() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        // More columns than the dense projection takes, but few rows. The
        // curvature of w vanishes, so the sparse proof does not apply.
        let result = run(&Job {
            source: "set i/1*2100/; positive variables x(i); variables w,z;
                 equations o,b,s(i); scalar after;
                 o.. z=e=sum(i,log(x(i)+1)/ord(i))-power(w,4); b.. sum(i,x(i))=l=500;
                 s(i)$(ord(i)<=200).. x(i)+x(i+200)=l=3;
                 model m/all/; solve m using nlp max z; after=1;"
                .into(),
            options: Default::default(),
        });
        assert!(result["solves"][0].is_object(), "{}", result["unsupported"]);
    }

    #[test]
    fn constrained_maximum_and_curved_valley_are_escaped() {
        if !opengams_native::precise::available() || !opengams_native::nonlinear::available() {
            return;
        }
        for (body, minimum) in [
            (
                "equations e,c; e.. z=e=sqr(x)+2*sqr(y); c..sqr(x)+sqr(y)=e=1; y.l=1;",
                1.,
            ),
            (
                "equation e; e..z=e=(y-sqr(x))*(y-2*sqr(x)); x.lo=-1; x.up=1;",
                -0.25,
            ),
        ] {
            let result = run(&Job {
                source: format!(
                    "variables z,x,y; {body} option nlp=ipopt; model m/all/; solve m using nlp minimizing z;"
                ),
                options: Default::default(),
            });
            let solve = &result["solves"][0];
            assert_eq!(solve["model_status"], 2, "{result}");
            assert!((solve["objective"].as_f64().unwrap() - minimum).abs() < 1e-6);
        }
    }
}
