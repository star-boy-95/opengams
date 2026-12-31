//! Prove a model unbounded without solving its face exactly. A direction
//! that increases every row it changes by a clear margin needs no exact
//! arithmetic: the rounding of a coefficient cannot reverse its effect.
//! A row that it changes without a margin has to stand still exactly, so
//! the direction is moved onto these rows with rational coefficients.
//! The solver only suggests a direction and a point. Both are proven here.
use super::{Interface, raw};
use crate::algebra::{Affine, Step};
use crate::ast::Solve;
use crate::clock::Instant;
use crate::generate::Problem;
use crate::proof::certificate::{WrittenRow, project, written_rows};
use crate::proof::{decimal, outward_pair};
use crate::rational::Q;
use crate::results::Solution;
use num_traits::Signed;
use std::cell::Cell;
use std::time::Duration;

/// Part of its largest term below which the change of a row is rounding.
const STILL: f64 = 1e-6;
/// The search for a direction and a point ends after so many seconds.
const SECONDS: f64 = 10.;
/// The first direction gets only a part of that, if its fractions grow.
const BRIEF: f64 = 1.;
/// How far from its limit a column has to go for the inner direction.
const INNER: f64 = 0.01;

/// How much the objective improves for each unit of the column that moves
/// most along a direction without a limit.
pub(super) fn rate(p: &Problem, s: &Solve) -> Option<f64> {
    let search = Search::new(p, s)?;
    // A direction that only has to improve the objective can stop at the
    // limit of a row with irrational coefficients. So the clear one, which
    // changes no row in vain, comes first.
    // A clear margin can be small, so such rows are moved onto zero only
    // if the direction does not hold without that.
    // It can also leave most columns at zero. The equations between the
    // others are then dense, and exact fractions take too long for them.
    // With every net output of an input-output model above zero, each of its
    // equations has a column of its own.
    let cut = Cell::new(false);
    let attempt = |kind: Kind, most: f64| {
        let direction = search.direction(kind)?;
        let until = Instant::now() + Duration::from_secs_f64(most.min(search.left()?));
        let exact = |settle| search.exact(&direction, settle, Some(until));
        let plain = (kind != Kind::Gain).then(|| exact(false)).flatten();
        let way = plain.or_else(|| exact(true));
        cut.set(cut.get() || way.is_none() && Instant::now() >= until);
        let way = way?;
        let near_zero = search.near_zero();
        near_zero
            .and_then(|start| search.allows(start, &way))
            .or_else(|| search.allowed(&way))
            .map(|()| way.gain)
    };
    // Without such columns the inner direction is as dense as the first,
    // which then needs all the time.
    if !search.own_columns() {
        return attempt(Kind::Clear, SECONDS).or_else(|| attempt(Kind::Gain, SECONDS));
    }
    let found = attempt(Kind::Clear, BRIEF)
        .or_else(|| attempt(Kind::Inner, SECONDS))
        .or_else(|| attempt(Kind::Gain, SECONDS));
    if found.is_none() && cut.get() {
        return attempt(Kind::Clear, SECONDS);
    }
    found
}

/// What a direction has to do beside improving the objective.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Kind {
    /// Improve every row that it changes by a margin.
    Clear,
    /// The same, with as many columns as possible away from their limits.
    Inner,
    /// Nothing.
    Gain,
}

/// A direction that certainly improves the objective.
struct Way {
    /// The rows that it does not change. Every other one improves.
    still: Vec<bool>,
    gain: f64,
}

struct Search<'a> {
    p: &'a Problem,
    s: Solve,
    /// The row that defines the objective, and its slope there.
    defined: usize,
    slope: f64,
    /// Whether this row has to increase.
    upward: bool,
    /// The columns, with a range for their direction.
    ways: Problem,
    /// Every row as written.
    written: Vec<WrittenRow>,
    started: Instant,
}

impl<'a> Search<'a> {
    fn new(p: &'a Problem, s: &Solve) -> Option<Self> {
        let objective = p.cols.first()?;
        if objective.integer || objective.lo.is_finite() || objective.up.is_finite() {
            return None;
        }
        // One equation defines the objective. It then holds for any point.
        let mut uses = p.rows.iter().enumerate().filter(|(_, r)| {
            r.sense != "n"
                && (r.affine.as_ref().is_none_or(|a| a.terms.contains_key(&0))
                    || r.expression.contains(&Step::Column(0)))
        });
        let (defined, cost) = uses.next()?;
        if uses.next().is_some() || cost.sense != "e" {
            return None;
        }
        let slope = *cost.affine.as_ref()?.terms.get(&0)?;

        // Only columns without a limit can move. Column 0 is the margin.
        let mut ways = p.clone();
        ways.rows.clear();
        for v in &mut ways.cols {
            v.lo = if v.lo.is_finite() { 0. } else { -1. };
            v.up = if v.up.is_finite() { 0. } else { 1. };
            v.integer = false;
        }
        ways.cols[0].lo = 0.;
        ways.cols[0].up = 1.;
        Some(Self {
            p,
            s: Solve {
                kind: "lp".into(),
                maximize: true,
                ..s.clone()
            },
            defined,
            slope,
            upward: s.maximize == (slope < 0.),
            ways,
            written: written_rows(p)?,
            started: Instant::now(),
        })
    }

    /// The seconds that are left, if any.
    fn left(&self) -> Option<f64> {
        let limit = self.p.options.get("reslim").copied().unwrap_or(60.);
        let left = limit.min(SECONDS) - self.started.elapsed().as_secs_f64();
        (left > 0.).then_some(left)
    }

    fn solve(&self, mut trial: Problem, integer: bool) -> Option<Solution> {
        trial.options.insert("reslim".into(), self.left()?);
        let kind = if integer { "mip" } else { "lp" }.into();
        raw(
            &trial,
            &Solve {
                kind,
                ..self.s.clone()
            },
            Interface::Highs,
        )
        .ok()
    }

    fn point(&self, found: Solution) -> Option<Vec<f64>> {
        (matches!(found.model_status, 1 | 8) && found.primal.len() == self.p.cols.len())
            .then_some(found.primal)
    }

    /// The direction with the largest gain. If it has to be clear, every
    /// other row that it can change improves by the same margin.
    fn direction(&self, kind: Kind) -> Option<Vec<f64>> {
        let clear = kind != Kind::Gain;
        let mut trial = self.ways.clone();
        // The margin is column 0, which is also what the search maximizes.
        // The inner direction gets a margin of its own.
        let n = trial.cols.len();
        let margin_at = if kind == Kind::Inner { n } else { 0 };
        for (i, row) in self.p.rows.iter().enumerate() {
            if row.sense == "n" {
                continue;
            }
            let mut effect = Affine::default();
            let mut largest = 0f64;
            for (j, a) in row.affine.as_ref()?.ordered() {
                if j != 0 && trial.cols[j].lo != trial.cols[j].up {
                    effect = effect.add(Affine::column(j).scaled(a), false);
                    largest = largest.max(a.abs());
                }
            }
            if effect.terms.is_empty() {
                if i == self.defined {
                    return None;
                }
                continue;
            }
            let greater = match row.sense {
                _ if i == self.defined => self.upward,
                "g" => true,
                "l" => false,
                _ => {
                    trial.rows.push(row.replaced("e", effect));
                    continue;
                }
            };
            if clear || i == self.defined {
                let margin = if greater { -largest } else { largest };
                effect = effect.add(Affine::column(margin_at).scaled(margin), false);
            }
            trial
                .rows
                .push(row.replaced(if greater { "g" } else { "l" }, effect));
        }
        if kind == Kind::Inner {
            self.inner(&mut trial)?;
        }
        let found = self.solve(trial, false)?;
        if !matches!(found.model_status, 1 | 8) || found.primal.len() < n {
            return None;
        }
        let mut direction = found.primal;
        if kind == Kind::Inner && *direction.get(n)? <= STILL {
            return None;
        }
        direction.truncate(n);
        // Without a movement the objective cannot improve, and the largest
        // gain of a bounded model is rounding. The exact point below can
        // take long, and would be of no use.
        if direction[1..].iter().all(|&x| x == 0.) || !clear && direction[0] <= STILL {
            return None;
        }
        direction[0] = 0.;
        for (x, v) in direction.iter_mut().zip(&self.ways.cols).skip(1) {
            *x = x.clamp(v.lo, v.up);
        }
        Some(direction)
    }

    /// Whether most equations have a column that can move and that no other
    /// equation uses.
    fn own_columns(&self) -> bool {
        let equations = || {
            let rows = self.p.rows.iter().enumerate();
            rows.filter(|&(i, r)| r.sense == "e" && i != self.defined)
                .filter_map(|(_, r)| r.affine.as_ref())
        };
        let mut uses = vec![0usize; self.p.cols.len()];
        for &j in equations().flat_map(|a| a.terms.keys()) {
            uses[j] += 1;
        }
        let own = |j: &usize| uses[*j] == 1 && self.ways.cols[*j].lo != self.ways.cols[*j].up;
        let with = equations().filter(|a| a.terms.keys().any(own)).count();
        2 * with > equations().count()
    }

    /// Reward every column that leaves its only limit, up to a small level.
    fn inner(&self, trial: &mut Problem) -> Option<()> {
        let row = self.p.rows.get(self.defined)?;
        let n = trial.cols.len();
        let away: Vec<usize> = (1..n)
            .filter(|&j| (trial.cols[j].lo, trial.cols[j].up) == (0., 1.))
            .chain((1..n).filter(|&j| (trial.cols[j].lo, trial.cols[j].up) == (-1., 0.)))
            .collect();
        // The margin, and the part of each column that counts.
        let mut column = trial.cols.first()?.clone();
        (column.lo, column.up) = (0., 1.);
        trial.cols.push(column.clone());
        trial.cols[0].up = 2.;
        let mut total = Affine::column(0).add(Affine::column(n), true);
        column.up = INNER;
        for (k, &j) in away.iter().enumerate() {
            let own = n + 1 + k;
            trial.cols.push(column.clone());
            let sign = if trial.cols[j].up > 0. { 1. } else { -1. };
            let rest = Affine::column(j).scaled(sign);
            trial
                .rows
                .push(row.replaced("g", rest.add(Affine::column(own), true)));
            let share = 1. / (INNER * away.len() as f64);
            total = total.add(Affine::column(own).scaled(share), true);
        }
        trial.rows.push(row.replaced("e", total));
        Some(())
    }

    /// The inequalities that a direction changes by rounding only.
    fn still(&self, direction: &[f64]) -> Vec<bool> {
        let each = self.p.rows.iter().enumerate();
        each.map(|(i, row)| {
            let Some(a) = row.affine.as_ref().filter(|_| i != self.defined) else {
                return false;
            };
            let terms = || a.ordered().map(|(j, a)| a * direction[j]);
            let largest = terms().fold(0f64, |m, t| m.max(t.abs()));
            matches!(row.sense, "g" | "l")
                && largest > 0.
                && terms().sum::<f64>().abs() <= STILL * largest
        })
        .collect()
    }

    /// The point next to zero within the limits of the columns.
    fn near_zero(&self) -> Option<Vec<f64>> {
        let each = self.p.cols.iter().map(|v| {
            let mut x = 0f64.max(v.lo).min(v.up);
            if v.integer {
                x = if x > 0. { x.ceil() } else { x.floor() };
            }
            (v.lo <= x && x <= v.up).then_some(x)
        });
        each.collect()
    }

    /// The exact direction next to the given one, if every row that it
    /// changes certainly improves. With `settle`, rows that it changes by
    /// rounding only are moved onto zero first.
    fn exact(&self, direction: &[f64], settle: bool, until: Option<Instant>) -> Option<Way> {
        let still = if settle {
            self.still(direction)
        } else {
            vec![false; self.p.rows.len()]
        };
        // A column at its limit may leave it in one direction only.
        let free: Vec<bool> = self
            .ways
            .cols
            .iter()
            .zip(direction)
            .map(|(v, &d)| (v.lo < 0. || d > 0.) && (v.up > 0. || d < 0.))
            .collect();
        let direction = direction
            .iter()
            .map(|&d| Q::from_float(d))
            .collect::<Option<_>>()?;
        let (met, direction) =
            project(self.p, direction, &free, true, self.defined, &still, until)?;
        for (v, d) in self.p.cols.iter().zip(&direction) {
            if v.lo.is_finite() && d.is_negative() || v.up.is_finite() && d.is_positive() {
                return None;
            }
        }
        let direction = ends(&direction)?;
        let mut gain = 0.;
        let mut still = vec![true; met.len()];
        for (i, (row, written)) in self.p.rows.iter().zip(&self.written).enumerate() {
            if row.sense == "n" || met[i] || !written.moves(&direction) {
                continue;
            }
            still[i] = false;
            let [low, high] = written.activity(&direction, false)?;
            let improves = match row.sense {
                _ if i == self.defined => {
                    gain = low.abs().min(high.abs()) / self.slope.abs();
                    if self.upward { low > 0. } else { high < 0. }
                }
                "g" => low > 0.,
                "l" => high < 0.,
                _ => false,
            };
            if !improves {
                return None;
            }
        }
        let most = direction.iter().flatten().fold(0f64, |m, d| m.max(d.abs()));
        (gain > 0.).then_some(Way {
            still,
            gain: gain / most,
        })
    }

    /// Find and check a base for the rows the direction does not improve.
    fn allowed(&self, way: &Way) -> Option<()> {
        let mut trial = self.p.clone();
        trial.rows.clear();
        trial.cols[0].lo = 0.;
        trial.cols[0].up = 1.;
        for (i, row) in self.p.rows.iter().enumerate() {
            if row.sense == "n" || i == self.defined || !way.still[i] {
                continue;
            }
            let mut a = row.affine.clone()?;
            let largest = a.terms.values().fold(0f64, |m, a| m.max(a.abs()));
            match row.sense {
                "g" => a = a.add(Affine::column(0).scaled(-largest), false),
                "l" => a = a.add(Affine::column(0).scaled(largest), false),
                _ => (),
            }
            trial.rows.push(row.replaced(row.sense, a));
        }
        let integer = trial.cols.iter().any(|v| v.integer);
        if integer {
            // Any feasible base suffices. Fixing the margin at zero keeps
            // all such points and avoids optimizing over the integers.
            let mut plain = trial.clone();
            plain.cols[0].up = 0.;
            let first = self.solve(plain, true)?;
            if first.model_status == 10 {
                // Even with no margin the search found no integer point.
                // This only withholds the ray, never proves infeasibility.
                return None;
            }
            if self.check(first, way).is_some() {
                return Some(());
            }
            // Projection can fail at a tight inequality. Try a fixed
            // margin well above rounding, then optimize it as before.
            let mut roomy = trial.clone();
            roomy.cols[0].lo = STILL.sqrt();
            roomy.cols[0].up = STILL.sqrt();
            if let Some(found) = self.solve(roomy, true)
                && self.check(found, way).is_some()
            {
                return Some(());
            }
        }
        self.check(self.solve(trial, integer)?, way)
    }

    fn check(&self, found: Solution, way: &Way) -> Option<()> {
        let mut point = self.point(found)?;
        point[0] = 0.;
        for (x, v) in point.iter_mut().zip(&self.p.cols) {
            if v.integer {
                *x = x.round();
                if *x < v.lo || *x > v.up {
                    return None;
                }
            }
            *x = x.max(v.lo).min(v.up);
        }
        self.allows(point, way)
    }

    /// Whether the point next to the start certainly meets every row that
    /// the direction does not improve. Far enough along the direction the
    /// other rows hold as well.
    fn allows(&self, start: Vec<f64>, way: &Way) -> Option<()> {
        let p = self.p;
        let until = Some(Instant::now() + Duration::from_secs_f64(self.left()?));
        let free: Vec<_> = p
            .cols
            .iter()
            .zip(&start)
            .map(|(v, &x)| !v.integer && v.lo < x && x < v.up)
            .collect();
        // An inequality without room has to hold as an equation.
        let rows = p.rows.iter().zip(&way.still);
        let full: Vec<_> = rows
            .map(|(row, &still)| {
                let Some(a) = row.affine.as_ref().filter(|_| still && row.sense != "n") else {
                    return false;
                };
                let terms = a.terms.iter().map(|(&j, a)| (a * start[j]).abs());
                let largest = terms.fold(row.rhs.abs().max(1.), f64::max);
                let miss = row.residual(&start);
                miss.is_ok_and(|v| v.abs() <= STILL * largest)
            })
            .collect();
        // A bound counts as the decimal it is written as, like the rows.
        let start = start.into_iter().map(decimal).collect::<Option<_>>()?;
        let (met, start) = project(p, start, &free, false, self.defined, &full, until)?;
        for (v, x) in p.cols.iter().zip(&start) {
            if v.lo.is_finite() && *x < decimal(v.lo)? || v.up.is_finite() && *x > decimal(v.up)? {
                return None;
            }
        }
        let start = ends(&start)?;
        for (i, (row, written)) in p.rows.iter().zip(&self.written).enumerate() {
            if row.sense == "n" || i == self.defined || !way.still[i] || met[i] {
                continue;
            }
            let [low, high] = written.activity(&start, true)?;
            let holds = match row.sense {
                "g" => low >= 0.,
                "l" => high <= 0.,
                _ => low == 0. && high == 0.,
            };
            if !holds {
                return None;
            }
        }
        Some(())
    }
}

fn ends(x: &[Q]) -> Option<Vec<[f64; 2]>> {
    x.iter().map(outward_pair).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn own_columns(columns: &str) -> bool {
        let source = format!(
            "set i/1*5/, j/1*20/; parameter a(i,j); a(i,j)=uniform(-1,1);
             positive variables x(j),y(i); variable z; equations o,e(i); o..z=e=sum(j,x(j));
             e(i)..sum(j,a(i,j)*x(j)){columns}=e=1; model m/all/;"
        );
        let job = crate::Job {
            source,
            ..Default::default()
        };
        let input = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&input).unwrap();
        let mut rt = crate::runtime::Runtime::new(&program, &input, &job.options);
        rt.run().unwrap();
        let solve = Solve {
            name: "m".into(),
            line: 1,
            kind: "lp".into(),
            objective: "z".into(),
            maximize: true,
        };
        let (p, _) = crate::generate::generate(&rt, &solve).unwrap();
        Search::new(&p, &solve).unwrap().own_columns()
    }

    #[test]
    fn only_equations_with_own_columns_shorten_the_first_attempt() {
        // Without such columns the inner direction is no easier, and with
        // 52 rows it took the time that the first one needs.
        assert!(!own_columns(""));
        assert!(own_columns("-y(i)"));
    }
}
