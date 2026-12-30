//! Statement control flow. Each nested block has a local index environment,
//! while symbol writes take effect immediately for the next iteration.
use super::{Env, Runtime};
use crate::ast::{Control, Expr, Id, Key, Loop, Statement};
use crate::error::{Diagnostic, Result};
use crate::index::Domain;
use crate::index::join::{MAX_VISITS, too_dense};
use crate::proof::decimal;
use crate::rational::Q;
use num_traits::ToPrimitive;

#[derive(Clone, Copy, Debug)]
pub(super) enum Transfer {
    Stop,
    // Zero is continue. Positive levels unwind that many nested loops.
    Jump(usize, usize),
}

fn limit_text(value: f64) -> String {
    let rounded = format!("{value:.5e}");
    let Some((mantissa, exponent)) = rounded.split_once('e') else {
        return rounded;
    };
    let power = exponent.parse::<i32>().unwrap_or_default();
    if (-4..6).contains(&power) {
        rounded.parse::<f64>().unwrap_or(value).to_string()
    } else {
        let digits = mantissa.trim_end_matches('0').trim_end_matches('.');
        format!("{digits}e{power:+03}")
    }
}

impl Runtime<'_> {
    pub(super) fn control(&mut self, line: usize, c: &Control, env: &mut Env) -> Result<()> {
        match c {
            Control::If {
                branches,
                otherwise,
            } => {
                for (test, body) in branches {
                    if self.holds(*test, env)? {
                        return self.block(body, env);
                    }
                }
                self.block(otherwise, env)
            }
            Control::Iterate(kind, body) => self.iterate(line, kind, body, env),
            Control::Jump { levels, conditions } => {
                if self.all(conditions, env)? {
                    self.transfer = Some(Transfer::Jump(*levels, line));
                }
                Ok(())
            }
            Control::Abort {
                normal,
                conditions,
                message,
                items,
            } => {
                if self.options.check_only && !self.solves.is_empty()
                    || !self.all(conditions, env)?
                {
                    return Ok(());
                }
                let mut words = Vec::new();
                let mut names = Vec::new();
                if let Some(id) = message
                    && let Expr::Text(s) = &self.program.exprs[*id].expr
                {
                    words.push(s.as_str());
                    if *normal && !s.is_empty() {
                        self.displays.push(super::display::message(line, s));
                    }
                }
                self.display_items(line, items, env)?;
                for &id in items {
                    match &self.program.exprs[id].expr {
                        Expr::Text(s) => words.push(s.as_str()),
                        Expr::Ref(r) => names.push(r.name.as_str()),
                        _ => {}
                    }
                }
                let message = words.join(" ");
                let message = message.trim();
                if *normal {
                    if !message.is_empty() {
                        self.log.push(format!("abort.noError: {message}"));
                    }
                    self.transfer = Some(Transfer::Stop);
                    return Ok(());
                }
                let msg = if message.is_empty() {
                    "condition triggered"
                } else {
                    message
                };
                let suffix = if names.is_empty() {
                    String::new()
                } else {
                    format!(" ({})", names.join(", "))
                };
                Err(Diagnostic::eval(line, format!("Aborted: {msg}{suffix}")))
            }
        }
    }

    fn all(&self, conditions: &[Id], env: &Env) -> Result<bool> {
        for &id in conditions {
            if !self.holds(id, env)? {
                return Ok(false);
            }
        }
        Ok(true)
    }
    fn block(&mut self, body: &[Statement], env: &mut Env) -> Result<()> {
        for stmt in body {
            self.execute(stmt, env)?;
            if self.transfer.is_some() {
                break;
            }
        }
        Ok(())
    }

    fn pass(&mut self, line: usize, body: &[Statement], env: &mut Env) -> Result<bool> {
        self.passes += 1;
        if let Some(max) = self.options.max_passes
            && self.passes > max
        {
            let mut shown = max.to_string();
            let digits = shown.len();
            for offset in (3..digits).step_by(3) {
                shown.insert(digits - offset, ',');
            }
            return Err(Diagnostic::eval(
                body.first().map_or(0, Statement::line),
                format!("the loops of the program exceed the limit of {shown} passes"),
            ));
        }
        if self.passes > 50_000_000 {
            return Err(Diagnostic::gap(line, "loop pass limit"));
        }
        self.block(body, env)?;
        match self.transfer.take() {
            None | Some(Transfer::Jump(0, _)) => Ok(true),
            Some(Transfer::Jump(1, _)) => Ok(false),
            Some(Transfer::Jump(n, origin)) => {
                self.transfer = Some(Transfer::Jump(n - 1, origin));
                Ok(false)
            }
            Some(Transfer::Stop) => {
                self.transfer = Some(Transfer::Stop);
                Ok(false)
            }
        }
    }

    fn iterate(
        &mut self,
        line: usize,
        kind: &Loop,
        body: &[Statement],
        env: &mut Env,
    ) -> Result<()> {
        let limit = self
            .settings
            .get("forlim")
            .copied()
            .or_else(|| {
                self.options
                    .gams_args
                    .as_ref()?
                    .iter()
                    .find_map(|(key, value)| {
                        // A double dash introduces a preprocessor definition.
                        if !key
                            .strip_prefix('-')
                            .unwrap_or(key)
                            .eq_ignore_ascii_case("forlim")
                        {
                            return None;
                        }
                        value.trim().parse::<f64>().ok().filter(|x| *x >= 0.)
                    })
            })
            .unwrap_or(f64::INFINITY);
        // A call option may be fractional. Repeat compares the number of
        // completed passes, while for and while compare the next pass.
        let passes = if matches!(kind, Loop::Repeat(_)) {
            limit.ceil()
        } else {
            limit.floor()
        };
        let check = |word: &str, n: usize| {
            if n as f64 >= passes {
                let limit = limit_text(limit);
                Err(Diagnostic::eval(
                    line,
                    format!(
                        "{word} loop exceeded maximum iteration limit ({limit}), see option forLim"
                    ),
                ))
            } else {
                Ok(())
            }
        };
        let mut n = 0usize;
        match kind {
            Loop::Domain(id) => {
                self.check_loop(*id, env, line)?;
                let domain = Domain::build(self, &[*id], env, true, line)?;
                let mut scope = env.clone();
                let mut checked = false;
                let mut size = 1usize;
                let mut values = Vec::new();
                for axis in &domain.axes {
                    let set = self
                        .set(axis)
                        .ok_or_else(|| Diagnostic::gap(line, "loop set"))?;
                    size = size.saturating_mul(set.elements.len());
                    scope.bind(axis, Vec::with_capacity(set.dim), false);
                    values.push(set.elements.keys().cloned().collect::<Vec<Key>>());
                }
                if size > 16
                    && let Some(name) = domain.live_guard(self, env).map(str::to_owned)
                {
                    use std::ops::Bound::{Excluded, Unbounded};
                    let mut previous: Option<Key> = None;
                    loop {
                        let set = self
                            .set(&name)
                            .ok_or_else(|| Diagnostic::gap(line, "missing loop guard"))?;
                        let lower = previous.as_ref().map_or(Unbounded, Excluded);
                        let Some((key, _)) =
                            set.elements.range::<Key, _>((lower, Unbounded)).next()
                        else {
                            break;
                        };
                        if key.len() != domain.axes.len() {
                            return Err(Diagnostic::gap(line, "loop guard dimension changed"));
                        }
                        previous = Some(key.clone());
                        if !values.iter().zip(key).all(|(keys, &x)| {
                            keys.binary_search_by(|k| k.as_slice().cmp(&[x])).is_ok()
                        }) {
                            continue;
                        }
                        for (axis, &x) in domain.axes.iter().zip(key) {
                            scope.bind(axis, vec![x], false);
                        }
                        if !std::mem::replace(&mut checked, true) {
                            self.check_loop_conditions(&domain, env)?;
                        }
                        if domain.accepts(self, &mut scope)?
                            && !self.pass(line, body, &mut scope)?
                        {
                            break;
                        }
                    }
                    return Ok(());
                }
                // The sets of the condition choose the tuples in advance.
                // One that they left out can only be due after a change.
                let chosen = if size > 16 {
                    domain.chosen(self, env)?
                } else {
                    None
                };
                let mut last = None;
                if let Some(chosen) = chosen {
                    for tuple in chosen.tuples() {
                        for (axis, key) in domain.axes.iter().zip(chosen.split(tuple)) {
                            if let Some(slot) = scope.get_mut(axis) {
                                slot.clear();
                                slot.extend_from_slice(key);
                            }
                        }
                        if !std::mem::replace(&mut checked, true) {
                            self.check_loop_conditions(&domain, env)?;
                        }
                        if domain.accepts(self, &mut scope)?
                            && !self.pass(line, body, &mut scope)?
                        {
                            return Ok(());
                        }
                        if chosen.changed(self) {
                            last = Some(tuple.to_vec());
                            break;
                        }
                    }
                    if last.is_none() {
                        return Ok(());
                    }
                }
                if size > MAX_VISITS {
                    return Err(too_dense(line, size));
                }
                if size == 0 {
                    return Ok(());
                }
                // Go on behind the last tuple, or start with the first one.
                let mut positions = vec![0; domain.axes.len()];
                let mut skip = false;
                if let Some(last) = last {
                    let mut start = 0;
                    for (at, keys) in positions.iter_mut().zip(&values) {
                        let end = start + keys.first().map_or(1, Vec::len);
                        let place = keys.binary_search_by(|k| k.as_slice().cmp(&last[start..end]));
                        *at = place.unwrap_or_else(|n| n);
                        start = end;
                    }
                    skip = true;
                }
                loop {
                    if !std::mem::take(&mut skip) {
                        for (n, axis) in domain.axes.iter().enumerate() {
                            if let Some(slot) = scope.get_mut(axis) {
                                slot.clone_from(&values[n][positions[n]]);
                            }
                        }
                        if !std::mem::replace(&mut checked, true) {
                            self.check_loop_conditions(&domain, env)?;
                        }
                        if domain.accepts(self, &mut scope)?
                            && !self.pass(line, body, &mut scope)?
                        {
                            break;
                        }
                    }
                    let mut more = false;
                    for (n, k) in positions.iter_mut().enumerate().rev() {
                        *k += 1;
                        if *k < values[n].len() {
                            more = true;
                            break;
                        }
                        *k = 0;
                    }
                    if !more {
                        break;
                    }
                }
            }
            Loop::While(cond) => {
                while self.holds(*cond, env)? {
                    check("while", n)?;
                    n += 1;
                    if !self.pass(line, body, env)? {
                        break;
                    }
                }
            }
            Loop::Repeat(cond) => loop {
                check("repeat", n)?;
                n += 1;
                if !self.pass(line, body, env)? || self.holds(*cond, env)? {
                    break;
                }
            },
            Loop::For {
                name,
                start,
                end,
                step,
                down,
            } => {
                if !self.params.get(name).is_some_and(|p| p.domain.is_empty()) {
                    return Err(Diagnostic::eval(
                        line,
                        format!("for-loop control variable '{name}' must be a scalar parameter"),
                    ));
                }
                let start = self.number(*start, env)?;
                let end = self.number(*end, env)?;
                let by = match step {
                    Some(id) => self.number(*id, env)?,
                    None => 1.,
                };
                if !start.is_finite() || !end.is_finite() || !by.is_finite() {
                    return Err(Diagnostic::eval(
                        line,
                        "Non-finite bound or step in for(...) statement",
                    ));
                }
                if by <= 0. {
                    return Err(Diagnostic::eval(
                        line,
                        format!("for(...) 'by' step must be positive, got {by:?}"),
                    ));
                }
                let [mut x, end, step] = progression([start, end, if *down { -by } else { by }])
                    .ok_or_else(|| Diagnostic::gap(line, "for loop precision"))?;
                while if *down { x >= end } else { x <= end } {
                    check("for", n)?;
                    n += 1;
                    let current = x
                        .to_f64()
                        .ok_or_else(|| Diagnostic::gap(line, "for loop conversion"))?;
                    self.params
                        .get_mut(name)
                        .ok_or_else(|| Diagnostic::gap(line, "for variable"))?
                        .set(vec![], current);
                    if !self.pass(line, body, env)? {
                        break;
                    }
                    x += &step;
                }
            }
        }
        Ok(())
    }
}

/// Decimal steps reach an inclusive endpoint even when repeated floating
/// additions would miss it. Preserve a precisely divisible binary grid too.
fn progression(input: [f64; 3]) -> Option<[Q; 3]> {
    let [a, b, c] = input.map(Q::from_float);
    let stored = [a?, b?, c?];
    let mut numbers = stored.clone();
    let mut short = true;
    for (j, &v) in input.iter().enumerate() {
        if format!("{v:.15e}").parse::<f64>().ok() == Some(v) {
            numbers[j] = decimal(v)?;
        }
        short &= format!("{v:.14e}").parse::<f64>().ok() == Some(v);
    }
    let divides = |[a, b, c]: &[Q; 3]| ((b - a) / c).is_integer();
    if !short && !divides(&numbers) && divides(&stored) {
        return Some(stored);
    }
    Some(numbers)
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::{Value, json};
    fn check(text: &str) -> Value {
        run(&Job {
            source: text.into(),
            ..Job::default()
        })
    }
    #[test]
    fn scalar_conditions_evaluate_both_operands_of_and() {
        for control in [
            "if(C,x=1;);",
            "while(C,x=1;);",
            "repeat(x=x+1;until (C) or 1);",
        ] {
            let evaluate = |right: &str| {
                let stmt = control.replace('C', &format!("0 and {right}"));
                check(&format!(
                    "scalar x /0/,y; option forlim=2; {stmt} y=uniform(0,1);"
                ))
            };
            let out = evaluate("uniform(0,1)");
            assert_eq!(
                out["state"]["params"]["y"]["records"],
                json!([[[], 0.21565873891392207]]),
                "{control}: {out}"
            );
            let out = evaluate("(1/0)");
            assert_eq!(
                out["error"]["message"], "Division by zero",
                "{control}: {out}"
            );
        }
    }

    #[test]
    fn loop_rechecks_conditions_and_understands_continue() {
        let v = check(
            "set i /a,b,c,d/; scalar n /0/; loop(i$(n<2),continue$(ord(i)=2);n=n+1;);display n;",
        );
        assert_eq!(v["state"]["displays"][0]["data"], 2., "{v}");
    }
    #[test]
    fn exact_decimal_range_and_nested_exit() {
        let v = check(
            "scalars k,n /0/;for(k=0 to 1 by 0.1,n=n+1;);repeat(n=n+1;while(1,break 2;);until 0); display n,k;",
        );
        assert_eq!(v["state"]["displays"][0]["data"], 12., "{v}");
        assert_eq!(v["state"]["displays"][1]["data"], 1.);
    }
    #[test]
    fn end_keyword_and_abort() {
        let v = check(
            "$onend\nscalar q /1/; while q<4 do q=q+1; endwhile; if q=4 then abort.noerror 'ok',q; else abort 'failed'; endif;q=42;",
        );
        assert_eq!(v["state"]["log"], json!(["abort.noError: ok"]), "{v}");
        assert_eq!(v["state"]["params"]["q"]["records"], json!([[[], 4.]]));
    }
    #[test]
    fn limited_repetition() {
        let v = check("option forlim=2; repeat until 0;");
        assert_eq!(
            v["error"]["message"],
            "repeat loop exceeded maximum iteration limit (2), see option forLim",
            "{v}"
        );
    }
    #[test]
    fn call_option_limits_loops_but_not_set_traversal() {
        for (command, passes) in [
            ("while(n<4, n=n+1; display n;);", 2),
            ("for(k=1 to 4, n=n+1; display n;);", 2),
            ("repeat(n=n+1; display n; until n>=4);", 3),
            ("loop(i, n=n+1; display n;);", 4),
            ("option forlim=5; while(n<4, n=n+1; display n;);", 4),
        ] {
            let mut job = Job {
                source: format!("set i /a*d/; scalar n /0/,k; {command}"),
                ..Job::default()
            };
            job.options.gams_args = Some(
                [
                    ("--forlim".into(), "1".into()),
                    ("-forLim".into(), "2.5".into()),
                ]
                .into(),
            );
            let v = run(&job);
            let result = if passes == 4 {
                &v["state"]
            } else {
                assert!(
                    v["error"]["message"]
                        .as_str()
                        .is_some_and(|s| s.contains("(2.5), see option forLim")),
                    "{v}"
                );
                &v
            };
            assert_eq!(
                result["displays"].as_array().map(Vec::len),
                Some(passes),
                "{v}"
            );
        }
    }
    #[test]
    fn host_pass_budget_is_shared_by_nested_loops() {
        let mut job = Job {
            source: "scalar n /0/; option forlim=1000000; while(1,repeat(\n n=n+1;until 1););"
                .into(),
            ..Job::default()
        };
        job.options.max_passes = Some(1001);
        let v = run(&job);
        assert_eq!(v["error"]["line"], 2, "{v}");
        assert_eq!(
            v["error"]["message"],
            "the loops of the program exceed the limit of 1,001 passes"
        );
    }
}
