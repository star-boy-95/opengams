//! Whether an unconfirmed point satisfies the model at all. Model status 7
//! stands for a feasible point, and programs that test it use the levels.
use super::Solution;
use crate::generate::{Problem, Row, full};
use crate::listing::solve::scientific;
use crate::proof::{RowLimits, written_range};
use crate::runtime::Runtime;

const TOL: f64 = 1e-6;

/// How far a row is off, if that is more than its tolerance. The equation
/// as written decides, and floats only where its interval does not.
fn missed(p: &Problem, r: &Row, x: &[f64], square: bool) -> Option<f64> {
    if r.sense == "n" {
        return None;
    }
    let seen = r.residual(x).ok().filter(|v| v.is_finite());
    let Some(range) = written_range(p, r, x).or(seen.map(|v| [v; 2])) else {
        return Some(f64::INFINITY);
    };
    // The numbers of a square system earn no relative allowance.
    let allowed = |up: bool| {
        let more = if square {
            crate::mcp::gradient::slopes(r, x)
                .map(|g| TOL + crate::nonlinear::square::last_digit(p, r, x, &g.terms, range))
        } else {
            let limits = r
                .evaluate(x)
                .and_then(|at| RowLimits::new(p, r, &at, x, TOL));
            limits.map(|v| if up { v.high } else { -v.low })
        };
        more.map_or(TOL, |v| v.max(TOL))
    };
    let above = |v: f64| r.sense != "g" && v > TOL && v > allowed(true);
    let below = |v: f64| r.sense != "l" && v < -TOL && v < -allowed(false);
    let [lo, hi] = range;
    if above(lo) {
        Some(lo)
    } else if below(hi) {
        Some(-hi)
    } else if above(hi) || below(lo) {
        seen.filter(|&v| above(v) || below(v)).map(f64::abs)
    } else {
        None
    }
}

impl Runtime<'_> {
    /// The result with status 6 instead of 7 if its point is not feasible.
    pub(super) fn checked(&self, kind: &str, p: &Problem, result: &Solution) -> Option<Solution> {
        if result.model_status != 7 || result.asked.is_some() {
            return None;
        }
        let why = self.unmet(kind, p, &result.primal)?;
        let mut result = result.clone();
        if result.silent() {
            result.message += result.ending();
        }
        result.message += "; ";
        result.message += &why;
        result.model_status = 6;
        Some(result)
    }

    /// What the point violates most, in words.
    fn unmet(&self, kind: &str, p: &Problem, x: &[f64]) -> Option<String> {
        if x.len() != p.cols.len() || x.iter().any(|v| !v.is_finite()) {
            return Some("the solver returned no point".into());
        }
        let worst = if kind == "mcp" {
            crate::mcp::certificate::worst(p, x)
        } else {
            let rows = p.rows.iter().enumerate();
            rows.filter_map(|(i, r)| Some((i, missed(p, r, x, kind == "cns")?)))
                .reduce(|a, b| if b.1 > a.1 { b } else { a })
        };
        if let Some((i, off)) = worst {
            let row = full(&self.labels, &p.rows[i].name, &p.rows[i].key);
            return Some(if off.is_finite() {
                format!("the point violates {row} by {}", scientific(off, 3))
            } else {
                format!("{row} is not defined at the point")
            });
        }
        p.cols.iter().zip(x).find_map(|(v, &a)| {
            let limit = a.max(v.lo).min(v.up);
            let off = (a - limit).abs();
            let near = off <= TOL
                || !matches!(kind, "mcp" | "cns") && off <= 1e-9 * limit.abs().max(a.abs());
            let what = if !near {
                "is outside its bounds"
            } else if v.integer && (a - a.round()).abs() > TOL {
                "is not an integer"
            } else {
                return None;
            };
            Some(format!(
                "{} {what} at the point",
                full(&self.labels, &v.name, &v.key)
            ))
        })
    }
}

#[cfg(test)]
mod tests {
    /// The status, the test of a program that wants a feasible point, and
    /// the message.
    fn ending(source: &str) -> (i64, bool, String) {
        let out = crate::run(&crate::Job {
            source: format!("{source}; scalar accepted; accepted = (m.modelstat = 7);"),
            options: crate::Options {
                output: crate::Output::Detailed,
                ..Default::default()
            },
        });
        let solve = &out["solves"][0];
        let status = solve["model_status"].as_i64();
        (
            status.unwrap_or_else(|| panic!("{out}")),
            out["state"]["params"]["accepted"]["records"][0][1] == 1.,
            solve["report"]["message"].as_str().unwrap().to_owned(),
        )
    }

    fn available() -> bool {
        opengams_native::precise::available() && opengams_native::nonlinear::available()
    }

    #[test]
    fn a_point_off_the_equations_is_no_feasible_one() {
        if !available() {
            return;
        }
        let head = "set i/u,v/; variables x(i),z; equations a(i),obj; obj.. z=e=sum(i,x(i));";
        for kind in ["nlp", "dnlp"] {
            let (status, accepted, message) = ending(&format!(
                "{head} a(i).. cos(x(i))=e=-1-0.1*ord(i); model m/all/; solve m min z using {kind}"
            ));
            assert!(
                matches!(status, 5 | 6) && !accepted,
                "{kind} {status}: {message}"
            );
            // The row that is off by 0.2, not the one that is off by 0.1.
            let named = message.contains("the point violates a(v) by 2.000e-01");
            assert!(status == 5 || named, "{message}");
        }
    }

    #[test]
    fn only_the_equation_as_written_decides_about_an_unconfirmed_point() {
        if !available() {
            return;
        }
        let near = "x.lo=0; x.up=6; x.l=3;";
        for (model, using, wanted) in [
            // Within the tolerance, though no point satisfies it exactly.
            (format!("a.. cos(x)=e=-1-5e-7; {near}"), "nlp min z", 7),
            (format!("a.. cos(x)=e=-1-5e-5; {near}"), "nlp min z", 6),
            // The solver saw no constant here, so its point is off by 1.
            ("a.. x=e=(1e16+1)-1e16;".into(), "lp min z", 6),
            ("a.. x=g=(1e16+1)-1e16; x.lo=0;".into(), "mip min z", 6),
            // As close as numbers of this size come. More digits show the
            // solution.
            ("a.. x*x=e=2e22; x.l=1e11;".into(), "mcp", 1),
        ] {
            let (rows, matched) = if using == "mcp" {
                ("a", "a.x")
            } else {
                ("a,o; o.. z=e=x", "all")
            };
            let (status, accepted, message) = ending(&format!(
                "variables x,z; equations {rows}; {model} model m/{matched}/; solve m using {using}"
            ));
            assert_eq!(status, wanted, "{model} {message}");
            assert_eq!(accepted, wanted == 7, "{model}");
            assert_eq!(
                message.contains("the point violates a by"),
                wanted == 6,
                "{message}"
            );
        }
    }

    #[test]
    fn a_solve_without_a_point_has_no_feasible_one() {
        if !available() || !opengams_native::HAS_HIGHS {
            return;
        }
        let (status, accepted, message) = ending(
            "scalar s/inf/; variables x,z; x.up=0; equations d,e; d..z=e=x; e..x+(s-s)=g=1;
             model m/all/; solve m using lp min z",
        );
        assert!(status == 6 && !accepted, "{status} {message}");
        assert!(
            message.contains("the solver returned no point"),
            "{message}"
        );
    }
}
