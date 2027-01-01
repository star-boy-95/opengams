//! Small nonlinear models can be checked by a second solver. All of the
//! attempts draw from the same time and iteration budgets.
use super::local::{STEPS, TIME};
use super::{Problem, Result, Solution, Solve, System, TOL, local};
use crate::auglag;
use crate::clock::Instant;
use crate::error::{Diagnostic, decided};

enum Recheck {
    /// Nothing speaks against the point. The reason says why the check for a
    /// saddle point is not finished, if it is not.
    Clear(Option<&'static str>),
    Unconfirmed,
    Disputed,
}

pub(super) struct Search<'a> {
    pub p: &'a Problem,
    pub s: &'a Solve,
    pub started: Instant,
    pub targets: Option<crate::IpoptTolerances>,
}

impl Search<'_> {
    fn limit(&self) -> i32 {
        self.p.options.get("iterlim").copied().unwrap_or(100000.) as i32
    }

    fn seconds(&self) -> f64 {
        self.p.options.get("reslim").copied().unwrap_or(60.) - self.started.elapsed().as_secs_f64()
    }

    fn remaining(&self, used: i32, cap: f64) -> Option<Problem> {
        let steps = self.limit().saturating_sub(used);
        let seconds = self.seconds().min(cap);
        if steps <= 0 || seconds <= 0. {
            return None;
        }
        let mut next = self.p.clone();
        next.options.insert("iterlim".into(), f64::from(steps));
        next.options.insert("reslim".into(), seconds);
        Some(next)
    }

    fn interrupted(&self, mut first: Solution) -> Solution {
        first.model_status = 7;
        first.solve_status = if first.iterations >= self.limit() {
            2
        } else {
            3
        };
        first
    }

    /// The point stands, but nobody could check whether it is a minimum.
    fn unconfirmed(&self, mut first: Solution) -> Solution {
        (first.model_status, first.solve_status) = (7, 4);
        first
    }

    /// Require a gain greater than the value of all residuals allowed by
    /// the row and bound tolerances. Multipliers are in the original units.
    fn better(&self, candidate: &Solution, current: &Solution) -> bool {
        let (Some(a), Some(b)) = (candidate.objective, current.objective) else {
            return false;
        };
        let gain = if self.s.maximize { a - b } else { b - a };
        let x = &candidate.primal;
        if gain <= TOL || !auglag::supported(self.p, x) {
            return false;
        }
        let mut worth = 0.;
        for ((c, &v), &price) in self.p.cols.iter().zip(x).zip(&candidate.reduced) {
            if price != 0. {
                worth += price.abs() * (c.lo - v).max(v - c.up).max(0.);
            }
        }
        for (row, &price) in self.p.rows.iter().zip(&candidate.duals) {
            if row.sense == "n" || price == 0. {
                continue;
            }
            let Ok(v) = row.residual(x) else {
                return false;
            };
            let amount = match row.sense {
                "l" => v,
                "g" => -v,
                _ => v.abs(),
            };
            worth += price.abs() * amount.max(0.);
        }
        gain > TOL + worth
    }

    fn try_ipopt(&self, first: &mut Solution, start: &[f64]) -> Result<Option<Solution>> {
        let Some(mut next) = self.remaining(first.iterations, f64::INFINITY) else {
            return Ok(None);
        };
        for (c, &v) in next.cols.iter_mut().zip(start) {
            c.initial = v;
        }
        let mut third = super::scaling::decide(&next, self.s, false, self.targets, false)?.result;
        first.iterations = first.iterations.saturating_add(third.iterations);
        third.iterations = first.iterations;
        Ok(Some(third))
    }

    /// The built-in solver checks stationarity. Probe a claimed minimum
    /// again from its own primal and multipliers to catch a saddle.
    fn recheck(&self, first: &mut Solution, other: &Solution) -> Result<Recheck> {
        let budget = self.remaining(first.iterations, f64::INFINITY);
        let left = budget.as_ref().unwrap_or(self.p);
        if other.primal.len() != left.cols.len()
            || other.duals.len() != left.rows.len()
            || other.reduced.len() != left.cols.len()
        {
            return Err(Diagnostic::gap(
                self.s.line,
                "incomplete multipliers for descent check",
            ));
        }
        let mut c = local::reported(left, self.s, other);
        let mut session = System::new(left, self.s)?;
        let mut at = session.primal(left, &c.primal)?;
        // The second solver uses a different evaluation tree. Audit the
        // coefficients as seen by this graph as well, even for a point
        // with a satisfactory dual bound.
        let same = crate::proof::quadratic::unchanged(
            left,
            &mut session.graph,
            &c.primal,
            crate::proof::quadratic::Claim::Minimum(&at.tolerances),
        );
        let Some(same) = same else {
            return Ok(Recheck::Unconfirmed);
        };
        if !same {
            return Ok(Recheck::Disputed);
        }
        // A downhill direction can disappear in the original units.
        // Never promote the alternate result without a scaled check.
        let scaled;
        let units = auglag::ObjectiveScale::detect(left, &c.primal);
        if matches!(units, auglag::ObjectiveUnits::Plateau) {
            return Ok(Recheck::Unconfirmed);
        }
        let left = if let auglag::ObjectiveUnits::Small(unit) = units {
            if budget.is_none() {
                return Ok(Recheck::Unconfirmed);
            }
            scaled = super::scaling::in_units(left, &c.primal, unit)?;
            c.primal[0] *= unit.factor;
            for value in c
                .lower_dual
                .iter_mut()
                .skip(1)
                .chain(c.upper_dual.iter_mut().skip(1))
            {
                *value *= unit.factor;
            }
            for ((i, _), v) in left
                .rows
                .iter()
                .enumerate()
                .filter(|(_, r)| r.sense != "n")
                .zip(&mut c.multipliers)
            {
                if i != unit.row {
                    *v *= unit.factor;
                }
            }
            session = System::new(&scaled, self.s)?;
            at = session.primal(&scaled, &c.primal)?;
            &scaled
        } else {
            left
        };
        let c = session.priced(c, &at);
        // The built-in solver already checked stationarity. At the
        // iteration boundary still require the independent feasibility
        // and coefficient audit above, but do not launch more solves.
        let bound = session.dual_bound(left, &c, &at.values, &at.jac);
        if bound.is_some_and(|gap| gap <= TOL) {
            return Ok(Recheck::Clear(None));
        }
        if budget.is_none() {
            let time = self.seconds() <= 0.;
            let why = if time { TIME } else { STEPS };
            return Ok(Recheck::Clear(Some(why)));
        }
        let minimum = session.local_minimum(left, &c, &at)?;
        first.iterations = first.iterations.saturating_add(session.iterations);
        let moved = |(new, old): (&f64, &f64)| (new - old).abs() > 1e-4 * old.abs().max(1.);
        Ok(match minimum {
            local::Minimum::Better(trial) if trial.primal.iter().zip(&c.primal).any(moved) => {
                Recheck::Unconfirmed
            }
            local::Minimum::Better(_) => Recheck::Clear(None),
            local::Minimum::Rejected(_) if session.descent => Recheck::Unconfirmed,
            // Restarts that do not return say nothing about the point.
            _ => Recheck::Clear(session.unchecked),
        })
    }

    /// A small model that IPOPT did not settle can benefit from a
    /// different search. All attempts start from the original point.
    /// Keep a feasible intermediate point in preference to no solution.
    pub(super) fn retry(&self, mut first: Solution, fit_pending: &mut bool) -> Result<Solution> {
        let stopped = self.limit() > 3000 && first.iterations >= 3000 && first.model_status != 5;
        let Some(left) = self.remaining(first.iterations, f64::INFINITY) else {
            return Ok(first);
        };
        let Some(mut second) = decided(auglag::probe(&left, self.s))? else {
            return Ok(first);
        };
        first.iterations = first.iterations.saturating_add(second.iterations);
        if second.model_status == 2 {
            match decided(self.recheck(&mut first, &second))? {
                Some(Recheck::Clear(why)) => second.unchecked = why,
                // A feasible point says more than a search without one.
                None | Some(Recheck::Unconfirmed) => {
                    if !matches!(first.model_status, 5 | 6 | 12 | 14) {
                        return Ok(first);
                    }
                    (second.model_status, second.solve_status) = (7, 4);
                }
                Some(Recheck::Disputed) => {
                    *fit_pending = false;
                    second.model_status = 7;
                    second.solve_status = 4;
                }
            }
            second.iterations = first.iterations;
            return Ok(second);
        }
        if second.model_status == 3 {
            second.iterations = first.iterations;
            return Ok(second);
        }

        // A retry of IPOPT from the same start can use up the whole budget.
        // Try the direct loss first only after both solvers failed, with
        // no feasible intermediate point left to refine.
        if stopped
            && first.model_status == 12
            && second.model_status != 7
            && std::mem::take(fit_pending)
        {
            super::dependent::fit::retry(self.p, self.s, self.targets, self.started, &mut first);
            if first.model_status == 2 {
                return Ok(first);
            }
        }
        // IPOPT's first attempt is capped to leave room for the second
        // solver. A real user limit still bounds the final attempt.
        if stopped
            && let Some(third) = decided(self.try_ipopt(&mut first, &[]))?.flatten()
            && (matches!(third.model_status, 1 | 2 | 3 | 4 | 5 | 8 | 10 | 16)
                || first.solve_status == 2)
        {
            first = third;
        }
        if says_more(self.s, &second, &first) {
            second.iterations = first.iterations;
            return Ok(second);
        }
        Ok(first)
    }

    pub(super) fn check_flat(&self, mut first: Solution, flat: bool) -> Result<Solution> {
        let x = &first.primal;
        let near_start = self.p.cols.len() <= 50
            || x.iter()
                .zip(&self.p.cols)
                .skip(1)
                .all(|(&v, c)| (v - c.initial).abs() <= 0.01 * c.initial.abs().max(1.));
        if !(flat && near_start) && auglag::smooth(self.p) {
            return Ok(first);
        }
        let alone = first.iterations;
        let Some(left) = self.remaining(alone, 5.) else {
            return Ok(self.interrupted(first));
        };
        let Some(mut second) = decided(auglag::probe(&left, self.s))? else {
            return Ok(self.unconfirmed(first));
        };
        first.iterations = alone.saturating_add(second.iterations);
        second.iterations = first.iterations;
        if second.model_status == 3 {
            return Ok(second);
        }
        if !self.better(&second, &first) {
            if matches!(second.solve_status, 2 | 3)
                && (first.iterations >= self.limit() || self.seconds() <= 0.)
                && first.iterations < alone.saturating_mul(2)
            {
                return Ok(self.interrupted(first));
            }
            return Ok(first);
        }
        let third = decided(self.try_ipopt(&mut first, &second.primal))?.flatten();
        if let Some(third) = third {
            if third.model_status == 3 || third.model_status == 2 && self.better(&third, &first) {
                return Ok(third);
            }
            if second.model_status != 2 && third.model_status == 2 && !self.better(&first, &third) {
                return Ok(first);
            }
        }
        if second.model_status == 2 {
            match decided(self.recheck(&mut first, &second))? {
                Some(Recheck::Clear(why)) => second.unchecked = why,
                _ => (second.model_status, second.solve_status) = (7, 4),
            }
        }
        second.iterations = first.iterations;
        Ok(second)
    }
}

/// Whether the unconfirmed point of the other solver says more than the
/// result of the first one. That may be not feasible, or a limit may have
/// ended its search at a point that is not better.
fn says_more(s: &Solve, second: &Solution, first: &Solution) -> bool {
    let sign = if s.maximize { -1. } else { 1. };
    let not_worse = || match (second.objective, first.objective) {
        (Some(second), Some(first)) => sign * second <= sign * first,
        _ => false,
    };
    second.model_status == 7
        && match (first.model_status, first.solve_status) {
            (5 | 6 | 12 | 14, _) => true,
            (7, 2) => second.solve_status == 1 && not_worse(),
            _ => false,
        }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};

    /// The built-in search stops between the rows of this blend. Taken for a
    /// feasible point, that end would keep IPOPT from its next attempt.
    #[test]
    fn an_unproven_miss_of_the_other_solver_is_not_a_feasible_point() {
        if !opengams_native::precise::available() {
            return;
        }
        let (p, mut s) = super::super::newton::tests::with_objective(
            "set i/1*3/;parameters a(i)/1 -.67,2 -.96,3 -.27/,c(i)/1 .99,2 .08,3 -.75/,
             m(i)/1 12.9e6,2 19e6,3 11.2e6/;
             positive variables x(i),q(i);variable z;x.up(i)=m(i);q.up(i)=1e7;q.l(i)=5e6;
             x.l(i)=1e6;x.l('3')=1e7;equations o,e,f,g;
             o..z=e=sum(i,a(i)*(x(i)/1e7)*(q(i)/1e7)+c(i)*(x(i)/1e7)-.3*(q(i)/1e7));
             e..sum(i,x(i)/1e7)=l=1.71;f..sum(i,(x(i)/1e7)*(q(i)/1e7))=e=.9057;
             g..sum(i,q(i)/1e7)=g=1.22;model test/all/;",
            "nlp",
            "z",
        );
        s.maximize = true;
        let found = super::auglag::probe(&p, &s).unwrap();
        assert_eq!((found.model_status, found.solve_status), (6, 4));
    }

    #[test]
    fn a_limit_does_not_hide_the_better_point_of_the_other_solver() {
        let end = |model_status, solve_status, objective| super::Solution {
            model_status,
            solve_status,
            objective: Some(objective),
            ..Default::default()
        };
        let s = |maximize| super::Solve {
            name: "m".into(),
            line: 1,
            kind: "nlp".into(),
            objective: "z".into(),
            maximize,
        };
        let (limit, normal) = (end(7, 2, -4e-10), end(7, 1, 3e-3));
        assert!(super::says_more(&s(true), &normal, &limit));
        assert!(!super::says_more(&s(false), &normal, &limit));
        assert!(!super::says_more(&s(true), &normal, &end(7, 4, -4e-10)));
        assert!(!super::says_more(&s(true), &end(7, 4, 3e-3), &limit));
        assert!(super::says_more(&s(false), &normal, &end(12, 2, -1.)));
        assert!(!super::says_more(&s(true), &end(12, 2, 1.), &end(5, 1, 0.)));
    }

    #[test]
    fn convex_quadratic_on_a_simplex_has_a_confirmed_minimum() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        // Q Q' + 0.01 I is positive definite. At 41 columns the 0.7.3
        // Rust engine left this problem without a verdict.
        // Exercise both the dense and sparse curvature checks.
        for n in [41, 60] {
            let source = format!(
                "set i /i1*i{n}/; alias (i,j,k); parameter q(i,j),s(i,j);
            q(i,j)=0.1*cos(ord(i)*ord(j));
            s(i,j)=sum(k,q(i,k)*q(j,k))+0.01$(ord(i)=ord(j));
            positive variables x(i); variable z; equations o,b;
            o..z=e=sum((i,j),x(i)*s(i,j)*x(j))-sum(i,0.01*ord(i)/{n}*x(i));
            b..sum(i,x(i))=e=1; model m/all/; solve m using qcp min z;"
            );
            let out = run(&Job {
                source,
                ..Job::default()
            });
            let result = &out["solves"][0];
            assert_eq!(result["solve_status"], 1, "{result}");
            assert_eq!(result["model_status"], 2, "{result}");
            if n == 41 {
                assert!((result["objective"].as_f64().unwrap() + 0.005827938).abs() < 1e-7);
            }
        }
    }

    #[test]
    fn a_second_solver_cannot_override_a_lost_coefficient() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        let source = "positive variables x,y; x.up=4; y.up=1e9; equation e;
            e.. sqr(x)=g=2-(sqr((1+1e-16)*y)-y*y);
            model m/all/; solve m using nlp min x;";
        let out = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        let result = &out["solves"][0];
        assert_eq!(result["solver"], "auglag", "{out}");
        assert_eq!(result["model_status"], 7);
        assert_eq!(result["solve_status"], 4);
        assert!(result["primal"][0].is_number());
    }

    #[test]
    fn cancellation_cannot_be_cleared_by_retrying_on_a_different_scale() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        let source = "positive variables x,y; x.up=4; y.up=1e9; equation e;
            e.. sqr(x)=g=2-abs((1+1e-16)*sqr(y)-(sqr(y+1)-2*y-1));
            model m/all/; solve m using qcp min x;";
        let out = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        let result = &out["solves"][0];
        assert_eq!(result["model_status"], 7, "{out}");
        assert_eq!(result["solve_status"], 4);
        assert_eq!(result["solver"], "ipopt");
    }

    #[test]
    fn inconclusive_restarts_do_not_erase_a_coefficient_dispute() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        let source = "positive variables x,y,w; x.up=4; y.up=1e9; equation e;
            e.. sqr(x)=g=2-((1+1e-16)*sqr(y)-(sqr(y+1)-2*y-1))+w;
            model m/all/; solve m using nlp min x;";
        let out = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        let result = &out["solves"][0];
        assert_eq!(result["model_status"], 7, "{out}");
        assert_eq!(result["solve_status"], 4);
        assert_eq!(result["solver"], "ipopt");
    }

    #[test]
    fn a_tiny_concave_objective_cannot_be_accepted_at_its_maximum() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        let source = "positive variables a,b; variable z; equations f,g;
            f.. z=e=1e-9*(log(a)+log(b)); g.. a+b=e=2e6;
            a.lo=1e3; b.lo=1e3; a.l=1e6; b.l=1e6;
            model m/all/; solve m using nlp min z;";
        let out = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        let result = &out["solves"][0];
        assert_eq!(result["solver"], "ipopt", "{out}");
        assert_eq!(result["model_status"], 7);
        assert_eq!(result["solve_status"], 4);
    }

    #[test]
    fn a_better_unfinished_point_refutes_a_flat_minimum() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        for limit in [15, 25] {
            let v = run(&Job {
                source: format!(
                    "variables x,y,z; equation f; f..z=e=sqr(y-power(x,3))+power(x,6)*(sqr(x)-0.5); option iterlim={limit}; model m/all/; solve m using nlp min z;"
                ),
                ..Job::default()
            });
            let r = &v["solves"][0];
            assert_eq!(r["model_status"], 7, "{v}");
            assert_eq!(r["solve_status"], 2);
            assert_eq!(r["solver"], "auglag");
            assert!(r["objective"].as_f64().unwrap() < -1e-6);
            assert_eq!(
                v["state"]["models"]["m"]["results"]["iterusd"],
                f64::from(limit)
            );
        }
    }
}
