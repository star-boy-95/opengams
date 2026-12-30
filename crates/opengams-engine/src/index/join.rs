//! The order in which an indexed operation finds its tuples. Records that
//! must exist for a condition to hold, or for a factor not to be zero,
//! restrict the walk: it goes through the smallest set or the fewest
//! matching records first. This order can be seen in random draws, and in
//! the first of several errors, so it has to be chosen as documented here.
use super::{Domain, Env, Expr, Guard, Id, Key, Label, Op, Reference, Result, Runtime};
use crate::arithmetic::{EPS, neg};
use crate::error::Diagnostic;
use crate::fields::{LEVEL, MARGINAL};
use crate::sparse::compatible;
use crate::store::{Parameter, Set};
use std::rc::Rc;

/// Tuples that a walk may visit without any record to restrict it. This is
/// a matter of hours, so that such a statement lacks a condition. In 32
/// bits the count cannot go that far.
pub(crate) const MAX_VISITS: usize = if usize::BITS > 32 {
    10_000_000_000_u64 as usize
} else {
    4_000_000_000
};
/// A label that no record has, for the element of an empty singleton set.
const NONE: Label = Label::MAX;
const MAX_WIDTH: usize = 20;

/// The records that may restrict a walk besides the conditions.
#[derive(Clone, Copy)]
pub(crate) enum Drivers<'t> {
    None,
    /// The factors of a term that is zero without them.
    Term(Id),
    /// The factors of a value, if it is assigned to records of the target.
    Value(Id, &'t Reference),
    /// The same for the members of a set.
    Members(Id, &'t Reference),
    /// The present records of a target, provided that no condition can fail.
    Erase(&'t Reference),
    /// The same whatever the conditions are.
    Records(&'t Reference),
}

#[derive(Clone, Copy)]
enum Source<'a> {
    Parameter(&'a Parameter),
    Set(&'a Set),
    /// The pairs of equal labels.
    Same,
}

#[derive(Clone, Copy)]
struct Part {
    slot: usize,
    /// The index with this one label.
    axis: Option<usize>,
}

#[derive(Clone)]
struct Atom<'a> {
    source: Source<'a>,
    parts: Vec<Part>,
}

/// Where the label of a slot comes from that no index of the walk fills.
enum Outer<'a> {
    Literal(Label),
    Bound(&'a str, usize),
    Single(&'a Set, usize),
}

struct Step<'a> {
    kind: Kind<'a>,
    tests: Vec<Atom<'a>>,
}

enum Kind<'a> {
    Scan {
        set: &'a Set,
        start: usize,
        width: usize,
    },
    Lookup {
        source: Source<'a>,
        width: usize,
        positions: Vec<usize>,
        fixed: Vec<usize>,
        /// Slots to fill, with their places among the free positions.
        fills: Vec<(usize, usize)>,
        members: Vec<(usize, &'a Set)>,
        repeats: Vec<(usize, usize)>,
    },
}

pub(crate) struct Join<'a> {
    line: usize,
    axes: Vec<(String, std::ops::Range<usize>)>,
    implied: Vec<(&'a str, Vec<usize>)>,
    outer: Vec<Outer<'a>>,
    before: Vec<Atom<'a>>,
    checks: Vec<(Atom<'a>, usize)>,
    steps: Vec<Step<'a>>,
    guards: Vec<Guard<'a>>,
    sorted: bool,
    /// Whether factors restrict the walk.
    pub(crate) driven: bool,
}

#[cfg(test)]
thread_local! {
    /// Tuples and parts of tuples looked at, to test the growth.
    pub(crate) static VISITS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}
#[cfg(test)]
pub(super) fn count_visit() {
    VISITS.with(|n| n.set(n.get() + 1));
}
#[cfg(not(test))]
#[inline(always)]
pub(super) fn count_visit() {}

pub(crate) fn too_dense(line: usize, size: usize) -> Diagnostic {
    let size = if size == usize::MAX {
        "too many".to_string()
    } else {
        size.to_string()
    };
    Diagnostic::gap(
        line,
        format!(
            "the indices run over {size} tuples, more than the limit of {MAX_VISITS}. Restrict them by a condition on a set or parameter, such as $p(i,j)"
        ),
    )
}

pub(crate) fn constant(rt: &Runtime<'_>, id: Id) -> Option<f64> {
    match rt.program.exprs[id].expr {
        Expr::Number(x) => Some(x),
        Expr::Neg(arg) => Some(neg(constant(rt, arg)?)),
        _ => None,
    }
}

/// The conditions that must all hold, in the order of evaluation.
pub(crate) fn conjuncts(rt: &Runtime<'_>, id: Id, out: &mut Vec<Id>) {
    match &rt.program.exprs[id].expr {
        Expr::Chain(chain) if chain.links.iter().all(|s| s.op == Op::And) => {
            for part in chain.operands() {
                conjuncts(rt, part, out);
            }
        }
        &Expr::Binary(Op::And, first, second) | &Expr::Binary(Op::When, second, first) => {
            conjuncts(rt, first, out);
            conjuncts(rt, second, out);
        }
        _ => out.push(id),
    }
}

/// p for a condition such as p > 0, which only a stored p can meet.
fn implied(rt: &Runtime<'_>, id: Id) -> Option<Id> {
    let Expr::Binary(op, left, right) = rt.program.exprs[id].expr else {
        return None;
    };
    let limit = constant(rt, right)?;
    let holds = match op {
        Op::Gt => limit >= 0.,
        Op::Lt => limit <= 0.,
        Op::Ne => limit == 0.,
        _ => false,
    };
    holds.then_some(left)
}

/// Whether an expression cannot fail or give a special value, so that a
/// term with a zero factor may be skipped. `reads` tells that this depends
/// on stored values, and `special` that they may be NA, UNDF or infinite.
struct Safety<'a, 'p> {
    rt: &'a Runtime<'p>,
    reads: bool,
    special: bool,
    /// The parameters among them, and whether there are fields as well.
    names: Vec<String>,
    fields: bool,
}

impl<'a, 'p> Safety<'a, 'p> {
    fn new(rt: &'a Runtime<'p>) -> Self {
        Self {
            rt,
            reads: false,
            special: false,
            names: Vec::new(),
            fields: false,
        }
    }

    fn read(&mut self, special: bool) {
        self.reads = true;
        self.special |= special;
    }

    fn reference(&mut self, r: &Reference) -> bool {
        let rt = self.rt;
        r.args.iter().all(|&arg| {
            let Expr::Binary(Op::Add | Op::Sub | Op::Lead | Op::Lag, base, lag) =
                rt.program.exprs[arg].expr
            else {
                return true;
            };
            let Expr::Ref(index) = &rt.program.exprs[base].expr else {
                return false;
            };
            let (Some(lag), Some(set)) = (constant(rt, lag), rt.set(&index.name)) else {
                return false;
            };
            self.read(set.unordered);
            lag.fract() == 0.
        })
    }

    fn condition(&mut self, id: Id) -> bool {
        match &self.rt.program.exprs[id].expr {
            Expr::Ref(r) => r.attr != "val" && self.reference(r),
            _ => self.value(id),
        }
    }

    fn value(&mut self, id: Id) -> bool {
        let rt = self.rt;
        let operator = |op: Op, right: Id| match op {
            Op::Add | Op::Sub | Op::Mul | Op::When => true,
            Op::Eq | Op::Ne | Op::Lt | Op::Le | Op::Gt | Op::Ge => true,
            Op::And | Op::Or | Op::Imp | Op::Eqv | Op::Xor => true,
            Op::Div => constant(rt, right).is_some_and(|x| x.abs() > 1e-300),
            _ => false,
        };
        match &rt.program.exprs[id].expr {
            Expr::Number(x) => x.is_finite(),
            Expr::Neg(arg) | Expr::Not(arg) => self.value(*arg),
            &Expr::Binary(op, a, b) => self.value(a) && self.value(b) && operator(op, b),
            Expr::Chain(chain) => {
                self.value(chain.first)
                    && chain
                        .links
                        .iter()
                        .all(|s| self.value(s.right) && operator(s.op, s.right))
            }
            Expr::Call(name, args) => match (name.as_str(), args.as_slice()) {
                ("sum", &[domain, body]) => {
                    let mut conds = Vec::new();
                    if let Expr::Binary(Op::When, _, cond) = rt.program.exprs[domain].expr {
                        conjuncts(rt, cond, &mut conds);
                    }
                    self.value(body) && conds.into_iter().all(|id| self.value(id))
                }
                // The values of the symbol do not matter.
                ("ord" | "card", &[arg]) => Safety::new(rt).value(arg),
                ("abs" | "sqr", args) => args.iter().all(|&id| self.value(id)),
                ("sameas" | "diag", args) => args.iter().all(|&id| {
                    matches!(rt.program.exprs[id].expr, Expr::Text(_)) || self.value(id)
                }),
                _ => false,
            },
            Expr::Ref(r) => {
                if !self.reference(r) {
                    return false;
                }
                if r.attr.is_empty()
                    && let Some(p) = rt.params.get(&r.name)
                {
                    self.read(p.special);
                    self.names.push(r.name.clone());
                    return true;
                }
                if rt.set(&r.name).is_some() {
                    return r.attr != "val";
                }
                let field = match r.attr.as_str() {
                    "" | "l" => LEVEL,
                    "m" => MARGINAL,
                    _ => return false, // bounds are often infinite
                };
                let Some(f) = rt.vars.get(&r.name) else {
                    return false;
                };
                // Results to be collected can hold any value.
                self.fields = true;
                self.read(f.special(field) || rt.results_pending());
                true
            }
            _ => false,
        }
    }
}

/// The factors of a product. Without a record of any of them it is zero.
fn factors(rt: &Runtime<'_>, id: Id, out: &mut Vec<Id>) {
    match &rt.program.exprs[id].expr {
        &Expr::Binary(Op::Mul, a, b) => {
            factors(rt, a, out);
            factors(rt, b, out);
        }
        &Expr::Binary(Op::Div, a, _) | &Expr::Neg(a) => factors(rt, a, out),
        &Expr::Binary(Op::When, a, cond) => {
            conjuncts(rt, cond, out);
            factors(rt, a, out);
        }
        Expr::Chain(chain)
            if chain
                .links
                .iter()
                .all(|s| matches!(s.op, Op::Mul | Op::Div)) =>
        {
            factors(rt, chain.first, out);
            for link in chain.links.iter().filter(|s| s.op == Op::Mul) {
                factors(rt, link.right, out);
            }
        }
        _ => out.push(id),
    }
}

impl<'a> Source<'a> {
    fn len(self, rt: &Runtime<'_>) -> usize {
        match self {
            Self::Parameter(p) => p.values.len(),
            Self::Set(s) => s.elements.len(),
            Self::Same => rt.labels.spelling.len(),
        }
    }
    fn distinct(self, rt: &Runtime<'_>, width: usize) -> Rc<[usize]> {
        match self {
            Self::Parameter(p) => p.reverse.distinct(&p.values, width),
            Self::Set(s) => s.reverse.distinct(&s.elements, width),
            Self::Same => vec![rt.labels.spelling.len().max(1); width].into(),
        }
    }
    fn contains(self, key: &[Label]) -> bool {
        match self {
            Self::Parameter(p) => p.values.contains_key(key),
            Self::Set(s) => s.contains(key),
            Self::Same => key.iter().all(|&x| x == key[0] && x != NONE),
        }
    }
    fn each(
        self,
        rt: &Runtime<'_>,
        width: usize,
        positions: &[usize],
        fixed: &[Label],
        visit: &mut dyn FnMut(&[Label]) -> Result<bool>,
    ) -> Result<()> {
        match self {
            Self::Parameter(p) => p
                .reverse
                .matching(&p.values, width, positions, fixed, visit),
            Self::Set(s) => s
                .reverse
                .matching(&s.elements, width, positions, fixed, visit),
            Self::Same => match fixed {
                [] => {
                    for x in rt.labels.universe() {
                        if !visit(&[x, x])? {
                            break;
                        }
                    }
                    Ok(())
                }
                &[x] if x != NONE => visit(&[x]).map(|_| ()),
                _ => Ok(()),
            },
        }
    }
}

/// Compiles the parts of the atoms. Slots hold one label each: first those
/// of the indices, then literals and labels bound outside the walk.
struct Builder<'a, 'd, 'p> {
    rt: &'a Runtime<'p>,
    env: &'d Env,
    domain: &'d Domain,
    axes: Vec<(&'a Set, std::ops::Range<usize>)>,
    implied: Vec<(&'a str, Vec<usize>)>,
    slots: usize,
    outer: Vec<Outer<'a>>,
}

impl<'a> Builder<'a, '_, '_> {
    fn outer(&mut self, outer: Outer<'a>) -> Part {
        self.outer.push(outer);
        self.slots += 1;
        Part {
            slot: self.slots - 1,
            axis: None,
        }
    }

    fn index(&mut self, name: &'a str, out: &mut Vec<Part>) -> Option<()> {
        if let Some(axis) = self.domain.axes.iter().position(|a| a == name) {
            let slots = self.axes[axis].1.clone();
            let axis = (slots.len() == 1).then_some(axis);
            out.extend(slots.map(|slot| Part { slot, axis }));
        } else if let Some((_, slots)) = self.implied.iter().find(|(n, _)| *n == name) {
            out.extend(slots.iter().map(|&slot| Part { slot, axis: None }));
        } else if let Some(key) = self.env.get(name) {
            for n in 0..key.len() {
                let part = self.outer(Outer::Bound(name, n));
                out.push(part);
            }
        } else {
            let set = self.rt.set(name).filter(|s| s.singleton)?;
            for n in 0..set.dim.max(1) {
                let part = self.outer(Outer::Single(set, n));
                out.push(part);
            }
        }
        Some(())
    }

    /// None for a lag, or for a label or index that cannot be resolved.
    fn key(&mut self, args: &'a [Id], nested: bool, out: &mut Vec<Part>) -> Option<()> {
        let rt = self.rt;
        for &arg in args {
            match &rt.program.exprs[arg].expr {
                Expr::Text(text) => {
                    let label = rt.labels.find(text)?;
                    let part = self.outer(Outer::Literal(label));
                    out.push(part);
                }
                Expr::Ref(r) if r.args.is_empty() && r.attr.is_empty() => {
                    self.index(&r.name, out)?;
                }
                Expr::Ref(r) if r.args.is_empty() && nested && r.attr == "local" => {
                    self.index(&r.name, out)?;
                }
                Expr::Ref(r) if nested => self.key(&r.args, true, out)?,
                _ => return None,
            }
        }
        Some(())
    }

    /// A record of the source restricts the walk only if every tuple that
    /// it leaves out would also pass the check of its domain.
    fn permitted(&self, args: &'a [Id], domain: &[String]) -> bool {
        let rt = self.rt;
        args.len() != domain.len()
            || args.iter().zip(domain).all(|(&arg, d)| {
                if rt.root(d) == "*" {
                    return true;
                }
                match &rt.program.exprs[arg].expr {
                    Expr::Text(text) => {
                        let (label, set) = (rt.labels.find(text), rt.set(d));
                        label.is_some_and(|x| set.is_some_and(|s| s.contains(&[x])))
                    }
                    Expr::Ref(r)
                        if r.args.is_empty()
                            && self.domain.axes.contains(&r.name)
                            && rt.set(&r.name).is_some_and(|s| s.dim == 1) =>
                    {
                        rt.declared_subset(&r.name, d)
                            || rt.set(d).is_some_and(|s| s.dim > 1)
                            || compatible(rt, &r.name, d, &Env::default())
                    }
                    _ => true,
                }
            })
    }

    /// A plain reference to a set or parameter, or sameas(i,j).
    fn atom(&mut self, id: Id, nested: bool) -> Option<Atom<'a>> {
        match &self.rt.program.exprs[id].expr {
            Expr::Call(name, args) if name == "sameas" && args.len() == 2 => {
                let mut parts = Vec::with_capacity(2);
                self.key(args, false, &mut parts)?;
                (parts.len() == 2).then_some(Atom {
                    source: Source::Same,
                    parts,
                })
            }
            Expr::Ref(r) => self.reference(r, nested),
            _ => None,
        }
    }

    fn reference(&mut self, r: &'a Reference, nested: bool) -> Option<Atom<'a>> {
        let rt = self.rt;
        if !r.attr.is_empty() || r.args.is_empty() {
            return None;
        }
        let mut parts = Vec::with_capacity(r.args.len());
        self.key(&r.args, nested, &mut parts)?;
        if parts.len() > MAX_WIDTH {
            return None;
        }
        let (source, domain, width) = if let Some(p) = rt.params.get(&r.name) {
            let mut width = 0;
            for d in &p.domain {
                width += if rt.root(d) == "*" {
                    1
                } else {
                    rt.set(d)?.dim.max(1)
                };
            }
            (Source::Parameter(p), &p.domain, width)
        } else {
            let set = rt.set(&r.name)?;
            // Reading an empty set can still settle its dimension.
            if set.domain.is_empty() && set.elements.is_empty() {
                return None;
            }
            (Source::Set(set), &set.domain, set.dim)
        };
        (width == parts.len() && self.permitted(&r.args, domain)).then_some(Atom { source, parts })
    }

    /// Choose the order of the walk.
    fn plan(&self, mut atoms: Vec<Atom<'a>>, line: usize, ordered: bool) -> Join<'a> {
        let rt = self.rt;
        let mut unbound = vec![false; self.slots];
        for (_, slots) in &self.axes {
            unbound[slots.clone()].fill(true);
        }
        fn ready<'a>(atoms: &mut Vec<Atom<'a>>, unbound: &[bool]) -> Vec<Atom<'a>> {
            let is_ready = |atom: &mut Atom<'_>| !atom.parts.iter().any(|p| unbound[p.slot]);
            atoms.extract_if(.., is_ready).collect()
        }
        let before = ready(&mut atoms, &unbound);
        let prefix = |atom: &Atom<'_>| {
            let free = |p: &Part| unbound[p.slot];
            atom.parts.iter().position(free).unwrap_or(0)
        };
        let checks = atoms.iter().map(|atom| (atom.clone(), prefix(atom)));
        let checks = checks.filter(|&(_, bound)| bound > 0).collect();
        let mut waiting: Vec<_> = (0..self.axes.len()).collect();
        let mut chosen = Vec::with_capacity(waiting.len());
        let mut steps = Vec::with_capacity(waiting.len());
        while !waiting.is_empty() {
            let size = |axis: usize| self.axes[axis].0.elements.len();
            let mut index = waiting[0];
            for &axis in &waiting[1..] {
                if size(axis) < size(index) {
                    index = axis;
                }
            }
            let mut best = size(index) as f64;
            let mut record = None;
            for (n, atom) in atoms.iter().enumerate() {
                let mut new = Vec::new();
                let free = |p: &&Part| unbound[p.slot];
                if !atom.parts.iter().filter(free).all(|p| {
                    p.axis.is_some_and(|axis| {
                        if !new.contains(&axis) {
                            new.push(axis);
                        }
                        true
                    })
                }) {
                    continue;
                }
                let mut count = atom.source.len(rt) as f64;
                if count > 0. {
                    let distinct = atom.source.distinct(rt, atom.parts.len());
                    for (part, &labels) in atom.parts.iter().zip(&*distinct) {
                        if !unbound[part.slot] {
                            count /= labels as f64;
                        }
                    }
                }
                let cost = count.powf(1. / new.len() as f64);
                // An index over the records has to be worth building.
                if cost < best * if record.is_none() { 0.5 } else { 1. } {
                    best = cost;
                    record = Some((n, new));
                }
            }
            let (kind, bound) = if let Some((n, new)) = record {
                (self.lookup(atoms.remove(n), &unbound), new)
            } else {
                let (set, slots) = &self.axes[index];
                let kind = Kind::Scan {
                    set,
                    start: slots.start,
                    width: slots.len(),
                };
                (kind, vec![index])
            };
            for axis in bound {
                waiting.retain(|&a| a != axis);
                unbound[self.axes[axis].1.clone()].fill(false);
                chosen.push(axis);
            }
            let tests = ready(&mut atoms, &unbound);
            steps.push(Step { kind, tests });
        }
        Join {
            line,
            axes: self
                .domain
                .axes
                .iter()
                .cloned()
                .zip(self.axes.iter().map(|(_, slots)| slots.clone()))
                .collect(),
            implied: Vec::new(),
            outer: Vec::new(),
            before,
            checks,
            steps,
            guards: Vec::new(),
            sorted: ordered && !chosen.is_sorted(),
            driven: false,
        }
    }

    fn lookup(&self, atom: Atom<'a>, unbound: &[bool]) -> Kind<'a> {
        let width = atom.parts.len();
        let (mut positions, mut fixed) = (Vec::new(), Vec::new());
        let (mut fills, mut members, mut repeats) = (Vec::new(), Vec::new(), Vec::new());
        let mut free = 0;
        for (n, part) in atom.parts.iter().enumerate() {
            if !unbound[part.slot] {
                positions.push(n);
                fixed.push(part.slot);
                continue;
            }
            if let Some(&(_, first)) = fills.iter().find(|&&(slot, _)| slot == part.slot) {
                repeats.push((free, first));
            } else {
                fills.push((part.slot, free));
                let control = part.axis.map(|axis| self.axes[axis].0);
                if let Some(set) = control
                    && !matches!(atom.source, Source::Set(s) if std::ptr::eq(s, set))
                {
                    members.push((free, set));
                }
            }
            free += 1;
        }
        Kind::Lookup {
            source: atom.source,
            width,
            positions,
            fixed,
            fills,
            members,
            repeats,
        }
    }
}

impl Domain {
    /// Plan a walk over the records. None if a relation of the domain
    /// cannot take part, which is then tested for every tuple. An ordered
    /// walk visits the tuples in the order of the Cartesian product.
    pub(crate) fn join<'a>(
        &self,
        rt: &'a Runtime<'_>,
        env: &Env,
        drivers: Drivers<'a>,
        ordered: bool,
    ) -> Option<Join<'a>> {
        let mut builder = Builder {
            rt,
            env,
            domain: self,
            axes: Vec::with_capacity(self.axes.len()),
            implied: Vec::new(),
            slots: 0,
            outer: Vec::new(),
        };
        for name in &self.axes {
            let set = rt.set(name)?;
            let start = builder.slots;
            builder.slots += set.dim.max(1);
            builder.axes.push((set, start..builder.slots));
        }
        let mut atoms = Vec::new();
        for &id in &self.relations {
            let atom = builder.atom(id, true)?;
            if let Expr::Ref(r) = &rt.program.exprs[id].expr
                && self.implied.contains(&id)
                && !self.axes.contains(&r.name)
            {
                let slots = atom.parts.iter().map(|p| p.slot).collect();
                builder.implied.retain(|(name, _)| *name != r.name);
                builder.implied.push((&r.name, slots));
            }
            atoms.push(atom);
        }
        let mut conds = Vec::new();
        for &id in &self.filters {
            if !self.relations.contains(&id) {
                conjuncts(rt, id, &mut conds);
            }
        }
        // Conditions apply in order. One that may fail is evaluated for
        // every tuple that meets those before it, so no record of a later
        // condition may rule out a tuple first. Later records also wait
        // for conditions that may meet a special value.
        let (mut later, mut rest, mut tests) = (Vec::new(), Vec::new(), Vec::new());
        let mut known = Safety::new(rt);
        let mut special = false; // whether `later` cannot be used
        let mut safe = true;
        for &id in &conds {
            let exact = builder.atom(id, false);
            let is_exact = exact.is_some() && safe;
            let atom = exact.or_else(|| builder.atom(implied(rt, id)?, false));
            if let Some(atom) = atom
                && safe
            {
                if known.reads {
                    later.push(atom);
                    special = known.special;
                } else {
                    atoms.push(atom);
                }
            }
            if !is_exact {
                rest.push(id);
            }
            if !is_exact || known.reads {
                tests.push(id);
            }
            safe = safe && known.condition(id);
        }
        let mut driving = Vec::new();
        let mut state = Safety::new(rt);
        let mut add = |builder: &mut Builder<'a, '_, '_>, state: &mut Safety<'_, '_>, value: Id| {
            let safe = state.value(value);
            if conds.iter().fold(safe, |ok, &id| state.condition(id) && ok) {
                let mut found = Vec::new();
                factors(rt, value, &mut found);
                let found = found.into_iter();
                driving.extend(found.filter_map(|id| builder.atom(id, false)));
            }
        };
        match drivers {
            Drivers::None => {}
            Drivers::Term(value) => add(&mut builder, &mut state, value),
            Drivers::Value(value, target) => {
                if builder.reference(target, true).is_some() {
                    add(&mut builder, &mut state, value);
                }
            }
            Drivers::Members(value, target) => {
                let mut parts = Vec::new();
                conjuncts(rt, value, &mut parts);
                if builder.reference(target, true).is_some()
                    && parts.iter().chain(&conds).all(|&id| state.condition(id))
                {
                    let mut found: Vec<_> =
                        parts.iter().filter_map(|&id| implied(rt, id)).collect();
                    for &id in &parts {
                        factors(rt, id, &mut found);
                    }
                    let found = found.into_iter();
                    driving.extend(found.filter_map(|id| builder.atom(id, false)));
                }
            }
            Drivers::Erase(target) => {
                if conds.iter().all(|&id| state.condition(id)) {
                    driving.extend(builder.reference(target, true));
                }
            }
            Drivers::Records(target) => driving.push(builder.reference(target, true)?),
        }
        // With a special value among them every tuple has to be visited,
        // apart from those that the first conditions rule out.
        let sparse = !(special || !driving.is_empty() && state.special);
        let driven = sparse && !driving.is_empty();
        let leaf = if sparse {
            atoms.append(&mut later);
            atoms.append(&mut driving);
            rest
        } else {
            tests
        };
        let mut join = builder.plan(atoms, self.line, ordered);
        join.driven = driven;
        join.guards = leaf.iter().map(|&id| Guard::prepare(rt, id)).collect();
        join.implied = builder.implied;
        join.outer = builder.outer;
        Some(join)
    }
}

/// The tuples of a loop that meet the sets in its condition.
pub(crate) struct Chosen {
    labels: Vec<Label>,
    widths: Vec<usize>,
    /// Sets that may let in more tuples, with their state.
    watched: Vec<(String, u64)>,
    /// The parameters that the choice relies on to hold no special value.
    finite: Vec<String>,
}

impl Chosen {
    pub(crate) fn tuples(&self) -> impl Iterator<Item = &[Label]> {
        self.labels
            .chunks_exact(self.widths.iter().sum::<usize>().max(1))
    }
    pub(crate) fn split<'t>(&'t self, tuple: &'t [Label]) -> impl Iterator<Item = &'t [Label]> {
        self.widths.iter().scan(0, |start, width| {
            *start += width;
            tuple.get(*start - width..*start)
        })
    }
    pub(crate) fn changed(&self, rt: &Runtime<'_>) -> bool {
        let grown = |(name, state): &(String, u64)| rt.set(name).is_none_or(|s| s.grown != *state);
        let special = |name: &String| rt.params.get(name).is_none_or(|p| p.special);
        self.watched.iter().any(grown) || self.finite.iter().any(special)
    }
}

impl Domain {
    /// Choose the tuples of a loop by the sets in its condition, up to the
    /// first part that may fail. None if there are none to choose by.
    pub(crate) fn chosen(&self, rt: &Runtime<'_>, env: &Env) -> Result<Option<Chosen>> {
        let mut conds = Vec::new();
        for &id in &self.filters {
            if !self.relations.contains(&id) {
                conjuncts(rt, id, &mut conds);
            }
        }
        let mut domain = Self {
            filters: self.relations.clone(),
            ..self.clone()
        };
        let mut known = Safety::new(rt);
        let mut finite = Vec::new();
        for id in conds {
            if let Expr::Ref(r) = &rt.program.exprs[id].expr
                && r.attr.is_empty()
                && rt.set(&r.name).is_some()
                && known.reference(r)
            {
                domain.filters.push(id);
                finite.clone_from(&known.names);
            }
            if !known.condition(id) {
                break;
            }
        }
        if domain.filters.is_empty() || known.fields {
            return Ok(None);
        }
        let mut chosen = Chosen {
            labels: Vec::new(),
            widths: Vec::new(),
            watched: Vec::new(),
            finite,
        };
        let mut pending = domain.filters.clone();
        while let Some(id) = pending.pop() {
            match &rt.program.exprs[id].expr {
                Expr::Ref(r) => {
                    if let Some(set) = rt.set(&r.name)
                        && (!r.args.is_empty() || set.singleton)
                    {
                        chosen.watched.push((r.name.clone(), set.grown));
                    }
                    pending.extend(&r.args);
                }
                Expr::Binary(_, a, b) => pending.extend([*a, *b]),
                Expr::Call(_, args) => pending.extend(args),
                _ => {}
            }
        }
        if chosen.changed(rt) {
            return Ok(None);
        }
        for axis in &self.axes {
            chosen.widths.push(rt.set(axis).map_or(1, |s| s.dim.max(1)));
        }
        let Some(mut join) = domain.join(rt, env, Drivers::None, true) else {
            return Ok(None);
        };
        join.walk(rt, env, &mut |scope| {
            for axis in &self.axes {
                chosen.labels.extend(scope.get(axis).into_iter().flatten());
            }
            Ok(())
        })?;
        Ok(Some(chosen))
    }
}

impl<'a> Join<'a> {
    pub(crate) fn walk(
        &mut self,
        rt: &'a Runtime<'_>,
        env: &Env,
        visit: &mut dyn FnMut(&Env) -> Result<()>,
    ) -> Result<()> {
        let width = self.axes.last().map_or(0, |(_, slots)| slots.end);
        let mut slots = vec![NONE; width + self.outer.len()];
        for (slot, outer) in slots[width..].iter_mut().zip(&self.outer) {
            *slot = match *outer {
                Outer::Literal(label) => label,
                Outer::Bound(name, n) => env
                    .get(name)
                    .and_then(|key| key.get(n))
                    .copied()
                    .unwrap_or(NONE),
                Outer::Single(set, n) => set
                    .elements
                    .keys()
                    .next()
                    .and_then(|key| key.get(n))
                    .copied()
                    .unwrap_or(NONE),
            };
        }
        if !self.before.iter().all(|atom| atom.holds(&slots)) {
            return Ok(());
        }
        for (atom, bound) in &self.checks {
            if !atom.any(rt, *bound, &slots)? {
                return Ok(());
            }
        }
        self.limit()?;
        let mut frame = env.clone();
        let mut places = Vec::with_capacity(self.axes.len() + self.implied.len());
        for (name, slots) in &self.axes {
            places.push(frame.place(name, slots.len(), false));
        }
        for (name, slots) in &self.implied {
            places.push(frame.place(name, slots.len(), true));
        }
        let Self {
            steps,
            guards,
            axes,
            implied,
            ..
        } = self;
        let mut leaf = |slots: &[Label]| -> Result<()> {
            for ((_, range), &place) in axes.iter().zip(&places) {
                if let Some(key) = frame.key_at(place) {
                    key.clear();
                    key.extend_from_slice(&slots[range.clone()]);
                }
            }
            for ((_, from), &place) in implied.iter().zip(&places[axes.len()..]) {
                if let Some(key) = frame.key_at(place) {
                    key.clear();
                    key.extend(from.iter().map(|&n| slots[n]));
                }
            }
            for guard in guards.iter_mut() {
                if !guard.holds(rt, &frame)? {
                    return Ok(());
                }
            }
            visit(&frame)
        };
        if !self.sorted {
            return walk(rt, self.line, steps, &mut slots, &mut leaf);
        }
        let mut found = Vec::new();
        walk(rt, self.line, steps, &mut slots, &mut |slots| {
            found.extend_from_slice(&slots[..width]);
            Ok(())
        })?;
        // The slots follow the written order of the indices, and labels
        // are numbered in the order in which sets are visited.
        let mut tuples: Vec<_> = found.chunks_exact(width.max(1)).collect();
        tuples.sort_unstable();
        for tuple in tuples {
            slots[..width].copy_from_slice(tuple);
            leaf(&slots)?;
        }
        Ok(())
    }

    /// The product of the leading sets that no record restricts.
    fn limit(&self) -> Result<()> {
        let mut size = 1_usize;
        for step in &self.steps {
            let Kind::Scan { set, .. } = &step.kind else {
                break;
            };
            size = size.saturating_mul(set.elements.len());
            if !step.tests.is_empty() {
                break;
            }
        }
        if size > MAX_VISITS {
            return Err(too_dense(self.line, size));
        }
        Ok(())
    }
}

impl Atom<'_> {
    fn holds(&self, slots: &[Label]) -> bool {
        let mut key = [NONE; MAX_WIDTH];
        for (label, part) in key.iter_mut().zip(&self.parts) {
            *label = slots[part.slot];
        }
        self.source.contains(&key[..self.parts.len()])
    }

    /// Whether any record starts with the labels that are bound already.
    fn any(&self, rt: &Runtime<'_>, bound: usize, slots: &[Label]) -> Result<bool> {
        let fixed: Key = self.parts[..bound].iter().map(|p| slots[p.slot]).collect();
        let positions: Vec<_> = (0..bound).collect();
        let mut found = false;
        self.source
            .each(rt, self.parts.len(), &positions, &fixed, &mut |_| {
                found = true;
                Ok(false)
            })?;
        Ok(found)
    }
}

fn walk(
    rt: &Runtime<'_>,
    line: usize,
    steps: &[Step<'_>],
    slots: &mut [Label],
    leaf: &mut dyn FnMut(&[Label]) -> Result<()>,
) -> Result<()> {
    let Some((step, inner)) = steps.split_first() else {
        return leaf(slots);
    };
    let mut next = |slots: &mut [Label]| -> Result<()> {
        if step.tests.iter().all(|atom| atom.holds(slots)) {
            walk(rt, line, inner, slots, leaf)?;
        }
        Ok(())
    };
    match &step.kind {
        Kind::Scan { set, start, width } => {
            for key in set.elements.keys() {
                count_visit();
                if key.len() != *width {
                    return Err(Diagnostic::gap(line, "inconsistent set arity"));
                }
                slots[*start..start + width].copy_from_slice(key);
                next(slots)?;
            }
            Ok(())
        }
        Kind::Lookup {
            source,
            width,
            positions,
            fixed,
            fills,
            members,
            repeats,
        } => {
            let mut key = [NONE; MAX_WIDTH];
            for (label, &slot) in key.iter_mut().zip(fixed) {
                *label = slots[slot];
            }
            source.each(rt, *width, positions, &key[..fixed.len()], &mut |tail| {
                count_visit();
                if tail.len() + fixed.len() != *width {
                    return Err(Diagnostic::gap(line, "sparse index arity"));
                }
                if members.iter().all(|&(n, set)| set.contains(&[tail[n]]))
                    && repeats.iter().all(|&(a, b)| tail[a] == tail[b])
                {
                    for &(slot, n) in fills {
                        slots[slot] = tail[n];
                    }
                    next(slots)?;
                }
                Ok(true)
            })
        }
    }
}

/// Whether a value is a zero that leaves no record.
pub(crate) fn erases(rt: &Runtime<'_>, value: Id) -> bool {
    constant(rt, value).is_some_and(|x| x == 0. && x.to_bits() != EPS.to_bits())
}

#[cfg(test)]
mod tests {
    use super::VISITS;
    use crate::{Job, run};
    use serde_json::{Value, json};

    const SETUP: &str = "Set i /i1*i%n%/, g /g1*g10/, t /t1*t4/; Alias (i,j,k), (g,h);
        Set near(i,j), map(i,g), a(i), nt(i,j,t);
        near(i,i+1) = yes; near(i,i+7) = yes; a(i)$(mod(ord(i),10) = 1) = yes;
        map(i,'g3')$(ord(i) < 20) = yes; nt(near(i,j),'t2') = yes;
        Parameter w(i,j), x(i), y(i), r(i,j), f(g,h), c3(i,j,t), one;
        w(near(i,j)) = 1 + ord(i)/ord(j); x(i) = ord(i); r(near) = 1; y(i) = 1; c3(nt) = 1; one = 1;
        Positive Variable q(i,j);\n";

    fn job(source: &str) -> Value {
        let out = run(&Job {
            source: source.into(),
            ..Job::default()
        });
        assert!(out["error"].is_null(), "{out}");
        assert!(out["unsupported"].is_null(), "{out}");
        out
    }

    fn visits(statement: &str, n: usize) -> usize {
        let count = |tail: &str| {
            VISITS.with(|v| v.set(0));
            job(&format!("{}{tail}", SETUP.replace("%n%", &n.to_string())));
            VISITS.with(std::cell::Cell::get)
        };
        count(statement) - count("")
    }

    #[test]
    fn statements_over_sparse_records_visit_a_number_of_tuples_in_proportion() {
        // The time follows the records and not the product of the sets.
        for statement in [
            "r(i,j) = w(i,j)*2;",
            "r(i,j) = w(j,i);",
            "r(i,j) = x(i)*w(i,j)*x(j)/3;",
            "r(i,j) = -w(i,j)*2;",
            "r(i,j) = w(i,j)$near(i,j);",
            "r(i,j) = w(i,j)$(w(i,j) > 1);",
            "r(i,j)$(w(i,j) > 1.5) = uniform(0,1);",
            "r(i,j)$(near(i,j) and ord(i) > 3) = 1/x(i);",
            "r(i,j)$sameas(i,j) = 2;",
            "r(i,j) = 0;",
            "c3(i,j,t) = c3(i,j,t)*2;",
            "near(i,j) = no;",
            "near(i,j) = w(i,j) > 1;",
            "nt(i,j,t) = near(i,j);",
            "near(i,j)$(w(i,j) < 1) = no;",
            "q.l(i,j)$near(i,j) = 1 + w(i,j);",
            "one = sum((i,j)$(w(i,j) > 1.5), 1);",
            "one = sum((i,j), w(i,j)*x(j));",
            "one = smax((i,j)$near(i,j), w(i,j));",
            "y(j) = sum(i$near(i,j), x(i));",
            "y(i) = sum(nt(i,j,t), x(j));",
            "y(i) = prod(j$near(i,j), 1.001);",
            "f(g,h) = sum((map(i,g),near(i,j))$map(j,h), w(i,j));",
            "Variable z; Equation o, b(j); o.. z =e= sum((i,j), x(j)*w(i,j)*q(i,j));
             b(j).. sum(i, w(i,j)*q(i,j)) =l= 1; Model m /all/; solve m using lp maximizing z;",
            "loop((i,j)$near(i,j), y(i) = y(i) + x(j));",
            "loop((i,j)$(near(i,j) and x(i) > 2), one = one + 1);",
        ] {
            let (small, large) = (visits(statement, 100), visits(statement, 400));
            assert!(
                large <= 5 * small.max(100),
                "{statement} {small} visits for 100 elements, {large} for 400"
            );
        }
    }

    #[test]
    fn an_assignment_draws_in_the_order_of_the_smallest_set() {
        // The condition does not change that, and draws only happen where
        // it holds. A set takes its members in the written order.
        let out = job(
            "set i /i1*i5/, t /t1*t4/; parameter v(i,t), u(t,i), d(t,i), n, m;
             set s(i,t), z(t,i);
             execseed=5; v(i,t)$(ord(i) <> 2) = uniform(0,1);
             execseed=5; loop((t,i)$(ord(i) <> 2), u(t,i) = uniform(0,1));
             execseed=7; v(i,t)$(uniform(0,1) > 0.5) = v(i,t) + 1;
             execseed=7; loop((t,i)$(uniform(0,1) > 0.5), u(t,i) = u(t,i) + 1);
             n = sum((i,t)$(v(i,t) <> u(t,i)), 1);
             execseed=9; s(i,t) = uniform(0,1) > 0.5;
             execseed=9; loop((i,t), z(t,i) = uniform(0,1) > 0.5);
             m = sum((i,t)$(s(i,t) xor z(t,i)), 1);",
        );
        for name in ["n", "m"] {
            let records = &out["state"]["params"][name]["records"];
            assert_eq!(*records, json!([]), "{out}");
        }
    }

    #[test]
    fn factors_leave_out_tuples_only_while_no_value_is_special() {
        let out = job(
            "set i /i1*i6/; alias(i,j); parameter p(i,j) /i1.i2 3, i4.i1 eps/, q(i) /i2 2/,
                 r(i,j) /i1.i2 7, i5.i5 8/, old(i,j) /i6.i6 1/; set s(i) /i1*i5/;
             r(i,j) = p(i,j)*q(j); old(s,j) = p(s,j);",
        );
        let p = &out["state"]["params"];
        assert_eq!(p["r"]["records"], json!([[["i1", "i2"], 6.]]), "{out}");
        let old = json!([
            [["i1", "i2"], 3.],
            [["i4", "i1"], "EPS"],
            [["i6", "i6"], 1.]
        ]);
        assert_eq!(p["old"]["records"], old, "{out}");
        let out = run(&Job {
            source: "set i /i1*i6/; alias(i,j); parameter p(i,j) /i1.i2 3/, q(i) /i3 inf/, r(i,j);
                r(i,j) = p(i,j)*q(j);"
                .into(),
            ..Job::default()
        });
        let message = "Undefined multiplication of zero and infinity";
        assert_eq!(out["error"]["message"], message, "{out}");
    }

    #[test]
    fn a_loop_sees_the_members_that_it_adds_behind_the_present_tuple() {
        let out = job(
            "set i /i1*i9/, s(i,i) /i1.i1, i3.i2, i8.i1/; alias(i,j); parameter n /0/, m /0/;
             loop((j,i)$(s(i,j) and ord(i) > 1),
                 n = n + 1; m = m + ord(i) + 10*ord(j);
                 s('i2','i1') = yes; s('i5','i2') = yes; s('i3',j)$(ord(j) = 2) = no);",
        );
        // i8.i1, then i3.i2 and the new i5.i2; i2.i1 comes too late.
        let p = &out["state"]["params"];
        assert_eq!(p["n"]["records"], json!([[[], 3.]]), "{out}");
        assert_eq!(p["m"]["records"], json!([[[], 66.]]), "{out}");
    }

    #[test]
    fn rows_follow_nested_relations_and_a_guard_that_adds_up_records() {
        // 1e16 + 1 - 1e16 is zero, and a sum of EPS counts as present.
        let source = "set i /n1*n10/, a(i) /n1*n4/, t(i) /n1*n4/, r(i,i) /n3.n4,n7.n2,n1.n1/;
            alias(i,j,k); parameter p(i,i,i,*) /n1.n1.n1.q eps, n2.n1.n2.q 1, n2.n7.n2.q -1,
                n3.n1.n3.q 1e16, n3.n3.n3.q 1, n3.n4.n3.q -1e16,
                n4.n1.n4.q 1e16, n4.n2.n4.q -1e16, n4.n3.n4.q 1/;
            variables x(i,i), z; equations e(i,i), f(i,i), o; o.. z =e= 0;
            e(a(i),t(j))$(sum(k,p(i,k,j,'q'))$(ord(i)=ord(j))).. x(i,j) =e= 1;
            f(r(a(i),t(j))).. x(r) + x(j,i)$(ord(i) > 2) =e= 1;
            model m /all/; solve m using lp minimizing z;";
        let check = |source: String| {
            run(&Job {
                source,
                options: crate::Options {
                    check_only: true,
                    ..Default::default()
                },
            })
        };
        let out = check(source.into());
        let columns = json!([
            ["z", []],
            ["x", ["n1", "n1"]],
            ["x", ["n4", "n4"]],
            ["x", ["n3", "n4"]],
            ["x", ["n4", "n3"]]
        ]);
        assert_eq!(out["solves"][0]["columns"], columns, "{out}");
        let out = check(source.replace("(ord(i)=ord(j))", "(0 and 1/0)"));
        assert_eq!(out["error"]["message"], "Division by zero", "{out}");
    }
}
