//! Equation previews, model statistics and the solution report. Row and
//! column indices still address solver vectors after grouping for display.
use super::{expression, number};
use crate::arithmetic::eps;
use crate::ast::{Key, Solve};
use crate::generate::Problem;
use crate::results::Solution;
use crate::runtime::Runtime;
use std::collections::{HashMap, HashSet};
use std::fmt::Write as _;

fn model_status(status: u8) -> &'static str {
    match status {
        1 => " Optimal",
        2 => " Locally Optimal",
        3 => " Unbounded",
        4 => " Infeasible",
        5 => " Locally Infeasible",
        6 => " Intermediate Infeasible",
        7 => " Intermediate Nonoptimal",
        8 => " Integer Solution",
        9 => " Intermediate Non-Integer",
        10 => " Integer Infeasible",
        12 => " Error Unknown",
        13 => " Error No Solution",
        14 => " No Solution Returned",
        16 => " Solved",
        _ => "",
    }
}
fn solve_status(status: u8) -> &'static str {
    match status {
        1 => " Normal Completion",
        2 => " Iteration Interrupt",
        3 => " Resource Interrupt",
        4 => " Terminated By Solver",
        5 => " Evaluation Error",
        6 => " Capability Problem",
        10 => " Internal Solver Failure",
        13 => " System Failure",
        _ => "",
    }
}

struct Names {
    blocks: usize,
    order: Vec<usize>,
    text: Vec<String>,
}

fn quote(label: &str) -> String {
    if label.contains('\'') && !label.contains('"') {
        format!("\"{label}\"")
    } else {
        format!("'{}'", label.replace('\'', "''"))
    }
}

fn spelled<'a>(rt: &'a Runtime<'_>, name: &'a str) -> &'a str {
    rt.program.names.get(name).map_or(name, String::as_str)
}

impl Names {
    fn new<'a>(rt: &Runtime<'_>, items: impl Iterator<Item = (&'a str, &'a Key)>) -> Self {
        let mut ranks = HashMap::new();
        let items = items
            .map(|(symbol, key)| {
                let next = ranks.len();
                let block = *ranks.entry(symbol).or_insert(next);
                (block, symbol, key)
            })
            .collect::<Vec<_>>();
        let mut order = (0..items.len()).collect::<Vec<_>>();
        order.sort_unstable_by_key(|&i| (items[i].0, items[i].2));
        let render = |i: usize, quoted: bool| {
            let (_, symbol, key) = items[i];
            let mut s = spelled(rt, symbol).to_owned();
            if !key.is_empty() {
                s.push('(');
                for (j, &id) in key.iter().enumerate() {
                    if j != 0 {
                        s.push(',');
                    }
                    let label = &rt.labels.spelling[id as usize];
                    if quoted {
                        s.push_str(&quote(label));
                    } else {
                        s.push_str(label);
                    }
                }
                s.push(')');
            }
            s
        };
        let mut text = (0..items.len())
            .map(|i| render(i, false))
            .collect::<Vec<_>>();
        // Different tuples can have identical spellings if a label
        // contains a comma. Quote just their labels whenever possible.
        let mut counts = HashMap::<&str, usize>::new();
        for name in &text {
            *counts.entry(name).or_default() += 1;
        }
        if counts.len() != text.len() {
            let collisions = text
                .iter()
                .enumerate()
                .filter(|(_, name)| counts[name.as_str()] > 1)
                .map(|(i, _)| i)
                .collect::<Vec<_>>();
            for i in collisions {
                text[i] = render(i, true);
            }
            if text.iter().collect::<HashSet<_>>().len() != text.len() {
                for (i, name) in text.iter_mut().enumerate() {
                    *name = render(i, true);
                }
            }
        }
        Self {
            blocks: ranks.len(),
            order,
            text,
        }
    }
}
fn header(out: &mut String, label: &str) {
    let _ = writeln!(
        out,
        "{label:<28} {:>12} {:>12} {:>12} {:>12}",
        "LOWER", "LEVEL", "UPPER", "MARGINAL"
    );
    let _ = writeln!(out, "{:->78}", "");
}
fn line(out: &mut String, name: &str, values: [f64; 4], acronyms: &[String]) {
    let _ = write!(out, "{name:<28}");
    for x in values {
        let text = if x == 0. && !eps(x) {
            ".".into()
        } else {
            number(x, 3, 12, acronyms)
        };
        let _ = write!(out, " {text:>12}");
    }
    out.push('\n');
}

fn scientific(x: f64) -> String {
    let value = format!("{x:.2e}");
    match value
        .split_once('e')
        .and_then(|(m, e)| Some((m, e.parse::<i32>().ok()?)))
    {
        Some((m, e)) => format!("{m}e{e:+03}"),
        None => value,
    }
}

/// Generate completion messages from the final verified status. A
/// provisional optimum can have been withdrawn after the solver returned.
fn message(r: &Solution) -> String {
    if !r.message.is_empty() {
        return r.message.clone();
    }
    match (r.solver.as_str(), r.model_status, r.solve_status) {
        ("simplex", 1, 1) => "Optimal solution found".into(),
        ("simplex", 3, 1) => "Model is unbounded".into(),
        ("bnb", 1, 1) => format!("Optimal MIP solution found ({} nodes)", r.nodes),
        ("highs", 1, 1) => "HighsModelStatus.kOptimal".into(),
        ("highs", 4 | 10, 1) => "HighsModelStatus.kInfeasible".into(),
        ("highs", 3, 1) => "HighsModelStatus.kUnbounded".into(),
        ("auglag", 2, 1) if let Some(check) = &r.local_check => format!(
            "Locally optimal NLP solution found (max violation={}, kkt={}, comp={})",
            scientific(check.violation),
            scientific(check.kkt),
            scientific(check.complementarity)
        ),
        ("auglag", 3, 1) => "Model appears unbounded along a verified feasible ray".into(),
        ("auglag", 5, 1) => "NLP did not reach feasibility".into(),
        ("auglag", 6, 2) => "Iteration limit reached (infeasible)".into(),
        ("auglag", 6, 3) => "Time limit reached (infeasible)".into(),
        ("auglag", 7, 2) => "Iteration limit reached (feasible)".into(),
        ("auglag", 7, 3) => "Time limit reached (feasible)".into(),
        ("auglag", 7, _) => "Feasible NLP point found but optimality not reached".into(),
        ("auglag", 12, 5) => "Nonlinear function evaluation error during solve".into(),
        ("mcp", 1 | 16, 1) => "Solution found".into(),
        ("mcp", 5 | 6, 1) => "No solution found from any starting point".into(),
        ("mcp", 6, 2) => "Iteration interrupt".into(),
        ("mcp", 6, 3) => "Resource interrupt".into(),
        ("mcp", 6 | 12, 5) => "The equations are undefined at every starting point".into(),
        ("mcp", 7, 4) => {
            "The solution cannot be checked: constants cancel or are rounded away".into()
        }
        _ => String::new(),
    }
}

impl Runtime<'_> {
    pub(crate) fn list_solve(&mut self, solve: &Solve, p: &Problem, r: &Solution, elapsed: f64) {
        let columns = Names::new(self, p.cols.iter().map(|x| (x.name.as_str(), &x.key)));
        let rows = Names::new(self, p.rows.iter().map(|x| (x.name.as_str(), &x.key)));
        let model = spelled(self, &solve.name).to_owned();
        let objective = spelled(self, &solve.objective).to_owned();
        let out = &mut self.solve_listings;
        let _ = writeln!(
            out,
            "\n---- Equation Listing   SOLVE #{} {} (line {})\n",
            self.solves.len() + 1,
            solve.name.to_ascii_uppercase(),
            solve.line
        );
        let mut previous = None;
        for &i in rows.order.iter().take(50) {
            let row = &p.rows[i];
            if previous != Some(&row.name) {
                let _ = write!(
                    out,
                    "---- {}  ={}=",
                    row.name.to_ascii_uppercase(),
                    row.sense.to_ascii_uppercase()
                );
                if let Some(eq) = self
                    .eqs
                    .get(&row.name)
                    .filter(|e| !e.description.is_empty())
                {
                    let _ = write!(out, "  {}", eq.description);
                }
                out.push('\n');
                previous = Some(&row.name);
            }
            let _ = writeln!(
                out,
                "  {}..  {} ;",
                rows.text[i],
                expression::equation(row, &columns.text)
            );
        }
        if p.rows.len() > 50 {
            let _ = writeln!(out, "  ... ({} more equations omitted)", p.rows.len() - 50);
        }
        out.push_str("\nMODEL STATISTICS\n\n");
        let _ = writeln!(
            out,
            "BLOCKS OF EQUATIONS      {:>6}     SINGLE EQUATIONS      {:>8}",
            rows.blocks,
            p.rows.len()
        );
        let _ = writeln!(
            out,
            "BLOCKS OF VARIABLES      {:>6}     SINGLE VARIABLES      {:>8}",
            columns.blocks,
            p.cols.len()
        );
        let _ = writeln!(
            out,
            "NON ZERO ELEMENTS        {:>6}     DISCRETE VARIABLES    {:>8}",
            p.nonzeros(),
            p.cols.iter().filter(|c| c.integer).count()
        );
        out.push_str("\n               S O L V E      S U M M A R Y\n\n");
        let kind = solve.kind.to_ascii_uppercase();
        if objective.is_empty() {
            let _ = writeln!(out, "     MODEL   {model}\n     TYPE    {kind}");
        } else {
            let direction = if solve.maximize {
                "MAXIMIZING"
            } else {
                "MINIMIZING"
            };
            let _ = writeln!(
                out,
                "     MODEL   {model:<20} OBJECTIVE  {objective}\n     TYPE    {kind:<20} DIRECTION  {direction}"
            );
        }
        let _ = writeln!(
            out,
            "     SOLVER  {:<20} FROM LINE  {}\n",
            r.solver.to_ascii_uppercase(),
            solve.line
        );
        let _ = writeln!(
            out,
            "**** SOLVER STATUS     {}{}",
            r.solve_status,
            solve_status(r.solve_status)
        );
        let _ = writeln!(
            out,
            "**** MODEL STATUS      {}{}",
            r.model_status,
            model_status(r.model_status)
        );
        let value = r
            .objective
            .map_or_else(|| "N/A".into(), |x| number(x, 4, 20, &[]));
        let _ = writeln!(out, "**** OBJECTIVE VALUE   {value}\n");
        let _ = writeln!(out, " RESOURCE USAGE, LIMIT     {elapsed:>10.4} s");
        let _ = writeln!(out, " ITERATION COUNT           {:>10}", r.iterations);
        if r.nodes != 0 {
            let _ = writeln!(out, " BRANCH-AND-BOUND NODES    {:>10}", r.nodes);
        }
        if let Some(gap) = r.gap {
            let _ = writeln!(out, " RELATIVE MIP GAP          {gap:>10.6}");
        }
        let message = message(r);
        if !message.is_empty() {
            let _ = writeln!(out, " SOLVER MESSAGE            {message}");
        }
        if r.primal.is_empty() {
            return;
        }
        out.push('\n');
        header(out, "EQUATION");
        let acronyms = &self.program.acronyms;
        for &i in &rows.order {
            let row = &p.rows[i];
            let (lo, up) = row.bounds();
            let shift = row.level_shift;
            let level = r.levels.get(i).map_or(0., |x| x - shift);
            let dual = r.duals.get(i).copied().unwrap_or_default();
            line(
                out,
                &rows.text[i],
                [lo - shift, level, up - shift, dual],
                acronyms,
            );
        }
        out.push('\n');
        header(out, "VARIABLE");
        for j in columns.order {
            let var = &p.cols[j];
            let level = r.primal.get(j).copied().unwrap_or_default();
            let reduced = r.reduced.get(j).copied().unwrap_or_default();
            line(
                out,
                &columns.text[j],
                [var.lo, level, var.up, reduced],
                acronyms,
            );
        }
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    #[test]
    fn a_nonlinear_solve_states_its_reason() {
        for (solver, model, expected) in [
            (
                "auglag",
                "e.. z =e= sqr(x) + 1;",
                "Locally optimal NLP solution found",
            ),
            (
                "ipopt",
                "e.. z =e= sqr(x) + 1;",
                "IPOPT: Algorithm terminated successfully",
            ),
            (
                "ipopt",
                "e.. z =e= sqr(x) + 1; x.lo = 1e9; x.up = 1;",
                "Conflicting variable bounds on x",
            ),
            (
                "ipopt",
                "e.. z =e= sqr(x) + 1; equation g; g.. sqr(x) =l= -1;",
                "IPOPT: Algorithm converged to a point of local infeasibility",
            ),
        ] {
            if solver == "ipopt" && !opengams_native::nonlinear::available() {
                continue;
            }
            let out = run(&Job {
                source: format!(
                    "variables x, z; equation e; {model} model m /all/; option nlp = {solver}; solve m using nlp min z;"
                ),
                options: crate::Options {
                    listing: true,
                    ..Default::default()
                },
            });
            let listing = out["listing"].as_str().unwrap_or_default();
            let line = listing.lines().find(|v| v.contains("SOLVER MESSAGE"));
            assert!(line.is_some_and(|v| v.contains(expected)), "{line:?} {out}");
        }
    }
}
