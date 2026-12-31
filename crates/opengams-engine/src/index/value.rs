//! Numeric assignments reuse resolved table keys and a small stack across
//! the domain. The walk owns the evaluation order. Only pure operators are
//! lowered here, and all other subexpressions run in the current frame at
//! their original position, including random draws. A nested aggregate
//! keeps its own plan from one tuple to the next.
use super::{Domain, Env, Expr, Id, Op, Result, Runtime, Walk, accumulate, neutral, reads::Read};
use crate::arithmetic::{binary, call, join, neg, truth};
use crate::error::Diagnostic;

/// The errors of the values that are undecided. On the stack a NaN with the
/// number of the error stands for each of them. A logical operator may settle
/// it, and every other use ends the evaluation with the error.
#[derive(Default)]
struct Open(Vec<Diagnostic>);

impl Open {
    const MARK: u64 = 0x7ff8_0be7_0000_0000;

    fn keep(&mut self, x: Result<f64>) -> Result<f64> {
        match x {
            Err(why) if why.undecided => {
                self.0.push(why);
                Ok(f64::from_bits(Self::MARK + self.0.len() as u64))
            }
            x => x,
        }
    }

    fn take(&self, x: f64) -> Result<f64> {
        if !x.is_nan() || self.0.is_empty() {
            return Ok(x);
        }
        let n = x.to_bits().wrapping_sub(Self::MARK + 1);
        match self.0.get(n as usize) {
            Some(why) => Err(why.clone()),
            None => Ok(x),
        }
    }
}

enum Instruction<'a> {
    Number(f64),
    Load(usize, Id),
    Evaluate(Id),
    Aggregate(usize),
    Neg,
    Not(usize),
    Binary(Op, usize),
    Call(&'a str, usize, usize),
    /// Where to go on if the condition is false, and the value behind it.
    When(usize, Id),
}

pub(crate) struct Value<'a> {
    id: Id,
    code: Vec<Instruction<'a>>,
    reads: Vec<Read<'a>>,
    aggregates: Vec<Aggregate<'a>>,
    stack: Vec<f64>,
}

/// All tuples of a walk bind the same names and see the same store, so
/// the domain and term of an aggregate are planned at its first use. Its
/// diagnostics appear there and not before.
struct Aggregate<'a> {
    name: &'a str,
    domain: Id,
    body: Id,
    line: usize,
    depth: usize,
    plan: Option<Plan<'a>>,
}

struct Plan<'a> {
    // Sums of a single parameter try their direct route on each tuple.
    direct: Option<(Domain, Id)>,
    domain: Domain,
    walk: Walk<'a>,
    term: Value<'a>,
}

impl<'a> Aggregate<'a> {
    fn plan(&self, rt: &'a Runtime<'_>, env: &Env) -> Result<Plan<'a>> {
        let mut domain = Domain::build(rt, &[self.domain], env, true, self.line)?;
        let mut body = self.body;
        let mut direct = None;
        if self.name == "sum" {
            body = domain.sum_body(rt, body);
            if matches!(&rt.program.exprs[body].expr, Expr::Ref(r) if rt.params.contains_key(&r.name))
            {
                direct = Some((domain.clone(), body));
            }
            domain.filter_term(rt, body);
        }
        domain.unordered = self.name != "sum" && self.name != "prod";
        Ok(Plan {
            direct,
            domain,
            walk: Walk::default(),
            term: Value::compile(rt, body, self.depth).unwrap_or_else(|| Value::plain(body)),
        })
    }

    fn evaluate(&mut self, rt: &'a Runtime<'_>, env: &Env) -> Result<f64> {
        if self.plan.is_none() {
            self.plan = Some(self.plan(rt, env)?);
        }
        let (name, line) = (self.name, self.line);
        let mut total = neutral(name);
        if let Some(plan) = &mut self.plan {
            if let Some((domain, body)) = &plan.direct
                && let Some(value) = domain.parameter_sum(rt, *body, env, line)
            {
                return value;
            }
            let term = &mut plan.term;
            let walked = plan
                .domain
                .walk_with(rt, env, &mut plan.walk, &mut |scope| {
                    let x = term
                        .evaluate(rt, scope)
                        .map_err(|why| rt.unguarded(name, self.body, why))?;
                    total = accumulate(name, total, x, line)?;
                    Ok(())
                });
            if let Err(why) = walked {
                return rt.settled_sum(name, self.domain, self.body, env, why);
            }
        }
        Ok(total)
    }
}

impl<'a> Value<'a> {
    pub(crate) fn prepare(rt: &'a Runtime<'_>, domain: &Domain, id: Id) -> Self {
        (domain.visits(rt) > 16)
            .then(|| Self::compile(rt, id, 0))
            .flatten()
            .unwrap_or_else(|| Self::plain(id))
    }

    /// Evaluate the expression from its syntax tree.
    fn plain(id: Id) -> Self {
        Self {
            id,
            code: Vec::new(),
            reads: Vec::new(),
            aggregates: Vec::new(),
            stack: Vec::new(),
        }
    }

    /// None if nothing in the expression can be reused between tuples.
    pub(super) fn compile(rt: &'a Runtime<'_>, id: Id, depth: usize) -> Option<Self> {
        let mut value = Self::plain(id);
        let useful =
            value.emit(rt, id, depth) && !(value.reads.is_empty() && value.aggregates.is_empty());
        useful.then_some(value)
    }

    fn emit(&mut self, rt: &'a Runtime<'_>, id: Id, depth: usize) -> bool {
        // A very large expression can run directly from its syntax tree
        // without allocating another copy for a single assignment.
        if self.code.len() >= 4096 || depth >= 64 {
            return false;
        }
        let node = &rt.program.exprs[id];
        let depth = depth + 1;
        match &node.expr {
            Expr::Number(x) => self.code.push(Instruction::Number(*x)),
            Expr::Ref(r) if let Some(read) = Read::resolve(rt, r) => {
                self.code.push(Instruction::Load(self.reads.len(), id));
                self.reads.push(read);
            }
            Expr::Neg(arg) | Expr::Not(arg) => {
                if !self.emit(rt, *arg, depth) {
                    return false;
                }
                self.code.push(if matches!(node.expr, Expr::Neg(_)) {
                    Instruction::Neg
                } else {
                    Instruction::Not(node.line)
                });
            }
            Expr::Binary(Op::When, value, guard) => {
                if !self.emit(rt, *guard, depth) {
                    return false;
                }
                let jump = self.code.len();
                self.code.push(Instruction::When(0, *value));
                if !self.emit(rt, *value, depth) {
                    return false;
                }
                self.code[jump] = Instruction::When(self.code.len(), *value);
            }
            Expr::Binary(op, left, right) => {
                if !self.emit(rt, *left, depth) || !self.emit(rt, *right, depth) {
                    return false;
                }
                self.code.push(Instruction::Binary(*op, node.line));
            }
            Expr::Chain(chain) => {
                if !self.emit(rt, chain.first, depth) {
                    return false;
                }
                for link in &chain.links {
                    if !self.emit(rt, link.right, depth) {
                        return false;
                    }
                    self.code.push(Instruction::Binary(link.op, link.line));
                }
            }
            Expr::Call(name, args)
                if matches!(name.as_str(), "sum" | "prod" | "smin" | "smax") && args.len() == 2 =>
            {
                self.code
                    .push(Instruction::Aggregate(self.aggregates.len()));
                self.aggregates.push(Aggregate {
                    name,
                    domain: args[0],
                    body: args[1],
                    line: node.line,
                    depth,
                    plan: None,
                });
            }
            Expr::Call(name, args)
                if matches!(
                    name.as_str(),
                    "sqr"
                        | "sqrt"
                        | "abs"
                        | "exp"
                        | "log"
                        | "min"
                        | "max"
                        | "power"
                        | "mod"
                        | "sign"
                ) =>
            {
                for &arg in args {
                    if !self.emit(rt, arg, depth) {
                        return false;
                    }
                }
                self.code
                    .push(Instruction::Call(name, args.len(), node.line));
            }
            _ => self.code.push(Instruction::Evaluate(id)),
        }
        true
    }

    pub(crate) fn evaluate(&mut self, rt: &'a Runtime<'_>, env: &Env) -> Result<f64> {
        if self.code.is_empty() {
            return rt.eval(self.id, env);
        }
        let invalid = || {
            Diagnostic::gap(
                rt.program.exprs[self.id].line,
                "invalid numeric assignment plan",
            )
        };
        let stack = &mut self.stack;
        stack.clear();
        let mut open = Open::default();
        let mut pc = 0;
        while let Some(instruction) = self.code.get(pc) {
            pc += 1;
            let x = match *instruction {
                Instruction::Number(v) => v,
                Instruction::Load(i, id) => match self.reads[i].value(rt, env) {
                    Some(v) => v,
                    None => open.keep(rt.eval(id, env))?,
                },
                Instruction::Evaluate(id) => open.keep(rt.eval(id, env))?,
                Instruction::Aggregate(i) => {
                    let aggregate = &mut self.aggregates[i];
                    let (domain, body) = (aggregate.domain, aggregate.body);
                    open.keep(
                        aggregate
                            .evaluate(rt, env)
                            .map_err(|why| rt.skips(domain, rt.skips(body, why))),
                    )?
                }
                Instruction::Not(line) => {
                    let x = open.take(stack.pop().ok_or_else(invalid)?);
                    open.keep(x.and_then(|x| crate::arithmetic::not(x, line)))?
                }
                Instruction::Neg => {
                    let x = open.take(stack.pop().ok_or_else(invalid)?);
                    open.keep(x.map(neg))?
                }
                Instruction::Binary(op, line) => {
                    let b = stack.pop().ok_or_else(invalid)?;
                    let a = stack.pop().ok_or_else(invalid)?;
                    if a.is_nan() || b.is_nan() {
                        open.keep(join(op, open.take(a), open.take(b), line))?
                    } else {
                        binary(op, a, b, line)?
                    }
                }
                Instruction::Call(name, n, line) => {
                    let first = stack.len().checked_sub(n).ok_or_else(invalid)?;
                    let args = &stack[first..];
                    let known = args.iter().try_for_each(|&x| open.take(x).map(|_| ()));
                    let value = open.keep(known.and_then(|()| call(name, args, line)))?;
                    stack.truncate(first);
                    value
                }
                Instruction::When(target, value) => {
                    let x = match open.take(stack.pop().ok_or_else(invalid)?) {
                        Ok(guard) if truth(guard) => continue,
                        Ok(_) => 0.,
                        Err(why) => open.keep(rt.behind(value, why, env))?,
                    };
                    pc = target;
                    x
                }
            };
            stack.push(x);
        }
        match stack.as_slice() {
            [value] => open.take(*value),
            _ => Err(invalid()),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, ast::Statement, parser, run, source};
    use serde_json::json;

    #[test]
    fn arithmetic_order_and_draws_match_ordinary_evaluation() {
        // Run each expression in two independent frames with the same seed.
        // Computed lags and draws keep the ordinary evaluation of a subtree.
        for expression in [
            "((p(i)*x.l(i)+q(i-1))$p(i))+x.infeas(i)",
            "sqr(p(i)-x.l(i))+max(x.up(i),x.lo(i),-p(i))",
            "x.range(i)-x.slacklo(i)-x.slackup(i)+x.m(i)",
            "(uniform(0,1)$p(i)) + uniform(0,1)*p(i)",
            "(p(i) and uniform(0,1)) or (not p(i))",
            "((1/p(i))$(p(i)>0)) + p(i) + 1e16 - 1e16 + eps",
            "p(i)+sum(j$active(j),p(j)) + active(i)",
            "q(i-w)+p(i+1)-p(i-1)+x.l(i++3)*q(i--18)+x.scale(i+1)-x.up(i-2)",
            "sum(j$(p(j) and ord(j)>ord(i)), q(j)+p(j)*x.l(i))",
            "sum((j,k)$(d(i,j)$active(k) and not sameas(j,k)), d(j,k)*uniform(0,1))",
            "prod(j$d(i,j), 1+d(i,j)) + smin(active(j), p(j)*p(i)) - smax(j, q(j-1))",
            "sum(j$d(i,j), p(j)*sum(k$(d(j,k) or p(k)), d(j,k)+uniform(0,1)))",
            "sum((j,k), d(i,j)*d(j,k)) + sum(k,d(i,k)) + sum(k,d(k,i))$p(i)",
            "sum(j$(d(i,j)>1), 1e16*d(i,j)) + sum(small$p(i), ord(small)*p(i))",
        ] {
            let job = Job {
                source: format!(
                    "set i /n1*n20/, active(i) /n2,n8,n15/, small /1*3/; alias(i,j,k); scalar w /2/;
                 parameter d(i,i) /n2.n3 2, n2.n8 -1, n8.n2 4, n3.n15 eps, n15.n20 1e-3/;
                 parameter p(i) /n2 5, n8 -3, n15 eps/, q(i) /n4 3/, out(i); positive variable x(i);
                 x.l(i)=2; x.up(i)=4; x.m(i)=1; out(i)={expression};"
                ),
                ..Job::default()
            };
            let src = source::preprocess(&job).unwrap();
            let program = parser::parse(&src).unwrap();
            let setup = || {
                let mut rt = Runtime::new(&program, &src, &job.options);
                rt.run().unwrap();
                rt
            };
            let a = setup();
            let b = setup();
            let Some(Statement::Assign { target, value, .. }) = program.statements.last() else {
                panic!("expected assignment")
            };
            let mut env = Env::new();
            let domain = Domain::build(&a, &target.args, &env, false, target.line).unwrap();
            let mut plan = Value::prepare(&a, &domain, *value);
            assert!(!plan.code.is_empty(), "{expression}");
            for key in a.set("i").unwrap().elements.keys() {
                env.bind("i", key.clone(), false);
                let actual = plan.evaluate(&a, &env).unwrap();
                let expected = b.eval(*value, &env).unwrap();
                assert_eq!(
                    actual.to_bits(),
                    expected.to_bits(),
                    "{expression} at {key:?}"
                );
            }
        }
    }

    #[test]
    fn a_nested_plan_fails_at_the_first_tuple_that_needs_it() {
        // The first two targets are written by neither form, and the
        // diagnostic is the one of the ordinary aggregate. A name that is
        // already controlled is refused before any target is looked at.
        for (term, message, always) in [
            (
                "sum(i,p(i))",
                "Duplicate controlling index 'i' (already controlled in outer scope)",
                true,
            ),
            ("sum(j$p(j),1/(p(j)-7))", "Division by zero", false),
        ] {
            let source = |guard| {
                format!(
                    "set i /n1*n20/; alias(i,j); parameter p(i) /n3 7/, q(i);
                     q(i)$(ord(i)>{guard})={term}$p(i);"
                )
            };
            let sample = |guard| {
                run(&Job {
                    source: source(guard),
                    ..Job::default()
                })
            };
            let out = sample("2");
            assert_eq!(out["error"]["message"], message, "{out}");
            assert_eq!(out["error"]["line"], 2, "{out}");
            assert_eq!(sample("3")["error"].is_null(), !always, "{term}");
        }
    }

    #[test]
    fn a_true_eps_guard_keeps_the_division_error() {
        let out = run(&Job {
            source: "set i /n1*n20/; parameter p(i) /n12 eps/, q(i);\n q(i)=(1/p(i))$p(i);".into(),
            ..Job::default()
        });
        assert_eq!(out["error"]["message"], "Division by EPS", "{out}");
        assert_eq!(out["error"]["line"], 2, "{out}");
    }

    #[test]
    fn no_partial_updates_and_no_evaluation_of_a_false_branch() {
        let out = run(&Job {
            source: "set i /n1*n20/; parameter p(i) /n1 2,n4 1/;
              p(i)=(p(i-1)+1)$p(i-1) + (1/p(i))$p(i);"
                .into(),
            ..Job::default()
        });
        assert_eq!(
            out["state"]["params"]["p"]["records"],
            json!([[["n1"], 0.5], [["n2"], 3.], [["n4"], 1.], [["n5"], 2.]]),
            "{out}"
        );
    }
}
