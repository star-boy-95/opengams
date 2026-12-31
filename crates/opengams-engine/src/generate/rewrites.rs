//! Symbolic functions expressed in the primitive operations of the tape.
//! Expand before constant folding. Source certification must still see,
//! for example, the additions inside a polynomial argument.
use super::{Builder, Diagnostic, Env, Id, Op, Result, Runtime, Step};
use crate::arithmetic::DataFunction;

impl Builder<'_> {
    pub(super) fn expand(
        &mut self,
        rt: &Runtime<'_>,
        env: &Env,
        name: &str,
        args: &[Id],
        line: usize,
        ops: &mut Vec<Step>,
    ) -> Result<bool> {
        match (name, args) {
            _ if let Some(f) = DataFunction::from_call(name, args.len())
                && (f != DataFunction::Div0 || !args.iter().any(|&id| self.varying[id])) =>
            {
                let start = ops.len();
                for &id in args {
                    if self.varying[id] {
                        return Err(self.endogenous(rt, id));
                    }
                    self.expr(rt, id, env, ops)?;
                }
                // Both exponential continuations default to a threshold of 150.
                if args.len() == 1 {
                    ops.push(Step::Number(150.));
                }
                // Only fold literal remainders after the rational and
                // decimal checks. Other data keep their full expression.
                if f == DataFunction::Remainder
                    && let [Step::Number(x), Step::Number(y)] = ops[start..]
                {
                    let r = crate::arithmetic::call("mod", &[x, y], line)?;
                    let proved = crate::proof::exact_remainder(x, y, r);
                    #[cfg(feature = "native")]
                    let proved = proved && crate::decimal::confirms_remainder(x, y, r);
                    if !proved {
                        return Err(Diagnostic::gap(
                            line,
                            "unverified constant remainder in mod()",
                        ));
                    }
                    self.truncate(ops, start);
                    ops.push(Step::Number(r));
                } else {
                    ops.push(Step::Binary(Op::Data(f)));
                }
            }
            _ if crate::calendar::arguments(name).is_some() => {
                let mut values = Vec::with_capacity(args.len());
                for &id in args {
                    if self.varying[id] {
                        return Err(self.endogenous(rt, id));
                    }
                    values.push(rt.eval(id, env)?);
                }
                ops.push(Step::Number(crate::arithmetic::call(name, &values, line)?));
            }
            ("mapval", [id]) => {
                if self.varying[*id] {
                    return Err(self.endogenous(rt, *id));
                }
                // mapval reads the stored tag, including EPS and NA.
                let value = rt.eval(*id, env)?;
                ops.push(Step::Number(crate::arithmetic::call(name, &[value], line)?));
            }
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
            ("logit", [x]) => {
                self.expr(rt, *x, env, ops)?;
                ops.push(Step::Number(1.));
                self.expr(rt, *x, env, ops)?;
                ops.extend([
                    Step::Binary(Op::Sub),
                    Step::Binary(Op::Div),
                    Step::Function("log"),
                ]);
            }
            ("beta" | "logbeta", [x, y]) => {
                for (i, x) in [x, y].into_iter().enumerate() {
                    self.expr(rt, *x, env, ops)?;
                    ops.push(Step::Function("loggamma"));
                    if i == 1 {
                        ops.push(Step::Binary(Op::Add));
                    }
                }
                self.expr(rt, *x, env, ops)?;
                self.expr(rt, *y, env, ops)?;
                ops.extend([
                    Step::Binary(Op::Add),
                    Step::Function("loggamma"),
                    Step::Binary(Op::Sub),
                ]);
                if name == "beta" {
                    ops.push(Step::Function("exp"));
                }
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
    #[cfg(feature = "native")]
    fn signed_remainders_in_equations_use_constant_operands() {
        let out = run(&Job {
            source: "set i /a,b/; scalar n /3/; variables z, x(i); equations cost, fix(i);
                cost.. z=e=sum(i,mod(-7*ord(i),n)*x(i)) + mod(3.75,-1.5);
                fix(i)..x(i)=e=ord(i); model p/all/; option lp=simplex; solve p using lp min z;"
                .into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["objective"], -4.25, "{out}");
        assert_eq!(out["solves"][0]["duals"], json!([1., -1., -2.]));
    }

    #[test]
    #[cfg(feature = "native")]
    fn constant_functions_keep_their_tags_and_continuation_points() {
        if !opengams_native::precise::available() {
            return;
        }
        for rhs in [
            "mapval(eps)-8",
            "mapval(na)-5",
            "cvpower(0,0)",
            "div0(1,0)-1e299",
            "slexp(2)-exp(2)",
            "sqexp(2)-exp(2)",
            "slexp(2,0)-3",
            "sqexp(2,0)-5",
        ] {
            let out = run(&Job {
                source: format!(
                    "positive variable x; equation e; e.. -x=n={rhs};
                    model m /e.x/; option mcp=mcp; solve m using mcp;"
                ),
                ..Default::default()
            });
            assert_eq!(out["solves"][0]["model_status"], 1, "{rhs}: {out}");
        }
        // The printed threshold rounds to zero. The original source
        // gives one, so the folded zero residual must not be accepted.
        let out = run(&Job {
            source: "positive variable x; equation e;
                e.. -x=n=slexp(1, (1e16+1)-1e16)-2;
                model m /e.x/; option mcp=mcp; solve m using mcp;"
                .into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["model_status"], 5, "{out}");
    }

    #[test]
    fn numeric_only_calls_reject_variables_inside_arguments() {
        for rhs in [
            "cvpower(0,x)",
            "slexp(x)",
            "sqexp(2,x)",
            "mapval(x)",
            "poly(x,1,2,3)",
        ] {
            let out = run(&Job {
                source: format!(
                    "variables x,z; equation e; e.. z=e={rhs};
                    model p/all/; solve p using lp min z;"
                ),
                options: crate::Options {
                    check_only: true,
                    ..Default::default()
                },
            });
            assert!(
                out["error"]["message"]
                    .as_str()
                    .unwrap()
                    .starts_with("Decision variable 'x'"),
                "{out}"
            );
        }
    }

    #[test]
    fn discrete_data_functions_reject_unsafe_constants_and_decision_variables() {
        for (expr, error) in [
            ("round(x,2)", "error"),
            ("round(0.25,x)", "error"),
            #[cfg(feature = "native")]
            ("mod(1e200,1)", "unsupported"),
            ("mod(x,3)", "error"),
            ("mod(\n2,0)", "error"),
        ] {
            let out = run(&Job {
                source: format!(
                    "variables x,z; equation f; f.. z=e={expr}; model p/all/; solve p using lp min z;"
                ),
                options: crate::Options {
                    check_only: true,
                    ..Default::default()
                },
            });
            assert_eq!(out[error]["line"], 1, "{expr}: {out}");
            assert!(out["solves"].as_array().unwrap().is_empty());
        }
    }

    #[test]
    #[cfg(feature = "native")]
    fn one_rounded_operand_does_not_decide_complementarity() {
        if !opengams_native::precise::available() {
            return;
        }
        for rhs in [
            "mod((1e16+1)-1e16,3)",
            "mod(8,(1e16+1)-1e16+2)",
            "round(0.4,(1e16+1)-1e16)",
        ] {
            let out = run(&Job {
                source: format!(
                    "positive variable x; equation e; e.. -x=n={rhs};
                    model m /e.x/; option mcp=mcp; solve m using mcp;"
                ),
                ..Default::default()
            });
            assert_eq!(out["solves"][0]["model_status"], 7, "{rhs}: {out}");
            assert_eq!(out["solves"][0]["solve_status"], 4, "{rhs}: {out}");
        }
    }

    #[test]
    #[cfg(feature = "native")]
    fn signed_digit_counts_round_half_away_from_zero_inside_rows() {
        if !opengams_native::precise::available() {
            return;
        }
        let out = run(&Job {
            source: "variable z; equation e; e.. z=e=round(1/3,2) + round(-25,-1);
                model p/all/; option lp=simplex; solve p using lp min z;"
                .into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["model_status"], 1, "{out}");
        assert_eq!(out["solves"][0]["objective"], -29.67, "{out}");
    }

    #[test]
    #[cfg(feature = "native")]
    fn a_division_rounded_to_an_integer_does_not_erase_the_remainder() {
        let out = run(&Job {
            source: "variable z; equation e; e.. z=e=mod(1,0.1);
                model p/all/; option lp=simplex; solve p using lp min z;"
                .into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["model_status"], 1, "{out}");
        assert_eq!(out["solves"][0]["objective"], 1. % 0.1);
    }

    #[test]
    #[cfg(feature = "native")]
    fn a_search_at_iterlim_can_still_price_the_integer_solution() {
        if !opengams_native::HAS_HIGHS {
            return;
        }
        let out = run(&Job {
            source: "option iterlim=1, mip=highs; set i /1*9/; binary variable b(i); variable z;
                equations cap,gain; cap.. sum(i,ord(i)*b(i)) =l= 20;
                gain.. z =e= sum(i,mod(7*ord(i),11)*b(i));
                model m /all/; solve m using mip maximizing z;"
                .into(),
            ..Default::default()
        });
        assert_eq!(out["solves"][0]["duals"][1], 1., "{out}");
        assert_eq!(out["state"]["models"]["m"]["results"]["marginals"], 1.);
    }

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
