//! Resolve table and field keys against a domain walk's immutable store.
//! Read live field values, including any pending grid collection, at use.
//! Unsupported keys and failed membership checks go back through eval so the
//! original diagnostic, source mode and singleton handling stay in force.
use super::{Domain, Env, Expr, Id, Key, Label, Op, Reference, Result, Runtime};
use crate::fields::{Fields, LOWER, SCALE, UPPER};
use crate::source::Mode;
use crate::store::{Parameter, Set};
use std::collections::HashMap;

enum Source<'a> {
    Parameter(&'a Parameter),
    Relation(&'a Set),
    Field(&'a Reference, &'a Fields, Option<usize>),
}

pub(crate) struct Read<'a> {
    source: Source<'a>,
    parts: Vec<Part<'a>>,
    // Storage only. Every position is filled from the current frame
    // before consulting either table.
    key: Key,
    resolved: bool,
}

pub(super) enum Part<'a> {
    Literal(Label),
    Index(&'a str, Option<&'a Set>, std::cell::Cell<usize>),
    /// A constant lag or lead on an index of the given set.
    Shift(
        &'a str,
        &'a Set,
        Shift,
        Option<&'a Set>,
        std::cell::Cell<usize>,
    ),
}

pub(super) struct Shift {
    step: i64,
    circular: bool,
}

impl Shift {
    /// Computed offsets, and sets that cannot be shifted here, are left
    /// to the ordinary subscript with its diagnostics.
    fn resolve(rt: &Runtime<'_>, set: &Set, op: Op, offset: Id, line: usize) -> Option<Self> {
        let Expr::Number(n) = rt.program.exprs[offset].expr else {
            return None;
        };
        if set.dim != 1
            || set.unordered && rt.source.modes(line).has(Mode::Order)
            || n.fract() != 0.
            || n.abs() > 1e9
        {
            return None;
        }
        let back = matches!(op, Op::Sub | Op::Lag);
        Some(Self {
            step: if back { -n as i64 } else { n as i64 },
            circular: matches!(op, Op::Lead | Op::Lag),
        })
    }
    /// None if the label does not belong to the set or leaves it.
    fn apply(&self, set: &Set, label: Label) -> Option<Label> {
        let at = i64::try_from(set.position(&[label])?).ok()? + self.step;
        let at = if self.circular {
            at.rem_euclid(set.elements.len() as i64)
        } else {
            at
        };
        set.at(usize::try_from(at).ok()?)?.first().copied()
    }
}

impl<'a> Read<'a> {
    pub(crate) fn resolve(rt: &'a Runtime<'_>, r: &'a Reference) -> Option<Self> {
        let (source, domains) = match r.attr.as_str() {
            "" => {
                if rt.field(&r.name).is_some()
                    || r.args.is_empty() && rt.program.acronyms.contains(&r.name)
                {
                    return None;
                }
                if let Some(set) = rt.set(&r.name) {
                    // Reads of sets without declared domains can infer their
                    // shape. Never bypass that operation or its diagnostic.
                    if set.domain.is_empty() {
                        return None;
                    }
                    (Source::Relation(set), &set.domain)
                } else {
                    let p = rt.params.get(&r.name)?;
                    (Source::Parameter(p), &p.domain)
                }
            }
            "l" | "m" | "lo" | "up" | "scale" | "prior" | "range" | "slacklo" | "slackup"
            | "slack" | "infeas"
                if !rt.put.is_file(&r.name) =>
            {
                let f = rt.field(&r.name)?;
                let which = f.which(&r.name, &r.attr, r.line).ok()?;
                (Source::Field(r, f, which), &f.domain)
            }
            _ => return None,
        };
        if domains.len() != r.args.len()
            || r.args.len() > 20
            || rt.models.list.contains_key(&r.name)
        {
            return None;
        }
        let mut parts = Vec::with_capacity(r.args.len());
        for (&id, name) in r.args.iter().zip(domains) {
            let domain = if rt.root(name) == "*" {
                None
            } else {
                let set = rt.set(name)?;
                if set.dim != 1 {
                    return None;
                }
                Some(set)
            };
            parts.push(match &rt.program.exprs[id].expr {
                Expr::Text(text) => {
                    let label = rt.labels.find(text)?;
                    if domain.is_some_and(|s| !s.contains(&[label])) {
                        return None;
                    }
                    Part::Literal(label)
                }
                Expr::Ref(index) if index.args.is_empty() && index.attr.is_empty() => {
                    Part::Index(&index.name, domain, std::cell::Cell::new(0))
                }
                &Expr::Binary(op @ (Op::Add | Op::Sub | Op::Lead | Op::Lag), base, offset)
                    if let Expr::Ref(index) = &rt.program.exprs[base].expr
                        && index.args.is_empty()
                        && index.attr.is_empty() =>
                {
                    let set = rt.set(&index.name)?;
                    let shift = Shift::resolve(rt, set, op, offset, rt.program.exprs[id].line)?;
                    Part::Shift(&index.name, set, shift, domain, std::cell::Cell::new(0))
                }
                _ => return None,
            })
        }
        Some(Self {
            source,
            key: vec![0; parts.len()],
            parts,
            resolved: false,
        })
    }

    pub(crate) fn field(&self) -> bool {
        matches!(self.source, Source::Field(..))
    }

    pub(crate) fn last_key(&self) -> Option<&[Label]> {
        self.resolved.then_some(self.key.as_slice())
    }

    pub(crate) fn field_slot(&self) -> Option<(&'a str, usize)> {
        match self.source {
            Source::Field(r, _, Some(which)) => Some((&r.name, which)),
            _ => None,
        }
    }

    pub(crate) fn is_parameter(&self) -> bool {
        matches!(self.source, Source::Parameter(_))
    }

    pub(crate) fn is_relation(&self) -> bool {
        matches!(self.source, Source::Relation(_))
    }

    pub(crate) fn value(&mut self, rt: &Runtime<'_>, env: &Env) -> Option<f64> {
        self.resolved = false;
        for (slot, part) in self.key.iter_mut().zip(&self.parts) {
            *slot = match part {
                Part::Shift(name, set, shift, domain, hint) => {
                    let &[label] = env.get_cached(name, hint)?.as_slice() else {
                        return None;
                    };
                    let Some(label) = shift.apply(set, label) else {
                        // A subscript beyond either end reads the default
                        // without looking at the subscripts after it.
                        let scale = matches!(self.source, Source::Field(_, _, Some(SCALE)));
                        return Some(if scale { 1. } else { 0. });
                    };
                    if domain.is_some_and(|s| !s.contains(&[label])) {
                        return None;
                    }
                    label
                }
                _ => part.bound(env)?,
            };
        }
        self.resolved = true;
        let key = &self.key;
        Some(match self.source {
            Source::Parameter(p) => p.get(key),
            Source::Relation(s) => crate::arithmetic::flag(s.contains(key)),
            Source::Field(_, f, Some(n)) if !rt.has_pending_grid.get() => match n {
                LOWER => f.bounds(key).0,
                UPPER => f.bounds(key).1,
                n => f.get(n, key),
            },
            Source::Field(r, f, which) => rt.field_at(r, f, which, key).ok()?,
        })
    }
}

/// Pre-resolved decision variable lookup avoiding `Vec<Label>` heap
/// allocation and string hashing on repeated appearances across rows.
pub(crate) struct VarRead<'a> {
    pub(crate) var_id: usize,
    pub(crate) fields: &'a Fields,
    parts: Vec<Part<'a>>,
    pub(crate) key: Key,
}

impl<'a> VarRead<'a> {
    pub(crate) fn resolve(rt: &'a Runtime<'_>, r: &'a Reference, var_id: usize) -> Option<Self> {
        if !r.attr.is_empty() || r.args.len() > 20 {
            return None;
        }
        let fields = rt.vars.get(&r.name)?;
        if fields.domain.len() != r.args.len() {
            return None;
        }
        let mut parts = Vec::with_capacity(r.args.len());
        for (&id, name) in r.args.iter().zip(&fields.domain) {
            let domain = if rt.root(name) == "*" {
                None
            } else {
                let set = rt.set(name)?;
                if set.dim != 1 {
                    return None;
                }
                Some(set)
            };
            parts.push(match &rt.program.exprs[id].expr {
                Expr::Text(text) => {
                    let label = rt.labels.find(text)?;
                    if domain.is_some_and(|s| !s.contains(&[label])) {
                        return None;
                    }
                    Part::Literal(label)
                }
                Expr::Ref(index) if index.args.is_empty() && index.attr.is_empty() => {
                    Part::Index(&index.name, domain, std::cell::Cell::new(0))
                }
                &Expr::Binary(op @ (Op::Add | Op::Sub | Op::Lead | Op::Lag), base, offset)
                    if let Expr::Ref(index) = &rt.program.exprs[base].expr
                        && index.args.is_empty()
                        && index.attr.is_empty() =>
                {
                    let set = rt.set(&index.name)?;
                    let shift = Shift::resolve(rt, set, op, offset, rt.program.exprs[id].line)?;
                    Part::Shift(&index.name, set, shift, domain, std::cell::Cell::new(0))
                }
                _ => return None,
            });
        }
        Some(Self {
            var_id,
            fields,
            parts,
            key: vec![0; r.args.len()],
        })
    }

    /// Fill `self.key` in-place. Returns:
    /// - `Some(true)`: key is valid and within all declared 1D domains.
    /// - `Some(false)`: a lag/lead shifted out of bounds (evaluates to `0.0`).
    /// - `None`: fall back to `rt.key` for full diagnostics.
    pub(crate) fn fill_key(&mut self, env: &Env) -> Option<bool> {
        for (slot, part) in self.key.iter_mut().zip(&self.parts) {
            *slot = match part {
                Part::Shift(name, set, shift, domain, hint) => {
                    let &[label] = env.get_cached(name, hint)?.as_slice() else {
                        return None;
                    };
                    let Some(label) = shift.apply(set, label) else {
                        return Some(false);
                    };
                    if domain.is_some_and(|s| !s.contains(&[label])) {
                        return None;
                    }
                    label
                }
                _ => part.bound(env)?,
            };
        }
        Some(true)
    }
}

/// For a single free index, resolve the other coordinates once. Only a
/// plain control can bypass the domain walker: a relation in the domain
/// also binds its own name, even if its condition looks identical.
pub(crate) fn select<'a>(
    reads: &HashMap<Id, Read<'_>>,
    rt: &Runtime<'_>,
    env: &Env,
    control: Id,
    domain: &'a Domain,
) -> Option<Selection<'a>> {
    let [axis] = domain.axes.as_slice() else {
        return None;
    };
    let [guard] = domain.filters.as_slice() else {
        return None;
    };
    let read = reads.get(guard)?;
    let control = match rt.program.exprs[control].expr {
        Expr::Binary(Op::When, base, _) => base,
        _ => control,
    };
    let Expr::Ref(r) = &rt.program.exprs[control].expr else {
        return None;
    };
    if r.name != *axis || !r.args.is_empty() || !r.attr.is_empty() {
        return None;
    }
    let mut labels = Vec::new();
    records(read, rt, env, axis, |label, _| labels.push(label))?;
    Some(Selection { axis, labels })
}

pub(crate) fn records(
    read: &Read<'_>,
    rt: &Runtime<'_>,
    env: &Env,
    axis: &str,
    mut take: impl FnMut(Label, f64),
) -> Option<()> {
    let Source::Parameter(source) = read.source else {
        return None;
    };
    let members = rt.set(axis)?;
    // Bound the selection buffer and stay below the dense visit limit.
    if members.dim != 1 || !(4..=100_000).contains(&members.elements.len()) {
        return None;
    }
    let mut fixed = Vec::with_capacity(read.parts.len());
    let mut slot = None;
    for part in &read.parts {
        if let Part::Index(name, parent, _) = *part
            && name == axis
        {
            if slot.replace(fixed.len()).is_some() {
                return None;
            }
            // Every rejected label must also be a valid lookup. A dynamic
            // subset need not still be contained in the declared parent.
            if parent.is_some_and(|set| !members.within(set)) {
                return None;
            }
        } else {
            fixed.push(part.bound(env)?);
        }
    }
    let slot = slot?;
    // A literal in an otherwise fixed key may prevent the standard
    // walker from indexing this table. Avoid building a large secondary
    // index just to select a few labels.
    if slot < fixed.len() && fixed.len() <= 2 && source.values.len() > 100_000 {
        return None;
    }
    // A selected subset may have only a handful of members in a
    // large table. Stop if a range turns out wider than a dense walk.
    // On fallback both callers discard their partial, local result.
    let mut budget = members.elements.len();
    if slot == fixed.len() {
        for (key, &value) in source.values.range(fixed.clone()..) {
            let Some(tail) = key.strip_prefix(fixed.as_slice()) else {
                break;
            };
            budget = budget.checked_sub(1)?;
            let &[label] = tail else { return None };
            if crate::arithmetic::truth(value) && members.contains(tail) {
                take(label, value);
            }
        }
    } else if let Some(scan) = source.reverse.remaining(&source.values, slot, &fixed) {
        fixed.insert(slot, 0);
        for label in scan {
            budget = budget.checked_sub(1)?;
            fixed[slot] = label;
            if members.contains(&[label]) {
                let value = source.get(&fixed);
                if crate::arithmetic::truth(value) {
                    take(label, value);
                }
            }
        }
    } else {
        fixed.insert(slot, 0);
        for key in members.elements.keys() {
            let &[label] = key.as_slice() else {
                return None;
            };
            fixed[slot] = label;
            let value = source.get(&fixed);
            if crate::arithmetic::truth(value) {
                take(label, value);
            }
        }
    }
    Some(())
}

pub(crate) struct Selection<'a> {
    axis: &'a str,
    labels: Vec<Label>,
}

impl Selection<'_> {
    pub(crate) fn walk(self, env: &Env, visit: &mut dyn FnMut(&Env) -> Result<()>) -> Result<()> {
        if self.labels.is_empty() {
            return Ok(());
        }
        let mut scope = env.clone();
        scope.bind(self.axis, Vec::with_capacity(1), false);
        for label in self.labels {
            if let Some(slot) = scope.get_mut(self.axis) {
                slot.clear();
                slot.push(label);
            }
            visit(&scope)?;
        }
        Ok(())
    }
}

impl Part<'_> {
    pub(super) fn bound(&self, env: &Env) -> Option<Label> {
        match self {
            Part::Shift(..) => None,
            Part::Literal(label) => Some(*label),
            Part::Index(name, domain, hint) => {
                let &[label] = env.get_cached(name, hint)?.as_slice() else {
                    return None;
                };
                if domain.is_some_and(|s| !s.contains(&[label])) {
                    return None;
                }
                Some(label)
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, ast::Statement, parser, run, source};
    use serde_json::json;

    #[test]
    fn prepared_relation_rebinds_every_slot_and_defers_stale_controls() {
        let job = Job {
            source: "set a /n1*n20/, i(a) /n1*n20/, sub(a) /n1,n3/;
                a('n3')=no; parameter p(i); p(i)$sub(i)=1;"
                .into(),
            ..Job::default()
        };
        let src = source::preprocess(&job).unwrap();
        let program = parser::parse(&src).unwrap();
        let mut rt = Runtime::new(&program, &src, &job.options);
        rt.run().unwrap();
        let Some(Statement::Assign {
            condition: Some(id),
            ..
        }) = program.statements.last()
        else {
            panic!("expected a filtered assignment")
        };
        let Expr::Ref(r) = &program.exprs[*id].expr else {
            panic!("expected a relation")
        };
        let mut read = Read::resolve(&rt, r).unwrap();
        let mut env = Env::new();
        for (name, expected) in [
            ("n1", Some(1.)),
            ("n2", Some(0.)),
            ("n3", None),
            ("n1", Some(1.)),
        ] {
            env.bind("i", vec![rt.labels.find(name).unwrap()], false);
            assert_eq!(read.value(&rt, &env), expected);
            assert_eq!(rt.domain_guard(*id, &env).unwrap(), name != "n2");
        }
        let out = run(&job);
        assert_eq!(
            out["state"]["params"]["p"]["records"],
            json!([[["n1"], 1.], [["n3"], 1.]]),
            "{out}"
        );
    }

    #[test]
    fn changed_membership_and_parameter_values_are_resolved_at_each_walk() {
        let out = run(&Job {
            source: "set i /n1*n20/, t /a,b/, active(i,t) /n1.a,n2.b/;
                alias (i,j); parameter p(j),q(j); p(j)$active(j,'a')=2;
                active('n1','a')=no; active('n3','a')=yes;
                p(j)$active(j,'a')=3; q(j)$p(j)=p(j);
                p('n1')=0; q(j)$p(j)=4;"
                .into(),
            ..Job::default()
        });
        assert_eq!(
            out["state"]["params"]["q"]["records"],
            json!([[["n1"], 2.], [["n3"], 4.]]),
            "{out}"
        );
    }
}
