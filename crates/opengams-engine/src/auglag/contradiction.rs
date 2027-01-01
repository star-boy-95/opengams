//! An infeasible end of the search is a verdict only if the rows contradict
//! each other there. In large units all slopes are small, so the search can
//! also stop where a move would still repair them.
use super::stationarity::{Sparse, least_squares};
use super::{Clock, Constraint, Model, TOL, maximum, sum};
use crate::generate::residual::Evaluation;

/// The part of the miss that a move may still remove.
const REPAIR: f64 = 0.01;

impl Model<'_> {
    /// Whether, to first order, no move within the bounds lowers the miss of
    /// the rows. Look for weights under which their slopes cancel and the
    /// miss remains. Measure a move by the range of its column, which is
    /// the same in all units. None if the clock ends the search.
    pub(super) fn contradict(
        &self,
        x: &[f64],
        rows: &[Evaluation<'_>],
        clock: &Clock,
    ) -> Option<bool> {
        let value = |c: &Constraint<'_>| c.sign * rows[c.index].value;
        let levels = self.p.cols.iter().map(|v| v.initial);
        let largest = maximum(x.iter().copied().chain(levels)).max(1.);
        let room = |distance: f64| {
            if distance.is_finite() {
                distance.max(0.)
            } else {
                largest
            }
        };
        let down = |j: usize| room(x[j] - self.p.cols[j].lo);
        let up = |j: usize| room(self.p.cols[j].up - x[j]);
        let mut free = vec![false; x.len()];
        for &j in &self.bounds.free {
            free[j] = true;
        }
        let missed = |c: &&Constraint<'_>| value(c) > 0. || c.equality() && value(c) != 0.;
        if !self
            .constraints
            .iter()
            .filter(missed)
            .any(|c| value(c).abs() > TOL)
        {
            return Some(false);
        }
        // One more entry for the miss of the row keeps the weights from 0.
        let last = x.len();
        let mut active = Vec::new();
        let mut entries: Vec<Sparse> = Vec::new();
        for c in &self.constraints {
            if !c.equality() && value(c) <= 0. && c.lambda <= 0. {
                continue;
            }
            let mut row: Sparse = rows[c.index]
                .gradient
                .iter()
                .filter(|&(&j, _)| free[j])
                .map(|(&j, &g)| (j, c.sign * g * down(j).min(up(j))))
                .collect();
            row.push((last, value(c)));
            let size = maximum(row.iter().map(|e| e.1));
            if size > 0. && size.is_finite() {
                for e in &mut row {
                    e.1 /= size;
                }
                active.push((c, size));
                entries.push(row);
            }
        }
        let miss = |row: &Sparse| row.last().map_or(0., |e| e.1);
        let mut target = vec![0.; last + 1];
        target[last] = 1. / maximum(entries.iter().map(miss));
        while !active.is_empty() && target[last].is_finite() {
            let (_, weights) = least_squares(&target, &entries, clock)?;
            // An inequality only counts in its own direction.
            let wrong = |i: usize| !active[i].0.equality() && weights[i] < 0.;
            if (0..active.len()).any(wrong) {
                let keep: Vec<_> = (0..active.len()).map(|i| !wrong(i)).collect();
                let mut kept = keep.iter();
                active.retain(|_| *kept.next().unwrap_or(&false));
                let mut kept = keep.iter();
                entries.retain(|_| *kept.next().unwrap_or(&false));
                continue;
            }
            let mut slopes = vec![0.; x.len()];
            let mut total = 0.;
            for (&(c, size), w) in active.iter().zip(weights) {
                let w = w / size;
                total += w * value(c);
                for (&j, &g) in rows[c.index].gradient.iter() {
                    slopes[j] += w * c.sign * g;
                }
            }
            let gain = sum(self.bounds.free.iter().map(|&j| {
                let side = if slopes[j] > 0. { down(j) } else { up(j) };
                slopes[j].abs() * side
            }));
            return Some(total > 0. && gain <= REPAIR * total);
        }
        Some(false)
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::Value;

    fn status(source: &str) -> [Value; 2] {
        let source = format!("option nlp=auglag;{source}");
        let out = run(&Job {
            source,
            ..Job::default()
        });
        let s = &out["solves"][0];
        [s["model_status"].clone(), s["solve_status"].clone()]
    }

    /// A blend of four oils in single units. Its start is feasible, but the
    /// slopes are about 1e-6 and the search stops early.
    #[test]
    fn a_feasible_model_in_large_units_is_not_called_infeasible() {
        if !opengams_native::precise::available() {
            return;
        }
        let source = "set i/1*4/;parameters a(i)/1 .29,2 1.48,3 -.29,4 -.48/,
             c(i)/1 .74,2 -.78,3 .94,4 -.86/,m(i)/1 1024119,2 2453616,3 2268411,4 1131694/;
             positive variables x(i),q(i);variable z;x.up(i)=m(i);q.up(i)=1e6;x.l(i)=5e5;q.l(i)=5e5;
             equations o,e,f,g;
             o..z=e=sum(i,a(i)*(x(i)/1e6)*(q(i)/1e6)+c(i)*(x(i)/1e6)-.3*(q(i)/1e6));
             e..sum(i,x(i)/1e6)=l=3.2;f..sum(i,(x(i)/1e6)*(q(i)/1e6))=l=1.2;
             g..sum(i,q(i)/1e6)=g=2;model m/all/;solve m using nlp max z;";
        let [model, _] = status(source);
        assert!(!matches!(model.as_i64(), Some(3..=5)), "{model}");
    }

    #[test]
    fn rows_that_contradict_each_other_stay_infeasible() {
        if !opengams_native::precise::available() {
            return;
        }
        for (u, rows) in [
            ("1", "e..sqr(x/u)+sqr(y/u)=l=.6241;f..x/u+y/u=g=1.235;"),
            (
                "100",
                "e..(x/u)*(y/u)=g=3.5721;f..sqr(x/u)+sqr(y/u)=l=6.787;",
            ),
        ] {
            let found = status(&format!(
                "scalar u/{u}/;positive variables x,y;variable z;equations o,e,f;
                 x.up=10*u;y.up=10*u;o..z=e=sqr(x/u-1.6)+y/u;{rows}
                 model m/all/;solve m using nlp min z;"
            ));
            assert_eq!(found, [5, 1], "{u} {rows}");
        }
    }
}
