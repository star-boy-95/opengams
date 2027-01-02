//! Indexed operations share a domain walk. An evaluation frame belongs to the
//! inner scope and may be reused across tuples. Writes are staged separately.
mod guard;
pub(crate) mod join;
mod membership;
pub(crate) mod reads;
mod sum;
mod value;
mod whole;
use guard::Guard;
pub(crate) use join::MAX_VISITS;
use join::{Drivers, Join, count_visit, too_dense};
pub(crate) use value::Value as AssignmentValue;

use crate::arithmetic::{self, Op, every, flag, truth};
use crate::ast::*;
use crate::error::{Diagnostic, Result};
use crate::runtime::{Env, Runtime};
use crate::source::Mode;

const UNORDERED: &str = "is not ordered: its labels appear in another order earlier in the program. Declare the set before that place, or write $offOrder to use the order of the labels";

#[derive(Clone, Default, Debug)]
pub struct Domain {
    /// Origin of the statement or aggregate that owns the walk.
    line: usize,
    pub axes: Vec<String>,
    pub filters: Vec<Id>,
    implied: Vec<Id>,
    /// The set relations among the filters.
    relations: Vec<Id>,
    /// The body of a sum, whose zero factors may leave out tuples.
    pub(crate) term: Option<Id>,
    /// Visit the smallest set or the fewest records first, and not the
    /// tuples in the order of the Cartesian product.
    pub(crate) unordered: bool,
}

/// What the caller of a repeated walk can keep. It holds for one state of
/// the store and one set of bound names.
#[derive(Default)]
pub(crate) struct Walk<'a> {
    guards: Vec<Guard<'a>>,
    join: Option<Option<Join<'a>>>,
}

impl Walk<'_> {
    /// Whether factors of the value restricted the walk.
    pub(crate) fn driven(&self) -> bool {
        self.join.iter().flatten().any(|join| join.driven)
    }
}

impl Domain {
    fn collect(
        &mut self,
        rt: &Runtime<'_>,
        id: Id,
        env: &Env,
        strict: bool,
        top: bool,
    ) -> Result<()> {
        let node = &rt.program.exprs[id];
        let line = node.line;
        match &node.expr {
            Expr::Text(_) => {}
            Expr::Tuple(ids) => {
                for &item in ids {
                    self.collect(rt, item, env, strict, top)?;
                }
            }
            Expr::Binary(Op::When, base, cond) => {
                self.collect(rt, *base, env, strict, top)?;
                self.filters.push(*cond);
            }
            Expr::Binary(Op::Add | Op::Sub | Op::Lag | Op::Lead, base, _) if !strict => {
                self.collect(rt, *base, env, strict, top)?;
            }
            Expr::Ref(r) if r.args.is_empty() && matches!(r.attr.as_str(), "" | "local") => {
                let name = &r.name;
                let known = self.axes.contains(name);
                // .local shadows an outer binding in the new frame. It
                // cannot bind an axis twice in a single domain.
                let outer = env.controls(name) || !strict && env.contains_key(name);
                if known || outer && r.attr != "local" {
                    if strict && top {
                        let why = if known {
                            ""
                        } else {
                            " (already controlled in outer scope)"
                        };
                        return Err(Diagnostic::eval(
                            line,
                            format!("Duplicate controlling index '{name}'{why}"),
                        ));
                    }
                    return Ok(());
                }
                if rt.set(name).is_none() {
                    let msg = if strict {
                        format!("Unknown set '{name}' in domain")
                    } else {
                        format!(
                            "Uncontrolled or undeclared set/index '{name}' (quote literal labels like '{name}')"
                        )
                    };
                    return Err(Diagnostic::eval(line, msg));
                }
                if self.axes.len() >= 32 {
                    return Err(Diagnostic::gap(line, "too many controlling indices"));
                }
                self.axes.push(name.clone());
            }
            Expr::Ref(Reference { args, .. }) | Expr::Call(_, args) => {
                if let Expr::Ref(r) = &node.expr
                    && rt.set(&r.name).is_none()
                {
                    return Err(Diagnostic::eval(
                        line,
                        format!("Unknown relation set '{}'", r.name),
                    ));
                }
                for &arg in args {
                    self.collect(rt, arg, env, strict, false)?;
                }
                self.filters.push(id);
                self.relations.push(id);
                if let Expr::Ref(r) = &node.expr
                    && !env.controls(&r.name)
                {
                    self.implied.push(id);
                }
            }
            Expr::Binary(Op::Add | Op::Sub | Op::Lag | Op::Lead, ..) => {
                return Err(Diagnostic::eval(
                    line,
                    "Lag/lead is not allowed in the index of an indexed operation or a loop. Write a condition: sum((i,t)$a(i,t+1), ...) and not sum(a(i,t+1), ...)",
                ));
            }
            _ => return Err(Diagnostic::gap(line, "index domain expression")),
        }
        Ok(())
    }
    pub fn build(
        rt: &Runtime<'_>,
        items: &[Id],
        env: &Env,
        strict: bool,
        line: usize,
    ) -> Result<Self> {
        let mut d = Self {
            line,
            ..Self::default()
        };
        for &id in items {
            d.collect(rt, id, env, strict, true)?;
        }
        Ok(d)
    }
    pub fn accepts(&self, rt: &Runtime<'_>, env: &mut Env) -> Result<bool> {
        self.accepts_with(rt, env, &mut [])
    }

    fn accepts_with<'a>(
        &self,
        rt: &'a Runtime<'_>,
        env: &mut Env,
        guards: &mut [Guard<'a>],
    ) -> Result<bool> {
        for &id in &self.implied {
            if let Expr::Ref(r) = &rt.program.exprs[id].expr
                && !self.axes.contains(&r.name)
            {
                let Some(key) = rt.key(&r.args, env)? else {
                    return Ok(false);
                };
                env.bind(&r.name, key, true);
            }
        }
        every(
            rt,
            self.filters.iter().enumerate(),
            |(i, &cond)| match guards.get_mut(i) {
                Some(guard) => guard.holds(rt, env),
                None => rt.domain_guard(cond, env),
            },
        )
    }
    /// A sum's outer dollar conditions select tuples before the term
    /// is evaluated. Other aggregates keep their conditional zero terms.
    pub(crate) fn sum_body(&mut self, rt: &Runtime<'_>, mut body: Id) -> Id {
        while let Expr::Binary(Op::When, term, guard) = rt.program.exprs[body].expr {
            self.filters.push(guard);
            body = term;
        }
        body
    }

    /// Let the term of a sum drive the walk where it is known to be zero
    /// at every record it leaves out.
    fn filter_term(&mut self, rt: &Runtime<'_>, body: Id) {
        if let Some(filter) = rt.tuple_factor(body) {
            self.filters.push(filter);
        } else {
            self.term = Some(body);
        }
    }

    /// For an unrestricted numeric assignment the smallest index is
    /// outermost. Ties keep their written order. The order is observable
    /// through random draws and the first diagnostic, even though all
    /// writes are staged. Conditions on records can change the order.
    pub(crate) fn assignment_order(&self, rt: &Runtime<'_>) -> Option<Vec<usize>> {
        if self.axes.len() < 2 {
            return None;
        }
        let sizes = self
            .axes
            .iter()
            .map(|name| Some(rt.set(name)?.elements.len()))
            .collect::<Option<Vec<_>>>()?;
        if sizes.is_sorted() {
            return None;
        }
        let mut order: Vec<_> = (0..sizes.len()).collect();
        order.sort_by_key(|&j| sizes[j]);
        Some(order)
    }

    /// Whether no two tuples have the same key.
    pub(crate) fn one_to_one(&self, rt: &Runtime<'_>, args: &[Id]) -> bool {
        fn names<'a>(rt: &'a Runtime<'_>, args: &[Id], out: &mut Vec<&'a str>) {
            for &arg in args {
                match &rt.program.exprs[arg].expr {
                    Expr::Ref(r) if r.args.is_empty() => out.push(&r.name),
                    Expr::Ref(r) => names(rt, &r.args, out),
                    _ => {}
                }
            }
        }
        let mut found = Vec::new();
        names(rt, args, &mut found);
        self.axes.iter().all(|axis| found.contains(&axis.as_str()))
    }

    /// The walk of an assignment. A set takes its members in the order of
    /// the Cartesian product, and numbers in the order of the join.
    pub(crate) fn walk_assignment<'a>(
        &self,
        rt: &'a Runtime<'_>,
        env: &Env,
        drivers: Drivers<'a>,
        walk: &mut Walk<'a>,
        visit: &mut dyn FnMut(&Env) -> Result<()>,
    ) -> Result<()> {
        if !matches!(drivers, Drivers::None) && self.visits(rt) > 16 {
            walk.join = Some(self.join(rt, env, drivers, !self.unordered));
        }
        self.walk_with(rt, env, walk, visit)
    }

    pub fn walk(
        &self,
        rt: &Runtime<'_>,
        env: &Env,
        visit: &mut dyn FnMut(&Env) -> Result<()>,
    ) -> Result<()> {
        self.walk_with(rt, env, &mut Walk::default(), visit)
    }

    fn walk_with<'a>(
        &self,
        rt: &'a Runtime<'_>,
        env: &Env,
        walk: &mut Walk<'a>,
        visit: &mut dyn FnMut(&Env) -> Result<()>,
    ) -> Result<()> {
        if let Some(Some(join)) = &mut walk.join {
            return join.walk(rt, env, visit);
        }
        if self.axes.is_empty() && self.implied.is_empty() {
            if self.filters.is_empty()
                || every(rt, self.filters.iter(), |&cond| rt.domain_guard(cond, env))?
            {
                visit(env)?;
            }
            return Ok(());
        }
        let mut frame = env.clone();
        let mut size = 1_usize;
        for name in &self.axes {
            let set = rt
                .set(name)
                .ok_or_else(|| Diagnostic::gap(self.line, "missing domain"))?;
            size = size.saturating_mul(set.elements.len());
            frame.bind(name, Vec::with_capacity(set.dim), false);
        }
        if size > 128
            && let Some(pairs) = self.joined_pairs(rt, env)
        {
            let mut pairs: Vec<_> = pairs.into_iter().collect();
            if self.unordered && self.assignment_order(rt).is_some() {
                pairs.sort_by_key(|&[_, last]| last);
            }
            for pair in pairs {
                for (axis, x) in self.axes.iter().zip(pair) {
                    if let Some(slot) = frame.get_mut(axis) {
                        slot.clear();
                        slot.push(x);
                    }
                }
                visit(&frame)?;
            }
            return Ok(());
        }
        if (129..=MAX_VISITS).contains(&size)
            && self.implied.is_empty()
            && let Some((axis, predicate)) = self.projection(rt)
        {
            // Keep the first use at its place in the Cartesian walk. A
            // failing predicate cannot mask an earlier failure in visit.
            let mut selected = std::collections::HashMap::new();
            let outer = Self {
                line: self.line,
                axes: self.axes.clone(),
                unordered: self.unordered,
                ..Self::default()
            };
            return outer.walk(rt, env, &mut |scope| {
                let key = scope
                    .get(axis)
                    .and_then(|k| k.first())
                    .copied()
                    .ok_or_else(|| {
                        Diagnostic::gap(rt.program.exprs[predicate].line, "missing reduction index")
                    })?;
                let take = if let Some(&v) = selected.get(&key) {
                    v
                } else {
                    let v = rt.domain_guard(predicate, scope)?;
                    selected.insert(key, v);
                    v
                };
                if take {
                    visit(scope)?;
                }
                Ok(())
            });
        }
        // Without a choice of order, or anything to restrict it, the walk
        // needs no plan.
        let joins = self.unordered && self.axes.len() > 1
            || size > 16 && (self.term.is_some() || !self.filters.is_empty());
        if joins && walk.join.is_none() {
            let drivers = self.term.map_or(Drivers::None, Drivers::Term);
            walk.join = Some(self.join(rt, env, drivers, !self.unordered));
            if let Some(Some(join)) = &mut walk.join {
                return join.walk(rt, env, visit);
            }
        }
        if size > MAX_VISITS {
            return Err(too_dense(self.line, size));
        }
        // A walk borrows the store until its staged writes commit.
        // Resolve simple guards once. On failed binding use the full guard,
        // including the rules for stale subsets, tuple controls and omitted
        // singleton labels.
        let guards = &mut walk.guards;
        if size > 16 && guards.is_empty() {
            guards.extend(self.filters.iter().map(|&id| Guard::prepare(rt, id)));
        }
        let mut accepted = |scope: &mut Env| {
            if self.accepts_with(rt, scope, guards)? {
                visit(scope)?;
            }
            Ok(())
        };
        self.step(rt, 0, &mut frame, &mut accepted)
    }
    fn step(
        &self,
        rt: &Runtime<'_>,
        pos: usize,
        env: &mut Env,
        visit: &mut dyn FnMut(&mut Env) -> Result<()>,
    ) -> Result<()> {
        let Some(name) = self.axes.get(pos) else {
            return visit(env);
        };
        let set = rt
            .set(name)
            .ok_or_else(|| Diagnostic::gap(self.line, "missing domain"))?;
        for key in set.elements.keys() {
            count_visit();
            if let Some(slot) = env.get_mut(name) {
                slot.clone_from(key);
            }
            self.step(rt, pos + 1, env, visit)?;
        }
        Ok(())
    }
}

fn neutral(aggregate: &str) -> f64 {
    match aggregate {
        "sum" => 0.0,
        "prod" => 1.0,
        "smin" => f64::INFINITY,
        _ => f64::NEG_INFINITY,
    }
}

fn accumulate(aggregate: &str, total: f64, x: f64, line: usize) -> Result<f64> {
    match aggregate {
        "sum" => arithmetic::binary(Op::Add, total, x, line),
        "prod" => arithmetic::binary(Op::Mul, total, x, line),
        _ => arithmetic::call(&aggregate[1..], &[total, x], line),
    }
}

impl Runtime<'_> {
    pub fn bound<'a>(&'a self, r: &Reference, env: &'a Env) -> Result<Option<&'a Key>> {
        if let Some(k) = env.get(&r.name) {
            return Ok(Some(k));
        }
        if let Some(set) = self.set(&r.name)
            && set.singleton
        {
            return Ok(set.elements.keys().next());
        }
        Err(Diagnostic::eval(
            r.line,
            format!(
                "Uncontrolled set/index '{}' (quote literal labels like '{}')",
                r.name, r.name
            ),
        ))
    }
    pub fn key(&self, args: &[Id], env: &Env) -> Result<Option<Key>> {
        let mut key = Key::with_capacity(args.len());
        for &arg in args {
            let node = &self.program.exprs[arg];
            let line = node.line;
            match &node.expr {
                Expr::Text(s) => {
                    let id = self
                        .labels
                        .find(s)
                        .ok_or_else(|| Diagnostic::gap(line, "unknown index label"))?;
                    key.push(id);
                }
                Expr::Ref(r) if r.args.is_empty() => {
                    let Some(k) = self.bound(r, env)? else {
                        return Ok(None);
                    };
                    key.extend_from_slice(k);
                }
                Expr::Ref(r) => {
                    let Some(k) = self.key(&r.args, env)? else {
                        return Ok(None);
                    };
                    key.extend(k);
                }
                Expr::Binary(op @ (Op::Add | Op::Sub | Op::Lead | Op::Lag), a, b) => {
                    let Expr::Ref(r) = &self.program.exprs[*a].expr else {
                        return Err(Diagnostic::gap(line, "lagged expression"));
                    };
                    let name = &r.name;
                    let Some(bound) = self.bound(r, env)? else {
                        return Ok(None);
                    };
                    let set = self.set(name).ok_or_else(|| {
                        Diagnostic::eval(line, format!("Unknown set for lag/lead on '{name}'"))
                    })?;
                    if set.dim != 1 {
                        return Err(Diagnostic::eval(
                            line,
                            format!("Lag/lead not supported on multi-dimensional set '{name}'"),
                        ));
                    }
                    if set.unordered && self.source.modes(line).has(Mode::Order) {
                        return Err(Diagnostic::eval(
                            line,
                            format!(
                                "Lag/lead on '{name}': set '{}' {UNORDERED}",
                                self.root(name)
                            ),
                        ));
                    }
                    let shift = self.eval(*b, env)?
                        * if matches!(op, Op::Sub | Op::Lag) {
                            -1.0
                        } else {
                            1.0
                        };
                    if !shift.is_finite() || (shift - shift.round()).abs() > 1e-9 {
                        return Err(Diagnostic::eval(
                            line,
                            format!("Lag/lead offset on '{name}' must be an integer, got {shift}"),
                        ));
                    }
                    let Some(pos) = set.position(bound) else {
                        return Ok(None);
                    };
                    let at = if matches!(op, Op::Lead | Op::Lag) {
                        // The offset can be much larger than i128. Both
                        // operands of the remainder are integers and set
                        // lengths fit exactly in f64. Reduce before casting
                        // so the current position is never saturated away.
                        let len = set.elements.len();
                        let step = (shift.round() % len as f64) as i128;
                        (pos as i128 + step).rem_euclid(len as i128)
                    } else {
                        (pos as i128).saturating_add(shift.round() as i128)
                    };
                    let Some(v) = usize::try_from(at).ok().and_then(|i| set.at(i)) else {
                        return Ok(None);
                    };
                    key.extend_from_slice(v);
                }
                _ => return Err(Diagnostic::gap(line, "computed subscript")),
            }
        }
        Ok(Some(key))
    }
    pub fn set_key(&self, r: &Reference, key: &Key) -> Result<()> {
        let name = &r.name;
        let s = self
            .set(name)
            .ok_or_else(|| Diagnostic::gap(r.line, "undeclared set"))?;
        if !s.domain.is_empty() {
            // A declared arity mismatch is already reported by the checker.
            // The execution-time shape can also come from a data load.
            return self.validate_key(name, &s.domain, key, r.line, false);
        }
        // A read with several indices can determine the shape of an
        // empty set. Single-index uses leave the shape open. Evaluation
        // has a shared borrow of the store, so defer installing the domain
        // until the statement boundary while checking later reads here.
        if s.elements.is_empty() {
            let root = self.root(name);
            let mut pending = self.inferred_sets.borrow_mut();
            if let Some(&dim) = pending.get(root) {
                if dim != key.len() {
                    return Err(Diagnostic::eval(
                        r.line,
                        format!(
                            "Index arity mismatch for '{name}': expected {dim}, got {}",
                            key.len()
                        ),
                    ));
                }
                return Ok(());
            }
            if key.len() > 20 {
                return Err(Diagnostic::gap(r.line, "expanded dimension exceeds 20"));
            }
            if key.len() > 1 {
                pending.insert(root.to_owned(), key.len());
                return Ok(());
            }
        }
        if key.len() != s.dim {
            return Err(Diagnostic::eval(
                r.line,
                format!(
                    "Index arity mismatch for set '{name}': expected {}, got {}",
                    s.dim,
                    key.len()
                ),
            ));
        }
        Ok(())
    }
    pub(crate) fn finish_set_reads(&mut self, line: usize) -> Result<()> {
        for (name, width) in std::mem::take(self.inferred_sets.get_mut()) {
            if self.sets.get(&name).is_some_and(|s| !s.elements.is_empty()) {
                return Err(Diagnostic::gap(
                    line,
                    format!("assignment and read of '{name}' infer different dimensions"),
                ));
            }
            self.size_for_keys(&name, Some(width), line)?;
            if let Some(set) = self.sets.get_mut(&name) {
                set.infer_dimension(width);
            }
        }
        Ok(())
    }
    pub fn set_value(&self, r: &Reference, env: &Env) -> Result<f64> {
        self.set_lookup(r, env, false)
    }
    fn set_lookup(&self, r: &Reference, env: &Env, filter: bool) -> Result<f64> {
        let line = r.line;
        let name = &r.name;
        let attr = r.attr.as_str();
        let s = self
            .set(name)
            .ok_or_else(|| Diagnostic::gap(line, "unknown set"))?;
        if !matches!(
            attr,
            "" | "val" | "pos" | "ord" | "off" | "len" | "first" | "last" | "rev" | "uel"
        ) {
            return Err(Diagnostic::eval(
                line,
                format!("Set '{name}' has no numeric attribute '.{attr}'"),
            ));
        }
        let tmp;
        let key = if r.args.is_empty() && !attr.is_empty() {
            self.bound(r, env).map_err(|_| {
                Diagnostic::eval(
                    line,
                    format!("{name}.{attr}: index '{name}' is not currently controlled"),
                )
            })?
        } else {
            tmp = self.key(&r.args, env)?;
            if let Some(k) = &tmp
                && !self.controlled_membership(s, r, k, env, filter)
            {
                self.set_key(r, k)?;
            }
            tmp.as_ref()
        };
        let Some(k) = key else {
            return Ok(0.0);
        };
        if attr.is_empty() {
            return Ok(flag(s.contains(k)));
        }
        let &[id] = k.as_slice() else {
            return Err(Diagnostic::eval(
                line,
                format!("{name}.{attr} requires a 1-dimensional set index"),
            ));
        };
        let label = &self.labels.folded[id as usize];
        if attr == "ord" && s.unordered && self.source.modes(line).has(Mode::Order) {
            return Err(Diagnostic::eval(
                line,
                format!(
                    "{name}.ord: set '{}' {UNORDERED}, or take .pos",
                    self.root(name)
                ),
            ));
        }
        match attr {
            "val" => {
                return label.parse().map_err(|_| {
                    Diagnostic::eval(
                        line,
                        format!("Cannot convert set label {label:?} to number in {name}.val")
                            .replace('"', "'"),
                    )
                });
            }
            "len" => return Ok(label.chars().count() as f64),
            "uel" => return Ok(f64::from(id) + 1.0),
            _ => {}
        }
        let Some(pos) = s.position(k) else {
            return Ok(0.0);
        };
        let last = s.elements.len() - 1;
        Ok(match attr {
            "pos" | "ord" => (pos + 1) as f64,
            "off" => pos as f64,
            "rev" => (last - pos) as f64,
            "first" => flag(pos == 0),
            "last" => flag(pos == last),
            _ => return Err(Diagnostic::gap(line, format!("set attribute .{attr}"))),
        })
    }

    pub fn condition(&self, id: Id, env: &Env) -> Result<bool> {
        self.eval(id, env).map(truth)
    }

    /// Domain filters are successive restrictions on the current tuple.
    /// Test the outer dollar guard first. Ordinary boolean expressions
    /// still evaluate both operands, including any errors on the right.
    pub(crate) fn domain_guard(&self, id: Id, env: &Env) -> Result<bool> {
        match self.program.exprs[id].expr {
            Expr::Ref(ref r)
                if r.attr.is_empty() && !r.args.is_empty() && self.set(&r.name).is_some() =>
            {
                self.set_lookup(r, env, true).map(truth)
            }
            Expr::Chain(ref chain) if chain.links.first().is_some_and(|s| s.op == Op::And) => {
                every(self, chain.operands(), |part| self.domain_guard(part, env))
            }
            Expr::Binary(Op::And, first, second) | Expr::Binary(Op::When, second, first) => {
                every(self, [first, second], |part| self.domain_guard(part, env))
            }
            _ => self.condition(id, env),
        }
    }

    pub fn aggregate(
        &self,
        name: &str,
        domain: Id,
        mut body: Id,
        env: &Env,
        line: usize,
    ) -> Result<f64> {
        let mut plan = Domain::build(self, &[domain], env, true, line)?;
        let term = body;
        if name == "sum" {
            body = plan.sum_body(self, body);
            if let Some(value) = plan.parameter_sum(self, body, env, line) {
                return value;
            }
            plan.filter_term(self, body);
        }
        plan.unordered = name != "sum" && name != "prod";
        let mut acc = neutral(name);
        let walked = plan.walk(self, env, &mut |scope| {
            let x = self
                .eval(body, scope)
                .map_err(|why| self.unguarded(name, body, why))?;
            acc = accumulate(name, acc, x, line)?;
            Ok(())
        });
        match walked {
            Ok(()) => Ok(acc),
            Err(why) => self.settled_sum(name, domain, term, env, why),
        }
    }
    /// A sum with an undecided condition. A term of 0 is 0 with and without
    /// it, so the error stays only if a term that is not 0 depends on it.
    fn settled_sum(
        &self,
        name: &str,
        domain: Id,
        mut body: Id,
        env: &Env,
        why: Diagnostic,
    ) -> Result<f64> {
        let why = self.skips(domain, self.skips(body, why));
        if !why.undecided || name != "sum" {
            return Err(why);
        }
        let mut plan = Domain::build(self, &[domain], env, true, why.line)?;
        body = plan.sum_body(self, body);
        let conditions = std::mem::take(&mut plan.filters);
        let mut total = neutral(name);
        plan.walk(self, env, &mut |scope| {
            let x = match every(self, &conditions, |&id| self.domain_guard(id, scope)) {
                Ok(false) => return Ok(()),
                Ok(true) => self.eval(body, scope)?,
                Err(why) => {
                    self.behind(body, why, scope)?;
                    return Ok(());
                }
            };
            total = accumulate(name, total, x, why.line)?;
            Ok(())
        })?;
        Ok(total)
    }
    /// The condition of one factor, as in `sum(i, 1$x(i)*x(i)**(-0.5))`, does
    /// not leave out the term: the other factor is still evaluated.
    fn unguarded(&self, name: &str, body: Id, mut why: Diagnostic) -> Diagnostic {
        let exprs = &self.program.exprs;
        let mut todo = vec![body];
        while let Some(id) = todo.pop() {
            match &exprs[id].expr {
                Expr::Binary(Op::Mul | Op::Div, a, b) => todo.extend([*a, *b]),
                Expr::Chain(chain) if chain.product() => todo.extend(chain.operands()),
                Expr::Binary(Op::When, ..)
                    if name == "sum" && why.message.starts_with("Division by zero") =>
                {
                    why.message.push_str(
                        ". A $ condition on one factor does not leave out the term. If the zero is where the condition is false, move the condition to the index: sum(i$x(i), ...)",
                    );
                    break;
                }
                _ => {}
            }
        }
        why
    }

    pub fn label_text(&self, arg: Id, env: &Env) -> Result<String> {
        match &self.program.exprs[arg].expr {
            Expr::Text(text) => Ok(text.trim_end().to_ascii_lowercase()),
            Expr::Ref(r)
                if matches!(r.attr.as_str(), "tl" | "te" | "ts")
                    || r.name == "system" && !r.attr.is_empty() =>
            {
                let text = self.text_value(r, env, 0)?.unwrap_or_default();
                Ok(text.to_ascii_lowercase())
            }
            Expr::Ref(r) if r.args.is_empty() && r.attr.is_empty() => {
                let Some(k) = self.bound(r, env)? else {
                    return Ok(String::new());
                };
                Ok(self.labels.key(k).join("."))
            }
            _ => Ok(format!("{:?}", self.eval(arg, env)?)),
        }
    }
    pub fn order_or_card(&self, name: &str, args: &[Id], env: &Env, line: usize) -> Result<f64> {
        let first = args.first().map(|&i| &self.program.exprs[i].expr);
        if matches!(first, Some(Expr::Text(_)))
            || matches!(first,Some(Expr::Ref(r)) if matches!(r.attr.as_str(),"tl"|"ts"|"te") || r.name=="system" && !r.attr.is_empty())
        {
            // Text functions count characters in the original spelling.
            // Label matching has separate case and whitespace rules.
            let pos = if name == "ord" && args.len() == 2 {
                self.eval(args[1], env)? as usize
            } else {
                1
            };
            let text = match first {
                Some(Expr::Text(text)) => text.clone(),
                Some(Expr::Ref(r)) => self
                    .text_value(r, env, 0)?
                    .ok_or_else(|| Diagnostic::gap(line, "expected text attribute"))?,
                _ => return Err(Diagnostic::gap(line, "expected text operand")),
            };
            if name == "card" {
                return Ok(text.chars().count() as f64);
            }
            return Ok(pos
                .checked_sub(1)
                .and_then(|n| text.chars().nth(n))
                .map_or(0.0, |c| f64::from(c as u32)));
        }
        if let Some(Expr::Ref(r)) = first
            && args.len() == 1
            && r.args.is_empty()
            && r.attr.is_empty()
        {
            let index = &r.name;
            if name == "card" {
                if let Some(f) = self.field(index) {
                    return self.field_count(index, f, line);
                }
                if let Some(p) = self.params.get(index) {
                    return Ok(p.values.len() as f64);
                }
                if let Some(s) = self.set(index) {
                    return Ok(s.elements.len() as f64);
                }
                return Err(Diagnostic::eval(
                    line,
                    format!("card(): unknown set '{index}'"),
                ));
            }
            let missing = || {
                Diagnostic::eval(
                    line,
                    format!("ord({index}): index is not currently controlled"),
                )
            };
            let Some(k) = self.bound(r, env).map_err(|_| missing())? else {
                return Ok(0.0);
            };
            let s = self.set(index).ok_or_else(missing)?;
            if k.len() != 1 {
                return Err(Diagnostic::eval(
                    line,
                    format!("ord({index}): only 1-dimensional sets are supported"),
                ));
            }
            if s.unordered && self.source.modes(line).has(Mode::Order) {
                return Err(Diagnostic::eval(
                    line,
                    format!("ord({index}): set '{}' {UNORDERED}", self.root(index)),
                ));
            }
            return Ok(s.position(k).map_or(0.0, |pos| (pos + 1) as f64));
        }
        Err(single_name(name, line))
    }
}

fn single_name(function: &str, line: usize) -> Diagnostic {
    let what = if function == "ord" {
        "a single set index identifier"
    } else {
        "a single set or parameter name"
    };
    Diagnostic::eval(line, format!("{function}() expects {what}"))
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::{Value, json};
    fn sample(source: &str) -> Value {
        run(&Job {
            source: source.into(),
            ..Job::default()
        })
    }
    #[test]
    fn local_rebinds_only_the_outer_index() {
        let out = sample(
            "set i/a,b/; parameter v(i)/a 1,b 2/,r(i),t(i);
             t(i)=0; r(i)=sum(i.local,v(i))+v(i);
             loop(i, loop(i.local, t(i)=t(i)+1); t(i)=10*t(i));",
        );
        let params = &out["state"]["params"];
        assert_eq!(
            params["r"]["records"],
            json!([[["a"], 4.], [["b"], 5.]]),
            "{out}"
        );
        assert_eq!(params["t"]["records"], json!([[["a"], 11.], [["b"], 20.]]));
        for indices in ["i,i.local", "i.local,i.local"] {
            let out = sample(&format!("set i/a,b/;scalar s;s=sum(({indices}),1);"));
            assert_eq!(out["error"]["message"], "Duplicate controlling index 'i'");
        }
    }

    #[test]
    fn sameas_reads_the_explanatory_text_of_a_label() {
        let out = sample(
            "set t /a 'Coal', b 'gas'/; scalar n, m; n = sum(t$sameas(t.te,'coal'), ord(t));
             m = sum(t$sameas(t.tl,'b'), ord(t));",
        );
        let params = &out["state"]["params"];
        assert_eq!(params["n"]["records"], json!([[[], 1.]]), "{out}");
        assert_eq!(params["m"]["records"], json!([[[], 2.]]));
    }

    #[test]
    fn numeric_writes_consume_draws_by_cardinality_without_reordering_sums() {
        let v = sample(
            "set i /n1*n3/, s(i) /n1,n2/; alias(i,j);
             parameter p(i,j), q(i,j), a(i,j) /n1.n1 1e16, n1.n2 1, n2.n1 -1e16/;
             variable x(i,j); scalar mismatches, total;
             execseed=17; p(i,s)=uniform(0,1);
             execseed=17; q(s,i)=uniform(0,1);
             execseed=17; x.l(i,s)=uniform(0,1);
             mismatches=sum((i,s),(p(i,s)<>q(s,i))+(x.l(i,s)<>q(s,i)));
             total=sum((i,s),a(i,s));",
        );
        for name in ["mismatches", "total"] {
            assert_eq!(v["state"]["params"][name]["records"], json!([]), "{v}");
        }
    }

    #[test]
    fn multi_index_reads_size_an_empty_set_only_when_evaluated() {
        let v = sample(
            "set u/a,b/; alias(u,v); set s; option clear=s; display$0 s('a','b');
             display s, s('a','b'), s; scalar n; n=sum(s(u,v),1);",
        );
        let display = &v["state"]["displays"];
        assert_eq!(display[0]["dim"], 1, "{v}");
        assert_eq!(display[2]["dim"], 2);
        assert_eq!(v["state"]["sets"]["s"]["domain"], json!(["*", "*"]));
        let v = sample("set s; option clear=s; display s('a','b'),s('a');");
        assert_eq!(
            v["error"]["message"], "Index arity mismatch for 's': expected 2, got 1",
            "{v}"
        );
    }

    #[test]
    fn relation_names_bind_their_key_and_allow_fresh_control() {
        let v = sample(
            "set i/a,b,c/,t(i)/a,c/; parameter v(i)/a 1,b 2,c 3/,p(i),r(i),u(i); p(t(i))=v(t);scalar q; q=sum(t(i),v(t));loop(t(i),r(t)=v(i););u(t(i))=sum(t,v(t));",
        );
        let p = &v["state"]["params"];
        assert_eq!(p["p"]["records"], json!([[["a"], 1.], [["c"], 3.]]), "{v}");
        assert_eq!(p["r"], p["p"]);
        assert_eq!(p["q"]["records"], json!([[[], 4.]]));
        assert_eq!(p["u"]["records"], json!([[["a"], 4.], [["c"], 4.]]));
    }
    #[test]
    fn sameas_restricts_a_relation_without_losing_its_tuple_or_subsets() {
        let v = sample(
            "set i/i1*i6/,s(i)/i1,i2,i5/,a(i,i)/i1.i3,i2.i4,i3.i5,i5.i5/;
             alias(i,j,u,v);
             parameter x(i,i),p(i,i),q(i,i),d(i);
             x(i,j)=10*ord(i)+ord(j);
             p(i,j)=sum(a(s,v)$(sameas(s,i)$sameas(j,v)),x(a));
             q(i,j)=sum(a(s,v)$(sameas(v,j) and sameas(i,s)),x(s,v));
             d(i)=sum(a(u,v)$(sameas(i,u) and sameas(v,u)),x(a));",
        );
        let p = &v["state"]["params"];
        assert_eq!(
            p["p"]["records"],
            json!([
                [["i1", "i3"], 13.],
                [["i2", "i4"], 24.],
                [["i5", "i5"], 55.]
            ]),
            "{v}"
        );
        assert_eq!(p["q"], p["p"]);
        assert_eq!(p["d"]["records"], json!([[["i5"], 55.]]));
    }

    #[test]
    fn sameas_equation_guard_preserves_column_order() {
        let v = run(&Job {
            source: "set i/i1*i6/,a(i,i)/i4.i1,i1.i5,i2.i4/; alias(i,j,u,v);
                     variable x(i,i),z; equation row(i,i),obj;
                     row(i,j)$sum(a(u,v)$(sameas(u,i)$sameas(v,j)),1).. x(i,j)=e=1;
                     obj.. z=e=0; model m/all/; solve m using lp minimizing z;"
                .into(),
            options: crate::Options {
                check_only: true,
                ..Default::default()
            },
        });
        assert_eq!(
            v["solves"][0]["columns"],
            json!([
                ["z", []],
                ["x", ["i1", "i5"]],
                ["x", ["i2", "i4"]],
                ["x", ["i4", "i1"]]
            ]),
            "{v}"
        );
    }

    #[test]
    fn sameas_cannot_hide_a_failing_predicate_or_rebind_itself() {
        let v = sample(
            "set i/i1*i6/, a(i,i)/i3.i5/; alias(i,j,u,v);
             parameter p(i,i);
             p(i,j)$(ord(i)=1)=sum(a(u,v)$((1/0) and sameas(i,u) and sameas(j,v)),1);",
        );
        assert_eq!(v["error"]["message"], "Division by zero", "{v}");
        let v = sample(
            "set i/i1*i20/, a(i)/i3,i5/; alias(i,j);
             parameter p(i); p(a(i))=sum(a(j)$sameas(j,a),1);",
        );
        assert_eq!(
            v["state"]["params"]["p"]["records"],
            json!([[["i3"], 2.], [["i5"], 2.]]),
            "{v}"
        );
    }

    #[test]
    fn text_ord_and_card_use_characters_and_the_original_spelling() {
        let out = sample(
            "set i 'My Set' /'Hello' 'First item','World'/;
            scalars a,b,c,d,e,g,h,t; parameter p(i), q(i),r(i),n(i);
            a=card('abc  '); b=ord('Abc',1); c=card(i.ts); d=ord(i.ts);
            e=ord('Téλ',3); g=ord('ab  ',4); h=ord('A',0); t=ord(system.tab);
            p(i)=ord(i.tl,1); q(i)=card(i.te);r(i)=ord(i.te,1);n(i)=card(i.te('Hello'));",
        );
        let p = &out["state"]["params"];
        for (name, value) in [
            ("a", 5.),
            ("b", 65.),
            ("c", 6.),
            ("d", 77.),
            ("e", 955.),
            ("g", 32.),
            ("t", 9.),
        ] {
            assert_eq!(p[name]["records"], json!([[[], value]]), "{out}");
        }
        assert_eq!(p["h"]["records"], json!([]), "{out}");
        assert_eq!(
            p["p"]["records"],
            json!([[["hello"], 72.], [["world"], 87.]]),
            "{out}"
        );
        assert_eq!(p["q"]["records"], json!([[["hello"], 10.]]), "{out}");
        assert_eq!(p["r"]["records"], json!([[["hello"], 70.]]), "{out}");
        assert_eq!(
            p["n"]["records"],
            json!([[["hello"], 10.], [["world"], 10.]]),
            "{out}"
        );
    }

    #[test]
    fn huge_circular_offsets_rotate_every_member() {
        let out = sample(
            "set i /a,b,c/; parameter p(i) /a 1,b 2,c 3/,q(i),r(i),s(i);
            q(i)=p(i++1e40); r(i)=p(i--1e40); s(i)=p(i+1e40);",
        );
        let p = &out["state"]["params"];
        assert_eq!(
            p["q"]["records"],
            json!([[["a"], 2.], [["b"], 3.], [["c"], 1.]]),
            "{out}"
        );
        assert_eq!(
            p["r"]["records"],
            json!([[["a"], 3.], [["b"], 1.], [["c"], 2.]]),
            "{out}"
        );
        assert_eq!(p["s"]["records"], json!([]), "{out}");
    }

    #[test]
    fn shift_and_stage() {
        let v =
            sample("set i /a,b,c/;parameter p(i) /a 4,b 2/;p(i)=p(i-1);display p;p(i)=p(i++1);");
        assert_eq!(
            v["state"]["displays"][0]["data"],
            json!([[["b"], 4.0], [["c"], 2.0]]),
            "{v}"
        );
        assert_eq!(
            v["state"]["params"]["p"]["records"],
            json!([[["a"], 4.0], [["b"], 2.0]])
        );
    }
    #[test]
    fn domain_conjunctions_skip_later_filters_in_dollar_order() {
        let out = sample(
            "set i /a,b/; scalar x /2/, y, z;
             x$((0 and 1/0)$1)=5;
             y=sum(i$((1/0 and 1)$0),1);
             z=sum(i,1$(0 and 1/0));",
        );
        let p = &out["state"]["params"];
        assert_eq!(p["x"]["records"], json!([[[], 2.]]), "{out}");
        for name in ["y", "z"] {
            assert_eq!(p[name]["records"], json!([]), "{out}");
        }
    }

    #[test]
    fn only_a_domain_conjunction_skips_a_failing_right_operand() {
        for stmt in [
            "x$((0 and 1/0)$(1/0))=1;",
            "x$((1/0 and 0)$1)=1;",
            "x=(0 and 1/0);",
            "if(0 and 1/0,x=1;);",
            "abort$(0 and 1/0);",
            "x=prod(i,1$(0 and 1/0));",
        ] {
            let out = sample(&format!("set i /a,b/; scalar x; {stmt}"));
            assert_eq!(out["error"]["message"], "Division by zero", "{stmt}: {out}");
        }
    }

    #[test]
    fn literal_and_index_equalities_keep_the_relation_binding() {
        let result = sample(
            "set i /i1*i10/, s(i) /i1*i8/, t /a,b/; alias(i,k,v);
             set arc(i,t) /i1.a,i3.a,i7.b/;
             parameter x(i,t,i,i) /i1.a.i4.i1 7,i3.a.i4.i3 -2,i7.b.i4.i7 eps/,
                       y(t), q(t);
             q(t)=sum((arc(k,t),s,v)$sameas(s,'i9')$sameas(v,k),1/0);
             y(t)=sum((arc(k,t),s,v)$sameas('I4',s)$sameas(k,v),x(arc,s,v));",
        );
        let p = &result["state"]["params"];
        assert_eq!(
            p["y"]["records"],
            json!([[["a"], 5.], [["b"], "EPS"]]),
            "{result}"
        );
        assert_eq!(p["q"]["records"], json!([]), "{result}");
    }

    #[test]
    fn a_literal_restricts_the_walk_but_cannot_hide_earlier_errors() {
        let v = sample(
            "set i /i1*i20/, s(i) /i2*i8/; alias(i,k);
             scalar total; total=sum((s,k)$(1/0)$sameas(s,'i1'),1);",
        );
        assert_eq!(v["error"]["message"], "Division by zero", "{v}");
        let v = sample(
            "set i /i1*i400/; alias(i,k,u);
             scalar total; total=sum((i,k,u)$sameas(k,'i2'),1);",
        );
        assert_eq!(
            v["state"]["params"]["total"]["records"],
            json!([[[], 160_000.]]),
            "{v}"
        );
    }

    #[test]
    fn filtered_product_and_index_attributes() {
        let v = sample(
            "set i /i1*i3/;alias(i,j);scalar x; x=sum((i,j)$(ord(i)<ord(j)),i.pos+j.pos);display x;",
        );
        assert_eq!(v["state"]["displays"][0]["data"], 12.0, "{v}");
    }
    #[test]
    fn singleton_and_membership() {
        let v = sample(
            "set i/a,b/;singleton set s(i);s(i)=sameas(i,'B');parameter p(i);p(i)=ord(i);scalar r;r=p(s);display r;",
        );
        assert_eq!(v["state"]["displays"][0]["data"], 2.0, "{v}");
    }
}
