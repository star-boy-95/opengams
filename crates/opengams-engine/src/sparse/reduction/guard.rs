//! Evaluate pure negated set counts by looking for a matching record.
//! Membership bits sum to an exact nonnegative integer on every permitted
//! domain. Parameter sums could cancel and must still run.
use super::{
    Domain, Env, Expr, Id, Label, MAX_VISITS, Op, Read, Reference, Runtime, Set, Table, truth,
};
use crate::error::{Diagnostic, Result};

enum Test<'a> {
    Present(Read<'a>),
    Absent(Read<'a>, &'a Set),
}

pub(crate) struct Guard<'a>(Vec<Test<'a>>);

impl Domain {
    pub(crate) fn prepare_guard<'a>(
        &self,
        rt: &'a Runtime<'_>,
        target: &Reference,
        condition: Id,
        env: &Env,
    ) -> Option<Guard<'a>> {
        // Only a simple Cartesian heading can build the key before the
        // guard without evaluating anything that might fail or have effects.
        if self.axes.is_empty()
            || !self.filters.is_empty()
            || self.axes.len() != target.args.len()
            || !(17..=MAX_VISITS).contains(&self.visits(rt, &[]))
        {
            return None;
        }
        let mut outer = Vec::new();
        for (axis, &arg) in self.axes.iter().zip(&target.args) {
            let Expr::Ref(r) = &rt.program.exprs[arg].expr else {
                return None;
            };
            if !r.args.is_empty() || !r.attr.is_empty() || r.name != *axis || rt.set(axis)?.dim != 1
            {
                return None;
            }
            outer.push(Some(axis.as_str()));
        }

        // Prove all operands are total, even the right side of an eager
        // numeric AND nested inside a dollar expression.
        let mut pending = vec![condition];
        let mut tests = Vec::new();
        while let Some(id) = pending.pop() {
            match &rt.program.exprs[id].expr {
                Expr::Binary(Op::When, a, b) => pending.extend([*a, *b]),
                Expr::Binary(Op::And, a, b) => pending.extend([*b, *a]),
                Expr::Not(id) => {
                    let Expr::Call(op, args) = &rt.program.exprs[*id].expr else {
                        return None;
                    };
                    let &[d, body] = args.as_slice() else {
                        return None;
                    };
                    if op != "sum" {
                        return None;
                    }
                    let Expr::Ref(r) = &rt.program.exprs[d].expr else {
                        return None;
                    };
                    if !r.attr.is_empty()
                        || !r.args.is_empty()
                        || env.contains_key(&r.name)
                        || self.axes.contains(&r.name)
                    {
                        return None;
                    }
                    let control = rt.set(&r.name)?;
                    if control.dim != 1 || !(8..=MAX_VISITS).contains(&control.elements.len()) {
                        return None;
                    }
                    let read = Read::prepare(rt, body, env, &outer, Some(&r.name), &[])?;
                    if !matches!(read.table, Table::Set(_)) || read.axis.is_none() {
                        return None;
                    }
                    tests.push(Test::Absent(read, control));
                }
                // A leading set predicate may already drive a sparse walk.
                Expr::Ref(_) if !tests.is_empty() => {
                    let read = Read::prepare(rt, id, env, &outer, None, &[])?;
                    if !matches!(read.table, Table::Set(_)) {
                        return None;
                    }
                    tests.push(Test::Present(read));
                }
                _ => return None,
            }
        }
        Some(Guard(tests))
    }
}

impl Guard<'_> {
    pub(crate) fn accepts(&mut self, key: &[Label]) -> Result<bool> {
        for test in &mut self.0 {
            match test {
                Test::Present(input) => {
                    input.bind(key);
                    if !truth(input.current()) {
                        return Ok(false);
                    }
                }
                Test::Absent(input, control) => {
                    input.bind(key);
                    if let Some(mut labels) = input.candidates() {
                        if labels.any(|x| control.elements.contains_key(&[x][..])) {
                            return Ok(false);
                        }
                    } else {
                        for k in control.elements.keys() {
                            let &[label] = k.as_slice() else {
                                return Err(Diagnostic::gap(1, "sparse index arity"));
                            };
                            if truth(input.value(label)) {
                                return Ok(false);
                            }
                        }
                    }
                }
            }
        }
        Ok(true)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, ast::Statement, run};
    use serde_json::json;

    fn job(source: &str) -> Job {
        Job {
            source: source.into(),
            ..Job::default()
        }
    }

    #[test]
    fn subset_counts_and_membership_are_checked_against_the_current_sets() {
        let job = job("set i /n1*n20/, sub(i) /n1*n8/, t /a,b/; alias(i,j);
             set active(j,t) /n2.a,n3.a,n2.b/, picked(i,j,t),
                 arc(i,j,t) /n1.n2.a,n9.n3.a,n3.n8.b,n2.n9.a/;
             picked(i,j,t)$((active(j,t)$(not sum(sub,arc(sub,j,t))))
                            $(not sum(sub,arc(i,sub,t))))=yes;");
        let source = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&source).unwrap();
        let mut rt = Runtime::new(&program, &source, &job.options);
        rt.install_declarations().unwrap();
        let Some(Statement::Assign {
            target,
            condition: Some(id),
            ..
        }) = program.statements.last()
        else {
            panic!("expected an assignment")
        };
        let env = Env::new();
        let plan = Domain::build(&rt, &target.args, &env, false, target.line).unwrap();
        let mut guard = plan.prepare_guard(&rt, target, *id, &env).unwrap();
        let mut accepted = 0;
        plan.walk(&rt, &env, &mut |scope| {
            let key = rt.key(&target.args, scope)?.unwrap();
            let take = guard.accepts(&key)?;
            assert_eq!(take, rt.domain_guard(*id, scope)?);
            accepted += usize::from(take);
            Ok(())
        })
        .unwrap();
        // n2.a is blocked by n1. The n9 in the first position is
        // outside sub, and n2.n9.a also misses the outgoing subset.
        assert_eq!(accepted, 37);
    }

    #[test]
    fn set_updates_are_staged_and_the_next_count_uses_the_new_rows() {
        let out = run(&job(
            "set i /n1*n10/, a(i) /n1,n2,n7*n9/, b(i) /n3*n6/; alias(i,j,k);
             set arc(i,j), missing(i,j), allowed(i,j) /n1.n3,n1.n4,n2.n3,n2.n4/;
             arc(i,j)=no;
             arc(a,b)$(not sum(k,arc(a,k)) and not sum(k,arc(k,b)) and allowed(a,b))=yes;
             missing(a,b)$(not sum(k,arc(k,b)) and allowed(a,b))=yes;",
        ));
        let sets = &out["state"]["sets"];
        assert_eq!(
            sets["arc"]["records"],
            json!([
                [["n1", "n3"], ""],
                [["n1", "n4"], ""],
                [["n2", "n3"], ""],
                [["n2", "n4"], ""]
            ]),
            "{out}"
        );
        assert_eq!(sets["missing"]["records"], json!([]), "{out}");
    }

    #[test]
    fn count_of_a_wide_relation_can_need_direct_membership_reads() {
        let out = run(&job("set i /n1*n20/; alias(i,k);
             set arc(i,i,*,*) /n1.n1.a.b,n19.n2.a.b/, ok(i) /n1,n2,n3/, result(i);
             result(i)$(not sum(k,arc(k,i,'a','b')) and ok(i))=yes;"));
        assert_eq!(
            out["state"]["sets"]["result"]["records"],
            json!([[["n3"], ""]]),
            "{out}"
        );
    }

    #[test]
    fn signed_values_can_cancel_and_guard_expressions_can_fail() {
        let out = run(&job("set i /n1*n20/, ok(i) /n1,n2/, result(i); alias(i,k);
             parameter x(i,i) /n1.n1 7,n2.n1 -7,n3.n2 -1/;
             result(i)$(not sum(k,x(k,i)) and ok(i))=yes;"));
        assert_eq!(
            out["state"]["sets"]["result"]["records"],
            json!([[["n1"], ""]]),
            "{out}"
        );
        let out = run(&job(
            "set i /n1*n20/, arc(i,i) /n1.n1/, result(i); alias(i,k);
             result(i)$(not sum(k,arc(k,i)) and (1/0))=yes;",
        ));
        assert_eq!(out["error"]["line"], 2, "{out}");
        assert_eq!(out["error"]["message"], "Division by zero", "{out}");
    }
}
