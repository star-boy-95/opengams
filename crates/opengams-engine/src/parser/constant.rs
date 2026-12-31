//! Compile-time expressions share the ordinary expression syntax. Their
//! numeric rules differ, particularly for EPS, undefined values, equality,
//! division by zero, and functions permitted in bracketed constants.
use super::{Kind, Parser};
use crate::arithmetic::{self, EPS, NA, Op, UNDF, flag, is_na};
use crate::ast::{Expr, Expressions, Id};
use crate::error::{Diagnostic, Result, quoted};
use crate::lexer::{Token, lex};
use crate::runtime::Runtime;
use crate::source::{Mode, Source, format_number};

/// Keep the spelling used in diagnostics separate from the normalized
/// expression between data brackets. Directives are reported at column 1.
#[derive(Clone, Copy)]
pub(super) enum Input<'a> {
    Directive(&'a str),
    Data { raw: &'a str, body: &'a str },
}

impl<'a> Input<'a> {
    fn body(self) -> &'a str {
        match self {
            Self::Directive(text) => text,
            Self::Data { body, .. } => body,
        }
    }

    pub(super) fn fail(self, line: usize, message: impl std::fmt::Display) -> Diagnostic {
        match self {
            Self::Directive(text) => Diagnostic::lex(
                line,
                1,
                format!(
                    "Invalid compile-time expression {}: {message}",
                    quoted(text.trim())
                ),
            ),
            Self::Data { raw, .. } => Diagnostic::parse(
                line,
                0,
                format!("Invalid constant expression {}: {message}", quoted(raw)),
            ),
        }
    }

    pub(super) fn operand_error(self, token: &Token) -> Diagnostic {
        let near: String = self.body()[token.start..].chars().take(20).collect();
        self.fail(
            token.line,
            format!("expected a number, function or '(' at {}", quoted(&near)),
        )
    }
}

/// Directive comparisons accept == and !=. The operands of sameas are
/// words even when they could spell a number or a declaration name.
pub(super) fn tokens(text: &str, line: usize) -> Result<Vec<Token>> {
    let mut out: Vec<Token> = vec![];
    for mut token in lex(text)? {
        token.line = line;
        if token.is("=")
            && let Some(prev) = out.last_mut()
            && prev.end == token.start
            && (prev.is("=") || prev.kind == Kind::Stray && prev.text == "!")
        {
            prev.kind = Kind::Op;
            if prev.text == "!" {
                prev.text = "<>".into();
            }
            prev.end = token.end;
            continue;
        }
        if token.is("++") || token.is("--") {
            let mut first = token.clone();
            first.end -= 1;
            first.text.truncate(1);
            out.push(first);
            token.start += 1;
            token.col += 1;
            token.text.truncate(1);
        }
        out.push(token);
    }
    for i in 0..out.len().saturating_sub(5) {
        if out[i].is("sameas") && out[i + 1].is("(") && out[i + 3].is(",") && out[i + 5].is(")") {
            for j in [i + 2, i + 4] {
                if matches!(out[j].kind, Kind::Name | Kind::Number) {
                    out[j].kind = Kind::Text;
                }
            }
        }
    }
    Ok(out)
}

pub(super) fn evaluate(
    parser: &Parser<'_>,
    root: Id,
    line: usize,
    runtime: Option<&Runtime<'_>>,
    condition: bool,
) -> Result<f64> {
    let source = parser.source;
    let input = parser
        .compile_time
        .ok_or_else(|| Diagnostic::gap(line, "missing constant input"))?;
    let ctx = Context {
        source,
        exprs: &parser.program.exprs,
        input,
        line,
        runtime,
        nonstop: runtime.is_none() && source.modes(line).has(Mode::Undf),
        dollar_eval: runtime.is_some() && !condition,
    };
    let value = ctx.eval(root)?;
    if runtime.is_some() {
        return Ok(value);
    }
    // With $offDigit an out-of-range literal became EPS or UNDF before
    // evaluation. Both affect how the final value is stored.
    let converted = parser.tokens.iter().any(|t| {
        t.kind == Kind::Number
            && arithmetic::literal(&t.text, line, source.modes(line), true)
                .is_ok_and(|v| v.is_nan() || arithmetic::eps(v))
    });
    if !ctx.nonstop
        && !converted
        && !is_na(value)
        && (value.is_nan() || value.is_infinite() && !input.body().contains("inf"))
    {
        return Err(ctx.fail("the result is undefined, which data can only be after $onUNDF"));
    }
    Ok(if value == 0. {
        if converted { EPS } else { 0. }
    } else if is_na(value) {
        NA
    } else if value.is_nan() {
        UNDF
    } else {
        value
    })
}

struct Context<'a, 'r> {
    source: &'a Source,
    exprs: &'a Expressions,
    input: Input<'a>,
    line: usize,
    runtime: Option<&'a Runtime<'r>>,
    nonstop: bool,
    dollar_eval: bool,
}

impl Context<'_, '_> {
    fn fail(&self, message: impl std::fmt::Display) -> Diagnostic {
        self.input.fail(self.line, message)
    }

    fn checked(&self, value: f64, args: &[f64]) -> Result<f64> {
        if value.is_infinite()
            && args.iter().all(|x| x.is_finite())
            && !self.nonstop
            && !(self.dollar_eval && args.iter().all(|x| x.abs() < 1e300))
        {
            return Err(self.fail("overflow"));
        }
        Ok(value)
    }

    fn word(&self, id: Id) -> Option<&str> {
        match &self.exprs[id].expr {
            Expr::Text(s) => Some(s),
            Expr::Ref(r) if r.args.is_empty() && r.attr.is_empty() => Some(&r.name),
            _ => None,
        }
    }

    fn eval(&self, id: Id) -> Result<f64> {
        let expr = &self.exprs[id].expr;
        match expr {
            Expr::Number(x) => Ok(*x),
            Expr::Neg(arg) => Ok(-self.eval(*arg)?),
            Expr::Not(arg) => {
                let x = self.eval(*arg)?;
                Ok(if x.is_nan() { x } else { flag(x == 0.) })
            }
            Expr::Binary(op, a, b) => self.binary(*op, self.eval(*a)?, self.eval(*b)?),
            Expr::Chain(chain) => chain
                .links
                .iter()
                .try_fold(self.eval(chain.first)?, |a, link| {
                    self.binary(link.op, a, self.eval(link.right)?)
                }),
            Expr::Ref(r) => {
                if let Some(rt) = self.runtime
                    && rt.params.contains_key(&r.name)
                {
                    return rt.eval(id, &Default::default());
                }
                Err(self.fail(format!("unknown name '{}'", r.name)))
            }
            Expr::Call(name, args) => {
                if let Some(rt) = self.runtime
                    && matches!(
                        name.as_str(),
                        "card" | "sum" | "prod" | "smin" | "smax" | "errorlevel"
                    )
                {
                    return rt.eval(id, &Default::default());
                }
                if name == "sameas"
                    && let [i, j] = args.as_slice()
                    && let (Some(a), Some(b)) = (self.word(*i), self.word(*j))
                {
                    return Ok(flag(a.eq_ignore_ascii_case(b)));
                }
                if matches!(name.as_str(), "uniform" | "uniformint" | "normal")
                    && (name != "uniform" || self.runtime.is_none())
                {
                    return Err(self.fail(format!("random numbers ({name}) are not available here; assign the value in the program, as in a = {name}(0,1)")));
                }
                let values = args
                    .iter()
                    .map(|&arg| self.eval(arg))
                    .collect::<Result<Vec<_>>>()?;
                self.function(name, &values)
            }
            _ => Err(self.fail("expected a numeric expression")),
        }
    }

    fn binary(&self, op: Op, a: f64, b: f64) -> Result<f64> {
        use Op::*;
        match op {
            Add => self.checked(a + b, &[a, b]),
            Sub => self.checked(a - b, &[a, b]),
            Mul => self.checked(a * b, &[a, b]),
            Div if b == 0. => {
                if self.runtime.is_none() && !self.nonstop {
                    return Err(self.fail("division by zero"));
                }
                Ok(if a == 0. || a.is_nan() {
                    UNDF
                } else {
                    f64::INFINITY.copysign(a)
                })
            }
            Div => self.checked(a / b, &[a, b]),
            Pow => self.power(a, b),
            Eq | Ne => {
                // Equality in compile-time expressions has its own relative
                // comparison, and distinguishes NA from UNDF.
                let same = a == b
                    || a.is_nan() && b.is_nan() && is_na(a) == is_na(b)
                    || (a - b).abs() / (1. + b.abs()) < 1e-12;
                Ok(flag(same == (op == Eq)))
            }
            When => Ok(if b == 0. { 0. } else { a }),
            _ if a.is_nan() => Ok(a),
            _ if b.is_nan() => Ok(b),
            Lt | Le | Gt | Ge => arithmetic::binary(op, a, b, self.line),
            And | Or | Imp | Eqv | Xor => {
                arithmetic::binary(op, flag(a != 0.), flag(b != 0.), self.line)
            }
            Lag | Lead | SignPow | Atan2 | Binomial | Data(_) | Smooth(_) => {
                Err(self.fail(format!("unexpected '{}'", op.text())))
            }
        }
    }

    fn power(&self, a: f64, b: f64) -> Result<f64> {
        if a == 0. && b < 0. {
            return Ok(f64::INFINITY);
        }
        let value = a.powf(b);
        if value.is_infinite() && a.is_finite() && b.is_finite() {
            return Err(self.fail("overflow"));
        }
        Ok(value)
    }

    fn function(&self, name: &str, args: &[f64]) -> Result<f64> {
        let arity = match name {
            "min" | "max" => 2..=999,
            "round" => 1..=2,
            "mod" | "power" | "uniform" => 2..=2,
            _ if let Some(n) = crate::calendar::arguments(name) => n..=n,
            "ifthen" => 3..=3,
            "abs" | "ceil" | "cos" | "exp" | "fact" | "floor" | "frac" | "log" | "log10"
            | "log2" | "logit" | "sign" | "sin" | "sqr" | "sqrt" | "tan" | "trunc" => 1..=1,
            _ => return Err(self.fail(format!("unsupported compile-time function '{name}'"))),
        };
        if !arity.contains(&args.len()) {
            return Err(self.fail(format!("{name}() got {} argument(s)", args.len())));
        }
        let a = args[0];
        if name == "ifthen" {
            return Ok(if a.is_nan() {
                a
            } else if a != 0. {
                args[1]
            } else {
                args[2]
            });
        }
        if let Some(&v) = args.iter().find(|x| x.is_nan()) {
            return Ok(v);
        }
        let value = match name {
            "min" => args.iter().copied().fold(a, f64::min),
            "max" => args.iter().copied().fold(a, f64::max),
            "mod" => {
                if args[1] == 0. {
                    a
                } else {
                    a % args[1]
                }
            }
            "power" if args[1].is_finite() && args[1].fract() != 0. => UNDF,
            "power" => return self.power(a, args[1]),
            "uniform" => self.source.uniform(a, args[1]),
            "abs" => a.abs(),
            "ceil" => a.ceil(),
            "floor" => a.floor(),
            "trunc" => a.trunc(),
            "frac" => a.fract(),
            "sign" => {
                if a == 0. {
                    0.
                } else {
                    a.signum()
                }
            }
            "log" => a.ln(),
            "log10" => a.log10(),
            "log2" => a.log2(),
            "logit" => (a / (1. - a)).ln(),
            "cos" => a.cos(),
            "sin" => a.sin(),
            "tan" => a.tan(),
            "sqr" => a * a,
            "sqrt" => a.sqrt(),
            "exp" => {
                // Unlike arithmetic overflow in $eval, overflow in
                // the exponential itself is a compile-time error.
                let result = a.exp();
                if a.is_finite() && result.is_infinite() {
                    return Err(self.fail("overflow"));
                }
                result
            }
            "round" => {
                let scale = 10_f64.powf(args.get(1).copied().unwrap_or(0.).trunc());
                if (a * scale).is_infinite() {
                    a
                } else {
                    (a * scale).round() / scale
                }
            }
            "fact" if !(0. ..=166.).contains(&a) || a.fract() != 0. => {
                if self.nonstop {
                    return Ok(UNDF);
                }
                if a > 166. {
                    return Err(self.fail("overflow"));
                }
                return Err(self.fail(format!(
                    "fact() needs a whole number that is not negative, not {}",
                    format_number(a)
                )));
            }
            "fact" => factorial(a as u32),
            _ if crate::calendar::arguments(name).is_some() => {
                return crate::calendar::evaluate(name, args, self.line);
            }
            _ => unreachable!(),
        };
        if args.contains(&0.) {
            Ok(value)
        } else {
            self.checked(value, args)
        }
    }
}

fn factorial(n: u32) -> f64 {
    // Carry the rounding residual to approximate one conversion of n! to f64.
    let mut product: f64 = 1.;
    let mut low = 0.;
    for i in 2..=n {
        let x = f64::from(i);
        let next = product * x;
        low = low * x + product.mul_add(x, -next);
        product = next;
    }
    product + low
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::{Value, json};

    fn evaluate(text: &str) -> Value {
        run(&Job {
            source: text.into(),
            ..Default::default()
        })
    }

    #[test]
    fn directive_overflow_is_reported_at_the_directive() {
        for expr in ["min(1,1e400)", "exp(1000)", "1e308*10", "-1e308 - 1e308"] {
            let out = evaluate(&format!("\n$eval n {expr}\nscalar v / %n% /;"));
            let e = &out["error"];
            assert_eq!(e["kind"], "LexError", "{expr}: {out}");
            assert_eq!(e["line"], 2);
            assert_eq!(e["col"], 1);
            assert_eq!(
                e["message"],
                format!("Invalid compile-time expression '{expr}': overflow")
            );
        }
        let out = evaluate("$eval n 1e308/1e308\nscalar v / %n% /;");
        assert!(out["state"].is_object(), "{out}");
    }

    #[test]
    fn malformed_operands_are_reported_in_their_expression_context() {
        for (text, why) in [
            (
                "1 + %x% + 2",
                "expected a number, function or '(' at '%x% + 2'",
            ),
            ("abs(2+)", "expected a number, function or '(' at ')'"),
            ("2 +", "expected a number, function or '(' at ''"),
            ("(3+4", "missing ')'"),
            (
                "1 + %ébcdefghijklmnopqrstuv",
                "expected a number, function or '(' at '%ébcdefghijklmnopqrs'",
            ),
        ] {
            let v = evaluate(&format!("\n$eval n {text}"));
            let error = &v["error"];
            assert_eq!(error["kind"], "LexError", "{v}");
            assert_eq!(error["line"], 2);
            assert_eq!(error["col"], 1);
            assert_eq!(
                error["message"],
                format!("Invalid compile-time expression '{text}': {why}")
            );
        }
        let v = evaluate("scalar a /[1+%x%]/;");
        assert_eq!(v["error"]["kind"], "ParseError");
        assert_eq!(v["error"]["col"], 0);
        assert_eq!(
            v["error"]["message"],
            "Invalid constant expression '[1+%x%]': expected a number, function or '(' at '%x%'"
        );
    }

    #[test]
    fn extended_results_in_brackets_depend_on_the_data_switch() {
        for (expr, expected) in [
            ("0/0", "UNDF"),
            ("5/0", "INF"),
            ("not undf", "UNDF"),
            ("1e200*1e200", "INF"),
            ("power(3,1.5)", "UNDF"),
            ("ifthen(undf,1,2)", "UNDF"),
            ("ceil(-inf)", "-INF"),
            ("fact(167)", "UNDF"),
            ("na", "NA"),
            ("eps", "EPS"),
        ] {
            let v = evaluate(&format!("$onUNDF\nscalar q /[{expr}]/;"));
            assert_eq!(
                v["state"]["params"]["q"]["records"],
                json!([[[], expected]]),
                "{expr}: {v}"
            );
        }
        for (expr, reason) in [
            ("1/0 > 2", "division by zero"),
            ("inf-inf", "only be after $onUNDF"),
            ("max(3)", "max() got 1 argument(s)"),
            ("fact(3.5)", "needs a whole number"),
            ("uniform(0,1)", "random numbers"),
            ("p*2", "unknown name 'p'"),
        ] {
            let v = evaluate(&format!("scalar p /3/;\nscalar q /[{expr}]/;"));
            assert_eq!(v["error"]["line"], 2, "{v}");
            assert_eq!(v["error"]["kind"], "ParseError");
            assert!(
                v["error"]["message"].as_str().unwrap().contains(reason),
                "{v}"
            );
        }
    }

    #[test]
    fn expressions_use_compile_time_comparisons_and_function_rules() {
        let v = evaluate(
            "$onUNDF\n$eval k (na <> undf)\nscalar n /%k%/, a /[0.1+0.2 == 0.3]/, b /[not (na != na)]/, c /[fact(4)]/, d /[logit(0.75)]/;",
        );
        let p = &v["state"]["params"];
        for key in ["n", "a", "b"] {
            assert_eq!(p[key]["records"], json!([[[], 1.]]), "{v}");
        }
        assert_eq!(p["c"]["records"], json!([[[], 24.]]));
        assert_eq!(p["d"]["records"][0][1], 3_f64.ln());
        let v = evaluate("$ifE 0/0 $abort");
        assert_eq!(v["error"]["kind"], "LexError");
        assert_eq!(
            v["error"]["message"],
            "The value of the condition '0/0 $abort' is undefined"
        );
    }

    #[test]
    fn directive_draws_are_per_job_and_separate_from_runtime() {
        let source = "$eval a uniform(2,3)\n$eval b uniform(2,3)\n$eval c sameas('YES',yes)+sameas(1,'1')+sameas(u,v)\nscalars a /%a%/, b /%b%/, c /%c%/, r; r=uniform(2,3);";
        let v = evaluate(source);
        let p = &v["state"]["params"];
        assert_eq!(p["a"]["records"], json!([[[], 2.36715082327839]]), "{v}");
        assert_eq!(p["b"]["records"], json!([[[], 2.21565873891392]]));
        assert_eq!(p["c"]["records"], json!([[[], 2.]]));
        assert_eq!(
            p["r"]["records"],
            evaluate("scalar r; r=uniform(2,3);")["state"]["params"]["r"]["records"]
        );
        assert_eq!(p, &evaluate(source)["state"]["params"]);
    }
}
