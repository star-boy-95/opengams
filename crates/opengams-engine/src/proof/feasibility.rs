//! Feasibility tolerances for exact linear and nonlinear residuals.
//! Magnitudes and directions are local to the row under consideration.
//!
//! One rule holds for every kind of model. A row may miss its limit by the
//! absolute tolerance of 1e-6, and where its slopes are small by no more than
//! a move of 1e-6 in one of its own columns gives. The slope of one column and
//! the level of another say nothing together, and a fixed column says nothing
//! at all. Beyond that only rounding counts: a part of 1e-9 of a level that
//! can move, and the last digits of a fixed term.
//!
//! - Here: rows of LP, NLP and MCP. `nonlinear::square`: the same for systems.
//! - `minlp::point`: the absolute tolerance only, and for the row that sets the
//!   objective the last digits of its value.
//! - `nonlinear::drifted`: the last word for all continuous kinds. Terms that
//!   only cancel each other can make any miss look like rounding, so it has to
//!   be small beside the row at the start as well.
//! - `nonlinear::level` and `newton::unmet` ask for more in tiny units: a row
//!   has to hold for a part of its own terms.
use crate::generate::{Problem, Row, residual::Evaluation};

/// Relative roundoff is local to one row and one direction. For a
/// positive residual only a change that lowers it can count. A fixed
/// column, an integer or a constant offset can never create room.
pub(crate) struct RowSlack {
    pub peak: f64,
    /// The largest slope of a column that can move, or of any if none can.
    norm: f64,
    /// What rounding leaves of the fixed terms. No level can remove it.
    rounding: f64,
    largest: f64,
    room: [f64; 2],
}

impl RowSlack {
    pub(crate) fn new(p: &Problem, row: &Row, x: &[f64], integer: bool) -> Option<Self> {
        Self::from_gradient(p, row.rhs, x, integer, row.affine.as_ref()?.ordered())
    }

    fn from_gradient(
        p: &Problem,
        rhs: f64,
        x: &[f64],
        integer: bool,
        terms: impl IntoIterator<Item = (usize, f64)>,
    ) -> Option<Self> {
        let mut size = Self {
            peak: rhs.abs(),
            norm: 0.,
            rounding: 0.,
            largest: 1.,
            room: [0.; 2],
        };
        let mut fixed = 0f64;
        for (j, g) in terms {
            let v = p.cols.get(j)?;
            let a = *x.get(j)?;
            let term = (g * a).abs();
            if !term.is_finite() {
                return None;
            }
            size.peak = size.peak.max(term);
            size.largest = size.largest.max(a.abs());
            if v.lo == v.up {
                fixed = fixed.max(g.abs());
                size.rounding += f64::EPSILON * term;
                continue;
            }
            size.norm = size.norm.max(g.abs());
            if integer && v.integer {
                continue;
            }
            let radius = 1e-9 * a.abs();
            let down = (a - v.lo).max(0.).min(radius);
            let up = (v.up - a).max(0.).min(radius);
            let sign = usize::from(g > 0.);
            size.room[sign] += g.abs() * down;
            size.room[1 - sign] += g.abs() * up;
        }
        if size.norm == 0. {
            size.norm = fixed;
            size.rounding = 0.;
        }
        Some(size)
    }

    pub(crate) fn allowed(&self, base: f64, positive: bool) -> f64 {
        let room = self.room[usize::from(positive)];
        let absolute = base.max(room.min(1e-9 * self.peak));
        if self.norm > 0. && self.norm < 1. {
            let scaled = base.max((room / self.norm).min(1e-9 * self.largest));
            absolute.min(scaled * self.norm + self.rounding)
        } else {
            absolute
        }
    }
}

/// A one-sided row leaves the opposite end open. An interval crossing
/// a finite limit establishes neither feasibility nor a violation.
pub(crate) struct RowLimits {
    pub(crate) low: f64,
    pub(crate) high: f64,
    pub(crate) peak: f64,
}

impl RowLimits {
    pub(crate) fn new(
        p: &Problem,
        r: &Row,
        at: &Evaluation<'_>,
        x: &[f64],
        tol: f64,
    ) -> Option<Self> {
        let slack = if r.affine.is_some() {
            RowSlack::new(p, r, x, false)?
        } else {
            let terms = at.gradient.iter().map(|(&j, &g)| (j, g));
            RowSlack::from_gradient(p, r.rhs, x, false, terms)?
        };
        let peak = slack.peak;
        let down = slack.allowed(tol, false);
        let up = slack.allowed(tol, true);
        (down.is_finite() && up.is_finite() && peak.is_finite()).then_some(Self {
            low: if r.sense == "l" {
                f64::NEG_INFINITY
            } else {
                -down
            },
            high: if r.sense == "g" { f64::INFINITY } else { up },
            peak,
        })
    }

    pub(crate) fn holds(&self, [lo, hi]: [f64; 2]) -> bool {
        self.low <= lo && hi <= self.high
    }

    pub(crate) fn violated(&self, [lo, hi]: [f64; 2]) -> bool {
        lo > self.high || hi < self.low
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::generate::Column;

    fn point(lo: f64, up: f64) -> Problem {
        Problem {
            cols: vec![Column {
                name: "x".into(),
                key: vec![],
                lo,
                up,
                initial: 1e12,
                integer: false,
            }],
            ..Problem::default()
        }
    }

    #[test]
    fn a_fixed_column_does_not_widen_the_tolerance() {
        let mut p = point(f64::NEG_INFINITY, f64::INFINITY);
        p.cols.push(point(0., 0.).cols.remove(0));
        let allowed = |p: &Problem, x: [f64; 2], terms: [(usize, f64); 2]| {
            let slack = RowSlack::from_gradient(p, 0., &x, false, terms).unwrap();
            slack.allowed(1e-6, true)
        };
        // Alone the slope of 1e-7 allows 1e-13.
        assert!(allowed(&p, [1., 0.], [(0, 1e-7), (1, 1e3)]) <= 1.1e-13);
        // What rounding leaves of a large fixed term is allowed.
        (p.cols[1].lo, p.cols[1].up) = (1e6, 1e6);
        let large = allowed(&p, [1., 1e6], [(0, 1e-7), (1, 1.)]);
        assert!((2e-10..1e-9).contains(&large), "{large}");
        // If no column can move, all of them count.
        (p.cols[0].lo, p.cols[0].up) = (1., 1.);
        assert!(allowed(&p, [1., 1e6], [(0, 1e-7), (1, 1.)]) >= 1e-6);
    }

    #[test]
    fn a_fixed_shock_hides_no_contradiction_from_a_dummy_objective() {
        if !opengams_native::nonlinear::available() || !opengams_native::precise::available() {
            return;
        }
        let out = crate::run(&crate::Job {
            source: "variables p,q,t,z; equations a,b,o; t.fx=0; p.l=2; q.l=2;
                a.. 1e-7*(p+q-1) + 1e3*t =e= 0; b.. p+q =e= 1.5; o.. z =e= 1;
                model m/all/; solve m using nlp min z;"
                .into(),
            ..Default::default()
        });
        let status = out["solves"][0]["model_status"].as_i64();
        assert!(!matches!(status, Some(1 | 2)), "{out}");
    }

    #[test]
    fn only_a_repair_in_the_required_direction_earns_relative_slack() {
        let p = point(1e12, 1e12 + 5.);
        for g in [-1., 1.] {
            let s = RowSlack::from_gradient(&p, 1e12, &[1e12], false, [(0, g)]).unwrap();
            assert_eq!(s.allowed(1e-6, g > 0.), 1e-6);
            assert_eq!(s.allowed(1e-6, g < 0.), 5.);
        }
    }

    #[test]
    fn only_movable_continuous_columns_in_this_row_can_help() {
        let mut p = point(0., f64::INFINITY);
        p.cols[0].integer = true;
        let fixed = point(1e12, 1e12);
        for (problem, discrete) in [(&p, true), (&fixed, false)] {
            let s = RowSlack::from_gradient(problem, 1e18, &[1e12], discrete, [(0, 0.25)]).unwrap();
            for positive in [false, true] {
                assert_eq!(s.allowed(1e-6, positive), 2.5e-7);
            }
        }
        let s = RowSlack::from_gradient(&p, 1e18, &[1e12], false, []).unwrap();
        assert_eq!(s.allowed(1e-6, true), 1e-6);
    }

    #[test]
    fn an_overlapping_interval_is_unverified_in_both_directions() {
        let limits = RowLimits {
            low: -1.,
            high: 2.,
            peak: 0.,
        };
        assert!(limits.holds([-1., 2.]));
        assert!(limits.violated([2.1, 3.]));
        assert!(!limits.violated([-2., 1.]));
        assert!(!limits.holds([-2., 1.]));
    }
}
