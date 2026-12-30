//! Resolve tables and key positions once for sums and set counts in
//! indexed assignments. The target key supplies the outer labels. The
//! ordinary assignment walk still checks the target and stages writes.
mod guard;
use super::{rows, segment::compatible};
use crate::arithmetic::{self, Op, flag, truth};
use crate::ast::{Expr, Id, Key, Label, Reference};
use crate::error::{Diagnostic, Result};
use crate::index::{Domain, MAX_VISITS};
use crate::runtime::{Env, Runtime};
use crate::store::{Parameter, Set};

enum Table<'a> {
    Set(&'a Set),
    Parameter(&'a Parameter),
}

struct Read<'a> {
    table: Table<'a>,
    key: Key,
    // Source key slot and corresponding target key slot.
    fill: Vec<(usize, usize)>,
    axis: Option<usize>,
}

impl<'a> Read<'a> {
    fn prepare(
        rt: &'a Runtime<'_>,
        id: Id,
        scope: &Env,
        outer: &[Option<&str>],
        axis: Option<&str>,
        filters: &[Id],
    ) -> Option<Self> {
        let Expr::Ref(r) = &rt.program.exprs[id].expr else {
            return None;
        };
        let (table, domain) = if let Some(set) = rt.set(&r.name) {
            (Table::Set(set), &set.domain)
        } else {
            let p = rt.params.get(&r.name)?;
            (Table::Parameter(p), &p.domain)
        };
        if !r.attr.is_empty() || r.args.is_empty() || r.args.len() != domain.len() {
            return None;
        }
        let mut input = Self {
            table,
            key: vec![0; domain.len()],
            fill: Vec::new(),
            axis: None,
        };
        for (slot, (&arg, d)) in r.args.iter().zip(domain).enumerate() {
            let label = match &rt.program.exprs[arg].expr {
                Expr::Text(s) => rt.labels.find(s)?,
                Expr::Ref(x) if x.args.is_empty() && x.attr.is_empty() => {
                    // Verify *all* values of each moving index, not just
                    // the one bound at the first visit to the statement.
                    if Some(x.name.as_str()) == axis {
                        if input.axis.replace(slot).is_some()
                            || !compatible(rt, &x.name, d, &Env::default())
                        {
                            return None;
                        }
                        continue;
                    }
                    if let Some(from) = outer.iter().position(|&n| n == Some(x.name.as_str())) {
                        if !compatible(rt, &x.name, d, &Env::default()) {
                            return None;
                        }
                        input.fill.push((slot, from));
                        continue;
                    }
                    // A nonempty singleton also supplies a fixed label,
                    // unless the walk binds that name to a relation tuple.
                    if !scope.controls(&x.name)
                        && (scope.contains_key(&x.name)
                            || filters.iter().any(|&id| {
                                matches!(&rt.program.exprs[id].expr, Expr::Ref(r) if r.name == x.name)
                            }))
                    {
                        return None;
                    }
                    let &[id] = rt.bound(x, scope).ok().flatten()?.as_slice() else {
                        return None;
                    };
                    id
                }
                _ => return None,
            };
            if rt.root(d) != "*" {
                let parent = rt.set(d)?;
                if parent.dim != 1 || !parent.elements.contains_key(&[label][..]) {
                    return None;
                }
            }
            input.key[slot] = label;
        }
        Some(input)
    }
    fn bind(&mut self, target: &[Label]) {
        for &(slot, from) in &self.fill {
            self.key[slot] = target[from];
        }
    }

    fn value(&mut self, label: Label) -> f64 {
        if let Some(slot) = self.axis {
            self.key[slot] = label;
        }
        self.current()
    }

    fn current(&self) -> f64 {
        match self.table {
            Table::Set(s) => flag(s.elements.contains_key(&self.key)),
            Table::Parameter(p) => p.get(&self.key),
        }
    }

    fn candidates(&self) -> Option<Box<dyn Iterator<Item = Label> + 'a>> {
        let slot = self.axis?;
        let mut fixed = self.key.clone();
        fixed.remove(slot);
        let suffix = slot == fixed.len();
        match self.table {
            Table::Set(s) if suffix => Some(rows(&s.elements, fixed)),
            Table::Parameter(p) if suffix => Some(rows(&p.values, fixed)),
            Table::Set(s) => s.reverse.remaining(&s.elements, slot, &fixed),
            Table::Parameter(p) => p.reverse.remaining(&p.values, slot, &fixed),
        }
    }
}

pub(crate) struct Sum<'a> {
    control: &'a Set,
    driver: Read<'a>,
    filter: Option<Read<'a>>,
    left: Read<'a>,
    right: Option<(Read<'a>, usize)>,
    line: usize,
}

impl Domain {
    pub(crate) fn prepare_sum<'a>(
        &self,
        rt: &'a Runtime<'_>,
        target: &Reference,
        body: Id,
        scope: &Env,
    ) -> Option<Sum<'a>> {
        let node = &rt.program.exprs[body];
        let Expr::Call(name, args) = &node.expr else {
            return None;
        };
        let &[domain, value] = args.as_slice() else {
            return None;
        };
        if name != "sum" || self.axes.is_empty() {
            return None;
        }
        let inner = Domain::build(rt, &[domain], scope, true, node.line).ok()?;
        let [axis] = inner.axes.as_slice() else {
            return None;
        };
        let control = rt.set(axis)?;
        if control.dim != 1
            || !(8..=MAX_VISITS).contains(&control.elements.len())
            || scope.contains_key(axis)
        {
            return None;
        }
        let [first, rest @ ..] = inner.filters.as_slice() else {
            return None;
        };
        // Match Runtime::key: y('fixed',arc(i,j),t) supplies four slots.
        // A bare tuple binding or a computed subscript still needs the
        // ordinary interpreter.
        let mut outer = Vec::new();
        let mut pending = target.args.iter().rev().copied().collect::<Vec<_>>();
        while let Some(arg) = pending.pop() {
            match &rt.program.exprs[arg].expr {
                Expr::Text(_) => outer.push(None),
                Expr::Ref(r)
                    if !r.args.is_empty() && r.attr.is_empty() && rt.set(&r.name).is_some() =>
                {
                    pending.extend(r.args.iter().rev().copied());
                }
                Expr::Ref(r)
                    if r.args.is_empty()
                        && r.attr.is_empty()
                        && rt.set(&r.name)?.dim == 1
                        && scope.get(&r.name)?.len() == 1
                        && scope.controls(&r.name) =>
                {
                    outer.push(Some(r.name.as_str()));
                }
                _ => return None,
            }
        }
        let read = |id| Read::prepare(rt, id, scope, &outer, Some(axis), &inner.filters);
        let driver = read(*first)?;
        driver.axis?;
        let filter = match rest {
            [] => None,
            [id] => Some(read(*id)?),
            _ => return None,
        };
        let (left, right) = match rt.program.exprs[value].expr {
            Expr::Binary(Op::Mul, a, b) => {
                (read(a)?, Some((read(b)?, rt.program.exprs[value].line)))
            }
            _ => (read(value)?, None),
        };
        Some(Sum {
            control,
            driver,
            filter,
            left,
            right,
            line: node.line,
        })
    }
}

impl Sum<'_> {
    pub(crate) fn evaluate(&mut self, target: &[Label]) -> Result<f64> {
        self.driver.bind(target);
        if let Some(guard) = &mut self.filter {
            guard.bind(target);
        }
        self.left.bind(target);
        if let Some((r, _)) = &mut self.right {
            r.bind(target);
        }
        let mut total = 0.;
        let mut add = |label| -> Result<()> {
            if let Some(test) = &mut self.filter
                && !truth(test.value(label))
            {
                return Ok(());
            }
            let mut term = self.left.value(label);
            if let Some((right, line)) = &mut self.right {
                term = arithmetic::binary(Op::Mul, term, right.value(label), *line)?;
            }
            total = arithmetic::binary(Op::Add, total, term, self.line)?;
            Ok(())
        };
        // Both the primary and secondary indexes yield labels in control
        // order. Intersect them with the current set, which may have shrunk.
        if let Some(labels) = self.driver.candidates() {
            for label in labels {
                if self.control.elements.contains_key(&[label][..])
                    && truth(self.driver.value(label))
                {
                    add(label)?;
                }
            }
        } else {
            for key in self.control.elements.keys() {
                let &[label] = key.as_slice() else {
                    return Err(Diagnostic::gap(1, "sparse index arity"));
                };
                if truth(self.driver.value(label)) {
                    add(label)?;
                }
            }
        }
        Ok(total)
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
    fn prepared_column_uses_label_order_and_current_control_membership() {
        let job = job("set i /a,b,c/, j /j1*j20/, keep(j) /j1*j19/;
             set arc(*,*,*) /a.j3.u,a.j1.u,a.j2.u,a.j20.u,a.other.u,b.j4.u,c.j1.u/;
             parameter x(*,*) /a.j1 1e16,a.j2 -1e16,a.j3 1,a.other 99,a.j20 14,b.j4 eps,c.j1 na/,
                       w(j) /j1 1,j2 1,j3 1,j4 2,j20 1/, y(i);
             y(i)=sum(arc(i,keep,'u')$w(keep),x(i,keep)*w(keep));");
        let out = run(&job);
        assert_eq!(
            out["state"]["params"]["y"]["records"],
            json!([[["a"], 1.], [["b"], "EPS"], [["c"], "NA"]]),
            "{out}"
        );

        let source = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&source).unwrap();
        let mut rt = Runtime::new(&program, &source, &job.options);
        rt.install_declarations().unwrap();
        let Some(Statement::Assign { target, value, .. }) = program.statements.last() else {
            panic!("expected an assignment")
        };
        let env = Env::new();
        let plan = Domain::build(&rt, &target.args, &env, false, target.line).unwrap();
        let mut prepared = None;
        plan.walk(&rt, &env, &mut |scope| {
            let sum = prepared
                .get_or_insert_with(|| plan.prepare_sum(&rt, target, *value, scope).unwrap());
            let key = rt.key(&target.args, scope)?.unwrap();
            assert_eq!(
                sum.evaluate(&key)?.to_bits(),
                rt.eval(*value, scope)?.to_bits()
            );
            Ok(())
        })
        .unwrap();
    }

    #[test]
    fn writes_are_staged_and_the_next_statement_sees_new_members() {
        let out = run(&job(
            "set i /i1*i20/; alias(i,j,k); set arc(i,j) /i1.i2,i2.i1/;
             parameter p(i,j) /i1.i1 7,i1.i2 11/, q(i,j);
             p(i,j)=sum(arc(k,j),p(i,k));
             arc('i2','i1')=no; arc('i1','i1')=yes;
             q(i,j)=sum(arc(k,j),p(i,k));",
        ));
        let p = &out["state"]["params"];
        assert_eq!(
            p["p"]["records"],
            json!([[["i1", "i1"], 11.], [["i1", "i2"], 7.]]),
            "{out}"
        );
        assert_eq!(
            p["q"]["records"],
            json!([[["i1", "i1"], 11.], [["i1", "i2"], 11.]]),
            "{out}"
        );
    }

    #[test]
    fn a_relation_in_the_target_expands_between_fixed_and_moving_slots() {
        let out = run(&job("set i /i1*i20/, t /u,v/; alias(i,j,k);
             set pair(i,j) /i1.i3,i2.i4/, next(j,k) /i3.i5,i4.i6/;
             parameter x(i,k,t) /i1.i5.u 3,i2.i6.v 7/, y(*,i,j,t);
             y('a',pair(i,j),t)=sum(next(j,k),x(i,k,t));"));
        assert_eq!(
            out["state"]["params"]["y"]["records"],
            json!([[["a", "i1", "i3", "u"], 3.], [["a", "i2", "i4", "v"], 7.]]),
            "{out}"
        );
    }

    #[test]
    fn singleton_labels_are_resolved_again_at_each_assignment() {
        let out = run(&job(
            "set i /a,b/, j /j1*j20/, t /u,v/, arc(i,j) /a.j1,a.j3,b.j2/;
             singleton set pick(t) /u/;
             parameter x(i,j,t) /a.j1.u 2,a.j3.u 3,b.j2.u eps,a.j1.v -5,b.j2.v 4/,
                       first(i), second(i), last(i);
             first(i)=sum(arc(i,j),x(i,j,pick));
             pick('v')=yes; second(i)=sum(arc(i,j),x(i,j,pick));
             pick('v')=no; last(i)=sum(arc(i,j),x(i,j,pick));",
        ));
        let p = &out["state"]["params"];
        assert_eq!(
            p["first"]["records"],
            json!([[["a"], 5.], [["b"], "EPS"]]),
            "{out}"
        );
        assert_eq!(
            p["second"]["records"],
            json!([[["a"], -5.], [["b"], 4.]]),
            "{out}"
        );
        assert_eq!(p["last"]["records"], json!([]), "{out}");
    }

    #[test]
    fn an_implied_binding_cannot_be_frozen_as_a_singleton() {
        let job = job("set i /a,b/, j /j1*j20/, arc(i,j) /a.j1,b.j2/;
             singleton set pick(j) /j1/;
             parameter x(i,j) /a.j1 2,b.j2 3/, y(i), z(i);
             y(i)=sum(arc(i,j),x(i,pick));
             z(i)=sum(pick(j),x(i,pick));");
        let source = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&source).unwrap();
        let mut rt = Runtime::new(&program, &source, &job.options);
        rt.install_declarations().unwrap();
        let mut scope = Env::new();
        scope.bind("i", vec![rt.labels.find("a").unwrap()], false);
        for stmt in &program.statements {
            if let Statement::Assign { target, value, .. } = stmt {
                let plan =
                    Domain::build(&rt, &target.args, &Env::default(), false, target.line).unwrap();
                let prepared = plan.prepare_sum(&rt, target, *value, &scope);
                assert_eq!(prepared.is_some(), target.name == "y", "{}", target.name);
            }
        }
    }

    #[test]
    fn an_empty_singleton_does_not_skip_the_other_factor() {
        let out = run(&job(
            "set i /a,b/, j /j1*j16/, t /u,v/, arc(i,j) /a.j1,b.j2/;
             singleton set pick(t) /u/;
             parameter x(i,j,t) /a.j1.u 1/, w(j) /j1 inf/, y(i);
             pick('u')=no;
             y(i)=sum(arc(i,j),x(i,j,pick)*w(j));",
        ));
        assert_eq!(out["error"]["line"], 5, "{out}");
        assert_eq!(
            out["error"]["message"], "Undefined multiplication of zero and infinity",
            "{out}"
        );
    }

    #[test]
    fn a_wide_parameter_mask_treats_eps_as_true() {
        let out = run(&job("set i /i1*i20/; alias(i,k);
             parameter mask(i,i,*,*,*) /i1.i2.a.b.c eps, i3.i2.a.b.c 1, i2.i2.a.b.d 1/,
                       x(i,i) /i1.i2 7,i2.i2 5,i3.i2 2/, y(i), z(i);
             y(i)=sum(k$mask(k,i,'a','b','c'),x(k,i));
             mask('i1','i2','a','b','c')=0;
             z(i)=sum(k$mask(k,i,'a','b','c'),x(k,i));"));
        let p = &out["state"]["params"];
        assert_eq!(p["y"]["records"], json!([[["i2"], 9.]]), "{out}");
        assert_eq!(p["z"]["records"], json!([[["i2"], 2.]]), "{out}");
    }

    #[test]
    fn a_valid_first_row_does_not_prove_a_later_lookup() {
        let job = job(
            "set i /a,b/, accepted(i) /a/, j /j1*j16/, arc(i,j) /a.j1,b.j1/;
             parameter x(accepted,j) /a.j1 2/, y(i);
             y(i)=sum(arc(i,j),x(i,j));",
        );
        // The compiler catches this declaration mismatch. Exercise the
        // optimizer separately so it must also reject the unsafe projection.
        let source = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&source).unwrap();
        let mut rt = Runtime::new(&program, &source, &job.options);
        rt.install_declarations().unwrap();
        let Some(Statement::Assign { target, value, .. }) = program.statements.last() else {
            panic!("expected an assignment")
        };
        let mut scope = Env::new();
        let plan = Domain::build(&rt, &target.args, &scope, false, target.line).unwrap();
        scope.bind("i", vec![rt.labels.find("a").unwrap()], false);
        assert_eq!(rt.eval(*value, &scope).unwrap(), 2.);
        assert!(plan.prepare_sum(&rt, target, *value, &scope).is_none());
        scope.bind("i", vec![rt.labels.find("b").unwrap()], false);
        assert!(
            rt.eval(*value, &scope)
                .unwrap_err()
                .message
                .contains("is not a member")
        );
    }

    #[test]
    fn a_missing_factor_cannot_hide_undefined_multiplication() {
        let out = run(&job("set i /u,v/, j /j1*j16/, arc(i,j) /u.j2,v.j4/;
             parameter x(i,j) /u.j2 2/, w(j) /j2 2,j4 inf/, y(i);
             y(i)=sum(arc(i,j),x(i,j)*w(j));"));
        assert_eq!(out["error"]["line"], 3, "{out}");
        assert_eq!(
            out["error"]["message"], "Undefined multiplication of zero and infinity",
            "{out}"
        );
    }
}
