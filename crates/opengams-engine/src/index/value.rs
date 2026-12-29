//! Numeric assignments reuse resolved table keys and a small stack across
//! the domain. The walk owns the evaluation order. Only pure operators are
//! lowered here, and all other subexpressions run in the current frame at
//! their original position, including random draws and nested aggregates.
use super::{Domain, Env, Expr, Id, Op, Result, Runtime, reads::Read};
use crate::arithmetic::{binary, call, flag, neg, truth};
use crate::error::Diagnostic;

enum Instruction<'a> {
    Number(f64),
    Load(usize, Id),
    Evaluate(Id),
    Neg,
    Not,
    Binary(Op, usize),
    Call(&'a str, usize, usize),
    When(usize),
}

pub(crate) struct Value<'a> {
    id: Id,
    code: Vec<Instruction<'a>>,
    reads: Vec<Read<'a>>,
    stack: Vec<f64>,
}

impl<'a> Value<'a> {
    pub(crate) fn prepare(rt: &'a Runtime<'_>, domain: &Domain, id: Id) -> Self {
        let mut value = Self {
            id,
            code: Vec::new(),
            reads: Vec::new(),
            stack: Vec::new(),
        };
        if domain.visits(rt, &[]) > 16 && (!value.emit(rt, id, 0) || value.reads.is_empty()) {
            value.code.clear();
            value.reads.clear();
        }
        value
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
                    Instruction::Not
                });
            }
            Expr::Binary(Op::When, value, guard) => {
                if !self.emit(rt, *guard, depth) {
                    return false;
                }
                let jump = self.code.len();
                self.code.push(Instruction::When(0));
                if !self.emit(rt, *value, depth) {
                    return false;
                }
                self.code[jump] = Instruction::When(self.code.len());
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

    pub(crate) fn evaluate(&mut self, rt: &Runtime<'_>, env: &Env) -> Result<f64> {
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
        let mut pc = 0;
        while let Some(instruction) = self.code.get(pc) {
            pc += 1;
            let x = match *instruction {
                Instruction::Number(v) => v,
                Instruction::Load(i, id) => match self.reads[i].value(rt, env) {
                    Some(v) => v,
                    None => rt.eval(id, env)?,
                },
                Instruction::Evaluate(id) => rt.eval(id, env)?,
                Instruction::Not => flag(!truth(stack.pop().ok_or_else(invalid)?)),
                Instruction::Neg => neg(stack.pop().ok_or_else(invalid)?),
                Instruction::Binary(op, line) => {
                    let b = stack.pop().ok_or_else(invalid)?;
                    let a = stack.pop().ok_or_else(invalid)?;
                    binary(op, a, b, line)?
                }
                Instruction::Call(name, n, line) => {
                    let first = stack.len().checked_sub(n).ok_or_else(invalid)?;
                    let value = call(name, &stack[first..], line)?;
                    stack.truncate(first);
                    value
                }
                Instruction::When(target) => {
                    if truth(stack.pop().ok_or_else(invalid)?) {
                        continue;
                    }
                    pc = target;
                    0.
                }
            };
            stack.push(x);
        }
        match stack.as_slice() {
            [value] => Ok(*value),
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
        // Mixing resolved lookups with a lag forces an ordinary subtree read.
        for expression in [
            "((p(i)*x.l(i)+q(i-1))$p(i))+x.infeas(i)",
            "sqr(p(i)-x.l(i))+max(x.up(i),x.lo(i),-p(i))",
            "x.range(i)-x.slacklo(i)-x.slackup(i)+x.m(i)",
            "(uniform(0,1)$p(i)) + uniform(0,1)*p(i)",
            "(p(i) and uniform(0,1)) or (not p(i))",
            "((1/p(i))$(p(i)>0)) + p(i) + 1e16 - 1e16 + eps",
            "p(i)+sum(j$active(j),p(j)) + active(i)",
        ] {
            let job = Job {
                source: format!(
                    "set i /n1*n20/, active(i) /n2,n8,n15/; alias(i,j);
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
