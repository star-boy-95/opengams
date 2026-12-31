//! The balances of an accounting matrix depend on each other: one of them
//! follows from the rest. Rounding alone decides whether IPOPT notices. If
//! it does not, its prices grow without limit, and it stops at a point that
//! is no optimum, or not at all, on one processor and not on another.
//!
//! The option `dependency_detector` of IPOPT would leave them out. It writes
//! outside its arrays if MUMPS finds a zero pivot in the part of the columns.
use super::{
    Candidate, Options, Problem, Result, Solution, Solve, System, ipopt, newton, stops_early,
};
use crate::IpoptTolerances;
use crate::error::decided;
use crate::proof::only_fixed;
use opengams_native::dense;
use opengams_native::nonlinear::Evaluate;
use std::collections::BTreeMap;
use std::time::Instant;

/// Larger dense decompositions would cost more than the solve.
const ROWS: usize = 500;
/// The sparse elimination passes over every pair of equations.
const EQUATIONS: usize = 20_000;
/// What is left of an equation that follows from others.
const REST: f64 = 1e-9;
/// Without the dependent equations a hundred steps were always enough.
const STEPS: f64 = 300.;

/// Whether the usual search may have failed for dependent equations. Then
/// its prices are beyond what a model can mean, or a linear equation shows
/// the dependence.
pub(super) fn wanted(p: &Problem, first: &Solution) -> bool {
    let steep = || first.duals.iter().any(|v| v.abs() > 1e10);
    p.left_out.is_empty()
        && !matches!(first.model_status, 1..=5)
        && first.solve_status != 3
        && !stops_early(p)
        && crate::proof::constant_objective(p).is_none()
        && (steep() || dependent(p))
}

fn limit(p: &Problem) -> f64 {
    p.options.get("iterlim").copied().unwrap_or(100_000.)
}

/// Whether the second search can come first without taking from the other
/// solvers what they need. They may use up every iteration.
pub(super) fn affordable(p: &Problem, first: &Solution) -> bool {
    limit(p) - f64::from(first.iterations) >= 20. * STEPS
}

/// Whether the objective looks like a sum of convex functions of one column
/// each, over linear equations. All optima are equally good then, and the
/// other solvers have nothing to add to a confirmed one. Elsewhere they may
/// lead to another solution, which has to stay. This chooses between points
/// and proves nothing.
pub(super) fn bowl(p: &Problem, s: &Solve, x: &[f64]) -> bool {
    let mut curved = p.rows.iter().filter(|r| r.affine.is_none());
    let (Some(row), None) = (curved.next(), curved.next()) else {
        return false;
    };
    let slope = |x: &[f64]| row.evaluate(x)?.gradient.get(&0).copied();
    let Some(slope) = slope(x).filter(|v| *v != 0.) else {
        return false;
    };
    let Ok(mut graph) = super::compile(x.len(), [row], row.line) else {
        return false;
    };
    let weight = if s.maximize { 1. } else { -1. } / slope;
    let mut values = vec![0.; graph.hessian_pattern().len()];
    let start = p.cols.iter().map(|c| c.initial.max(c.lo).min(c.up));
    let start = start.collect::<Vec<_>>();
    [0., 0.1, 0.5, 1.].into_iter().all(|t| {
        let at = x.iter().zip(&start).map(|(a, b)| a + t * (b - a));
        let at = at.collect::<Vec<_>>();
        graph.hessian(&at, &[weight], &mut values)
            && (graph.hessian_pattern().iter().zip(&values))
                .all(|(&[i, j], &v)| if i == j { v >= 0. } else { v == 0. })
    })
}

/// Whether a linear equation follows from others, up to rounding. This only
/// selects a search and proves nothing.
fn dependent(p: &Problem) -> bool {
    let mut columns = BTreeMap::<usize, Vec<(usize, f64)>>::new();
    let mut m = 0;
    for a in p.rows.iter().filter(|r| r.sense == "e") {
        let Some(a) = &a.affine else { continue };
        let free = |j: &usize| p.cols[*j].lo < p.cols[*j].up;
        let terms = a.terms.iter().filter(|(j, v)| free(j) && **v != 0.);
        let norm = terms.clone().map(|(_, v)| v * v).sum::<f64>().sqrt();
        if norm > 0. && norm.is_finite() {
            for (&j, v) in terms {
                columns.entry(j).or_default().push((m, v / norm));
            }
            m += 1;
        }
    }
    if !(2..=ROWS).contains(&m) {
        return false;
    }
    let mut products = vec![0.; m * m];
    for column in columns.values() {
        for &(i, a) in column {
            for &(k, b) in column {
                products[i * m + k] += a * b;
            }
        }
    }
    dense::symmetric(products, m).is_ok_and(|s| s.values.first().is_some_and(|&v| v < 1e-12))
}

/// What IPOPT sees without some of the rows.
pub(super) struct Part {
    problem: ipopt::Problem,
    rows: Vec<usize>,
    /// Places of the remaining slopes among all.
    slopes: Vec<usize>,
    /// The numbers of all rows and slopes.
    all: [usize; 2],
}

impl Part {
    pub(super) fn new(p: &Problem, whole: &ipopt::Problem) -> Self {
        let rows = p.rows.iter().enumerate().filter(|(_, r)| r.sense != "n");
        let kept = rows.map(|(i, _)| !p.left_out.contains(&i));
        let rows: Vec<_> = (0..).zip(kept).filter(|e| e.1).map(|e| e.0).collect();
        let mut place = vec![None; whole.row_lower.len()];
        for (new, &old) in (0..).zip(&rows) {
            place[old] = Some(new);
        }
        let entries = whole.jacobian.iter().enumerate();
        let entries = entries.filter_map(|(k, &[i, j])| Some((k, [place[i as usize]?, j])));
        let (slopes, jacobian) = entries.unzip();
        Self {
            problem: ipopt::Problem {
                lower: whole.lower.clone(),
                upper: whole.upper.clone(),
                row_lower: rows.iter().map(|&i| whole.row_lower[i]).collect(),
                row_upper: rows.iter().map(|&i| whole.row_upper[i]).collect(),
                objective: whole.objective,
                jacobian,
                hessian: whole.hessian.clone(),
                settings: whole.settings.clone(),
            },
            rows,
            slopes,
            all: [whole.row_lower.len(), whole.jacobian.len()],
        }
    }

    /// The rows left out get the price zero.
    pub(super) fn solve(
        &self,
        x: &[f64],
        eval: &mut dyn Evaluate,
        options: Options,
    ) -> opengams_native::Result<Candidate> {
        let mut c = self
            .problem
            .solve(x, &mut View { part: self, eval }, options)?;
        c.multipliers = self.spread(&c.multipliers);
        Ok(c)
    }

    fn spread(&self, prices: &[f64]) -> Vec<f64> {
        let mut all = vec![0.; self.all[0]];
        for (&i, &v) in self.rows.iter().zip(prices) {
            all[i] = v;
        }
        all
    }
}

struct View<'a> {
    part: &'a Part,
    eval: &'a mut dyn Evaluate,
}

fn pick(all: &[f64], places: &[usize], values: &mut [f64]) {
    for (v, &k) in values.iter_mut().zip(places) {
        *v = all[k];
    }
}

impl Evaluate for View<'_> {
    fn constraints(&mut self, x: &[f64], values: &mut [f64]) -> bool {
        let mut all = vec![0.; self.part.all[0]];
        let defined = self.eval.constraints(x, &mut all);
        pick(&all, &self.part.rows, values);
        defined
    }
    fn jacobian(&mut self, x: &[f64], values: &mut [f64]) -> bool {
        let mut all = vec![0.; self.part.all[1]];
        let defined = self.eval.jacobian(x, &mut all);
        pick(&all, &self.part.slopes, values);
        defined
    }
    fn hessian(&mut self, x: &[f64], multipliers: &[f64], values: &mut [f64]) -> bool {
        self.eval.hessian(x, &self.part.spread(multipliers), values)
    }
}

/// The equations whose slopes follow from those of earlier ones, at the
/// start or beside it. This only selects a search and proves nothing: other
/// equations can depend on each other at one point only, or contradict each
/// other.
fn following(p: &Problem, s: &Solve, seconds: f64, beside_it: bool) -> Result<Vec<usize>> {
    let mut system = System::new(p, s)?;
    system.limit.seconds = seconds;
    let mut start: Vec<_> = p.cols.iter().map(|c| c.initial).collect();
    let steps = super::local::signs(start.len());
    let beside = start.iter().zip(steps);
    let mut beside: Vec<_> = beside.map(|(x, d)| x + 0.1 * d * x.abs().max(1.)).collect();
    let mut slopes = vec![0.; system.problem.jacobian.len()];
    let mut defined = false;
    let places = [&mut beside, &mut start];
    for x in places.into_iter().skip(usize::from(!beside_it)) {
        system.clip(x);
        defined = system.graph.jacobian(x, &mut slopes) && slopes.iter().all(|v| v.is_finite());
        if defined {
            break;
        }
    }
    let free = |j: usize| p.cols[j].lo < p.cols[j].up;
    let mut rows = vec![Vec::new(); system.problem.row_lower.len()];
    for (&[i, j], &v) in system.problem.jacobian.iter().zip(&slopes) {
        if free(j as usize) && v != 0. {
            rows[i as usize].push((j as usize, v));
        }
    }
    let places = p.rows.iter().enumerate().filter(|(_, r)| r.sense != "n");
    let equations = places.zip(rows).filter(|((_, r), _)| r.sense == "e");
    let equations: Vec<_> = equations.map(|((i, _), row)| (i, row)).collect();
    if !defined || equations.len() > EQUATIONS {
        return Ok(Vec::new());
    }
    // Each earlier equation is reduced, with the slope one at its pivot.
    let mut pivots = Vec::<(usize, Vec<(usize, f64)>)>::new();
    let mut found = Vec::new();
    let mut dense = vec![0.; p.cols.len()];
    for (i, row) in equations {
        if system.remaining() == 0. {
            return Ok(Vec::new());
        }
        let largest = |row: &[(usize, f64)]| row.iter().fold(0f64, |a, e| a.max(e.1.abs()));
        let size = largest(&row);
        dense.fill(0.);
        for (j, v) in row {
            dense[j] = v / size;
        }
        for (at, row) in &pivots {
            let v = dense[*at];
            if v != 0. {
                for &(j, a) in row {
                    dense[j] -= v * a;
                }
                dense[*at] = 0.;
            }
        }
        let rest = dense
            .iter()
            .copied()
            .enumerate()
            .filter(|e| e.1.abs() > REST);
        let mut rest: Vec<_> = rest.collect();
        let Some(&(at, pivot)) = rest.iter().max_by(|a, b| a.1.abs().total_cmp(&b.1.abs())) else {
            found.push(i);
            continue;
        };
        rest.iter_mut().for_each(|e| e.1 /= pivot);
        pivots.push((at, rest));
    }
    Ok(found)
}

/// Whether a model stays open that has more equations than free columns.
/// IPOPT refuses it, although some equations may follow from the others.
pub(super) fn overfull(p: &Problem, s: &Solve, first: &Solution) -> bool {
    let free = p.cols.iter().filter(|v| v.lo < v.up).count();
    let equations = p.rows.iter().filter(|r| r.sense == "e");
    s.kind != "cns"
        && !stops_early(p)
        && !matches!(first.model_status, 1..=5)
        && equations.filter(|r| !only_fixed(p, r)).count() > free
}

/// Solve such a model without the equations that follow from others. An
/// optimum of the rest that also meets the equations left out is one of the
/// whole model, where they have the price zero. Without one the first result
/// stands.
///
/// Balances written as products follow from others at a solution only. If
/// the slopes beside the start leave no direction, Newton's method first
/// looks for a point that meets all equations, and the rows are chosen there.
pub(super) fn reduced(
    p: &Problem,
    s: &Solve,
    second: super::Second,
    targets: Option<IpoptTolerances>,
    mut first: Solution,
    started: Instant,
) -> Result<Solution> {
    let whole = p.options.get("reslim").copied().unwrap_or(60.);
    let left = || whole - started.elapsed().as_secs_f64();
    let find = |p: &Problem, beside| -> Result<Vec<usize>> {
        Ok(decided(following(p, s, left(), beside))?.unwrap_or_default())
    };
    let equations = || p.rows.iter().filter(|r| r.sense == "e");
    let free = p.cols.iter().filter(|v| v.lo < v.up).count();
    let left_out = find(p, true)?;
    let mut tries = Vec::new();
    if equations().count() - left_out.len() == free {
        let start = p.cols.iter().map(|v| v.initial.max(v.lo).min(v.up));
        if let Some(x) = newton::feasible(p, equations(), s.line, start.collect()) {
            let mut there = p.clone();
            for (v, x) in there.cols.iter_mut().zip(x) {
                v.initial = x;
            }
            let left_out = find(&there, false)?;
            tries.push((there, left_out));
        }
    }
    tries.push((p.clone(), left_out));
    // With many products that have to be zero IPOPT can lose its way from
    // one start and not from the next. Another path is the last attempt.
    let mut other = tries[tries.len() - 1].clone();
    let path = ("mu_strategy".to_string(), "adaptive".into());
    other.0.ipopt.insert(0, path);
    tries.push(other);
    let last = tries.len() - 1;
    for (k, (mut rest, left_out)) in tries.into_iter().enumerate() {
        // An early attempt leaves half of the limits to the others.
        let share = if k == last { 1. } else { 0.5 };
        let steps = ((limit(p) - f64::from(first.iterations)) * share).floor();
        let seconds = left() * share;
        if left_out.is_empty() || steps < 1. || seconds <= 0. {
            continue;
        }
        for &i in &left_out {
            rest.rows[i].sense = "n";
        }
        rest.options.insert("iterlim".into(), steps);
        rest.options.insert("reslim".into(), seconds);
        let Some(mut found) = decided(super::solve(&rest, s, second, targets))? else {
            continue;
        };
        first.iterations = first.iterations.saturating_add(found.iterations);
        if matches!(found.model_status, 1 | 2)
            && decided(super::as_written(p, s, &found.primal))? == Some(true)
        {
            found.iterations = first.iterations;
            found.message = format!(
                "Equations that follow from the others were left out of the search: {}",
                left_out.len()
            );
            let open = (free + left_out.len()).saturating_sub(equations().count());
            if open > 0 && p.cols[0].lo == p.cols[0].up {
                found.message += &format!(
                    ". The objective is fixed and the equations leave {open} variables open, so \
                     other solutions may exist"
                );
            }
            return Ok(found);
        }
    }
    Ok(first)
}

/// Search again from the same start without the dependent equations. The
/// point passes the same checks of all equations as any other one. Without
/// a confirmed minimum the first result stands, with the iterations of both.
pub(super) fn again(
    p: &Problem,
    s: &Solve,
    targets: Option<IpoptTolerances>,
    first: &mut Solution,
    seconds: f64,
) -> Result<Option<Solution>> {
    let steps = (limit(p) - f64::from(first.iterations)).min(STEPS);
    if steps < 1. || seconds <= 0. {
        return Ok(None);
    }
    let started = std::time::Instant::now();
    let left_out = decided(following(p, s, seconds, true))?.unwrap_or_default();
    let seconds = seconds - started.elapsed().as_secs_f64();
    if left_out.is_empty() || seconds <= 0. {
        return Ok(None);
    }
    let mut next = p.clone();
    next.left_out = left_out;
    next.options.insert("iterlim".into(), steps);
    next.options.insert("reslim".into(), seconds);
    let Some(found) = decided(super::scaling::decide(&next, s, false, targets, false))? else {
        return Ok(None);
    };
    let mut second = found.result;
    first.iterations = first.iterations.saturating_add(second.iterations);
    if second.model_status != 2 || found.flat || found.disputed {
        return Ok(None);
    }
    second.iterations = first.iterations;
    Ok(Some(second))
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};

    fn solve(source: &str) -> Option<serde_json::Value> {
        (opengams_native::nonlinear::available() && opengams_native::precise::available()).then(
            || {
                run(&Job {
                    source: source.into(),
                    ..Default::default()
                })
            },
        )
    }

    #[test]
    fn a_cge_model_with_dependent_equations_runs_to_its_end() {
        if let Some(out) = solve(include_str!("../../tests/dependent_equations.gms")) {
            assert_eq!(out["solves"].as_array().unwrap().len(), 4, "{out}");
        }
    }

    #[test]
    fn equations_that_only_seem_to_follow_confirm_nothing() {
        // The last equation follows from the first two, contradicts them, or
        // has the same slopes at the start only.
        for (last, best) in [
            ("3*x+2*y+w=e=11", Some(2.)),
            ("3*x+2*y+w=e=11.001", None),
            ("3*x+2*y+w+power(x-1,2)*(x-5)=e=11", None),
        ] {
            let out = solve(&format!(
                "variables z,x,y,w; equations o,a,b,c; x.l=1; y.l=1; w.l=1;
                 x.lo=0.1; y.lo=0.1; w.lo=0.1; x.up=9; y.up=9; w.up=9;
                 a.. x+y+w=e=6; b.. 2*x+y=e=5; c.. {last};
                 o.. z=e=sqr(x-2)+sqr(y-1)+sqr(w-3)+2;
                 model m/all/; option nlp=ipopt; solve m using nlp min z;"
            ));
            let Some(out) = out else { return };
            let s = &out["solves"][0];
            if s["model_status"] == 2 {
                let x = s["primal"].as_array().unwrap();
                let x: Vec<_> = x.iter().map(|v| v.as_f64().unwrap_or(0.)).collect();
                let left = 3. * x[1] + 2. * x[2] + x[3];
                let curved = (x[1] - 1.).powi(2) * (x[1] - 5.);
                let gap = if last.contains("power") {
                    left + curved - 11.
                } else {
                    left - 11.
                };
                assert!(
                    !last.contains("11.001") && gap.abs() < 2e-5,
                    "{last}: {out}"
                );
                assert!(best.is_none_or(|z| (x[0] - z).abs() < 1e-6), "{out}");
            } else {
                assert!(best.is_none(), "{last}: {out}");
            }
        }
    }

    #[test]
    fn a_row_left_out_is_an_equation_that_follows_and_has_no_price() {
        use super::{System, following};
        // One equation is the sum of two others, one has no free variable,
        // and an inequality never counts.
        let job = Job {
            source: "variables z,x,y,w,f; f.fx=2; x.l=1; y.l=2; w.l=3; x.lo=-9; y.lo=-9; w.lo=-9;
                     equations o,a,g,b,c,d; o.. z=e=sqr(x)+sqr(y)+sqr(w); a.. x*y+w=e=5;
                     g.. x+y=l=9; b.. x-w=e=-2; c.. x*y+x=e=3; d.. f=e=2; model m/all/;"
                .into(),
            ..Default::default()
        };
        let input = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&input).unwrap();
        let mut rt = crate::runtime::Runtime::new(&program, &input, &job.options);
        rt.run().unwrap();
        let s = crate::ast::Solve {
            name: "m".into(),
            line: 1,
            kind: "nlp".into(),
            objective: "z".into(),
            maximize: false,
        };
        let (mut p, _) = crate::generate::generate(&rt, &s).unwrap();
        let names = |rows: &[usize]| {
            let names = rows.iter().map(|&i| p.rows[i].name.to_lowercase());
            names.collect::<Vec<_>>()
        };
        p.left_out = following(&p, &s, 20., true).unwrap();
        assert_eq!(names(&p.left_out), ["c", "d"]);
        if opengams_native::nonlinear::available() {
            let mut system = System::new(&p, &s).unwrap();
            let start: Vec<_> = p.cols.iter().map(|c| c.initial).collect();
            let found = system.candidate(&p, &start, false).unwrap();
            assert_eq!(found.status, 0);
            assert_eq!(found.multipliers.len(), p.rows.len());
            for &i in &p.left_out {
                assert_eq!(found.multipliers[i], 0.);
            }
            assert!(system.primal(&p, &found.primal).is_ok());
        }
    }

    #[test]
    fn more_equations_than_free_columns_are_no_obstacle_if_some_follow() {
        for (rows, start) in [
            // Multiples of the first equation.
            (
                "a(i).. x(i)+y(i)=e=2; b(i).. 2*x(i)+2*y(i)=e=4+wrong$sameas(i,'7');
                 c(i).. w(i)*x(i)+w(i)*y(i)=e=2*w(i);",
                1.,
            ),
            // Products, which only follow from the others at a solution.
            (
                "a(i).. v(i)=e=x(i)*y(i); b(i).. v(i)*y(i)=e=x(i)*sqr(y(i));
                 c(i).. x(i)*y(i)=e=w(i)+wrong$sameas(i,'7'); d(i).. v(i)=e=w(i);",
                1.5,
            ),
        ] {
            for (wrong, solver) in [(0., "ipopt"), (0., "auto"), (0.01, "ipopt")] {
                let Some(out) = solve(&format!(
                    "set i /1*200/; scalar wrong /{wrong}/; parameter w(i); w(i)=1+mod(ord(i),7)/10;
                     variables x(i),y(i),v(i),z; equations a(i),b(i),c(i){},o;
                     x.l(i)={start}; y.l(i)=2; v.l(i)=1; x.lo(i)=0.01; y.lo(i)=0.01;
                     {rows} o.. z=e=sum(i,sqr(x(i)-1)+w(i)*sqr(y(i)-2)); model m/all/;
                     option nlp={solver}; solve m using nlp min z;",
                    if rows.contains("d(i)..") { ",d(i)" } else { "" }
                )) else {
                    return;
                };
                let out = &out["solves"][0];
                if wrong != 0. {
                    assert_eq!(out["model_status"], 14, "{solver} {rows}");
                    continue;
                }
                assert_eq!(out["model_status"], 2, "{solver} {rows}");
                let prices = out["duals"].as_array().unwrap();
                let zero = prices.iter().filter(|v| v.as_f64() == Some(0.)).count();
                assert!(zero >= 400, "{zero}");
            }
        }
    }

    #[test]
    fn a_fixed_objective_with_open_variables_says_that_solutions_may_differ() {
        if !super::ipopt::available() || !opengams_native::precise::available() {
            return;
        }
        let (p, s) = crate::nonlinear::tests::generated(
            "set i /1*200/; variables x(i),y(i),z; equations a(i),b(i),c(i),o;
             a(i).. x(i)*y(i)=e=2; b(i).. 2*x(i)*y(i)=e=4; c(i).. 3*x(i)*y(i)=e=6;
             o.. z=e=0*x('1'); x.l(i)=1; y.l(i)=1; x.lo(i)=0.01; y.lo(i)=0.01; z.fx=0;",
        );
        let never = crate::nonlinear::Second::Never;
        let first = crate::nonlinear::solve(&p, &s, never, None).unwrap();
        let out = super::reduced(&p, &s, never, None, first, std::time::Instant::now()).unwrap();
        assert_eq!(out.model_status, 2, "{}", out.message);
        assert!(
            out.message.contains("leave 200 variables open"),
            "{}",
            out.message
        );
    }

    #[test]
    fn an_accounting_matrix_in_large_units_is_balanced() {
        let source = "set i /a1*a4/; alias(i,j); parameter t(i,j) /a1.a2 78.8, a1.a3 189.1,
            a1.a4 147, a2.a3 107.3, a2.a4 33.9, a3.a2 229.8, a3.a4 185.4, a4.a2 66.2, a4.a1 280.4/;
            t(i,j)=t(i,j)*1e3; positive variable x(i,j); variable z; equations b(i),g,o;
            b(i).. sum(j$t(i,j),x(i,j))=e=sum(j$t(j,i),x(j,i));
            g.. sum((i,j)$t(i,j),x(i,j))=e=sum((i,j),t(i,j));
            o.. z=e=sum((i,j)$t(i,j),x(i,j)*log(x(i,j)/t(i,j)));
            x.l(i,j)=t(i,j); x.lo(i,j)$t(i,j)=0.001*t(i,j); option iterlim=20000;
            model m/b,o/; solve m using nlp min z;";
        if let Some(out) = solve(source) {
            assert_eq!(out["solves"][0]["model_status"], 2, "{out}");
            let z = out["solves"][0]["objective"].as_f64().unwrap();
            assert!((z + 461216.06715862).abs() < 1e-4, "{z}");
        }
    }

    #[test]
    fn a_long_regression_is_confirmed() {
        let source = "set i /1*150/; parameters t(i),y(i); t(i)=0.05*(ord(i)+3); option seed=7;
            y(i)=round(8*exp(-0.9*t(i))+1.5+normal(0,0.15),3);
            variables a,b,c,s; equation o; o.. s=e=sum(i,sqr(y(i)-(a*exp(-b*t(i))+c)));
            a.l=6; b.l=1; c.l=1; b.lo=0.01; b.up=20;
            model m/all/; option nlp=auglag; solve m using nlp min s;";
        if let Some(out) = solve(source) {
            assert_eq!(out["solves"][0]["model_status"], 2, "{out}");
            let b = out["solves"][0]["primal"][2].as_f64().unwrap();
            assert!((b - 0.9).abs() < 0.1, "{b}");
        }
    }
}
