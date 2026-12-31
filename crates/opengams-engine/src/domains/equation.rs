//! Equation definitions take their first domain from the head, but an
//! explicit declaration may still follow it. A tuple set contributes one
//! position per component and membership still applies to the whole tuple.
use crate::arithmetic::{self, Op, flag, truth};
use crate::ast::*;
use crate::error::{Diagnostic, Result, quoted};
use crate::index::Domain;
use crate::runtime::{Env, Runtime};
use crate::source::Mode;

struct Part<'a> {
    /// Set which supplies this coordinate, and the coordinate in that set.
    origin: Option<(&'a str, usize)>,
    /// Atomic domain, or "*" when a tuple set has no declared component.
    component: &'a str,
    index: Option<&'a str>,
    literal: Option<Label>,
}

impl<'a> Runtime<'a> {
    pub(crate) fn install_equation(&mut self, def: &'a Equation) -> Result<()> {
        let head = &def.head;
        let name = &head.name;
        let line = head.line;
        if self.models.definitions.contains_key(name) && !self.source.modes(line).has(Mode::MultiR)
        {
            return Err(Diagnostic::eval(
                line,
                format!("Equation '{name}' is already defined (use $onMultiR to replace it)"),
            ));
        }
        let missing = || {
            Diagnostic::eval(
                line,
                format!("Equation '{name}' is defined, but was never declared"),
            )
        };
        let eq = self.eqs.get(name).ok_or_else(missing)?;
        let inferred = if eq.domain.is_empty() && !head.args.is_empty() {
            let domain = self.head_domain(head)?;
            self.check_equation_head(def, &domain, line)?;
            if eq.scalar {
                return Err(Diagnostic::eval(
                    line,
                    format!("Redeclaration of '{name}' changes its dimension"),
                ));
            }
            for key in eq.keys() {
                self.validate_key(name, &domain, key, line, false)?;
            }
            Some(domain)
        } else {
            self.check_equation_head(def, &eq.domain, line)?;
            None
        };
        self.infer_equation(def)?;
        let eq = self.eqs.get_mut(name).ok_or_else(missing)?;
        if let Some(domain) = inferred {
            eq.domain = domain;
        }
        eq.scalar = eq.domain.is_empty();
        eq.define_equation(def.relation);
        self.models.definitions.insert(name.clone(), def);
        Ok(())
    }

    fn head_domain(&self, head: &Reference) -> Result<Vec<String>> {
        let width = self.arity(&head.args);
        if width > 20 {
            return Err(Diagnostic::gap(head.line, "expanded dimension exceeds 20"));
        }
        // A filter like e(arc(i,j)) controls i and j, but does not
        // declare either one as the domain of e.
        if head
            .args
            .iter()
            .any(|&id| matches!(&self.program.exprs[id].expr, Expr::Ref(r) if !r.args.is_empty()))
        {
            return Ok(vec!["*".into(); width]);
        }
        head.args
            .iter()
            .map(|&id| {
                let expr = match &self.program.exprs[id].expr {
                    Expr::Binary(Op::Add | Op::Sub | Op::Lag | Op::Lead, base, _) => {
                        &self.program.exprs[*base].expr
                    }
                    other => other,
                };
                let Expr::Ref(r) = expr else {
                    return Ok("*".into());
                };
                if self.root(&r.name) == "*" {
                    return Ok("*".into());
                }
                if self.set(&r.name).is_none() {
                    return Err(Diagnostic::eval(
                        head.line,
                        format!("Unknown domain set '{}'", r.name),
                    ));
                }
                Ok(r.name.clone())
            })
            .collect()
    }

    fn components<'s>(&'s self, name: &'s str, line: usize) -> Result<Vec<&'s str>> {
        let mut out = vec![];
        let mut todo = vec![(name, 0usize)];
        while let Some((name, depth)) = todo.pop() {
            let root = self.root(name);
            if root == "*" {
                out.push("*");
                continue;
            }
            let set = self
                .sets
                .get(root)
                .ok_or_else(|| Diagnostic::eval(line, format!("Unknown domain set '{name}'")))?;
            if set.dim <= 1 {
                out.push(root);
            } else if set.domain.is_empty() {
                if set.dim > 20 {
                    return Err(Diagnostic::gap(line, "expanded dimension exceeds 20"));
                }
                out.resize(out.len() + set.dim, "*");
            } else if depth >= self.sets.len() {
                return Err(Diagnostic::eval(
                    line,
                    format!("Circular domain of set '{name}'"),
                ));
            } else {
                todo.extend(set.domain.iter().rev().map(|d| (d.as_str(), depth + 1)));
            }
            if out.len() > 20 {
                return Err(Diagnostic::gap(line, "expanded dimension exceeds 20"));
            }
        }
        Ok(out)
    }

    fn fits_domain<'s>(&'s self, mut component: &'s str, wanted: &str) -> bool {
        for _ in 0..=self.sets.len() {
            if component == wanted || wanted == "*" {
                return true;
            }
            let Some([parent]) = self.sets.get(component).map(|s| s.domain.as_slice()) else {
                return false;
            };
            component = self.root(parent);
        }
        false
    }

    fn head_parts(&self, head: &Reference) -> Result<Vec<Part<'_>>> {
        let mut parts = Vec::new();
        let mut todo: Vec<_> = head.args.iter().copied().rev().collect();
        while let Some(id) = todo.pop() {
            let node = &self.program.exprs[id];
            let (expr, lag) = match &node.expr {
                Expr::Binary(Op::Add | Op::Sub | Op::Lag | Op::Lead, base, _) => {
                    (&self.program.exprs[*base].expr, true)
                }
                other => (other, false),
            };
            match expr {
                Expr::Text(s) => {
                    let literal = self
                        .labels
                        .find(s)
                        .ok_or_else(|| Diagnostic::gap(node.line, "unknown index label"))?;
                    parts.push(Part {
                        origin: None,
                        component: "*",
                        index: None,
                        literal: Some(literal),
                    });
                }
                Expr::Ref(r) if !r.args.is_empty() => todo.extend(r.args.iter().rev().copied()),
                Expr::Ref(r) => {
                    let name = r.name.as_str();
                    let root = self.root(name);
                    let components = self.components(root, node.line)?;
                    let single = components.len() == 1;
                    if lag && !single {
                        return Err(Diagnostic::eval(
                            node.line,
                            format!("Lag/lead not supported on multi-dimensional set '{name}'"),
                        ));
                    }
                    parts.extend(
                        components
                            .into_iter()
                            .enumerate()
                            .map(|(n, component)| Part {
                                origin: Some((root, n)),
                                component,
                                index: (single && !lag).then_some(name),
                                literal: None,
                            }),
                    );
                }
                _ => return Err(Diagnostic::gap(node.line, "computed subscript")),
            }
        }
        Ok(parts)
    }

    pub(crate) fn check_equation_head(
        &self,
        def: &Equation,
        domain: &[String],
        line: usize,
    ) -> Result<()> {
        let head = &def.head;
        let name = &head.name;
        if domain.is_empty() && head.args.is_empty() {
            return Ok(());
        }
        let env = Env::new();
        let plan = Domain::build(self, &head.args, &env, false, head.line)?;
        let parts = self.head_parts(head)?;
        let expected = self.dimension(domain);
        if parts.len() != expected {
            return Err(Diagnostic::eval(
                line,
                format!(
                    "Equation '{name}' defined with index arity {}, declared with {expected}",
                    parts.len()
                ),
            ));
        }
        if self.source.modes(line).has(Mode::Uni) {
            return Ok(());
        }
        let mut open = false;
        let mut at = 0;
        for d in domain {
            for wanted in self.components(d, line)? {
                let part = parts
                    .get(at)
                    .ok_or_else(|| Diagnostic::gap(line, "inconsistent domain width"))?;
                at += 1;
                if part.literal.is_some() || self.fits_domain(part.component, wanted) {
                    continue;
                }
                if part.component == "*" && part.index.is_none() {
                    open = true;
                    continue;
                }
                let index = part.index.unwrap_or(part.component);
                return Err(Diagnostic::eval(
                    line,
                    format!(
                        "Domain mismatch in equation '{name}' at position {at}: index set '{index}' is not compatible with declared domain '{wanted}'"
                    ),
                ));
            }
        }
        let mut at = 0;
        for d in domain {
            let root = self.root(d);
            if root == "*" {
                at += 1;
                continue;
            }
            let set = self
                .sets
                .get(root)
                .ok_or_else(|| Diagnostic::eval(line, format!("Unknown domain set '{d}'")))?;
            let dim = set.dim.max(1);
            let here = &parts[at..at + dim];
            at += dim;
            // Literal positions must be possible together even if a later
            // condition could filter out every row of this equation.
            if here.iter().any(|p| p.literal.is_some()) {
                let key: Key = here.iter().filter_map(|p| p.literal).collect();
                let found = if key.len() == dim {
                    set.elements.contains_key(&key)
                } else {
                    set.elements.keys().any(|k| {
                        here.iter()
                            .enumerate()
                            .all(|(n, p)| p.literal.is_none_or(|id| k.get(n) == Some(&id)))
                    })
                };
                if !found {
                    let label = quoted(&self.labels.key(&key).join("."));
                    return Err(Diagnostic::eval(
                        line,
                        format!(
                            "Domain violation for '{name}': {label} is not a member of set '{d}'"
                        ),
                    ));
                }
            }
            if dim > 1
                && !set.elements.is_empty()
                && here
                    .iter()
                    .enumerate()
                    .any(|(n, p)| p.origin != Some((root, n)))
            {
                open = true;
            }
        }
        // Check a Cartesian product against a tuple domain only when it
        // cannot be narrowed by a condition at solve time.
        if open && def.condition.is_none_or(|c| self.settled(c) == Some(true)) {
            plan.walk(self, &env, &mut |scope| {
                if let Some(key) = self.key(&head.args, scope)? {
                    self.validate_key(name, domain, &key, line, false)?;
                }
                Ok(())
            })?;
        }
        Ok(())
    }

    /// A logical expression may be settled even with a dynamic operand.
    /// Other expressions must be independent of all symbols and operations
    /// with side effects, including random draws and system measurements.
    fn settled(&self, id: Id) -> Option<bool> {
        match self.program.exprs[id].expr {
            Expr::Not(x) => self.settled(x).map(|t| !t),
            Expr::Binary(
                op @ (Op::And | Op::Or | Op::Imp | Op::Eqv | Op::Xor | Op::When),
                a,
                b,
            ) => match (op, self.settled(a), self.settled(b)) {
                (Op::And | Op::When, Some(false), _) | (Op::And | Op::When, _, Some(false)) => {
                    Some(false)
                }
                (Op::Or, Some(true), _)
                | (Op::Or | Op::Imp, _, Some(true))
                | (Op::Imp, Some(false), _) => Some(true),
                (_, Some(a), Some(b)) => {
                    arithmetic::binary(op, flag(a), flag(b), 0).ok().map(truth)
                }
                _ => None,
            },
            _ => self.fixed_value(id).map(truth),
        }
    }

    fn fixed_value(&self, id: Id) -> Option<f64> {
        let node = &self.program.exprs[id];
        match &node.expr {
            Expr::Number(x) => Some(*x),
            Expr::Neg(x) => Some(arithmetic::neg(self.fixed_value(*x)?)),
            Expr::Not(x) => arithmetic::not(self.fixed_value(*x)?, node.line).ok(),
            Expr::Chain(chain) => {
                chain
                    .links
                    .iter()
                    .try_fold(self.fixed_value(chain.first)?, |a, link| {
                        arithmetic::binary(link.op, a, self.fixed_value(link.right)?, link.line)
                            .ok()
                    })
            }
            Expr::Binary(op, a, b) => {
                arithmetic::binary(*op, self.fixed_value(*a)?, self.fixed_value(*b)?, node.line)
                    .ok()
            }
            Expr::Call(name, args) => {
                if matches!(name.as_str(), "sameas" | "diag")
                    && let [a, b] = args.as_slice()
                    && let (Expr::Text(a), Expr::Text(b)) =
                        (&self.program.exprs[*a].expr, &self.program.exprs[*b].expr)
                {
                    return Some(flag(a.trim_end().eq_ignore_ascii_case(b.trim_end())));
                }
                let values = args
                    .iter()
                    .map(|&a| self.fixed_value(a))
                    .collect::<Option<Vec<_>>>()?;
                match (name.as_str(), values.as_slice()) {
                    ("ifthen", [cond, a, b]) => Some(if truth(*cond) { *a } else { *b }),
                    ("bool_not", [a]) => arithmetic::not(*a, node.line).ok(),
                    (n, [a, b]) if n.starts_with("bool_") || n.starts_with("rel_") => {
                        let (_, op) = n.split_once('_')?;
                        arithmetic::binary(Op::parse(op)?.0, *a, *b, node.line).ok()
                    }
                    _ => arithmetic::call(name, &values, node.line).ok(),
                }
            }
            _ => None,
        }
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::{Value, json};

    fn evaluate(text: &str) -> Value {
        let source = format!(
            "set i/u,v/,j/outside/,m(i,i)/u.v/,ij(i,j)/u.outside/; alias(i,k),(m,mm); variable y;\n{text}"
        );
        run(&Job {
            source,
            ..Default::default()
        })
    }

    #[test]
    fn checks_whole_and_partial_literals_even_without_a_solve() {
        for (text, label, set, line) in [
            ("equation e(m); e('v','u').. y=e=1;", "v.u", "m", 2),
            ("equation e(m); e(i,'u')$0.. y=e=1;", "u", "m", 2),
            (
                "equation e; e(i,'w').. y=e=1;\nequation e(i,i);",
                "w",
                "i",
                3,
            ),
            (
                "equation e; e(i,k).. y=e=1;\n$onMultiR\ne(m(i,'w'))..y=g=2;",
                "w",
                "k",
                4,
            ),
        ] {
            let v = evaluate(text);
            assert_eq!(v["error"]["line"], line, "{v}");
            assert_eq!(
                v["error"]["message"],
                format!("Domain violation for 'e': '{label}' is not a member of set '{set}'"),
                "{v}"
            );
        }
    }

    #[test]
    fn tuple_components_keep_their_origin_and_offset() {
        let v = evaluate("equation e; e(ij).. y=e=1;\nequation e(i,i);");
        assert_eq!(
            v["error"]["message"],
            "Domain mismatch in equation 'e' at position 2: index set 'j' is not compatible with declared domain 'i'",
            "{v}"
        );
        for condition in [
            "",
            "$1$1",
            "$(1 or n)",
            "$(n imp 1)",
            "$sameas('X','x')",
            "$rel_gt(2,1)",
            "$bool_not(0)",
        ] {
            let v = evaluate(&format!(
                "scalar n /0/; equation e(i,m,i); e(m,mm){condition}.. y=e=1;"
            ));
            assert_eq!(
                v["error"]["message"], "Domain violation for 'e': 'v.u' is not a member of set 'm'",
                "{v}"
            );
        }
        for condition in ["$0", "$n", "$(n and 1)", "$(n and 0)", "$uniform(0,1)"] {
            let v = evaluate(&format!(
                "scalar n /1/; equation e(i,m,i); e(m,mm){condition}.. y=e=1;"
            ));
            assert!(v.get("state").is_some(), "{v}");
        }
        let v = evaluate("equation e(m); e(m(i,k)).. y=e=1;");
        assert!(v.get("state").is_some(), "{v}");
    }

    #[test]
    fn definitions_supply_domains_and_scalar_width() {
        let v = evaluate("equations e,f; e(m(i,k))..y=e=1; f(i+1)..y=e=1;");
        assert_eq!(v["state"]["eqs"]["e"]["domain"], json!(["*", "*"]), "{v}");
        assert_eq!(v["state"]["eqs"]["f"]["domain"], json!(["i"]));
        let v = evaluate("equation e(i); e.. y=e=1;");
        assert_eq!(
            v["error"]["message"], "Equation 'e' defined with index arity 0, declared with 1",
            "{v}"
        );
        let v = evaluate("equation e; e..y=e=1;\n$onMultiR\ne(i)..y=e=2;");
        assert_eq!(
            v["error"]["message"], "Redeclaration of 'e' changes its dimension",
            "{v}"
        );
    }

    #[test]
    fn invalid_replacement_is_checked_at_its_execution_position() {
        let v = evaluate(
            "equation e(i); e(i)..y=g=1; display 'before';\n$onMultiR\ne('bad').. y=l=1; display 'after';",
        );
        assert_eq!(v["displays"].as_array().unwrap().len(), 1, "{v}");
        assert_eq!(v["error"]["line"], 4, "{v}");
        let v = evaluate("equation e; e..y=g=1; display 'before';\ne..y=l=1;");
        assert_eq!(v["displays"].as_array().unwrap().len(), 1, "{v}");
        assert_eq!(
            v["error"]["message"],
            "Equation 'e' is already defined (use $onMultiR to replace it)"
        );
    }
}
