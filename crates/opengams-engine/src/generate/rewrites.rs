//! Symbolic functions expressed in the primitive operations of the tape.
//! Expand before constant folding. Source certification must still see,
//! for example, the additions inside a polynomial argument.
use super::{Builder, Env, Id, Op, Result, Runtime, Step};

impl Builder {
    pub(super) fn expand(
        &mut self,
        rt: &Runtime<'_>,
        env: &Env,
        name: &str,
        args: &[Id],
        ops: &mut Vec<Step>,
    ) -> Result<bool> {
        match (name, args) {
            ("poly", [x, coefficients @ ..]) if (3..=21).contains(&coefficients.len()) => {
                // Emit a0 + x * (a1 + x * (...)) in postfix order. The
                // order matters both for rounding and column registration.
                for (i, &c) in coefficients.iter().enumerate() {
                    if i != 0 {
                        self.expr(rt, *x, env, ops)?;
                    }
                    self.expr(rt, c, env, ops)?;
                }
                for _ in 1..coefficients.len() {
                    ops.extend([Step::Binary(Op::Mul), Step::Binary(Op::Add)]);
                }
            }
            ("edist", xs) if !xs.is_empty() => {
                for (i, &x) in xs.iter().enumerate() {
                    self.expr(rt, x, env, ops)?;
                    ops.push(Step::Function("sqr"));
                    if i != 0 {
                        ops.push(Step::Binary(Op::Add));
                    }
                }
                ops.push(Step::Function("sqrt"));
            }
            ("centropy", [x, y, z @ ..]) if z.len() <= 1 => {
                self.expr(rt, *x, env, ops)?;
                for &v in [x, y] {
                    self.expr(rt, v, env, ops)?;
                    if let Some(&v) = z.first() {
                        self.expr(rt, v, env, ops)?;
                    } else {
                        ops.push(Step::Number(1e-20));
                    }
                    ops.push(Step::Binary(Op::Add));
                }
                ops.extend([
                    Step::Binary(Op::Div),
                    Step::Function("log"),
                    Step::Binary(Op::Mul),
                ]);
            }
            ("div" | "div0", [a, b]) => {
                self.expr(rt, *a, env, ops)?;
                self.expr(rt, *b, env, ops)?;
                ops.push(Step::Binary(Op::Div));
            }
            _ => return Ok(false),
        }
        Ok(true)
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;

    #[test]
    fn polynomials_expand_before_presolving() {
        let source = "variables x,z;equations o,c;o..z=e=poly(x,1,2,0);c..x=g=3; model m/all/;option lp=simplex; solve m using lp min z;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        #[cfg(feature = "native")]
        assert_eq!(out["solves"][0]["primal"], json!([7., 3.]), "{out}");
        #[cfg(not(feature = "native"))]
        assert_ne!(out["unsupported"], json!(null));
    }

    #[cfg(feature = "native")]
    #[test]
    fn an_argument_lost_to_rounding_cannot_yield_an_optimum() {
        let source = "variable x;equation e;e..x=g=poly((1e16+1)-1e16,1,1,1);model m/all/;option lp=simplex;solve m using lp min x;";
        let out = run(&Job {
            source: source.into(),
            ..Default::default()
        });
        let record = &out["solves"][0];
        assert_eq!(record["model_status"], 7, "{out}");
    }
}
