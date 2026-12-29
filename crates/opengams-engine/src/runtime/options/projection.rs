//! Option data operations read the old records throughout, including
//! when projecting a symbol onto itself or onto one of its domains.
use crate::arithmetic::{self, Op};
use crate::ast::Key;
use crate::error::{Diagnostic, Result};
use crate::runtime::{ASSIGNMENT_LIMIT, Runtime};
use std::collections::{BTreeMap, HashSet, btree_map::Entry};

struct Symbol<'a> {
    name: &'a str,
    set: bool,
    domain: &'a [String],
    axes: Vec<&'a str>,
    rows: Box<dyn Iterator<Item = (&'a Key, f64)> + 'a>,
}

enum Output {
    Members(BTreeMap<Key, String>),
    Values(BTreeMap<Key, f64>),
}

impl Output {
    fn new(set: bool) -> Self {
        if set {
            Self::Members(BTreeMap::new())
        } else {
            Self::Values(BTreeMap::new())
        }
    }

    fn add(&mut self, key: Key, value: f64, line: usize) -> Result<()> {
        let count = match self {
            Self::Members(members) => {
                members.entry(key).or_default();
                members.len()
            }
            Self::Values(values) => {
                match values.entry(key) {
                    Entry::Vacant(slot) => {
                        slot.insert(value);
                    }
                    Entry::Occupied(mut slot) => {
                        slot.insert(arithmetic::binary(Op::Add, *slot.get(), value, line)?);
                    }
                }
                values.len()
            }
        };
        if count > ASSIGNMENT_LIMIT {
            return Err(Diagnostic::gap(line, "assignment record limit"));
        }
        Ok(())
    }
}

impl Runtime<'_> {
    pub(super) fn project(&mut self, lhs: &str, op: &str, rhs: &str, line: usize) -> Result<()> {
        // The reference checks the right operand first for both right
        // arrows, although '>' stores the permutations on the left.
        let (first, second) = if matches!(op, ">" | ">=") {
            (rhs, lhs)
        } else {
            (lhs, rhs)
        };
        let (name, data) = {
            let a = self.operand(first, op, "target", line)?;
            let b = self.operand(second, op, "source", line)?;
            if op == ">" {
                (b.name.to_owned(), self.permutations(&b, a, line)?)
            } else {
                (a.name.to_owned(), self.projection(&a, b, op, line)?)
            }
        };
        match data {
            Output::Members(members) if op != ">" => {
                return self.replace_members(&name, members, None, line);
            }
            Output::Members(members) => {
                // Permutations list every pair, even for a singleton target.
                self.sets
                    .get_mut(&name)
                    .ok_or_else(|| Diagnostic::gap(line, "missing permutation target"))?
                    .replace(members);
            }
            Output::Values(values) => {
                self.params
                    .get_mut(&name)
                    .ok_or_else(|| Diagnostic::gap(line, "missing projection target"))?
                    .replace(values);
            }
        }
        Ok(())
    }

    fn operand<'a>(&'a self, name: &str, op: &str, role: &str, line: usize) -> Result<Symbol<'a>> {
        if let Some((name, s)) = self.sets.get_key_value(self.root(name)) {
            Ok(Symbol {
                name,
                set: true,
                domain: &s.domain,
                axes: self.option_axes(&s.domain, s.dim.max(1), line)?,
                rows: Box::new(s.elements.keys().map(|k| (k, 1.))),
            })
        } else if let Some((name, p)) = self.params.get_key_value(name) {
            Ok(Symbol {
                name,
                set: false,
                domain: &p.domain,
                axes: self.option_axes(&p.domain, 0, line)?,
                rows: Box::new(p.values.iter().map(|(k, &v)| (k, v))),
            })
        } else {
            Err(Diagnostic::eval(
                line,
                format!("Option '{op}': {role} '{name}' must be a declared set or parameter"),
            ))
        }
    }

    /// Expand tuple sets down to individual coordinates, retaining the
    /// names of one-dimensional subsets for exact matches.
    fn option_axes<'a>(
        &'a self,
        domain: &'a [String],
        fallback: usize,
        line: usize,
    ) -> Result<Vec<&'a str>> {
        if domain.is_empty() {
            return Ok(vec!["*"; fallback]);
        }
        let mut todo = domain.iter().rev().map(|d| (d, 0)).collect::<Vec<_>>();
        let mut axes = Vec::new();
        while let Some((d, depth)) = todo.pop() {
            let name = self.root(d);
            if name == "*" {
                axes.push("*");
            } else {
                let set = self
                    .sets
                    .get(name)
                    .ok_or_else(|| Diagnostic::eval(line, format!("Unknown domain set '{d}'")))?;
                if set.dim <= 1 || set.domain.is_empty() {
                    axes.extend(std::iter::repeat_n(name, set.dim.max(1)));
                } else {
                    if depth >= self.sets.len() {
                        return Err(Diagnostic::gap(line, "circular tuple domain"));
                    }
                    todo.extend(set.domain.iter().rev().map(|p| (p, depth + 1)));
                }
            }
            if axes.len() + todo.len() > 20 {
                return Err(Diagnostic::gap(line, "expanded dimension exceeds 20"));
            }
        }
        Ok(axes)
    }

    fn ancestor<'a>(&'a self, mut name: &'a str) -> &'a str {
        let mut seen = HashSet::new();
        while let Some([parent]) = self.sets.get(name).map(|s| s.domain.as_slice()) {
            let next = self.root(parent);
            seen.insert(name);
            if next == "*" || seen.contains(next) {
                break;
            }
            name = next;
        }
        name
    }

    fn projection(
        &self,
        out: &Symbol<'_>,
        source: Symbol<'_>,
        op: &str,
        line: usize,
    ) -> Result<Output> {
        let (n, m) = (out.axes.len(), source.axes.len());
        if n > m {
            return Err(Diagnostic::eval(
                line,
                format!(
                    "Option '{op}': target '{}' (dim {n}) cannot have higher dimension than source '{}' (dim {m})",
                    out.name, source.name
                ),
            ));
        }
        let mut available = (0..m).collect::<Vec<_>>();
        if op == "<" {
            available.reverse();
        }
        let roots = source
            .axes
            .iter()
            .map(|d| self.ancestor(d))
            .collect::<Vec<_>>();
        let open_set = out.set && n == 1 && (out.domain.is_empty() || out.domain == ["*"]);
        let mut mapping = Vec::with_capacity(n);
        for &domain in &out.axes {
            // An unqualified set first tries its own identity, then
            // falls back to the same behaviour as a wildcard.
            let wanted = if open_set { out.name } else { domain };
            let root = self.ancestor(wanted);
            let Some(index) = available
                .iter()
                .position(|&i| wanted != "*" && source.axes[i] == wanted)
                .or_else(|| {
                    available
                        .iter()
                        .position(|&i| root != "*" && roots[i] == root)
                })
                .or_else(|| {
                    available
                        .iter()
                        .position(|&i| domain == "*" || source.axes[i] == "*")
                })
            else {
                return Err(Diagnostic::eval(
                    line,
                    format!(
                        "Option '{op}': cannot match domain '{domain}' of '{}' in '{}'",
                        out.name, source.name
                    ),
                ));
            };
            mapping.push(available.remove(index));
        }
        let mut result = Output::new(out.set);
        for (key, value) in source.rows {
            if key.len() != m {
                return Err(Diagnostic::gap(
                    line,
                    "inconsistent projection source dimension",
                ));
            }
            let key = mapping.iter().map(|&i| key[i]).collect::<Key>();
            if self
                .domain_miss(out.name, out.domain, &key, line)?
                .is_none()
            {
                result.add(key, value, line)?;
            }
        }
        Ok(result)
    }

    fn permutations(&self, out: &Symbol<'_>, source: Symbol<'_>, line: usize) -> Result<Output> {
        let mut wanted = source
            .axes
            .iter()
            .map(|d| self.ancestor(d))
            .collect::<Vec<_>>();
        if source.set {
            if wanted.len() == 1 {
                wanted[0] = self.ancestor(source.name);
            }
            wanted.extend_from_within(..);
        }
        let positions = out
            .axes
            .iter()
            .skip(1)
            .map(|d| self.ancestor(d))
            .collect::<Vec<_>>();
        let fits = |(a, b): (&&str, &&str)| *a == "*" || *b == "*" || a == b;
        if out.set != source.set
            || wanted.is_empty()
            || positions.len() != wanted.len()
            || !positions.iter().zip(&wanted).all(fits)
            || source.set
                && !positions
                    .iter()
                    .zip(&positions[wanted.len() / 2..])
                    .all(fits)
        {
            return Err(Diagnostic::eval(
                line,
                format!(
                    "option {0} > {1} lists permutations: '{0}' needs an index to count them, and then the indices of '{1}', twice for a set. A projection is written with <, <= or >=",
                    out.name, source.name
                ),
            ));
        }
        let count = self
            .set(out.axes[0])
            .ok_or_else(|| Diagnostic::gap(line, "missing permutation index"))?;
        let rows = source.rows.collect::<Vec<_>>();
        let mut order = (0..rows.len()).collect::<Vec<_>>();
        let mut result = Output::new(out.set);
        for number in count.elements.keys() {
            for ((key, _), &index) in rows.iter().zip(&order) {
                let (other, value) = rows[index];
                let mut new = Vec::with_capacity(out.axes.len());
                new.extend_from_slice(number);
                new.extend_from_slice(key);
                if out.set {
                    new.extend_from_slice(other);
                }
                self.validate_key(out.name, out.domain, &new, line, false)?;
                result.add(new, value, line)?;
            }
            if !next_permutation(&mut order) {
                break;
            }
        }
        Ok(result)
    }
}

/// Lexicographic successor. Never compute a factorial or generate
/// permutations beyond the number of available index labels.
fn next_permutation(order: &mut [usize]) -> bool {
    let Some(pivot) = order.windows(2).rposition(|pair| pair[0] < pair[1]) else {
        return false;
    };
    let mut successor = order.len() - 1;
    while order[successor] <= order[pivot] {
        successor -= 1;
    }
    order.swap(pivot, successor);
    order[pivot + 1..].reverse();
    true
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::{Value, json};

    fn sample(source: &str) -> Value {
        run(&Job {
            source: source.into(),
            ..Job::default()
        })
    }

    #[test]
    fn projection_sums_in_label_order_and_removes_only_positive_zero() {
        let out = sample(
            "set i /c,a,b/, j /x,y,z/;
             parameter p(i,j) /a.x -1e20, b.x 1, c.x 1e20, a.y 2, b.y -2, a.z eps, b.z eps/;
             parameter q(j) /x 99,y 98/, n; set s(j);
             option q < p, s < p, n < s;",
        );
        assert_eq!(
            out["state"]["params"]["q"]["records"],
            json!([[["x"], 1.], [["z"], "EPS"]]),
            "{out}"
        );
        assert_eq!(out["state"]["params"]["n"]["records"], json!([[[], 3.]]));
        let out = sample(
            "$onUndf\nset i /a,b/, j /x,y/;
             parameter p(i,j) /a.x na,b.x undf,a.y +inf,b.y -inf/, q(j); option q < p;",
        );
        assert_eq!(
            out["state"]["params"]["q"]["records"],
            json!([[["x"], "UNDF"]]),
            "{out}"
        );
    }

    #[test]
    fn tuple_subsets_and_aliases_filter_after_reordering() {
        let out = sample(
            "set i /a,b,c/, j /x,y/, ij(i,j) /a.y,c.x/, keep(ij) /c.x/, s(i) /a,b/;
             alias(i,ip); parameter p(j,ip) /y.a 1, x.a 5, y.b 2, x.c 7/, q(keep), r(s);
             option q < p, p >= r, ip < ij;",
        );
        assert_eq!(
            out["state"]["params"]["q"]["records"],
            json!([[["c", "x"], 7.]]),
            "{out}"
        );
        assert_eq!(
            out["state"]["params"]["r"]["records"],
            json!([[["a"], 6.], [["b"], 2.]])
        );
        assert_eq!(
            out["state"]["sets"]["i"]["records"],
            json!([[["a"], ""], [["c"], ""]])
        );
    }

    #[test]
    fn repeated_coordinates_are_selected_in_arrow_order_even_in_place() {
        let out = sample(
            "set i /a,b,c/; parameter p(i,i) /a.b eps, c.a 9/, copy(i,i), last(i);
             option copy <= p, last < p, p < p;",
        );
        let p = &out["state"]["params"];
        assert_eq!(
            p["copy"]["records"],
            json!([[["a", "b"], "EPS"], [["c", "a"], 9.]]),
            "{out}"
        );
        assert_eq!(
            p["p"]["records"],
            json!([[["a", "c"], 9.], [["b", "a"], "EPS"]])
        );
        assert_eq!(p["last"]["records"], json!([[["a"], 9.], [["b"], "EPS"]]));
    }

    #[test]
    fn permutations_stop_at_the_last_order_or_the_last_count() {
        let out = sample(
            "set n /n1*n4/, i /a,b/, pairs(n,i,i); parameter x(i) /a 2,b eps/, v(n,i);
             option pairs > i, v > x;",
        );
        assert_eq!(
            out["state"]["sets"]["pairs"]["records"],
            json!([
                [["n1", "a", "a"], ""],
                [["n1", "b", "b"], ""],
                [["n2", "a", "b"], ""],
                [["n2", "b", "a"], ""]
            ]),
            "{out}"
        );
        assert_eq!(
            out["state"]["params"]["v"]["records"],
            json!([
                [["n1", "a"], 2.],
                [["n1", "b"], "EPS"],
                [["n2", "a"], "EPS"],
                [["n2", "b"], 2.]
            ])
        );
        let small = sample("set n /f/, i /a1*a24/, p(n,i,i); option p > i;");
        assert_eq!(
            small["state"]["sets"]["p"]["records"]
                .as_array()
                .map(Vec::len),
            Some(24)
        );
    }

    #[test]
    fn bad_domains_and_missing_operands_are_diagnostics() {
        let head = "set i /a,b/, j /x/, sub(i) /a/, pairs(j,sub,sub); parameter p(i), q(j);";
        for (command, msg) in [
            ("q < p", "Option '<': cannot match domain 'j' of 'q' in 'p'"),
            (
                "pairs > i",
                "Domain violation for 'pairs': 'b' is not a member of set 'sub'",
            ),
            (
                "p >= absent",
                "Option '>=': target 'absent' must be a declared set or parameter",
            ),
        ] {
            let out = sample(&format!("{head}\noption {command};"));
            assert_eq!(out["error"]["line"], 2, "{out}");
            assert_eq!(out["error"]["message"], msg);
        }
    }

    #[test]
    fn clear_and_kill_distinguish_open_and_declared_sets() {
        let out = sample(
            "set i /a,b/, s /a.b/, t(*,*) /a.b/; alias(s,k);
            option kill=k, clear=t; display s,t; option s < i;",
        );
        assert_eq!(out["state"]["displays"][0]["dim"], 1, "{out}");
        assert_eq!(out["state"]["displays"][1]["dim"], 2);
        assert_eq!(
            out["state"]["sets"]["s"]["records"],
            json!([[["a"], ""], [["b"], ""]])
        );
        let empty = sample("set i /a,b/, s /a.b/; option clear=s; s(i,i)$0=yes;");
        assert_eq!(
            empty["state"]["sets"]["s"]["domain"],
            json!(["*", "*"]),
            "{empty}"
        );
    }
}
