//! Numeric conditions control the shape of the generated graph. Check
//! their signs before discarding the unselected branches. Once folded,
//! the chosen branch alone cannot tell whether that choice was valid.
use super::{Builder, Domain, Env, Expr, Id, Op, Result, Runtime, Step};
use crate::arithmetic::{binary, flag, truth};

enum Predicate {
    Not(Id),
    Compare(Op, Id, Id),
    Logical(Op, Id, Id),
}

fn predicate(expr: &Expr) -> Option<Predicate> {
    let (op, a, b) = match expr {
        Expr::Not(x) => return Some(Predicate::Not(*x)),
        Expr::Binary(op, a, b) => (*op, *a, *b),
        Expr::Call(name, args) => match (name.as_str(), args.as_slice()) {
            ("bool_not", [x]) => return Some(Predicate::Not(*x)),
            (s, [a, b]) if s.starts_with("rel_") || s.starts_with("bool_") => {
                (Op::parse(s.split_once('_')?.1)?.0, *a, *b)
            }
            _ => return None,
        },
        _ => return None,
    };
    match op {
        Op::Eq | Op::Ne | Op::Gt | Op::Ge | Op::Lt | Op::Le => Some(Predicate::Compare(op, a, b)),
        Op::And | Op::Or | Op::Xor | Op::Imp | Op::Eqv => Some(Predicate::Logical(op, a, b)),
        _ => None,
    }
}

pub(super) fn boolean(expr: &Expr) -> bool {
    matches!(expr,Expr::Chain(chain) if chain.logical()) || predicate(expr).is_some()
}

fn count(rt: &Runtime<'_>, id: Id) -> bool {
    match &rt.program.exprs[id].expr {
        Expr::Number(n) => n.fract() == 0. && n.abs() < 1e9,
        Expr::Call(name, _) => matches!(name.as_str(), "ord" | "card"),
        Expr::Binary(Op::Add | Op::Sub, a, b) => count(rt, *a) && count(rt, *b),
        _ => false,
    }
}

fn computes(rt: &Runtime<'_>, id: Id) -> bool {
    let node = &rt.program.exprs[id].expr;
    match node {
        Expr::Ref(r) => matches!(
            r.attr.as_str(),
            "range" | "slack" | "slacklo" | "slackup" | "infeas"
        ),
        Expr::Chain(chain) => !chain.logical() || chain.operands().any(|part| computes(rt, part)),
        Expr::Binary(Op::Add | Op::Sub, _, _) => !count(rt, id),
        Expr::Binary(Op::Mul | Op::Div | Op::Pow, _, _) => true,
        Expr::Neg(a) | Expr::Not(a) => computes(rt, *a),
        Expr::Binary(_, a, b) => computes(rt, *a) || computes(rt, *b),
        Expr::Call(_, args) if boolean(node) => args.iter().any(|&a| computes(rt, a)),
        Expr::Call(name, _) => !matches!(name.as_str(), "ord" | "card" | "sameas" | "diag"),
        _ => false,
    }
}

/// Check arithmetic predicates even when they exclude the entire sum.
/// Preserve subsequent tests in order. A later false must never mask
/// an earlier domain error such as a zero denominator.
pub(super) fn deferred(rt: &Runtime<'_>, domain: &mut Domain) -> Vec<Id> {
    if !domain.filters.iter().any(|&id| computes(rt, id)) {
        return Vec::new();
    }
    fn split(rt: &Runtime<'_>, id: Id, keep: &mut Vec<Id>, check: &mut Vec<Id>) {
        if let Expr::Chain(chain) = &rt.program.exprs[id].expr
            && chain.links.first().is_some_and(|s| s.op == Op::And)
        {
            for part in chain.operands() {
                split(rt, part, keep, check);
            }
        } else if let Expr::Binary(Op::And, a, b) = rt.program.exprs[id].expr {
            split(rt, a, keep, check);
            split(rt, b, keep, check);
        } else if !check.is_empty() || computes(rt, id) {
            check.push(id);
        } else {
            keep.push(id);
        }
    }
    let mut check = Vec::new();
    for id in std::mem::take(&mut domain.filters) {
        split(rt, id, &mut domain.filters, &mut check);
    }
    check
}

impl Builder<'_> {
    pub(super) fn decision(
        &mut self,
        rt: &Runtime<'_>,
        id: Id,
        env: &Env,
        ops: &mut Vec<Step>,
    ) -> Result<bool> {
        let node = &rt.program.exprs[id];
        if let Expr::Chain(chain) = &node.expr
            && chain.logical()
        {
            let mut yes = self.decision(rt, chain.first, env, ops)?;
            for link in &chain.links {
                let right = self.decision(rt, link.right, env, ops)?;
                yes = truth(binary(link.op, flag(yes), flag(right), link.line)?);
            }
            return Ok(yes);
        }
        let (op, a, b) = match predicate(&node.expr) {
            Some(Predicate::Not(a)) => return Ok(!self.decision(rt, a, env, ops)?),
            Some(Predicate::Logical(op, a, b)) => {
                let x = self.decision(rt, a, env, ops)?;
                let y = self.decision(rt, b, env, ops)?;
                return binary(op, flag(x), flag(y), node.line).map(truth);
            }
            Some(Predicate::Compare(op, a, b)) => (op, a, Some(b)),
            None => (Op::Ne, id, None),
        };
        if let Some(part) = [Some(a), b]
            .into_iter()
            .flatten()
            .find(|&i| self.varying[i])
        {
            return Err(self.endogenous(rt, part));
        }
        let found = if let Some(b) = b {
            truth(binary(
                op,
                self.numeric(rt, a, env)?,
                self.numeric(rt, b, env)?,
                node.line,
            )?)
        } else {
            truth(self.numeric(rt, a, env)?)
        };
        if !computes(rt, a) && b.is_none_or(|b| !computes(rt, b)) {
            return Ok(found);
        }
        // Its sides may be infinite, unlike operands of the equation.
        let start = ops.len();
        let outer = std::mem::replace(&mut self.inside_data, true);
        let built = self.expr(rt, a, env, ops).and_then(|()| match b {
            Some(b) => self.expr(rt, b, env, ops),
            None => {
                ops.push(Step::Number(0.));
                Ok(())
            }
        });
        self.inside_data = outer;
        built?;
        ops.push(Step::Binary(Op::Sub));
        self.constants.check_condition(&ops[start..], op, found);
        self.truncate(ops, start);
        Ok(found)
    }
}

#[cfg(all(test, feature = "native"))]
mod tests {
    use crate::{Job, run};
    use serde_json::Value;

    fn solve(rhs: &str) -> Value {
        run(&Job {
            source: format!(
                "set i/a,b/; positive variable x; equation e; e.. -x=n={rhs}; model m/e.x/; option mcp=mcp; solve m using mcp;"
            ),
            ..Default::default()
        })
    }

    #[test]
    fn discarded_terms_and_comparisons_can_invalidate_a_solution() {
        for expr in [
            "not (1e16+1=1e16)",
            "ifthen(1e16+1-1e16,1,0)",
            "1$(1e16+1-1e16)",
            "sum(i$(1e16+1-1e16), 1)",
            "sum(i,1$(1e16+1-1e16))",
            "rel_gt(1e16+1,1e16)",
            "bool_not(bool_not(1e16+1-1e16))",
        ] {
            let v = solve(expr);
            assert_eq!(v["solves"][0]["model_status"], 7, "{expr}: {v}");
            assert_eq!(v["solves"][0]["solve_status"], 4);
        }
    }

    #[test]
    fn an_uncertain_condition_leaves_every_verdict_open() {
        // sqrt(2)*sqrt(2) is 2, but larger once rounded.
        let status = |condition: &str, sense: &str, kind: &str, hold: i32| {
            let v = run(&Job {
                source: format!(
                    "positive variable x; binary variable b; variable z; equations o,c;
                    x.up=1; b.fx=1; o..z=e=x+b; c$({condition})..{sense}; model m/all/;
                    m.holdfixed={hold}; solve m using {kind} max z;"
                ),
                ..Default::default()
            });
            v["solves"][0]["model_status"]
                .as_i64()
                .unwrap_or_else(|| panic!("{v}"))
        };
        let near = "sqrt(2)*sqrt(2)-2-1e-16>0";
        let far = "sqrt(2)*sqrt(2)-2+1e-9>0";
        let mut kinds = vec!["rmip", "mip"];
        if opengams_native::nonlinear::available() {
            kinds.push("rminlp");
        }
        for kind in kinds {
            let body = if kind == "rminlp" {
                "sqr(x)=g=2"
            } else {
                "x=g=2"
            };
            assert_eq!(status(near, body, kind, 0), 7, "{kind}");
            let sure = status(far, body, kind, 0);
            assert!(matches!(sure, 4 | 5 | 10), "{kind} {sure}");
        }
        assert_eq!(status(near, "b=g=2", "mip", 1), 7);
        // Decimals that agree with the branch taken settle it.
        assert_eq!(status("0.1*10=1", "x=l=0.5", "mip", 0), 1);
        let v = run(&Job {
            source: "positive variable x; variable z; equations o,c; o..z=e=x;
                c$(sqrt(2)*sqrt(2)-2-1e-16<0)..x=l=1; model m/all/; solve m using lp max z;"
                .into(),
            ..Default::default()
        });
        assert_eq!(v["solves"][0]["model_status"], 7);
    }

    #[test]
    fn a_condition_on_a_variable_names_the_way_out() {
        for expr in ["ifthen(x>0,x,-x)", "ifthen(x,1,2)", "1$(1<x)"] {
            let v = solve(expr);
            let text = v["error"]["message"].as_str().unwrap_or_default();
            assert!(text.contains("use min, max or abs"), "{expr}: {v}");
        }
    }

    #[test]
    fn later_predicate_does_not_hide_division_by_zero() {
        let v = solve("sum(i,(1$(ord(i)=1))$(1/(2-ord(i))))");
        assert_eq!(v["error"]["message"], "Division by zero", "{v}");
    }

    #[test]
    fn exact_false_does_not_invalidate_a_solution() {
        for expr in [
            "ifthen(0.5+0.5=1,0,1)",
            "sum(i$(ord(i)+1<1),1)",
            "1$(1.25-1.25)",
            "1$(x.up-1 < inf)",
            "1$(x.up+1 = inf)-1",
            "1$(x.up-x.lo > 3)-1",
            "1$(x.up/2 < 3)",
        ] {
            let v = solve(expr);
            assert_eq!(v["solves"][0]["model_status"], 1, "{expr}: {v}");
        }
    }
}
