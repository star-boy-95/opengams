//! Pointwise scaling of sparse levels. Walk stored keys in the same order
//! as a dense numeric assignment. The ordinary field assignment still evaluates
//! the right-hand side, validates each value and stages the writes.
use super::segment::compatible;
use crate::arithmetic::Op;
use crate::ast::{Expr, Id, Key, Reference};
use crate::error::Result;
use crate::fields::LEVEL;
use crate::index::Domain;
use crate::runtime::{Env, MAX_ASSIGNMENT_RECORDS, Runtime};
use std::collections::BTreeMap;

impl Domain {
    fn scaled_levels<'a>(
        &self,
        rt: &'a Runtime<'_>,
        target: &Reference,
        value: Id,
    ) -> Option<&'a BTreeMap<Key, f64>> {
        if target.attr != "l"
            || self.axes.is_empty()
            || !self.filters.is_empty()
            || target.args.len() != self.axes.len()
        {
            return None;
        }
        let Expr::Binary(Op::Mul, a, b) = rt.program.exprs[value].expr else {
            return None;
        };
        let (Expr::Ref(previous), Expr::Ref(factor)) =
            (&rt.program.exprs[a].expr, &rt.program.exprs[b].expr)
        else {
            return None;
        };
        if previous.name != target.name
            || previous.attr != "l"
            || previous.args.len() != self.axes.len()
            || !factor.args.is_empty()
            || !factor.attr.is_empty()
        {
            return None;
        }
        // An omitted positive zero remains positive zero even for EPS or
        // a negative multiplier. A nonfinite factor could fail there.
        let field = rt.vars.get(&target.name)?;
        let scalar = rt.params.get(&factor.name)?;
        if field.defaults[LEVEL].to_bits() != 0
            || field.domain.len() != self.axes.len()
            || !scalar.domain.is_empty()
            || !scalar.get(&[]).is_finite()
        {
            return None;
        }
        let size = self.visits(rt, &[]);
        let levels = &field.values[LEVEL];
        // Do not change the dense assignment's record limit or scan a
        // large table for an update over a small subset.
        if !(17..=MAX_ASSIGNMENT_RECORDS).contains(&size) || levels.len().saturating_mul(2) >= size
        {
            return None;
        }
        for (slot, axis) in self.axes.iter().enumerate() {
            let direct = |id: Id| {
                matches!(
                    &rt.program.exprs[id].expr,
                    Expr::Ref(r) if &r.name == axis && r.args.is_empty() && r.attr.is_empty()
                )
            };
            if !direct(target.args[slot])
                || !direct(previous.args[slot])
                || rt.set(axis)?.dim != 1
                || !compatible(rt, axis, &field.domain[slot], &Env::default())
            {
                return None;
            }
        }
        Some(levels)
    }

    pub(crate) fn walk_field(
        &self,
        rt: &Runtime<'_>,
        env: &Env,
        target: &Reference,
        value: Id,
        visit: &mut dyn FnMut(&Env) -> Result<()>,
    ) -> Result<()> {
        let Some(levels) = self.scaled_levels(rt, target, value) else {
            return self.walk_assignment(rt, env, false, visit);
        };
        // Only direct reads are eligible. No guard or computed index can
        // collect another solve and introduce records during this walk.
        let mut frame = env.clone();
        for axis in &self.axes {
            frame.bind(axis, Vec::with_capacity(1), false);
        }
        // Explicit solver zeroes still need a write to remove the record.
        let update = |key: &Key| -> Result<()> {
            if self.bind_tuple(rt, 0, key, &mut frame) {
                visit(&frame)?;
            }
            Ok(())
        };
        let mut keys = levels.keys().filter(|key| key.len() == self.axes.len());
        if let Some(order) = self.assignment_order(rt) {
            let mut keys: Vec<_> = keys.collect();
            keys.sort_unstable_by(|a, b| {
                order.iter().map(|&j| a[j]).cmp(order.iter().map(|&j| b[j]))
            });
            keys.into_iter().try_for_each(update)
        } else {
            keys.try_for_each(update)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, arithmetic::EPS, ast::Statement, run};
    use serde_json::json;

    fn job(source: &str) -> Job {
        Job {
            source: source.into(),
            ..Job::default()
        }
    }

    #[test]
    fn sparse_and_dense_level_writes_report_the_same_first_overflow() {
        for n in [3, 10] {
            let out = run(&job(&format!(
                "set i /n1*n{n}/, s(i) /n1,n2/; alias(i,j); variable x(i,j); scalar f /1e110/;
                 x.l('n1','n2')=1e200; x.l('n2','n1')=-1e200;
                 x.l(i,s)=x.l(i,s)*f;"
            )));
            assert_eq!(
                out["error"]["message"], "Overflow in -1e+200 * 1e+110",
                "{out}"
            );
        }
    }

    #[test]
    fn scaling_visits_explicit_zeroes_in_order_and_keeps_excluded_keys() {
        let job = job("set i /n1*n10/, a(i) /n1*n8/; alias(i,j);
            variable x(i,j); scalar factor /-2/;
            x.l(a,j)=x.l(a,j)*factor;");
        let source = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&source).unwrap();
        let mut rt = Runtime::new(&program, &source, &job.options);
        rt.install_declarations().unwrap();
        let Some(Statement::Assign { target, value, .. }) = program.statements.last() else {
            panic!("expected an assignment")
        };
        let env = Env::new();
        let plan = Domain::build(&rt, &target.args, &env, false, target.line).unwrap();
        let id = |s| rt.labels.find(s).unwrap();
        let zero = vec![id("n1"), id("n2")];
        let normal = vec![id("n2"), id("n1")];
        let special = vec![id("n3"), id("n4")];
        let outside = vec![id("n9"), id("n3")];
        let levels = &mut rt.vars.get_mut("x").unwrap().values[LEVEL];
        levels.insert(outside.clone(), f64::INFINITY);
        levels.insert(special.clone(), EPS);
        levels.insert(normal.clone(), -7.);
        levels.insert(zero.clone(), 0.);
        let mut keys = Vec::new();
        plan.walk_field(&rt, &env, target, *value, &mut |scope| {
            keys.push(rt.key(&target.args, scope)?.unwrap());
            Ok(())
        })
        .unwrap();
        assert_eq!(keys, [zero.clone(), normal.clone(), special.clone()]);
        rt.assign_field(target, None, *value, &env).unwrap();
        let levels = &rt.vars["x"].values[LEVEL];
        assert!(!levels.contains_key(&zero));
        assert_eq!(levels[&normal], 14.);
        assert_eq!(levels[&special].to_bits(), EPS.to_bits());
        assert_eq!(levels[&outside], f64::INFINITY);

        // A blanket EPS default changes which records are implicit.
        // Scaling by zero must now write every positive zero explicitly.
        rt.vars.get_mut("x").unwrap().defaults[LEVEL] = EPS;
        rt.params.get_mut("factor").unwrap().set(Vec::new(), 0.);
        rt.assign_field(target, None, *value, &env).unwrap();
        let levels = &rt.vars["x"].values[LEVEL];
        assert_eq!(levels.len(), 81);
        assert_eq!(levels[&zero].to_bits(), 0);
        assert_eq!(levels[&outside], f64::INFINITY);
    }

    #[test]
    fn shrinking_subsets_and_a_zero_multiplier_use_current_membership() {
        let out = run(&job("set i /n1*n10/, a(i) /n1*n8/; alias(i,j);
             variable x(i,j); scalar factor /0/;
             x.l('n1','n2')=inf; x.l('n2','n3')=eps; x.l('n3','n4')=-8;
             a('n1')=no; x.l(a,j)=x.l(a,j)*factor;"));
        assert_eq!(
            out["state"]["vars"]["x"]["level"],
            json!([[["n1", "n2"], "INF"]]),
            "{out}"
        );
    }

    #[test]
    fn neither_implicit_nor_explicit_zero_times_infinity_is_omitted() {
        for (x, factor) in [("0", "inf"), ("inf", "0")] {
            let out = run(&job(&format!(
                "set i /n1*n10/; alias(i,j); variable x(i,j); scalar f /{factor}/;
                 x.l('n3','n4')={x};
                 x.l(i,j)=x.l(i,j)*f;"
            )));
            assert_eq!(out["error"]["line"], 3, "{out}");
            assert_eq!(
                out["error"]["message"], "Undefined multiplication of zero and infinity",
                "{out}"
            );
        }
    }

    #[test]
    fn a_mask_still_runs_on_an_empty_level_table() {
        let out = run(&job(
            "set i /n1*n10/; alias(i,j); variable x(i,j); scalar f /3/,first,second;
             parameter probe(i,j); x.l(i,j)=0; execseed=17;
             x.l(i,j)$(uniform(0,1)>0.5)=x.l(i,j)*f;
             first=uniform(0,1); execseed=17; probe(i,j)=uniform(0,1); second=uniform(0,1);",
        ));
        let p = &out["state"]["params"];
        assert!(p["first"]["records"][0][1].is_number(), "{out}");
        assert_eq!(p["first"], p["second"], "{out}");
        let out = run(&job(
            "set i /n1*n10/; alias(i,j); variable x(i,j); scalar f /3/;
             x.l(i,j)=0; x.l(i,j)$(1/0)=x.l(i,j)*f;",
        ));
        assert_eq!(out["error"]["message"], "Division by zero", "{out}");
    }

    #[test]
    fn skipping_implicit_rows_requires_a_valid_key_and_an_admissible_size() {
        for source in [
            "set i /n1*n2300/; alias(i,j); variable x(i,j); scalar f /2/;
             x.l(i,j)=x.l(i,j)*f;",
            "set i /n1*n24/; alias(i,j); variable x(i,j); scalar f /2/;
             x.l(i)=x.l(i)*f;",
            "set i /n1*n24/, a(i) /n1*n8/; alias(i,j); variable x(a,j); scalar f /2/;
             x.l(i,j)=x.l(i,j)*f;",
        ] {
            // Bypass the earlier static diagnostics to check the plan itself.
            let job = job(source);
            let source = crate::source::preprocess(&job).unwrap();
            let program = crate::parser::parse(&source).unwrap();
            let mut rt = Runtime::new(&program, &source, &job.options);
            rt.install_declarations().unwrap();
            let Some(Statement::Assign { target, value, .. }) = program.statements.last() else {
                panic!("expected an assignment")
            };
            let plan =
                Domain::build(&rt, &target.args, &Env::default(), false, target.line).unwrap();
            assert!(plan.scaled_levels(&rt, target, *value).is_none());
        }
    }

    #[test]
    fn a_different_key_is_not_a_pointwise_update() {
        let out = run(&job(
            "set i /n1*n10/; alias(i,j); variable x(i,j); scalar f /-2/;
             x.l('n1','n2')=3; x.l(i,j)=x.l(j,i)*f;",
        ));
        assert_eq!(
            out["state"]["vars"]["x"]["level"],
            json!([[["n2", "n1"], -6.]]),
            "{out}"
        );
    }
}
