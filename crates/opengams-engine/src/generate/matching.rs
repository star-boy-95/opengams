//! Match rows after unused columns are dropped. Explicit pairs can
//! include fixed variables. The remaining free columns and equality
//! rows form a square system, paired in encounter order by the solver.
use super::{Problem, Row, full, model_error};
use crate::ast::{Labels, Solve};
use crate::error::Result;
use crate::runtime::Runtime;
use std::collections::{BTreeMap, HashMap};

fn some(names: impl Iterator<Item = String>) -> String {
    let mut list = names.take(6).collect::<Vec<_>>();
    if list.len() == 6 {
        list[5] = "...".into();
    }
    list.join(", ")
}
impl Problem {
    pub(super) fn match_pairs(
        &mut self,
        rt: &Runtime<'_>,
        s: &Solve,
        pairs: &BTreeMap<String, crate::model::Pair>,
    ) -> Result<()> {
        let labels = &rt.labels;
        let lookup: HashMap<_, _> = self
            .cols
            .iter()
            .enumerate()
            .map(|(i, c)| ((c.name.as_str(), &c.key), i))
            .collect();
        let mut missing = Vec::new();
        let mut held = Vec::new();
        for row in std::mem::take(&mut self.rows) {
            let mut row = row;
            if let Some(pair) = pairs.get(&row.name) {
                let found = || {
                    pair.variables
                        .iter()
                        .filter_map(|v| lookup.get(&(v.as_str(), &row.key)).copied())
                };
                let unfixed = || found().filter(|&j| self.cols[j].lo != self.cols[j].up);
                let mut candidates = unfixed();
                row.pair = candidates.next().or_else(|| found().next());
                if candidates.next().is_some() {
                    let names = unfixed()
                        .map(|j| full(labels, &self.cols[j].name, &row.key))
                        .collect::<Vec<_>>()
                        .join(", ");
                    return Err(model_error(
                        s,
                        format!(
                            "MCP model '{}': equation {} is matched with more than one unfixed variable: {names}",
                            s.name,
                            full(labels, &row.name, &row.key)
                        ),
                    ));
                }
                if row.pair.is_none() {
                    // With holdFixed a missing column may be fixed. The
                    // corresponding complementarity condition is then vacuous.
                    let fixed: Vec<_> = pair
                        .variables
                        .iter()
                        .filter_map(|name| {
                            let (lo, up) = rt.vars.get(name)?.bounds(&row.key);
                            (lo == up).then_some((name, lo))
                        })
                        .collect();
                    if !fixed.is_empty() {
                        for (name, value) in fixed {
                            held.push((name, row.key.clone(), value));
                        }
                        continue;
                    }
                    missing.push(format!(
                        "{} with {}",
                        full(labels, &row.name, &row.key),
                        pair.variables.join(" | ")
                    ));
                }
            }
            self.rows.push(row);
        }
        for (name, key, value) in held {
            self.hold(name, &key, value);
        }
        if !missing.is_empty() {
            let tail = if missing.len() > 5 { ", ..." } else { "" };
            return Err(model_error(
                s,
                format!(
                    "MCP model '{}' matches {} equation(s) with variables that do not exist or do not appear in the model: {}{tail}",
                    s.name,
                    missing.len(),
                    missing[..5.min(missing.len())].join(", ")
                ),
            ));
        }
        Ok(())
    }
    pub(super) fn validate_matching(&self, labels: &Labels, s: &Solve) -> Result<()> {
        let what = format!("MCP model '{}'", s.name);
        let row_name = |r: &Row| full(labels, &r.name, &r.key);
        let col_name = |j: usize| full(labels, &self.cols[j].name, &self.cols[j].key);
        let mut matched = vec![None; self.cols.len()];
        let mut rows = Vec::new();
        for row in &self.rows {
            let Some(j) = row.pair else {
                rows.push(row);
                continue;
            };
            let Some(v) = self.cols.get(j) else {
                return Err(model_error(
                    s,
                    format!(
                        "{what}: equation {} is matched with invalid column {j}",
                        row_name(row)
                    ),
                ));
            };
            if let Some(other) = matched[j].replace(row) {
                return Err(model_error(
                    s,
                    format!(
                        "{what}: variable {} is matched with two equations, {} and {}",
                        col_name(j),
                        row_name(other),
                        row_name(row)
                    ),
                ));
            }
            let (side, fits) = match row.sense {
                "l" if v.lo.is_finite() && v.up == f64::INFINITY => ("a lower", "=g="),
                "g" if v.lo == f64::NEG_INFINITY && v.up.is_finite() => ("an upper", "=l="),
                _ => continue,
            };
            return Err(model_error(
                s,
                format!(
                    "{what}: ={}= equation {} cannot be matched with {}, which has only {side} bound. Use {fits} or =n=, or -{}.{} to match the flipped equation",
                    row.sense,
                    row_name(row),
                    col_name(j),
                    row.name,
                    v.name
                ),
            ));
        }
        let cols = self
            .cols
            .iter()
            .enumerate()
            .filter_map(|(j, v)| (v.lo != v.up && matched[j].is_none()).then_some(j))
            .collect::<Vec<_>>();
        let bad = some(
            rows.iter()
                .filter(|r| r.sense != "e")
                .map(|r| format!("{} (={}=)", row_name(r), r.sense)),
        );
        if !bad.is_empty() {
            return Err(model_error(
                s,
                format!("{what}: only =e= equations may be left unmatched, not {bad}"),
            ));
        }
        let bad = some(
            cols.iter()
                .copied()
                .filter(|&j| self.cols[j].lo.is_finite() || self.cols[j].up.is_finite())
                .map(col_name),
        );
        if !bad.is_empty() {
            return Err(model_error(
                s,
                format!(
                    "{what}: variables with bounds must be matched with an equation or fixed: {bad}"
                ),
            ));
        }
        if rows.len() != cols.len() {
            let mut msg = format!(
                "{what} is not square: {} unmatched equation(s) but {} unmatched free variable(s)",
                rows.len(),
                cols.len()
            );
            if !rows.is_empty() {
                msg += &format!("; equations: {}", some(rows.into_iter().map(row_name)));
            }
            if !cols.is_empty() {
                msg += &format!("; variables: {}", some(cols.into_iter().map(col_name)));
            }
            return Err(model_error(s, msg));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, Options, run};
    use serde_json::Value;
    fn check(text: &str) -> Value {
        run(&Job {
            source: format!("variables x,y; equations e,f; {text} solve m using mcp;"),
            options: Options {
                check_only: true,
                ..Default::default()
            },
        })
    }
    #[test]
    fn one_alternative_per_row_can_move() {
        let source = "set i /a,b/;variables x(i),y(i); equations e(i);e(i)..x(i)+y(i)=e=3;
            x.fx('a')=1; y.fx('b')=2; model m/e:(x|y)/;solve m using mcp;";
        for hold in [false, true] {
            let out = run(&Job {
                source: if hold {
                    source.replace("solve m", "m.holdfixed=1;solve m")
                } else {
                    source.into()
                },
                options: Options {
                    check_only: true,
                    ..Default::default()
                },
            });
            assert_eq!(out["solves"][0]["model_status"], 14, "{out}");
            assert_eq!(out["state"]["models"]["m"]["pairs"]["e"], "e:(x|y)");
        }
        let out = check("e..x+y=e=1;model m/e:(y|x)/;");
        assert_eq!(
            out["error"]["message"],
            "MCP model 'm': equation e is matched with more than one unfixed variable: y, x"
        );
        let out = check("e..x+y=e=1;x.fx=1;y.fx=1;model m/e:(x|y)/;m.holdfixed=1;");
        assert_eq!(out["solves"][0]["model_status"], 14, "{out}");
        assert_eq!(out["solves"][0]["rows"], serde_json::json!([]));
    }
    #[test]
    fn signs_owners_and_free_remainders() {
        for (src, why) in [
            ("e..x=l=1; x.lo=0; model m/e.x/;", "only a lower bound"),
            ("e..x=g=1; x.up=0; model m/e.x/;", "only an upper bound"),
            (
                "e..x=e=0; f..x=e=1; model m/e.x,f.x/;",
                "matched with two equations, e and f",
            ),
            ("e..x=l=1; model m/e/;", "only =e= equations"),
            ("e..x=e=1; x.lo=0; model m/e/;", "fixed: x"),
            (
                "e..x=e=y; model m/e/;",
                "1 unmatched equation(s) but 2 unmatched free variable(s)",
            ),
        ] {
            let out = check(src);
            assert!(
                out["error"]["message"]
                    .as_str()
                    .is_some_and(|s| s.contains(why)),
                "{out}"
            );
        }
        for src in [
            "e..x=l=1; x.lo=0; model m/-e.x/;",
            "e..x=e=y; y.fx=2; model m/e/;",
        ] {
            let out = check(src);
            assert_eq!(out["solves"][0]["model_status"], 14, "{out}");
        }
    }
}
