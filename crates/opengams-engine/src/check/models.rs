//! Visibility of explicit model matches and diagnostics for equation names.
use super::{Checker, Symbol};
use crate::ast::{ModelSpec, Solve, Statement, SymbolKind};
use crate::error::{Diagnostic, Result};

impl Checker<'_> {
    /// The runtime refuses the same at a solve, but not every solve runs.
    pub(super) fn check_objective(&self, s: &Solve) -> Result<()> {
        let name = &s.objective;
        let why = match self.symbols.get(name) {
            _ if name.is_empty() => return Ok(()),
            Some(symbol) if symbol.kind != SymbolKind::Var => "is not a variable",
            Some(Symbol {
                domain: Some(domain),
                ..
            }) if !domain.is_empty() => "must be a scalar variable",
            Some(_) => return Ok(()),
            None => "is not declared",
        };
        Err(Diagnostic::new(
            "ModelError",
            s.line,
            0,
            format!("Objective variable '{name}' {why}"),
        ))
    }

    /// The names in a model list are equations or models. One that is
    /// declared later is accepted, as it was before.
    pub(super) fn check_list(&self, item: &ModelSpec) -> Result<()> {
        for entry in item.data.iter().flatten() {
            let name = &entry.symbol;
            let equation = self
                .symbols
                .get(name)
                .is_some_and(|s| s.kind == SymbolKind::Eq);
            let later = !self.symbols.contains_key(name)
                && self.program.names.contains_key(name)
                && !self.program.statements.iter().any(|stmt| {
                    matches!(stmt, Statement::Declare(items)
                        if items.iter().any(|x| x.name == *name && x.kind != SymbolKind::Eq))
                });
            if name == "all" || equation || later || self.models.list.contains_key(name) {
                continue;
            }
            return Err(Diagnostic::eval(
                item.line,
                format!(
                    "Model '{}' lists '{name}', which is no equation or model of the program",
                    item.name
                ),
            ));
        }
        Ok(())
    }

    pub(super) fn check_matches(&self, item: &ModelSpec) -> Result<()> {
        for entry in item.data.iter().flatten() {
            if entry.variables.is_empty() {
                continue;
            }
            let name = &entry.symbol;
            if self
                .symbols
                .get(name)
                .is_none_or(|s| s.kind != SymbolKind::Eq)
            {
                return Err(Diagnostic::eval(
                    item.line,
                    format!("'{name}' is matched with a variable, but is not a declared equation"),
                ));
            }
            for variable in &entry.variables {
                if self
                    .symbols
                    .get(variable)
                    .is_none_or(|s| s.kind != SymbolKind::Var)
                {
                    return Err(Diagnostic::eval(
                        item.line,
                        format!(
                            "Equation '{name}' is matched with '{variable}', which is not a variable"
                        ),
                    ));
                }
            }
        }
        Ok(())
    }

    pub(super) fn suggestion(&self, name: &str) -> String {
        // Only equations still awaiting a definition are candidates.
        let mut best = None;
        for candidate in &self.models.order {
            if self.models.definitions.contains_key(candidate) {
                continue;
            }
            let total = candidate.len() + name.len();
            if 10 * candidate.len().min(name.len()) < 3 * total {
                continue;
            }
            let count = matching_chars(candidate.as_bytes(), name.as_bytes());
            if 10 * count >= 3 * total
                && best.is_none_or(|(n, d, old)| (count * d, candidate) > (n * total, old))
            {
                best = Some((count, total, candidate));
            }
        }
        best.map_or_else(String::new, |(_, _, name)| {
            format!(": did you mean '{name}'?")
        })
    }
}

// As in get_close_matches, count the longest common contiguous run and
// then the runs on either side. Ties prefer earlier positions.
fn matching_chars(a: &[u8], b: &[u8]) -> usize {
    let (mut width, mut left, mut right) = (0, 0, 0);
    let mut previous = vec![0; b.len() + 1];
    for (i, &x) in a.iter().enumerate() {
        let mut diagonal = 0;
        for (j, &y) in b.iter().enumerate() {
            let run = if x == y { diagonal + 1 } else { 0 };
            diagonal = std::mem::replace(&mut previous[j], run);
            if run > width {
                (width, left, right) = (run, i + 1 - run, j + 1 - run);
            }
        }
    }
    if width == 0 {
        return 0;
    }
    width
        + matching_chars(&a[..left], &b[..right])
        + matching_chars(&a[left + width..], &b[right + width..])
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::{Value, json};

    fn evaluate(text: &str) -> Value {
        run(&Job {
            source: format!("variables x,y; equations e,f,g; e..x=e=0; f..y=g=1;\n{text}"),
            ..Default::default()
        })
    }

    #[test]
    fn lists_distinguish_exclusions_from_flipped_matches() {
        let v = evaluate("models a/e.x, f.y/, b/a, e.x/, m/b - e + (-e.x)/;");
        let m = &v["state"]["models"]["m"];
        assert_eq!(m["equations"], json!(["f", "e"]), "{v}");
        assert_eq!(m["pairs"], json!({"e":"-e.x","f":"f.y"}));
        let v = evaluate("model m /-(e|f):x, g:(y|x)/;");
        assert_eq!(
            v["state"]["models"]["m"]["pairs"],
            json!({"e":"-e.x","f":"-f.x","g":"g:(y|x)"}),
            "{v}"
        );
        // An alternative absent from the model adds no new column.
        #[cfg(feature = "native")]
        {
            let v = evaluate("model m /e:(x|y)/; solve m using mcp;");
            assert_eq!(v["solves"][0]["columns"], json!([["x", []]]), "{v}");
            assert_eq!(v["solves"][0]["model_status"], 1, "{v}");
        }
    }

    #[test]
    fn list_errors_belong_to_the_model_name() {
        for (text, expected) in [
            ("-e", "excludes equations without specifying base"),
            ("e.x - all", "Cannot exclude 'all'"),
            ("e:(x,y)", "Expected names separated by '|'"),
            ("(e|f)", "Unexpected token '('"),
            ("e + -f", "Unexpected token '-'"),
            ("all.x", "Cannot match 'all'"),
        ] {
            let v = evaluate(&format!("model\n m /{text}/;"));
            assert_eq!(v["error"]["line"], 3, "{v}");
            assert_eq!(v["error"]["col"], 0, "{v}");
            assert_eq!(v["error"]["kind"], "ParseError");
            assert!(
                v["error"]["message"].as_str().unwrap().contains(expected),
                "{v}"
            );
        }
    }

    #[test]
    fn names_are_checked_before_execution_and_conflicts_at_declaration() {
        for (text, expected, displays) in [
            ("model m/e.a/; variable a;", "which is not a variable", 0),
            ("model m/a.x/; equation a;", "not a declared equation", 0),
            ("model m/e, -e.x/;", "adds the flipped equation", 1),
            (
                "model a/e.x/, b/-e.y/, m/a,b/;",
                "has both 'e.x' and '-e.y'",
                1,
            ),
            (
                "set i/a/; variable w(i); model m/e.w/;",
                "dimensions of the match e.w",
                1,
            ),
        ] {
            let v = evaluate(&format!("display 'before'; {text}"));
            assert_eq!(v["displays"].as_array().unwrap().len(), displays, "{v}");
            assert!(
                v["error"]["message"].as_str().unwrap().contains(expected),
                "{v}"
            );
        }
    }

    #[test]
    fn suggests_only_an_undefined_equation() {
        let v = evaluate("equations limit,limitx; limitx..x=e=0; limt.. x=l=5;");
        assert!(
            v["error"]["message"]
                .as_str()
                .unwrap()
                .ends_with(": did you mean 'limit'?"),
            "{v}"
        );
        let v = evaluate("equation limit; limit..x=e=0; limt.. x=l=5;");
        assert!(
            v["error"]["message"]
                .as_str()
                .unwrap()
                .ends_with("correct the name"),
            "{v}"
        );
    }
}
