//! Numeric conditions control the shape of the generated graph. Check
//! their signs before discarding the unselected branches. Once folded,
//! the chosen branch alone cannot tell whether that choice was valid.
use super::{Builder, Domain, Env, Expr, Id, Op, Result, Runtime, Step};
use crate::arithmetic::{binary, flag, settled, truth};

pub(crate) enum Predicate {
    Not(Id),
    Compare(Op, Id, Id),
    Logical(Op, Id, Id),
}

pub(crate) fn predicate(expr: &Expr) -> Option<Predicate> {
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

/// Whether `not` of a value that may be missing can leave this undecided. A
/// later test may still settle the result.
fn missing(rt: &Runtime<'_>, id: Id) -> bool {
    let node = &rt.program.exprs[id].expr;
    match predicate(node) {
        Some(Predicate::Not(a)) => {
            missing(rt, a)
                || match &rt.program.exprs[a].expr {
                    Expr::Ref(r) => rt.set(&r.name).is_none(),
                    e => !boolean(e),
                }
        }
        Some(Predicate::Logical(_, a, b)) => missing(rt, a) || missing(rt, b),
        _ => match node {
            Expr::Chain(chain) => chain.logical() && chain.operands().any(|a| missing(rt, a)),
            Expr::Binary(Op::When, a, b) => missing(rt, *a) || missing(rt, *b),
            _ => false,
        },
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
        } else if !check.is_empty() || computes(rt, id) || missing(rt, id) {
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

/// The truth value of a condition, and whether rounding could change it.
#[derive(Clone, Copy)]
struct Judged {
    value: bool,
    certain: bool,
}

impl Judged {
    /// An uncertain operand matters only if its other value changes the
    /// result. A certain `true or` or `false and` settles it alone.
    fn combine(op: Op, a: Self, b: Self, line: usize) -> Result<Self> {
        let result = |x, y| binary(op, flag(x), flag(y), line).map(truth);
        let value = result(a.value, b.value)?;
        let mut certain = true;
        for x in [a.value, a.value == a.certain] {
            for y in [b.value, b.value == b.certain] {
                certain &= result(x, y)? == value;
            }
        }
        Ok(Self { value, certain })
    }

    /// The same if one side may be undecided.
    fn join(op: Op, a: Result<Self>, b: Result<Self>, line: usize) -> Result<Self> {
        let alone = |x: Self, left, why| match settled(op, flag(x.value), left) {
            Some(value) if x.certain => Ok(Self {
                value: truth(value),
                certain: true,
            }),
            _ => Err(why),
        };
        match (a, b) {
            (Ok(a), Ok(b)) => Self::combine(op, a, b, line),
            (Err(why), _) | (_, Err(why)) if !why.undecided => Err(why),
            (Ok(x), Err(why)) => alone(x, true, why),
            (Err(why), Ok(x)) => alone(x, false, why),
            (Err(why), Err(_)) => Err(why),
        }
    }
}

impl Builder<'_> {
    /// Whether the value behind an undecided condition is 0. Then the result
    /// is 0 with and without it.
    pub(super) fn nothing(
        &mut self,
        rt: &Runtime<'_>,
        value: Id,
        env: &Env,
        holds: &Result<bool>,
    ) -> bool {
        holds.as_ref().is_err_and(|why| why.undecided)
            && !self.varying[value]
            && self.numeric(rt, value, env).is_ok_and(|x| !truth(x))
    }

    pub(super) fn decision(
        &mut self,
        rt: &Runtime<'_>,
        id: Id,
        env: &Env,
        ops: &mut Vec<Step>,
    ) -> Result<bool> {
        self.all(rt, &[id], env, ops)
    }

    /// Whether every condition holds, tested in order up to the first that
    /// does not. A certain false settles the result even next to uncertain
    /// ones.
    pub(super) fn all(
        &mut self,
        rt: &Runtime<'_>,
        checks: &[Id],
        env: &Env,
        ops: &mut Vec<Step>,
    ) -> Result<bool> {
        let mut open = false;
        for (k, &id) in checks.iter().enumerate() {
            let start = ops.len();
            let found = match self.judge(rt, id, env, ops) {
                Err(why) if why.undecided => {
                    let settled = checks[k + 1..].iter().any(|&id| {
                        let other = self.judge(rt, id, env, ops);
                        self.truncate(ops, start);
                        other.is_ok_and(|v| v.certain && !v.value)
                    });
                    return if settled { Ok(false) } else { Err(why) };
                }
                found => found?,
            };
            if found.value {
                open |= !found.certain;
                continue;
            }
            let start = ops.len();
            // The rest is not part of the evaluation. An error in it only
            // means that it cannot settle the result.
            let settled = found.certain
                || checks[k + 1..].iter().any(|&id| {
                    let other = self.judge(rt, id, env, ops);
                    self.truncate(ops, start);
                    other.is_ok_and(|v| v.certain && !v.value)
                });
            if !settled {
                self.constants.uncertain_condition();
            }
            return Ok(false);
        }
        if open {
            self.constants.uncertain_condition();
        }
        Ok(true)
    }

    fn judge(
        &mut self,
        rt: &Runtime<'_>,
        id: Id,
        env: &Env,
        ops: &mut Vec<Step>,
    ) -> Result<Judged> {
        let node = &rt.program.exprs[id];
        if let Expr::Chain(chain) = &node.expr
            && chain.logical()
        {
            let mut left = self.judge(rt, chain.first, env, ops);
            for link in &chain.links {
                if left.as_ref().is_err_and(|why| !why.undecided) {
                    return left;
                }
                let right = self.judge(rt, link.right, env, ops);
                left = Judged::join(link.op, left, right, link.line);
            }
            return left;
        }
        let (op, a, b) = match predicate(&node.expr) {
            Some(Predicate::Not(a)) => {
                if !self.varying[a] && !boolean(&rt.program.exprs[a].expr) {
                    crate::arithmetic::not(self.numeric(rt, a, env)?, node.line)?;
                }
                let x = self.judge(rt, a, env, ops)?;
                return Ok(Judged {
                    value: !x.value,
                    ..x
                });
            }
            Some(Predicate::Logical(op, a, b)) => {
                let x = self.judge(rt, a, env, ops);
                if x.as_ref().is_err_and(|why| !why.undecided) {
                    return x;
                }
                let y = self.judge(rt, b, env, ops);
                return Judged::join(op, x, y, node.line);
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
        let value = if let Some(b) = b {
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
            return Ok(Judged {
                value,
                certain: true,
            });
        }
        if let Expr::Binary(Op::When, value, guard) = node.expr {
            // Not 0 if the condition holds and the value is not 0.
            let guard = self.judge(rt, guard, env, ops);
            if let Ok(no @ Judged { value: false, .. }) = guard {
                // The value is not part of the evaluation.
                let value = self.judge(rt, value, env, ops);
                return Ok(Judged {
                    certain: no.certain || value.is_ok_and(|v| v.certain && !v.value),
                    ..no
                });
            }
            let value = self.judge(rt, value, env, ops);
            return Judged::join(Op::And, guard, value, node.line);
        }
        // Its sides may be infinite, unlike operands of the equation.
        let start = ops.len();
        let outer = std::mem::replace(&mut self.inside_data, true);
        let mut middle = start;
        let built = self.expr(rt, a, env, ops).and_then(|()| {
            middle = ops.len();
            match b {
                Some(b) => self.expr(rt, b, env, ops),
                None => {
                    ops.push(Step::Number(0.));
                    Ok(())
                }
            }
        });
        self.inside_data = outer;
        if let Err(why) = built {
            self.truncate(ops, start);
            return Err(why);
        }
        let ordinary =
            crate::proof::ordinary(&ops[start..middle]) && crate::proof::ordinary(&ops[middle..]);
        ops.push(Step::Binary(Op::Sub));
        let certain = ordinary || crate::proof::settles(&ops[start..], op, value);
        self.truncate(ops, start);
        Ok(Judged { value, certain })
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

    fn status(condition: &str) -> Value {
        let v = run(&Job {
            source: format!(
                "Set i /1*3/; Alias(i,j); Parameter a(i) /2 0.5, 3 1/; Positive Variable x(i); Variable z; x.up(i) = 5;
                 Equations o, l(i); o.. z =e= sum(i, x(i)); l(i)$({condition}).. x(i) =l= 1;
                 Model m /all/; Solve m using lp max z;"
            ),
            ..Default::default()
        });
        v["solves"][0]["model_status"].clone()
    }

    #[test]
    fn functions_are_exact_at_their_special_points() {
        for condition in [
            "sin(a(i)) > 0",
            "sqrt(2)*sin(a(i)) > 0",
            "tan(a(i)) > 0",
            "arctan(a(i)) > 0",
            "arcsin(a(i)) > 0",
            "cos(a(i)) < 1",
            "errorf(a(i)) > 0.5",
            "exp(a(i)) > 1",
            "log(1 + a(i)) > 0",
            "sqrt(0.09) = 0.3",
            "0.09**0.5 = 0.3",
            "(1 + a(i))**0 = 1",
            "0.01 + 0.02 = 0.03",
        ] {
            assert_eq!(status(condition), 1, "{condition}");
        }
        assert_eq!(status("exp(log(3)) = 3"), 7);
    }

    #[test]
    fn floats_decide_ordinary_arithmetic_on_data() {
        for condition in [
            "1/7 + 2/7 + 4/7 >= 1",
            "1/3 + 1/3 + 1/3 = 1",
            "sum(j, 1/3) >= 1",
            "(1/49)*49 < 1",
            "0.1*3 > 0.3",
            "0.1*3 - 0.2 > 0.1",
        ] {
            assert_eq!(status(condition), 1, "{condition}");
            assert_eq!(status(&format!("not ({condition})")), 1, "{condition}");
        }
        // Terms cancel, one is lost, or a function is rounded.
        for condition in [
            "(1/49)*49 - 1 < 0",
            "(1e16 + 1) - 1e16 = 0",
            "1e16 + 1 = 1e16",
            "sqrt(2)*sqrt(2) = 2",
            "2**0.5*2**0.5 = 2",
        ] {
            assert_eq!(status(condition), 7, "{condition}");
        }
    }

    #[test]
    fn an_uncertain_operand_counts_only_if_it_can_change_the_result() {
        let open = "1e16 + 1 - 1e16 = 1";
        for (condition, expected) in [
            (format!("a(i) >= 0 or {open}"), 1),
            (format!("{open} or a(i) >= 0"), 1),
            (format!("a(i) < 0 and {open}"), 1),
            (format!("({open}) and a(i) < 0"), 1),
            (format!("not ({open} and a(i) < 0)"), 1),
            (format!("a(i) < 0 or {open}"), 7),
            (format!("a(i) >= 0 and {open}"), 7),
            (format!("({open}) xor a(i) >= 0"), 7),
            (format!("not ({open})"), 7),
        ] {
            assert_eq!(status(&condition), expected, "{condition}");
        }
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
            assert_eq!(status(near, body, kind, 0), 6, "{kind}");
            let sure = status(far, body, kind, 0);
            assert!(matches!(sure, 4 | 5 | 10), "{kind} {sure}");
        }
        // Without the row in the model its miss is still named.
        assert_eq!(status(near, "b=g=2", "mip", 1), 6);
        // Decimals that agree with the branch taken settle it.
        assert_eq!(status("0.1*10=1", "x=l=0.5", "mip", 0), 1);
        let v = run(&Job {
            source: "positive variable x; variable z; equations o,c; o..z=e=x;
                c$(sqrt(2)*sqrt(2)-2-1e-16<0)..x=l=1; model m/all/; solve m using lp max z;"
                .into(),
            ..Default::default()
        });
        assert_eq!(v["solves"][0]["model_status"], 6);
    }

    #[test]
    fn a_condition_on_a_variable_names_the_way_out() {
        for expr in ["ifthen(x>0,x,-x)", "ifthen(x,1,2)"] {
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
