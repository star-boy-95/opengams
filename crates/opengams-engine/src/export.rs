//! CPLEX LP and free MPS text of the last linear model that a program
//! generates. Both formats keep every coefficient at full precision.
use crate::arithmetic::repr;
use crate::ast::{Control, Solve, Statement};
use crate::error::{Diagnostic, Result};
use crate::generate::{Column, Problem, Row};
use crate::listing::solve::Names;
use crate::runtime::Runtime;
use std::collections::{HashMap, HashSet};
use std::fmt::Write as _;

#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Format {
    Lp,
    Mps,
}

/// Whether the last model can depend on an earlier solve or on a command.
/// Otherwise generating it is enough, and nothing has to be solved.
pub(crate) fn needs_solves(statements: &[Statement]) -> bool {
    #[derive(Default)]
    struct Seen {
        solve: bool,
        file: bool,
    }
    fn walk(statements: &[Statement], nested: bool, seen: &mut Seen) -> bool {
        statements.iter().any(|s| match s {
            Statement::Solve(_) => std::mem::replace(&mut seen.solve, true) || nested,
            Statement::Control(_, Control::Iterate(_, body)) => {
                seen.solve || walk(body, true, seen)
            }
            Statement::Control(
                _,
                Control::If {
                    branches,
                    otherwise,
                },
            ) => {
                seen.solve
                    || branches.iter().any(|(_, body)| walk(body, true, seen))
                    || walk(otherwise, true, seen)
            }
            Statement::Command { .. } | Statement::Tool { .. } | Statement::Embedded(_) => true,
            Statement::Exchange(x) => {
                let reads = seen.file && x.action != "unload";
                seen.file = true;
                reads || seen.solve
            }
            Statement::Assign { .. }
            | Statement::Put(_)
            | Statement::Control(_, Control::Abort { .. }) => seen.solve,
            _ => false,
        })
    }
    walk(statements, false, &mut Seen::default())
}

/// Section names, bound types and other words of either format, numbers,
/// and what could be read as the exponent of the number before it.
fn reserved(name: &str) -> bool {
    let name = name.to_ascii_lowercase();
    if let Some(rest) = name.strip_prefix('e') {
        // Not e4, e or end, but any word such as each, exp or e_1.
        if !rest.starts_with(|c: char| matches!(c, 'a'..='d' | 'f'..='z' | '_')) {
            return true;
        }
    }
    // C reads nan(a) as a number, too.
    let number = name.split_once('(').map_or(name.as_str(), |(head, _)| head);
    if matches!(number, "inf" | "infinity" | "nan") {
        return true;
    }
    let split = |first: &str, seconds: &[&str]| {
        name.strip_prefix(first).is_some_and(|rest| {
            let mut tail = rest.chars();
            tail.next();
            seconds.contains(&rest) || seconds.contains(&tail.as_str())
        })
    };
    split("semi", &["continuous", "integer", "integers"])
        || split("multi", &["objective", "objectives"])
        || matches!(
            name.as_str(),
            "st" | "st."
                | "s.t"
                | "s.t."
                | "such"
                | "subject"
                | "to"
                | "that"
                | "bound"
                | "bounds"
                | "free"
                | "fixed"
                | "min"
                | "minimise"
                | "minimize"
                | "minimum"
                | "max"
                | "maximise"
                | "maximize"
                | "maximum"
                | "bin"
                | "binary"
                | "binaries"
                | "gen"
                | "general"
                | "generals"
                | "int"
                | "integer"
                | "integers"
                | "semi"
                | "semis"
                | "sos"
                | "sos1"
                | "sos2"
                | "s1"
                | "s2"
                | "set"
                | "sets"
                | "sec"
                | "end"
                | "lazy"
                | "user"
                | "cut"
                | "cuts"
                | "constraint"
                | "constraints"
                | "lazycons"
                | "usercuts"
                | "pwlobj"
                | "pwlnam"
                | "pwlcon"
                | "pwl"
                | "gencon"
                | "gencons"
                | "scenario"
                | "scenarios"
                | "name"
                | "rows"
                | "columns"
                | "rhs"
                | "ranges"
                | "endata"
                | "objsense"
                | "objsensemax"
                | "objsensemin"
                | "objsection"
                | "objname"
                | "marker"
                | "intorg"
                | "intend"
                | "refrow"
                | "quad"
                | "quadobj"
                | "quads"
                | "quadratic"
                | "qmatrix"
                | "qsection"
                | "qcmatrix"
                | "csection"
                | "indicator"
                | "indicators"
                | "branch"
                | "priorities"
                | "n"
                | "e"
                | "g"
                | "l"
                | "up"
                | "lo"
                | "fx"
                | "fr"
                | "mi"
                | "pl"
                | "bv"
                | "li"
                | "ui"
                | "sc"
                | "si"
        )
}

impl Format {
    /// The name as the format allows it, or nothing if it needs a new one.
    fn legal(self, name: &str) -> String {
        let allowed = |c: char| match self {
            Self::Lp => c.is_ascii_alphanumeric() || "_(),.".contains(c),
            Self::Mps => c.is_ascii_graphic(),
        };
        let name = if name.chars().nth(255).is_some() || !name.chars().all(allowed) {
            name.chars()
                .take(240)
                .map(|c| if allowed(c) { c } else { '_' })
                .collect()
        } else {
            name.to_owned()
        };
        if reserved(&name) || !name.starts_with(|c: char| c.is_ascii_alphabetic()) {
            String::new()
        } else {
            name
        }
    }

    /// Distinct names, and a table of those that had to be changed.
    fn names(self, wanted: Vec<String>, taken: &[&str], spare: char) -> (Vec<String>, Vec<String>) {
        let mut used = taken
            .iter()
            .map(|s| s.to_lowercase())
            .collect::<HashSet<_>>();
        let stays = wanted
            .iter()
            .map(|name| self.legal(name) == *name && used.insert(name.to_lowercase()))
            .collect::<Vec<_>>();
        let mut counts = HashMap::new();
        let mut table = Vec::new();
        let names = wanted
            .into_iter()
            .zip(stays)
            .enumerate()
            .map(|(i, (name, stays))| {
                if stays {
                    return name;
                }
                let mut base = self.legal(&name);
                if base.is_empty() {
                    base = format!("{spare}{i}");
                }
                let mut new = base.clone();
                while !used.insert(new.to_lowercase()) {
                    let n = counts.entry(base.clone()).or_insert(1);
                    *n += 1;
                    new = format!("{base}_{n}");
                }
                table.push(format!("{new} = {name}"));
                new
            })
            .collect();
        (names, table)
    }
}

struct Model<'a> {
    problem: &'a Problem,
    columns: Vec<String>,
    /// Rows with a sense, in the order of the model.
    rows: Vec<(&'a Row, String)>,
    objective: String,
    /// Column of the objective variable.
    goal: usize,
    binary: Vec<bool>,
    maximize: bool,
}

fn terms(row: &Row) -> impl Iterator<Item = (usize, f64)> + '_ {
    row.affine
        .iter()
        .flat_map(|a| a.ordered())
        .filter(|&(_, c)| c != 0.)
}

impl Model<'_> {
    /// Bounds of a binary variable are at most 0 and 1, unless they
    /// contradict that.
    fn bounds(&self, j: usize) -> (f64, f64) {
        let Column { lo, up, .. } = self.problem.cols[j];
        if self.binary[j] && lo <= 1. && up >= 0. {
            (lo.max(0.), up.min(1.))
        } else {
            (lo, up)
        }
    }

    fn lp(&self, out: &mut String) {
        let goal = &self.columns[self.goal];
        let direction = if self.maximize {
            "Maximize"
        } else {
            "Minimize"
        };
        let _ = writeln!(out, "{direction}\n {}: {goal}\nSubject To", self.objective);
        for (row, name) in &self.rows {
            let _ = write!(out, " {name}:");
            let mut first = true;
            for (j, c) in terms(row) {
                let column = &self.columns[j];
                let _ = if first {
                    write!(out, " {} {column}", repr(c))
                } else {
                    let sign = if c > 0. { '+' } else { '-' };
                    write!(out, " {sign} {} {column}", repr(c.abs()))
                };
                first = false;
            }
            if first {
                let _ = write!(out, " 0 {goal}");
            }
            let relation = match row.sense {
                "l" => "<=",
                "g" => ">=",
                _ => "=",
            };
            let _ = writeln!(out, " {relation} {}", repr(row.rhs + 0.));
        }
        out.push_str("Bounds\n");
        for (j, name) in self.columns.iter().enumerate() {
            let (lo, up) = self.bounds(j);
            let _ = match (lo.is_finite(), up.is_finite()) {
                (false, false) => writeln!(out, " {name} free"),
                (true, true) if lo == up => writeln!(out, " {name} = {}", repr(lo + 0.)),
                (true, true) => writeln!(out, " {} <= {name} <= {}", repr(lo + 0.), repr(up + 0.)),
                (true, false) => writeln!(out, " {name} >= {}", repr(lo + 0.)),
                (false, true) => writeln!(out, " -inf <= {name} <= {}", repr(up + 0.)),
            };
        }
        for (title, binary) in [("Binary", true), ("General", false)] {
            let mut names = self
                .columns
                .iter()
                .zip(&self.problem.cols)
                .zip(&self.binary)
                .filter(|((_, c), b)| if binary { **b } else { c.integer && !**b })
                .map(|((name, _), _)| name.as_str())
                .peekable();
            if names.peek().is_some() {
                let _ = writeln!(out, "{title}\n {}", names.collect::<Vec<_>>().join(" "));
            }
        }
        out.push_str("End\n");
    }

    fn mps(&self, title: &str, out: &mut String) {
        let direction = if self.maximize { "MAX" } else { "MIN" };
        let title = title.to_uppercase().chars().take(16).collect::<String>();
        let _ = writeln!(
            out,
            "NAME          {title}\nOBJSENSE\n {direction}\nROWS\n N  {}",
            self.objective
        );
        let mut entries = vec![Vec::new(); self.columns.len()];
        entries[self.goal].push((self.objective.as_str(), 1.));
        for (row, name) in &self.rows {
            let _ = writeln!(out, " {}  {name}", row.sense.to_ascii_uppercase());
            for (j, c) in terms(row) {
                entries[j].push((name, c));
            }
        }
        out.push_str("COLUMNS\n");
        let start = "    MARK0000  'MARKER'                 'INTORG'\n";
        let end = "    MARK0001  'MARKER'                 'INTEND'\n";
        let mut discrete = false;
        for ((name, column), entries) in self.columns.iter().zip(&self.problem.cols).zip(entries) {
            if column.integer != discrete {
                discrete = column.integer;
                out.push_str(if discrete { start } else { end });
            }
            if entries.is_empty() {
                // Every column has to appear before its bounds.
                let _ = writeln!(out, "    {name:<12} {:<12} 0.0", self.objective);
            }
            for (row, c) in entries {
                let _ = writeln!(out, "    {name:<12} {row:<12} {}", repr(c));
            }
        }
        if discrete {
            out.push_str(end);
        }
        out.push_str("RHS\n");
        for (row, name) in self.rows.iter().filter(|(row, _)| row.rhs != 0.) {
            let _ = writeln!(out, "    RHS1         {name:<12} {}", repr(row.rhs));
        }
        out.push_str("BOUNDS\n");
        for (j, name) in self.columns.iter().enumerate() {
            let (lo, up) = self.bounds(j);
            let _ = if lo.is_finite() && lo == up {
                writeln!(out, " FX BND1         {name:<12} {}", repr(lo + 0.))
            } else if self.binary[j] && lo == 0. && up == 1. {
                writeln!(out, " BV BND1         {name}")
            } else if !self.binary[j] && !lo.is_finite() && !up.is_finite() {
                writeln!(out, " FR BND1         {name}")
            } else {
                let _ = if lo.is_finite() {
                    writeln!(out, " LO BND1         {name:<12} {}", repr(lo + 0.))
                } else {
                    writeln!(out, " MI BND1         {name}")
                };
                if up.is_finite() {
                    writeln!(out, " UP BND1         {name:<12} {}", repr(up + 0.))
                } else if self.problem.cols[j].integer {
                    // Readers may take 1 for the missing bound of an integer.
                    writeln!(out, " PL BND1         {name}")
                } else {
                    Ok(())
                }
            };
        }
        out.push_str("ENDATA\n");
    }
}

impl Runtime<'_> {
    pub(crate) fn model_text(&self, format: Format, solve: &Solve, p: &Problem) -> Result<String> {
        let what = match format {
            Format::Lp => "CPLEX LP",
            Format::Mps => "MPS",
        };
        let refuse = |kind: &str| {
            let message = format!("Cannot export {kind} problem to {what} format");
            Diagnostic::new("SolverError", 0, 0, message)
        };
        if let Some((row, _)) = &p.open.missed {
            let message = format!(
                "Cannot export to {what} format: {row} has only fixed variables and does not hold, and the file would not show that"
            );
            return Err(Diagnostic::new("SolverError", 0, 0, message));
        }
        if p.rows.iter().any(|r| r.affine.is_none()) {
            return Err(refuse("nonlinear"));
        }
        let goal = p.cols.iter().position(|c| c.name == solve.objective);
        let Some(goal) = goal.filter(|_| !solve.objective.is_empty()) else {
            return Err(refuse(&solve.kind.to_uppercase()));
        };
        let columns = Names::new(self, p.cols.iter().map(|x| (x.name.as_str(), &x.key))).text;
        let rows = Names::new(self, p.rows.iter().map(|x| (x.name.as_str(), &x.key))).text;
        let (columns, mut changed) =
            format.names(columns, &["MARK0000", "MARK0001", "RHS1", "BND1"], 'v');
        let (rows, changed_rows) = format.names(rows, &["RHS1", "BND1"], 'r');
        changed.extend(changed_rows);
        let mut objective = String::from("obj");
        while rows.iter().any(|r| r.eq_ignore_ascii_case(&objective)) {
            objective.push('_');
        }
        if format == Format::Mps {
            objective = objective.to_uppercase();
        }
        let binary = p
            .cols
            .iter()
            .map(|c| c.integer && self.field(&c.name).is_some_and(|f| f.kind == "binary"))
            .collect();
        let model = Model {
            problem: p,
            columns,
            rows: p
                .rows
                .iter()
                .zip(rows)
                .filter(|(r, _)| r.sense != "n")
                .collect(),
            objective,
            goal,
            binary,
            maximize: solve.maximize,
        };
        let comment = match format {
            Format::Lp => '\\',
            Format::Mps => '*',
        };
        let mut out = String::new();
        if format == Format::Lp {
            let _ = writeln!(out, "\\ OpenGAMS LP Export: {}", solve.name);
        }
        if !changed.is_empty() {
            let _ = writeln!(out, "{comment} Changed names:");
        }
        for line in changed {
            let _ = writeln!(out, "{comment} {line}");
        }
        match format {
            Format::Lp => model.lp(&mut out),
            Format::Mps => model.mps(&solve.name, &mut out),
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, Options, run};

    fn text(source: &str, format: Format) -> serde_json::Value {
        run(&Job {
            source: source.into(),
            options: Options {
                export: Some(format),
                ..Default::default()
            },
        })
    }

    const MODEL: &str = "set i /a, 'b c'/; positive variable x(i); integer variable n; binary variable b;
        free variables z, bounds; equations o, c(i), rows, idle;
        o.. z =e= 2*x('a') - 0.1*n + b - bounds; c(i).. x(i) =l= 4; rows.. x('a') + n =g= -2; idle.. x('a') =n= 3;
        n.up = 7; bounds.up = 5; model m /all/; solve m using mip minimizing z;";

    #[test]
    fn formats_change_reserved_names_and_keep_bounds() {
        let out = text(MODEL, Format::Lp);
        assert_eq!(
            out["export"],
            "\\ OpenGAMS LP Export: m
\\ Changed names:
\\ v2 = n
\\ v4 = bounds
\\ x(b_c) = x(b c)
\\ c(b_c) = c(b c)
\\ r3 = rows
Minimize
 obj: z
Subject To
 o: 1.0 z - 2.0 x(a) + 0.1 v2 - 1.0 b + 1.0 v4 = 0.0
 c(a): 1.0 x(a) <= 4.0
 c(b_c): 1.0 x(b_c) <= 4.0
 r3: 1.0 x(a) + 1.0 v2 >= -2.0
Bounds
 z free
 x(a) >= 0.0
 0.0 <= v2 <= 7.0
 0.0 <= b <= 1.0
 -inf <= v4 <= 5.0
 x(b_c) >= 0.0
Binary
 b
General
 v2
End
",
            "{out}"
        );
    }

    #[test]
    fn a_nonlinear_model_or_none_is_no_export() {
        let source = "variables x, z; equation e; e.. z =e= sqr(x); model m /all/; solve m using nlp minimizing z;";
        let out = text(source, Format::Mps);
        assert_eq!(
            out["error"]["message"],
            "Cannot export nonlinear problem to MPS format"
        );
        assert!(text("scalar a;", Format::Lp)["export"].is_null());
    }

    #[test]
    fn earlier_solves_count_only_where_they_can_matter() {
        let model =
            "variables x, z; equation e; scalar f /1/; x.up = 3; e.. z =e= f*x; model m /all/;";
        for (rest, solved) in [
            ("solve m using lp maximizing z;", false),
            (
                "solve m using lp maximizing z; f = z.l; solve m using lp maximizing z;",
                true,
            ),
        ] {
            let out = text(&format!("{model}{rest}"), Format::Lp);
            assert_eq!(
                out["solves"][0]["primal"]
                    .as_array()
                    .is_some_and(|x| !x.is_empty()),
                solved,
                "{out}"
            );
        }
    }
}
