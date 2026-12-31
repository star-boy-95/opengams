//! A statement is checked as a whole before it runs for the first time. A
//! false condition, an empty set or a zero factor must not hide a mistake.
use super::{Domain, UNORDERED};
use crate::arithmetic::{self, Op};
use crate::ast::{Equation, Expr, Id, Reference};
use crate::error::{Diagnostic, Result, quoted};
use crate::fields::Fields;
use crate::runtime::{Env, Runtime};
use crate::source::Mode;

fn reduction(name: &str) -> bool {
    matches!(name, "sum" | "prod" | "smin" | "smax")
}
/// Functions about the run itself. They take no arguments.
fn about_run(name: &str) -> bool {
    matches!(
        name,
        "timecomp"
            | "timestart"
            | "timeclose"
            | "timeelapsed"
            | "timeexec"
            | "heapsize"
            | "jnow"
            | "jstart"
            | "jobhandle"
            | "errorlevel"
            | "execseed"
            | "execerror"
            | "gamsrelease"
            | "gamsversion"
    )
}
fn count(name: &str, expected: &str, got: usize, line: usize) -> Diagnostic {
    Diagnostic::eval(
        line,
        format!("{name}() expects {expected} argument(s), got {got}"),
    )
}

mod program;

impl Runtime<'_> {
    /// True only once for every expression that a statement starts with.
    /// The indices under control there never change.
    fn first_use(&self, id: Id) -> bool {
        let mut checked = self.checked.borrow_mut();
        if checked.is_empty() {
            checked.resize(self.program.exprs.len(), false);
        }
        checked
            .get_mut(id)
            .is_some_and(|seen| !std::mem::replace(seen, true))
    }

    /// The value of an expression that belongs to a statement.
    pub(crate) fn number(&self, id: Id, env: &Env) -> Result<f64> {
        if self.first_use(id) {
            self.whole_check(env, false).value(id)?;
        }
        self.eval(id, env)
    }

    /// The condition of a statement.
    pub(crate) fn holds(&self, id: Id, env: &Env) -> Result<bool> {
        self.number(id, env).map(arithmetic::truth)
    }

    fn whole_check<'e>(&'e self, env: &Env, equation: bool) -> Whole<'e> {
        Whole {
            rt: self,
            scope: env.clone(),
            equation,
            early: false,
        }
    }

    pub(crate) fn check_assignment(
        &self,
        target: &Reference,
        condition: Option<Id>,
        value: Id,
        env: &Env,
    ) -> Result<()> {
        if !self.first_use(value) {
            return Ok(());
        }
        let mut check = self.whole_check(env, false);
        check.head(target, condition)?;
        check.value(value)
    }

    /// The set relations of a loop choose its tuples in advance. Other
    /// conditions are only read for a tuple, by `check_loop_conditions`.
    pub(crate) fn check_loop(&self, domain: Id, env: &Env, line: usize) -> Result<()> {
        if !self.first_use(domain) {
            return Ok(());
        }
        let mut check = self.whole_check(env, false);
        let plan = Domain::build(self, &[domain], env, true, line)?;
        for cond in check.control(&plan)? {
            if !check.leading(cond)? {
                break;
            }
        }
        Ok(())
    }
    pub(crate) fn check_loop_conditions(&self, plan: &Domain, env: &Env) -> Result<()> {
        let mut check = self.whole_check(env, false);
        for cond in check.control(plan)? {
            if self.first_use(cond) {
                check.value(cond)?;
            }
        }
        Ok(())
    }

    pub(crate) fn check_equation(&self, eq: &Equation, varying: &[bool]) -> Result<()> {
        if !self.first_use(eq.left) {
            return Ok(());
        }
        let mut check = self.whole_check(&Env::new(), true);
        check.head(&eq.head, eq.condition)?;
        check.term(eq.left, varying)?;
        check.term(eq.right, varying)
    }
}

struct Whole<'a> {
    rt: &'a Runtime<'a>,
    /// The names under control. Their labels are not known yet.
    scope: Env,
    equation: bool,
    /// Before the first statement runs. Models do not exist yet, and what an
    /// equation permits depends on the type of the model that contains it.
    early: bool,
}

impl Whole<'_> {
    fn known(&self, name: &str) -> bool {
        self.scope.contains_key(name) || self.rt.set(name).is_some_and(|s| s.singleton)
    }

    fn controlled(&self, r: &Reference, line: usize) -> Result<()> {
        if self.known(&r.name) {
            return Ok(());
        }
        Err(Diagnostic::eval(
            line,
            format!(
                "Uncontrolled set/index '{0}' (quote literal labels like '{0}'; the set {0} needs its own sum or loop here, unless an index of the left side is meant)",
                r.name
            ),
        ))
    }

    fn attribute_index(&self, r: &Reference) -> Result<()> {
        if self.known(&r.name) {
            return Ok(());
        }
        Err(Diagnostic::eval(
            r.line,
            format!(
                "{}.{}: index '{}' is not currently controlled",
                r.name, r.attr, r.name
            ),
        ))
    }

    fn unordered(&self, name: &str, line: usize) -> bool {
        self.rt.set(name).is_some_and(|s| s.unordered)
            && self.rt.source.modes(line).has(Mode::Order)
    }

    fn head(&mut self, target: &Reference, condition: Option<Id>) -> Result<()> {
        self.target(target)?;
        let plan = Domain::build(self.rt, &target.args, &self.scope, false, target.line)?;
        for cond in self.control(&plan)? {
            self.value(cond)?;
        }
        if let Some(cond) = condition {
            self.value(cond)?;
        }
        self.key(&target.args, true).map(|_| ())
    }

    /// What an assignment or a definition is for. The rest of the program
    /// declares models, files and acronyms.
    fn target(&self, r: &Reference) -> Result<()> {
        let (rt, name) = (self.rt, r.name.as_str());
        if let Some(fields) = rt.field(name) {
            return fields.which(name, &r.attr, r.line).map(|_| ());
        }
        let known = rt.set(name).is_some()
            || rt.params.contains_key(name)
            || rt.program.names.contains_key(name)
            || rt.models.list.contains_key(name)
            || rt.put.is_file(name);
        if known || matches!(name, "system" | "execerror" | "execseed") {
            return Ok(());
        }
        Err(Diagnostic::eval(
            r.line,
            format!("Cannot assign to undeclared symbol {}", quoted(name)),
        ))
    }

    /// Put the indices of a domain under control and check the relations
    /// among them. Returns the conditions of the domain.
    fn control(&mut self, plan: &Domain) -> Result<Vec<Id>> {
        for name in &plan.axes {
            self.scope.bind(name, Vec::new(), false);
        }
        for &id in &plan.relations {
            let Expr::Ref(r) = &self.rt.program.exprs[id].expr else {
                self.value(id)?;
                continue;
            };
            // `e(a(i,t+1))..` is defined for the member (i,t+1) of a, as
            // `e(t+1)..` is for t+1. It is not documented which member the
            // name a would then stand for, so that it stays uncontrolled.
            if self.key(&r.args, true)? {
                continue;
            }
            if !self.scope.controls(&r.name) {
                self.scope.bind(&r.name, Vec::new(), true);
            }
        }
        Ok(plan
            .filters
            .iter()
            .copied()
            .filter(|id| !plan.relations.contains(id))
            .collect())
    }

    /// The set relations at the start of the condition of a loop.
    fn leading(&mut self, id: Id) -> Result<bool> {
        match &self.rt.program.exprs[id].expr {
            Expr::Ref(r) if r.attr.is_empty() && !self.rt.params.contains_key(&r.name) => {
                self.value(id)?;
                Ok(true)
            }
            Expr::Chain(chain) if chain.links.first().is_some_and(|s| s.op == Op::And) => {
                for part in chain.operands() {
                    if !self.leading(part)? {
                        return Ok(false);
                    }
                }
                Ok(true)
            }
            Expr::Binary(Op::And, a, b) | Expr::Binary(Op::When, b, a) => {
                Ok(self.leading(*a)? && self.leading(*b)?)
            }
            _ => Ok(false),
        }
    }

    /// Check a list of indices. Returns whether one of them has a lag.
    fn key(&mut self, args: &[Id], filters: bool) -> Result<bool> {
        let rt = self.rt;
        let mut lagged = false;
        for &arg in args {
            let node = &rt.program.exprs[arg];
            let line = node.line;
            match &node.expr {
                Expr::Ref(r) if r.args.is_empty() => self.controlled(r, line)?,
                Expr::Ref(r) if !filters => {
                    return Err(Diagnostic::eval(
                        line,
                        format!(
                            "Set filter {}(...) is only allowed where indices are controlled",
                            r.name
                        ),
                    ));
                }
                Expr::Ref(r) => lagged |= self.key(&r.args, true)?,
                Expr::Binary(_, base, amount) => {
                    lagged = true;
                    let Expr::Ref(r) = &rt.program.exprs[*base].expr else {
                        continue;
                    };
                    self.controlled(r, line)?;
                    let name = &r.name;
                    if rt.set(name).is_some_and(|s| s.dim > 1) {
                        return Err(Diagnostic::eval(
                            line,
                            format!("Lag/lead not supported on multi-dimensional set '{name}'"),
                        ));
                    }
                    self.value(*amount)?;
                }
                _ => {}
            }
        }
        Ok(lagged)
    }

    fn value(&mut self, id: Id) -> Result<()> {
        let rt = self.rt;
        let node = &rt.program.exprs[id];
        let line = node.line;
        match &node.expr {
            Expr::Number(_) | Expr::Tuple(_) => Ok(()),
            Expr::Text(s) => Err(Diagnostic::eval(
                line,
                format!("Text {} cannot be used as a number", quoted(s)),
            )),
            Expr::Ref(r) => self.symbol(r),
            Expr::Neg(a) | Expr::Not(a) => self.value(*a),
            Expr::Binary(Op::When, x, cond) => {
                self.value(*cond)?;
                self.value(*x)
            }
            Expr::Binary(_, a, b) => {
                self.value(*a)?;
                self.value(*b)
            }
            Expr::Chain(chain) => chain.operands().try_for_each(|part| self.value(part)),
            Expr::Call(name, args) if reduction(name) => {
                self.reduce(name, args, line, |check, body| check.value(body))
            }
            Expr::Call(name, args) => self.call(name, args, line),
        }
    }

    /// The domain, conditions and body of an indexed operation.
    fn reduce(
        &mut self,
        name: &str,
        args: &[Id],
        line: usize,
        body: impl FnOnce(&mut Self, Id) -> Result<()>,
    ) -> Result<()> {
        let &[domain, mut term] = args else {
            return Ok(());
        };
        let outer = self.scope.clone();
        let mut plan = Domain::build(self.rt, &[domain], &outer, true, line)?;
        if name == "sum" {
            term = plan.sum_body(self.rt, term);
        }
        for cond in self.control(&plan)? {
            self.value(cond)?;
        }
        body(self, term)?;
        self.scope = outer;
        Ok(())
    }

    fn symbol(&mut self, r: &Reference) -> Result<()> {
        let rt = self.rt;
        let Reference {
            name,
            attr,
            args,
            line,
        } = r;
        let line = *line;
        if let Some(fields) = rt.field(name) {
            return self.field(r, fields);
        }
        if rt.set(name).is_some() {
            return match attr.as_str() {
                "" if args.is_empty() => rt.set_key(r, &Vec::new()),
                "" => self.key(args, false).map(|_| ()),
                "val" | "pos" | "ord" | "off" | "len" | "first" | "last" | "rev" | "uel" => {
                    if args.is_empty() {
                        self.attribute_index(r)?;
                    } else {
                        self.key(args, false)?;
                    }
                    if attr == "ord" && self.unordered(name, line) {
                        return Err(Diagnostic::eval(
                            line,
                            format!(
                                "{name}.ord: set '{}' {UNORDERED}, or take .pos",
                                rt.root(name)
                            ),
                        ));
                    }
                    Ok(())
                }
                _ => Err(Diagnostic::eval(
                    line,
                    format!("Set '{name}' has no numeric attribute '.{attr}'"),
                )),
            };
        }
        if attr.is_empty() && rt.params.contains_key(name) {
            return self.key(args, false).map(|_| ());
        }
        if self.early && rt.program.names.contains_key(name) {
            return Ok(());
        }
        let model = !attr.is_empty() && rt.models.list.contains_key(name);
        if model && !args.is_empty() {
            return Err(Diagnostic::eval(
                line,
                format!("Model attribute {name}.{attr} cannot be indexed"),
            ));
        }
        if model
            || args.is_empty()
                && (!attr.is_empty() && rt.put.is_file(name)
                    || attr.is_empty() && rt.program.acronyms.contains(name))
        {
            return Ok(());
        }
        Err(Diagnostic::eval(
            line,
            format!("Undeclared symbol {}", quoted(name)),
        ))
    }

    fn field(&mut self, r: &Reference, fields: &Fields) -> Result<()> {
        if self.early && self.equation && r.attr.is_empty() && !fields.equation {
            return self.key(&r.args, false).map(|_| ());
        }
        if self.equation && r.attr.is_empty() && !self.early {
            return Err(crate::generate::endogenous(r));
        }
        self.rt.readable(r, fields)?;
        self.key(&r.args, false).map(|_| ())
    }

    fn call(&mut self, name: &str, args: &[Id], line: usize) -> Result<()> {
        match (name, args) {
            ("$undf", _) => return Err(Diagnostic::eval(line, "UNDF needs $onUndf")),
            ("ord" | "card", _) => return self.order_or_card(name, args, line),
            ("sameas" | "diag", [a, b]) => {
                self.label(*a)?;
                return self.label(*b);
            }
            ("sameas" | "diag", _) => {
                return Err(Diagnostic::eval(
                    line,
                    format!("{name}() expects 2 arguments"),
                ));
            }
            ("ifthen", _) if args.len() != 3 => {
                return Err(Diagnostic::eval(
                    line,
                    "ifthen(cond, a, b) expects 3 arguments",
                ));
            }
            ("mapval", _) if args.len() != 1 => {
                return Err(Diagnostic::eval(line, "mapval() expects 1 argument(s)"));
            }
            _ if self.early && (crate::grid::function(name) || name == "readycollect") => {
                return Ok(());
            }
            ("readycollect", _) => {
                crate::grid::ready_operand(self.rt, args, line)?;
                if self.equation {
                    return Err(crate::grid::in_equation(name, args.len(), line));
                }
                return args.get(1).map_or(Ok(()), |&wait| self.value(wait));
            }
            _ => {}
        }
        for &arg in args {
            self.value(arg)?;
        }
        let logical = name.starts_with("bool_") || name.starts_with("rel_");
        if logical {
            if args.len() != if name == "bool_not" { 1 } else { 2 } {
                return Err(Diagnostic::eval(
                    line,
                    format!("{name}() has the wrong number of arguments"),
                ));
            }
        } else if crate::grid::function(name) {
            if self.equation || args.len() != 1 {
                return Err(crate::grid::in_equation(name, args.len(), line));
            }
        } else if let Some(n) = crate::random::arity(name) {
            if args.len() != n {
                return Err(count(name, &n.to_string(), args.len(), line));
            }
            if self.equation && !self.early {
                return Err(Diagnostic::eval(
                    line,
                    format!("{name}() cannot be used in an equation"),
                ));
            }
        } else if about_run(name) {
            if !args.is_empty() {
                return Err(count(name, "0", args.len(), line));
            }
        } else if name != "ifthen" && !(self.early && arithmetic::without_support(name)) {
            arithmetic::check_arguments(name, args.len(), line)?;
        }
        Ok(())
    }

    fn text(&mut self, r: &Reference) -> Result<()> {
        let (name, attr, line) = (&r.name, &r.attr, r.line);
        if name == "system" {
            return Ok(());
        }
        if attr == "ts" {
            return match self.rt.symbol_text(name) {
                Some(_) => Ok(()),
                None if self.early && self.rt.program.names.contains_key(name) => Ok(()),
                None => Err(Diagnostic::eval(
                    line,
                    format!("Undeclared symbol '{name}'"),
                )),
            };
        }
        if self.rt.set(name).is_none() {
            return Err(Diagnostic::eval(
                line,
                format!("{name}.{attr}: '{name}' is not a set"),
            ));
        }
        if r.args.is_empty() {
            self.attribute_index(r)
        } else {
            self.key(&r.args, false).map(|_| ())
        }
    }

    /// The text attribute that an expression reads, if it does.
    fn text_operand(&self, id: Id) -> Option<&Reference> {
        match &self.rt.program.exprs[id].expr {
            Expr::Ref(r)
                if matches!(r.attr.as_str(), "tl" | "te" | "ts")
                    || r.name == "system" && !r.attr.is_empty() =>
            {
                Some(r)
            }
            _ => None,
        }
    }

    fn label(&mut self, id: Id) -> Result<()> {
        let rt = self.rt;
        match &rt.program.exprs[id].expr {
            Expr::Text(_) => Ok(()),
            Expr::Ref(r) if r.args.is_empty() && r.attr.is_empty() => self.controlled(r, r.line),
            Expr::Ref(r) if self.text_operand(id).is_some() => self.text(r),
            _ => self.value(id),
        }
    }

    fn order_or_card(&mut self, name: &str, args: &[Id], line: usize) -> Result<()> {
        let rt = self.rt;
        if let Some(&first) = args.first() {
            let text = self.text_operand(first).is_some();
            if text || matches!(rt.program.exprs[first].expr, Expr::Text(_)) {
                self.label(first)?;
                return match args {
                    [_, place] if name == "ord" => self.value(*place),
                    _ => Ok(()),
                };
            }
        }
        let [first] = args else {
            return Err(super::single_name(name, line));
        };
        let Expr::Ref(r) = &rt.program.exprs[*first].expr else {
            return Err(super::single_name(name, line));
        };
        if !r.args.is_empty() || !r.attr.is_empty() {
            return Err(super::single_name(name, line));
        }
        let index = &r.name;
        if name == "card" {
            if rt.field(index).is_some() || rt.params.contains_key(index) || rt.set(index).is_some()
            {
                return Ok(());
            }
            return Err(Diagnostic::eval(
                line,
                format!("card(): unknown set '{index}'"),
            ));
        }
        let why = if !self.known(index) {
            "index is not currently controlled".into()
        } else if rt.set(index).is_some_and(|s| s.dim > 1) {
            "only 1-dimensional sets are supported".into()
        } else if self.unordered(index, line) {
            format!("set '{}' {UNORDERED}", rt.root(index))
        } else {
            return Ok(());
        };
        Err(Diagnostic::eval(line, format!("ord({index}): {why}")))
    }

    /// A part of an equation, which may contain variables.
    /// The first argument of `ifthen`, the only condition with variables.
    fn condition(&mut self, id: Id, varying: &[bool]) -> Result<()> {
        use crate::generate::conditions::{Predicate, predicate};
        let expr = &self.rt.program.exprs[id].expr;
        if !varying[id] {
            return self.value(id);
        }
        if let Expr::Chain(chain) = expr
            && chain.logical()
        {
            return chain
                .operands()
                .try_for_each(|part| self.condition(part, varying));
        }
        match predicate(expr) {
            Some(Predicate::Not(a)) => self.condition(a, varying),
            Some(Predicate::Logical(_, a, b)) => {
                self.condition(a, varying)?;
                self.condition(b, varying)
            }
            Some(Predicate::Compare(_, a, b)) => {
                self.term(a, varying)?;
                self.term(b, varying)
            }
            None => self.term(id, varying),
        }
    }

    fn term(&mut self, id: Id, varying: &[bool]) -> Result<()> {
        let rt = self.rt;
        let node = &rt.program.exprs[id];
        if !varying[id] {
            return self.value(id);
        }
        match &node.expr {
            Expr::Ref(r) => self.key(&r.args, false).map(|_| ()),
            Expr::Neg(a) => self.term(*a, varying),
            Expr::Binary(Op::When, x, cond) => {
                self.value(*cond)?;
                self.term(*x, varying)
            }
            Expr::Binary(Op::Add | Op::Sub | Op::Mul | Op::Div | Op::Pow, a, b) => {
                self.term(*a, varying)?;
                self.term(*b, varying)
            }
            Expr::Chain(chain) if !chain.logical() => chain
                .operands()
                .try_for_each(|part| self.term(part, varying)),
            Expr::Call(name, args) if reduction(name) => {
                self.reduce(name, args, node.line, |check, body| {
                    check.term(body, varying)
                })
            }
            Expr::Call(name, args) => match (name.as_str(), args.as_slice()) {
                ("ifthen", &[cond, yes, no]) => {
                    self.condition(cond, varying)?;
                    self.term(yes, varying)?;
                    self.term(no, varying)
                }
                ("ifthen", _) => self.call(name, args, node.line),
                _ if crate::generate::symbolic(name, args.len(), node.line)? => {
                    args.iter().try_for_each(|&arg| self.term(arg, varying))
                }
                _ => self.call(name, args, node.line),
            },
            _ => self.value(id),
        }
    }
}

#[cfg(all(test, feature = "native"))]
mod tests {
    use crate::{Job, run};
    use serde_json::Value;

    fn sample(text: &str) -> Value {
        run(&Job {
            source: format!(
                "set i/a,b/, n(i), u/b,a/; alias(i,j); parameter p(i)/a 1/, t(i);
                 scalar s/1/; variables x(i),z; equation o; n(i)=no; {text}"
            ),
            ..Job::default()
        })
    }

    #[test]
    fn a_mistake_is_found_where_nothing_is_computed() {
        let bare = "Variable 'x' cannot be referenced in a numeric expression without";
        for (text, message) in [
            ("p(i)$0 = p(j);", "Uncontrolled set/index 'j'"),
            ("p(n) = p(j);", "Uncontrolled set/index 'j'"),
            ("p(i)$0 = q;", "Undeclared symbol 'q'"),
            ("p(i)$(0 and q) = 1;", "Undeclared symbol 'q'"),
            ("p(i)$0 = x(i);", bare),
            (
                "p(i)$0 = x.foo(i);",
                "Unknown attribute '.foo' on variable 'x'",
            ),
            ("p(i)$0 = i.foo;", "Set 'i' has no numeric attribute '.foo'"),
            ("s$0 = sum(u, ord(u));", "ord(u): set 'u' is not ordered"),
            ("s$0 = ord(i);", "ord(i): index is not currently controlled"),
            ("s$0 = card(q);", "card(): unknown set 'q'"),
            ("p(i)$0 = sum(i, 1);", "Duplicate controlling index 'i'"),
            ("p(i)$0 = p(ord(i));", "Set filter ord(...) is only allowed"),
            ("s$0 = sum(q(i), 1);", "Unknown relation set 'q'"),
            ("p(i)$sameas(i) = 1;", "sameas() expects 2 arguments"),
            (
                "s$0 = ifthen(1,2);",
                "ifthen(cond, a, b) expects 3 arguments",
            ),
            ("s$0 = log(1,2);", "log() expects 1 argument(s), got 2"),
            (
                "s$0 = uniform(1);",
                "uniform() expects 2 argument(s), got 1",
            ),
            ("p(i)$0 = i;", "Index arity mismatch for set 'i'"),
            ("s$0 = 'big';", "Text 'big' cannot be used as a number"),
            ("x.up(i)$0 = q;", "Undeclared symbol 'q'"),
            ("if(0*q, s = 1);", "Undeclared symbol 'q'"),
            ("loop(n$q(n), s = 1);", "Undeclared symbol 'q'"),
            ("loop(i$(p(i) > 5 and q), s = 1);", "Undeclared symbol 'q'"),
        ] {
            let out = sample(text);
            let why = out["error"]["message"].as_str().unwrap_or_default();
            assert!(why.starts_with(message), "{text}: {out}");
        }
    }

    #[test]
    fn a_zero_does_not_hide_a_mistake_in_an_equation() {
        let inside = "Decision variable 'x' cannot appear in an endogenous condition";
        for (row, message) in [
            ("sum(i, x(i) + t(i)*x(j))", "Uncontrolled set/index 'j'"),
            ("sum(i$0, q*x(i))", "Undeclared symbol 'q'"),
            ("sum(i$(x(i) > 1), x(i))", inside),
            ("sum(n, floor(x(n)))", inside),
            ("sum(n, power(x(n)))", "power() expects 2 argument(s)"),
        ] {
            let out = sample(&format!(
                "t(i)=0; x.lo(i)=1; o..z=e={row}; model m/o/; solve m using nlp min z;"
            ));
            let why = out["error"]["message"].as_str().unwrap_or_default();
            assert!(why.starts_with(message), "{row}: {out}");
        }
    }

    #[test]
    fn names_that_are_under_control_stay_allowed() {
        let out = sample(
            "singleton set c(i)/a/; set r(i,i)/a.b/; parameter v(i,i);
             v(r(i,j)) = p(c); v(r(i,j)) = v(r) + sum(r(j,i), 1);
             loop(r(i,j), s = s + v(r));",
        );
        assert_eq!(out["state"]["params"]["s"]["records"][0][1], 2., "{out}");
    }
}
