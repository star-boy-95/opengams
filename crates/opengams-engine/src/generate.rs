//! Expand equation domains into ordered rows and assign columns at first
//! use. The objective, when present, is column zero.
pub(crate) mod branches;
pub(crate) mod conditions;
mod infinite;
mod matching;
mod order;
use crate::index::reads;
pub(crate) use order::Orders;
#[cfg(test)]
mod read_tests;
pub(crate) mod residual;
mod rewrites;
pub(crate) mod template;
mod vanished;
use crate::algebra::{self, Affine, Reduction, Step};
use crate::arithmetic::Op;
use crate::ast::*;
use crate::error::{Diagnostic, Result};
use crate::fields::{LEVEL, LOWER, SCALE};
use crate::index::Domain;
use crate::runtime::{Env, Runtime};
use std::collections::{BTreeMap, HashMap, HashSet};

#[derive(Clone, Default, Debug)]
pub struct Column {
    pub name: String,
    pub key: Key,
    pub lo: f64,
    pub up: f64,
    pub initial: f64,
    pub integer: bool,
}

impl Column {
    // Infinite endpoints are valid only on their open side. Finite
    // contradictory bounds are passed to the chosen solver for a verdict.
    fn invalid(&self) -> Option<String> {
        let show = crate::arithmetic::repr;
        if self.lo.is_nan() || self.up.is_nan() {
            Some(format!(
                "NaN bound ([{}, {}])",
                show(self.lo),
                show(self.up)
            ))
        } else if self.lo == f64::INFINITY {
            Some("invalid lower bound +INF".into())
        } else if self.up == f64::NEG_INFINITY {
            Some("invalid upper bound -INF".into())
        } else if !self.initial.is_finite() {
            Some(format!("non-finite initial level ({})", show(self.initial)))
        } else {
            None
        }
    }
}

#[derive(Clone, Debug)]
pub struct Row {
    pub name: String,
    pub key: Key,
    pub sense: &'static str,
    pub expression: Vec<Step>,
    pub folded: Vec<Step>,
    pub level_shift: f64,
    pub affine: Option<Affine>,
    pub rhs: f64,
    pub line: usize,
    pub pair: Option<usize>,
}
impl Row {
    /// Another linear row in the place of this one. Its source is the sum
    /// of its terms.
    #[cfg(feature = "native")]
    pub(crate) fn replaced(&self, sense: &'static str, affine: Affine) -> Self {
        let mut expression = Vec::new();
        affine.append(&mut expression);
        Self {
            sense,
            folded: expression.clone(),
            expression,
            level_shift: 0.,
            rhs: -affine.constant,
            affine: Some(affine),
            ..self.clone()
        }
    }
    /// Whether the row of a complementarity problem does not hold as it is
    /// written, because its column is at a bound. GAMS calls it redefined.
    pub(crate) fn redefined(&self, reduced: &[f64]) -> bool {
        let value = self.pair.and_then(|j| reduced.get(j));
        value.is_some_and(|&v| match self.sense {
            "e" => v.abs() > 1e-6,
            "g" => v < -1e-6,
            "l" => v > 1e-6,
            _ => false,
        })
    }
    pub fn residual(&self, x: &[f64]) -> Result<f64> {
        if let Some(a) = &self.affine {
            a.value(x)
                .ok_or_else(|| Diagnostic::gap(self.line, "missing activity column"))
        } else {
            algebra::activity::gradient(&self.folded, x, self.line).map(|(value, _)| value)
        }
    }
    /// Every column that the row contains, also where its slope is 0.
    pub(crate) fn columns(&self) -> impl Iterator<Item = usize> {
        let affine = self.affine.iter().flat_map(|a| a.terms.keys().copied());
        let folded = self.folded.iter().filter(|_| self.affine.is_none());
        affine.chain(folded.filter_map(|step| match step {
            Step::Column(j) => Some(*j),
            _ => None,
        }))
    }
    pub fn bounds(&self) -> (f64, f64) {
        (
            if matches!(self.sense, "e" | "g") {
                self.rhs
            } else {
                f64::NEG_INFINITY
            },
            if matches!(self.sense, "e" | "l") {
                self.rhs
            } else {
                f64::INFINITY
            },
        )
    }
}
#[derive(Clone, Default, Debug)]
pub struct Problem {
    pub cols: Vec<Column>,
    pub rows: Vec<Row>,
    pub options: BTreeMap<String, f64>,
    /// Bounds of unfixed variables that disappeared from the collected
    /// model. Step::Absent uses their indices before column compaction.
    pub omitted: BTreeMap<usize, [f64; 2]>,
    /// Presentation order for the free, unmatched MCP columns. The
    /// search continues to use first-appearance order.
    pub mcp_columns: Vec<usize>,
    /// Fixed variables that holdFixed turned into constants, with their value.
    pub held: BTreeMap<String, BTreeMap<Key, f64>>,
    /// The columns of `ifthen` conditions and of both their branches, by row.
    pub branches: Vec<(usize, Vec<usize>)>,
    /// What a caller who solves this model again has to know about it.
    pub open: crate::proof::Open,
    /// Options of the caller for IPOPT itself.
    pub ipopt: crate::IpoptOptions,
    /// How many equations without variables are off by more than GAMS allows,
    /// and the first of them.
    pub off: Option<(usize, String, f64)>,
    /// Rows that IPOPT does not see in a second search. Every check does.
    pub left_out: Vec<usize>,
    /// The `=e=` rows that did not hold after the last solve, which looked in
    /// vain for a solution in which all do, if this one starts from there.
    pub known: Vec<usize>,
}
impl Problem {
    fn hold(&mut self, name: &str, key: &Key, value: f64) {
        if self.held.get(name).is_some_and(|all| all.contains_key(key)) {
            return;
        }
        let all = self.held.entry(name.into()).or_default();
        all.insert(key.clone(), value);
    }
    pub fn nonzeros(&self) -> usize {
        let branches: HashMap<_, _> = self.branches.iter().map(|(i, cols)| (*i, cols)).collect();
        let mut seen = vec![0u32; self.cols.len()];
        let mut stamp = 0u32;
        let mut total = 0usize;
        for (i, r) in self.rows.iter().enumerate() {
            if let Some(cols) = branches.get(&i) {
                stamp += 1;
                for &j in cols.iter() {
                    if j < seen.len() && seen[j] != stamp {
                        seen[j] = stamp;
                        total += 1;
                    }
                }
                for j in r.columns() {
                    if j < seen.len() && seen[j] != stamp {
                        seen[j] = stamp;
                        total += 1;
                    }
                }
            } else if let Some(a) = &r.affine {
                total += a.terms.len();
            } else {
                stamp += 1;
                for j in r.columns() {
                    if j < seen.len() && seen[j] != stamp {
                        seen[j] = stamp;
                        total += 1;
                    }
                }
            }
        }
        total
    }
    fn drop_unused(&mut self, objective: bool) {
        let mut used = vec![false; self.cols.len()];
        if objective && let Some(x) = used.first_mut() {
            *x = true;
        }
        for r in &self.rows {
            if let Some(a) = &r.affine {
                for &j in a.terms.keys() {
                    used[j] = true;
                }
            } else {
                for s in &r.folded {
                    if let Step::Column(j) = s {
                        used[*j] = true;
                    }
                }
            }
        }
        for &j in self.branches.iter().flat_map(|(_, cols)| cols) {
            used[j] = true;
        }
        if used.iter().all(|&x| x) {
            return;
        }
        let mut place = vec![None; used.len()];
        let mut original = Vec::with_capacity(used.len());
        for (i, col) in std::mem::take(&mut self.cols).into_iter().enumerate() {
            if used[i] {
                place[i] = Some(self.cols.len());
                original.push(Step::Column(self.cols.len()));
                self.cols.push(col);
            } else if col.lo == col.up {
                // In the equation as written a fixed symbol remains a
                // constant, even after its collected slope cancels.
                original.push(Step::Number(col.lo));
            } else {
                self.omitted.insert(i, [col.lo, col.up]);
                original.push(Step::Absent(i));
            }
        }
        for (_, cols) in &mut self.branches {
            for j in cols {
                *j = place[*j].unwrap_or(*j);
            }
        }
        for r in &mut self.rows {
            if let Some(a) = &mut r.affine {
                a.remap(&place);
            }
            for step in &mut r.expression {
                if let Step::Column(j) = step {
                    *step = original[*j];
                }
            }
            for step in &mut r.folded {
                if let Step::Column(j) = step {
                    *step = place[*j].map_or(Step::Absent(*j), Step::Column);
                }
            }
            // An affine row with a constant such as sqrt(2) has no exact form.
            let dropped = r.expression.iter().any(|op| matches!(op, Step::Absent(_)));
            if dropped && (r.affine.is_none() || !crate::proof::is_exact_affine(&r.expression)) {
                crate::proof::remove_additive_cancellations(&mut r.expression);
            }
        }
    }
}

pub(crate) fn full(labels: &Labels, name: &str, k: &[Label]) -> String {
    if k.is_empty() {
        name.into()
    } else {
        format!("{name}({})", labels.key(k).join(","))
    }
}
fn model_error(s: &Solve, message: impl Into<String>) -> Diagnostic {
    Diagnostic::new("ModelError", s.line, 0, message)
}

#[derive(Default)]
struct Builder<'a> {
    reads: HashMap<Id, reads::Read<'a>>,
    var_reads: HashMap<Id, reads::VarRead<'a>>,
    var_ids: HashMap<String, usize>,
    var_lookup: Vec<crate::store::FastMap<usize>>,
    p: Problem,
    constants: crate::proof::Decisions,
    hold: bool,
    checking_omitted: bool,
    /// Within a term with the coefficient 0. A fixed variable in it stays a
    /// variable even with holdfixed: 0*x**(-1) is no part of the equation
    /// also where x is fixed at 0.
    zero_term: bool,
    /// Within a maximal operand without variables, or a condition.
    inside_data: bool,
    /// Whether an operand of this row has no provable value.
    undefined_row: bool,
    instructions: usize,
    varying: Vec<bool>,
    planner: order::Planner,
    reductions: Vec<(usize, Reduction)>,
    vanished: vanished::Vanished,
    branches: branches::Branches,
    /// Sums without variables that test their conditions term by term.
    apart: HashSet<Id>,
    /// Parametric template capture state (#92). What the equations read is noted
    /// even if a part of them rules a template out.
    capture: bool,
    template_ok: bool,
    slots: Vec<template::SlotSource>,
    slot_map: HashMap<template::SlotSource, usize>,
    row_slots: Vec<(usize, usize)>,
    row_zero_guards: Vec<(usize, usize, bool)>,
    row_templates: Vec<template::RowTemplate>,
    held_slots: Vec<(String, Key, usize)>,
    params_struct_read: HashSet<String>,
    params_value_read: HashSet<String>,
    vars_fixed_read: HashSet<String>,
    var_fields_struct_read: HashSet<(String, usize)>,
    var_fields_value_read: HashSet<(String, usize)>,
}
impl<'a> Builder<'a> {
    fn var_id(&mut self, name: &str) -> usize {
        if let Some(&id) = self.var_ids.get(name) {
            return id;
        }
        let id = self.var_lookup.len();
        self.var_ids.insert(name.to_owned(), id);
        self.var_lookup.push(crate::store::FastMap::default());
        id
    }

    fn slot(&mut self, source: template::SlotSource) -> usize {
        if let Some(&idx) = self.slot_map.get(&source) {
            return idx;
        }
        let idx = self.slots.len();
        self.slot_map.insert(source.clone(), idx);
        self.slots.push(source);
        idx
    }

    fn truncate(&mut self, ops: &mut Vec<Step>, n: usize) {
        ops.truncate(n);
        self.vanished.truncate(n);
        self.reductions
            .truncate(self.reductions.partition_point(|&(i, _)| i < n));
        self.row_slots
            .truncate(self.row_slots.partition_point(|&(i, _)| i < n));
        self.row_zero_guards.retain(|&(_, e, _)| e <= n);
    }
    fn collect(&self, ops: &[Step], start: usize, line: usize) -> Result<Option<Affine>> {
        algebra::fold_marked(ops, line, &self.reductions, start).map(|(affine, _)| affine)
    }

    fn column_at(
        &mut self,
        var_id: usize,
        name: &str,
        key: &[Label],
        vs: &crate::fields::Fields,
        objective: bool,
        (line, op_pos): (usize, usize),
    ) -> Result<Step> {
        if let Some(&j) = self.var_lookup[var_id].get(key) {
            return Ok(Step::Column(j));
        }
        let (lo, up) = vs.bounds(key);
        if self.hold && !objective && !self.zero_term && lo == up {
            let owned = key.to_vec();
            let is_new = !self
                .p
                .held
                .get(name)
                .is_some_and(|all| all.contains_key(&owned));
            self.p.hold(name, &owned, lo);
            if self.capture && self.checking_omitted {
                self.var_fields_value_read.insert((name.to_owned(), LOWER));
            }
            if self.template_ok && !self.checking_omitted {
                if !lo.is_finite() {
                    self.template_ok = false;
                } else {
                    let slot = self.slot(template::SlotSource::HeldVar {
                        name: name.to_owned(),
                        key: owned.clone(),
                    });
                    if is_new {
                        self.held_slots.push((name.to_owned(), owned, slot));
                    }
                    self.row_slots.push((op_pos, slot));
                }
            }
            return Ok(Step::Number(lo));
        }
        let mut initial = vs.get(LEVEL, key);
        if !self.branches.point.is_empty()
            && let Some(&x) = self.branches.point.get(&(name.to_owned(), key.to_vec()))
        {
            initial = x;
        }
        if lo.is_finite() && initial < lo {
            initial = lo;
        }
        if up.is_finite() && initial > up {
            initial = up;
        }
        let integer = vs.discrete() && vs.get(SCALE, key) != f64::INFINITY;
        let j = self.p.cols.len();
        if j >= 2_000_000 {
            return Err(Diagnostic::gap(line, "column count limit"));
        }
        let owned = key.to_vec();
        self.var_lookup[var_id].insert(crate::store::InlineKey::from_slice(&owned), j);
        self.p.cols.push(Column {
            name: name.into(),
            key: owned,
            lo,
            up,
            initial,
            integer,
        });
        Ok(Step::Column(j))
    }

    fn column(
        &mut self,
        rt: &Runtime<'_>,
        name: &str,
        key: Key,
        objective: bool,
        line: usize,
        op_pos: usize,
    ) -> Result<Step> {
        let var_id = self.var_id(name);
        if let Some(&j) = self.var_lookup[var_id].get(key.as_slice()) {
            return Ok(Step::Column(j));
        }
        let vs = rt
            .vars
            .get(name)
            .ok_or_else(|| Diagnostic::gap(line, "undeclared column"))?;
        rt.validate_key(name, &vs.domain, &key, line, true)?;
        self.column_at(var_id, name, &key, vs, objective, (line, op_pos))
    }
    /// Fold the constant factors of a product before allocating columns.
    /// A zero coefficient must not reserve a place in the column order.
    fn product(&mut self, rt: &Runtime<'_>, id: Id, env: &Env, ops: &mut Vec<Step>) -> Result<()> {
        let line = rt.program.exprs[id].line;
        let mut factors = Vec::new();
        let mut first = id;
        loop {
            match &rt.program.exprs[first].expr {
                Expr::Binary(op @ (Op::Mul | Op::Div), a, b) => {
                    factors.push((*op, *b));
                    first = *a;
                }
                Expr::Chain(chain) if chain.product() => {
                    factors.extend(chain.links.iter().rev().map(|link| (link.op, link.right)));
                    first = chain.first;
                }
                _ => break,
            }
        }
        factors.push((Op::Mul, first));
        let start = ops.len();
        let mut omitted = None;
        let within = self.zero_term;
        for variable in [false, true] {
            let zero = variable
                && match &ops[start..] {
                    [] => false,
                    [Step::Number(value)] => *value == 0.,
                    _ => self
                        .collect(ops, start, line)?
                        .is_some_and(|a| a.constant == 0. && a.terms.is_empty()),
                };
            if zero {
                self.zero_term = true;
                // Still evaluate the constant parts of compound factors. They
                // can contain a domain error or a zero denominator.
                let cols = self.p.cols.len();
                for &(_, term) in factors.iter().rev() {
                    if !self.varying[term] {
                        continue;
                    }
                    if let Expr::Ref(r) = &rt.program.exprs[term].expr {
                        if !r.simple_indices(&rt.program.exprs) {
                            rt.key(&r.args, env)?;
                        }
                    } else {
                        let pos = ops.len();
                        let outer = std::mem::replace(&mut self.checking_omitted, true);
                        self.expr(rt, term, env, ops)?;
                        self.checking_omitted = outer;
                        self.collect(ops, pos, line)?;
                        self.truncate(ops, pos);
                    }
                }
                for v in self.p.cols.drain(cols..) {
                    if let Some(&vid) = self.var_ids.get(&v.name) {
                        self.var_lookup[vid].remove(v.key.as_slice());
                    }
                }
                if crate::proof::exactly_zero(&ops[start..]) {
                    if self.row_slots.iter().any(|&(pos, _)| pos >= start) {
                        self.template_ok = false;
                    }
                    self.zero_term = within;
                    self.truncate(ops, start);
                    ops.push(Step::Number(0.));
                    return Ok(());
                }
                // The solver's coefficient may vanish even when the exact
                // coefficient does not. In that case build both forms.
                omitted = Some(self.p.cols.len());
            } else if variable
                && self.template_ok
                && !self.checking_omitted
                && ops.len() > start + 1
                && self.row_slots.iter().any(|&(pos, _)| pos >= start)
            {
                let guard = (start, ops.len(), false);
                if !self.row_zero_guards.contains(&guard) {
                    self.row_zero_guards.push(guard);
                }
            }
            for &(op, term) in factors.iter().rev() {
                if self.varying[term] != variable {
                    continue;
                }
                if ops.len() == start && (variable || op == Op::Div) {
                    ops.push(Step::Number(1.));
                }
                let offset = ops.len();
                self.expr(rt, term, env, ops)?;
                let possible_zero = variable
                    && op == Op::Mul
                    && match &ops[offset..] {
                        [Step::Number(v)] => *v == 0.,
                        [Step::Column(_)] => false,
                        _ => matches!(ops.last(), Some(Step::Binary(Op::Sub | Op::Add))),
                    };
                if offset != start {
                    ops.push(Step::Binary(op));
                    // A fixed variable or a false dollar filter can turn a
                    // factor into zero only after column discovery. Preserve
                    // first use in later rows, but drop this term when its
                    // affine value is identically zero in both arithmetics.
                    if possible_zero
                        && !self.vanished.from(start)
                        && self
                            .collect(ops, start, line)?
                            .is_some_and(|a| a.constant == 0. && a.terms.is_empty())
                        && crate::proof::exactly_zero(&ops[start..])
                    {
                        if self.row_slots.iter().any(|&(pos, _)| pos >= start) {
                            self.template_ok = false;
                        }
                        self.truncate(ops, start);
                        ops.push(Step::Number(0.));
                    } else if possible_zero
                        && self.template_ok
                        && !self.checking_omitted
                        && ops.len() > offset + 2
                        && self.row_slots.iter().any(|&(pos, _)| pos >= offset)
                    {
                        if ops[offset..ops.len() - 1]
                            .iter()
                            .any(|op| matches!(op, Step::Column(_) | Step::Absent(_)))
                        {
                            self.template_ok = false;
                        } else {
                            let guard = (offset, ops.len() - 1, false);
                            if !self.row_zero_guards.contains(&guard) {
                                self.row_zero_guards.push(guard);
                            }
                        }
                    }
                }
            }
        }
        self.zero_term = within;
        if let Some(columns) = omitted {
            self.omit_product(ops, start, columns, line)?;
        }
        Ok(())
    }

    fn endogenous(&self, rt: &Runtime<'_>, mut id: Id) -> Diagnostic {
        loop {
            let node = &rt.program.exprs[id];
            id = match &node.expr {
                Expr::Ref(r) => {
                    return endogenous(r);
                }
                Expr::Neg(a) | Expr::Not(a) => *a,
                Expr::Binary(_, a, b) => {
                    if self.varying[*a] {
                        *a
                    } else {
                        *b
                    }
                }
                Expr::Call(_, args) if let Some(&j) = args.iter().find(|&&j| self.varying[j]) => j,
                _ => return Diagnostic::gap(node.line, "endogenous function"),
            };
        }
    }

    /// The error of the operands before the one that failed. They are
    /// folded only once the row is complete, but come first.
    fn earlier_error(&self, ops: &[Step], line: usize) -> Option<Diagnostic> {
        if ops
            .iter()
            .any(|op| matches!(op, Step::Number(x) if !x.is_finite()))
        {
            return None;
        }
        let why = algebra::reduce(ops, line, &self.reductions, 0).err()?;
        (why.kind != "Unsupported").then_some(why)
    }

    fn numeric(&mut self, rt: &Runtime<'_>, id: Id, env: &Env) -> Result<f64> {
        match self.reads.get_mut(&id).and_then(|read| read.value(rt, env)) {
            Some(x) => Ok(x),
            None => rt.eval(id, env),
        }
    }

    fn numeric_ref(
        &mut self,
        rt: &Runtime<'_>,
        id: Id,
        r: &Reference,
        env: &Env,
        op_pos: usize,
    ) -> Result<f64> {
        if self.capture && self.checking_omitted {
            // No slot holds this value, but another one may have no result.
            if r.attr.is_empty() {
                if !self.params_value_read.contains(&r.name) {
                    self.params_value_read.insert(r.name.clone());
                }
            } else if let Some(vs) = rt.vars.get(&r.name)
                && let Ok(Some(field)) = vs.which(&r.name, &r.attr, r.line)
            {
                self.var_fields_value_read.insert((r.name.clone(), field));
            }
        }
        let mut slot_source = None;
        let value = if let Some(read) = self.reads.get_mut(&id)
            && let Some(x) = read.value(rt, env)
        {
            if self.template_ok && !self.checking_omitted {
                if read.is_parameter() {
                    if !x.is_finite() {
                        self.template_ok = false;
                    } else if let Some(key) = read.last_key() {
                        slot_source = Some(template::SlotSource::Param {
                            name: r.name.clone(),
                            key: key.to_vec(),
                            was_zero: x == 0.0,
                        });
                    }
                } else if let Some((name, field)) = read.field_slot() {
                    if !x.is_finite() || !rt.vars.contains_key(name) {
                        self.template_ok = false;
                    } else if let Some(key) = read.last_key() {
                        slot_source = Some(template::SlotSource::VarField {
                            name: name.to_owned(),
                            field,
                            key: key.to_vec(),
                            was_zero: x == 0.0,
                        });
                    }
                } else if !read.is_relation() {
                    self.template_ok = false;
                }
            }
            x
        } else {
            let x = rt.eval(id, env)?;
            if self.template_ok && !self.checking_omitted {
                if !x.is_finite() {
                    self.template_ok = false;
                } else if r.attr.is_empty() && rt.params.contains_key(&r.name) {
                    if let Ok(Some(key)) = rt.key(&r.args, env) {
                        slot_source = Some(template::SlotSource::Param {
                            name: r.name.clone(),
                            key,
                            was_zero: x == 0.0,
                        });
                    } else {
                        self.template_ok = false;
                    }
                } else if !r.attr.is_empty()
                    && let Some(vs) = rt.vars.get(&r.name)
                    && let Ok(Some(field)) = vs.which(&r.name, &r.attr, r.line)
                    && let Ok(Some(key)) = rt.key(&r.args, env)
                {
                    slot_source = Some(template::SlotSource::VarField {
                        name: r.name.clone(),
                        field,
                        key,
                        was_zero: x == 0.0,
                    });
                } else if !(r.attr.is_empty()
                    && (rt.set(&r.name).is_some()
                        || rt.aliases.contains_key(&r.name)
                        || rt.program.acronyms.contains(&r.name)))
                {
                    self.template_ok = false;
                }
            }
            x
        };
        if let Some(source) = slot_source {
            let idx = self.slot(source);
            self.row_slots.push((op_pos, idx));
        }
        Ok(value)
    }

    fn quotient(&mut self, ops: &mut Vec<Step>, start: usize) {
        // A finite data leaf divided by either infinity is exactly zero in
        // both forms. Keep compound numerators intact for the original check.
        match ops[start..] {
            [Step::Number(a), Step::Number(b)] | [Step::Number(a), Step::Number(b), Step::Neg]
                if a.is_finite() && b.is_infinite() =>
            {
                self.truncate(ops, start);
                ops.push(Step::Number(0.));
            }
            _ => {
                self.reductions.push((ops.len(), Reduction::Quotient));
                ops.push(Step::Binary(Op::Div));
            }
        }
    }

    fn expr(&mut self, rt: &Runtime<'_>, id: Id, env: &Env, ops: &mut Vec<Step>) -> Result<()> {
        let start = ops.len();
        self.build(rt, id, env, ops)?;
        // Of an omitted term only the data must have values. log(0*x) or
        // 1/(x - x) in it is no constant, although it can be folded to one.
        if self.checking_omitted && !self.inside_data && self.varying[id] {
            self.truncate(ops, start);
            ops.push(Step::Column(0));
        }
        Ok(())
    }

    fn build(&mut self, rt: &Runtime<'_>, id: Id, env: &Env, ops: &mut Vec<Step>) -> Result<()> {
        let node = &rt.program.exprs[id];
        let line = node.line;
        if !self.inside_data && !self.varying[id] {
            // Validate each maximal data operand under its own guards
            // and before the operands after it. Extended arithmetic can
            // turn an infinite intermediate into a finite result, for
            // example INF - INF.
            let start = ops.len();
            self.inside_data = true;
            let built = self.expr(rt, id, env, ops);
            self.inside_data = false;
            if let Err(why) = built {
                self.truncate(ops, start);
                return Err(data_error(rt, id, env, line).unwrap_or(why));
            }
            let value = match ops[start..] {
                [Step::Number(x)] if x.is_finite() => x,
                _ => match algebra::activity::constant(&ops[start..], line) {
                    Ok(x) => x,
                    Err(why) => match data_error(rt, id, env, line) {
                        Some(first) => {
                            self.truncate(ops, start);
                            return Err(first);
                        }
                        None if self.checking_omitted => return Err(why),
                        None => return Ok(()),
                    },
                },
            };
            if self.checking_omitted {
                // An operand of an omitted term will never be part of a
                // candidate or its verification.
                self.truncate(ops, start);
                ops.push(Step::Number(value));
            } else {
                if !value.is_finite() {
                    self.template_ok = false;
                }
                let before_len = ops.len();
                self.settle_infinite(ops, start, value);
                if ops.len() != before_len {
                    self.template_ok = false;
                } else if self.template_ok
                    && ops.len() > start + 1
                    && self.row_slots.iter().any(|&(pos, _)| pos >= start)
                {
                    let guard = (start, ops.len(), value == 0.0);
                    if !self.row_zero_guards.contains(&guard) {
                        self.row_zero_guards.push(guard);
                    }
                }
            }
            return Ok(());
        }
        self.instructions += match &node.expr {
            Expr::Chain(chain) => chain.links.len(),
            _ => 1,
        };
        if self.instructions > 20_000_000 {
            return Err(Diagnostic::gap(line, "equation operation limit"));
        }
        let step = match &node.expr {
            Expr::Call(name, args) if crate::grid::function(name) => {
                return Err(crate::grid::in_equation(name, args.len(), line));
            }
            Expr::Call(name, _) if crate::random::distribution(name) => {
                return Err(Diagnostic::eval(
                    line,
                    format!("{name}() cannot be used in an equation"),
                ));
            }
            Expr::Number(n) => Step::Number(*n),
            Expr::Ref(r) if self.varying[id] => {
                let op_pos = ops.len();
                let fast = self
                    .var_reads
                    .get_mut(&id)
                    .and_then(|vr| vr.fill_key(env).map(|ok| (ok, vr.var_id, vr.fields)));
                match fast {
                    Some((true, var_id, vs)) => {
                        let key_slice = self.var_reads[&id].key.as_slice();
                        // Fast path: check lookup without cloning key.
                        if let Some(&j) = self.var_lookup[var_id].get(key_slice) {
                            Step::Column(j)
                        } else {
                            let key = key_slice.to_vec();
                            self.column_at(var_id, &r.name, &key, vs, false, (line, op_pos))?
                        }
                    }
                    Some((false, _, _)) => Step::Number(0.0),
                    None => {
                        if let Some(key) = rt.key(&r.args, env)? {
                            self.column(rt, &r.name, key, false, line, op_pos)?
                        } else {
                            Step::Number(0.0)
                        }
                    }
                }
            }
            Expr::Ref(r)
                if r.attr == "range"
                    && let Some(field) = rt.field(&r.name) =>
            {
                self.template_ok = false;
                let mut bound = r.clone();
                bound.attr = "up".into();
                let up = rt.field_value(&bound, field, env)?;
                bound.attr = "lo".into();
                let lo = rt.field_value(&bound, field, env)?;
                ops.extend([Step::Number(up), Step::Number(lo)]);
                Step::Binary(Op::Sub)
            }
            Expr::Ref(r) => {
                let op_pos = ops.len();
                Step::Number(self.numeric_ref(rt, id, r, env, op_pos)?)
            }
            expression if conditions::boolean(expression) => {
                Step::Number(crate::arithmetic::flag(self.decision(rt, id, env, ops)?))
            }
            Expr::Neg(a) if let Expr::Number(x) = rt.program.exprs[*a].expr => {
                Step::Number(crate::arithmetic::neg(x))
            }
            Expr::Neg(a) => {
                self.expr(rt, *a, env, ops)?;
                Step::Neg
            }
            Expr::Binary(Op::When, a, c) => {
                let holds = self.decision(rt, *c, env, ops);
                if self.nothing(rt, *a, env, &holds) {
                    Step::Number(0.0)
                } else if holds? {
                    return self.expr(rt, *a, env, ops);
                } else {
                    Step::Number(0.0)
                }
            }
            Expr::Chain(chain) if chain.product() && self.varying[id] => {
                return self.product(rt, id, env, ops);
            }
            Expr::Chain(chain) if !chain.logical() => {
                let start = ops.len();
                self.expr(rt, chain.first, env, ops)?;
                for link in &chain.links {
                    self.expr(rt, link.right, env, ops)?;
                    if link.op == Op::Div {
                        self.quotient(ops, start);
                    } else {
                        ops.push(Step::Binary(link.op));
                    }
                }
                return Ok(());
            }
            Expr::Binary(Op::Mul | Op::Div, _, _) if self.varying[id] => {
                return self.product(rt, id, env, ops);
            }
            Expr::Binary(op @ (Op::Add | Op::Sub | Op::Mul | Op::Div | Op::Pow), a, b) => {
                let start = ops.len();
                self.expr(rt, *a, env, ops)?;
                self.expr(rt, *b, env, ops)?;
                if *op == Op::Div {
                    // Products with a variable take the separate path above.
                    self.quotient(ops, start);
                    return Ok(());
                }
                Step::Binary(*op)
            }
            Expr::Call(name, args)
                if matches!(name.as_str(), "sum" | "prod" | "smin" | "smax") && args.len() == 2 =>
            {
                let mut domain =
                    Domain::build(rt, &[args[0]], env, true, rt.program.exprs[id].line)?;
                let sum = name == "sum";
                let (op, neutral) = match name.as_str() {
                    "smin" => (Step::Extremum(true), f64::INFINITY),
                    "smax" => (Step::Extremum(false), f64::NEG_INFINITY),
                    "prod" => (Step::Binary(Op::Mul), 1.),
                    _ => (Step::Binary(Op::Add), 0.),
                };
                let body = if sum {
                    domain.sum_body(rt, args[1])
                } else {
                    args[1]
                };
                let checks = if self.apart.contains(&id) {
                    std::mem::take(&mut domain.filters)
                } else {
                    conditions::deferred(rt, &mut domain)
                };
                if sum && checks.is_empty() {
                    domain.filter_sum(rt, body, env);
                }
                let start = ops.len();
                let mut original = self.planner.arrange(id, &mut domain);
                let mut empty = true;
                let mut first_add = true;
                // A sole field predicate has no sparse parameter or set
                // driver. Keep the entire walk and test the prepared key
                // at the same point, after all implied bindings.
                let field = match domain.filters.as_slice() {
                    [id] if self.reads.get(id).is_some_and(reads::Read::field) => {
                        domain.filters.pop()
                    }
                    _ => None,
                };
                let selected = reads::select(&self.reads, rt, env, args[0], &domain);
                let mut visit = |scope: &Env| {
                    if let Some(id) = field
                        && !crate::arithmetic::truth(self.numeric(rt, id, scope)?)
                    {
                        return Ok(());
                    }
                    let holds = self.all(rt, &checks, scope, ops);
                    if sum && self.nothing(rt, body, scope, &holds) || !holds? {
                        return Ok(());
                    }
                    let offset = ops.len();
                    self.expr(rt, body, scope, ops)?;
                    if neutral.is_infinite()
                        && matches!(&ops[offset..],[Step::Number(x)] if *x==neutral)
                    {
                        self.truncate(ops, offset);
                        return Ok(());
                    }
                    if let Some(original) = &mut original {
                        let term = self.vanished.restore(ops[offset..].to_vec(), offset);
                        original.term(scope, term);
                    }
                    if !empty {
                        if sum && self.varying[id] {
                            self.reductions.push((ops.len(), Reduction::Sum(first_add)));
                            first_add = false;
                        }
                        ops.push(op);
                    }
                    empty = false;
                    Ok(())
                };
                let walked = if let Some(selection) = selected {
                    selection.walk(env, &mut visit)
                } else {
                    domain.walk(rt, env, &mut visit)
                };
                if let Err(why) = walked {
                    if why.undecided && sum && !self.varying[body] && self.apart.insert(id) {
                        // Look at each term behind an undecided condition.
                        self.truncate(ops, start);
                        return self.expr(rt, id, env, ops);
                    }
                    return Err(why);
                }
                if let Some(original) = original {
                    original.finish(&mut self.vanished, start, ops.len(), op);
                }
                if empty {
                    if neutral.is_infinite() && self.varying[id] {
                        return Err(Diagnostic::eval(
                            line,
                            format!("{name}() over an empty domain in an equation"),
                        ));
                    }
                    ops.push(Step::Number(neutral));
                }
                return Ok(());
            }
            Expr::Call(name, args)
                if matches!(name.as_str(), "min" | "max") && !args.is_empty() =>
            {
                let start = ops.len();
                let neutral = if name == "min" {
                    f64::INFINITY
                } else {
                    f64::NEG_INFINITY
                };
                for &arg in args {
                    let offset = ops.len();
                    self.expr(rt, arg, env, ops)?;
                    if matches!(&ops[offset..],[Step::Number(x)] if *x==neutral) {
                        self.truncate(ops, offset);
                    } else if offset != start {
                        ops.push(Step::Extremum(name == "min"));
                    }
                }
                if ops.len() == start {
                    ops.push(Step::Number(neutral));
                }
                return Ok(());
            }
            Expr::Call(name, args)
                if let Some(f) = crate::arithmetic::Smoothing::from_name(name) =>
            {
                if !(1..=2).contains(&args.len()) {
                    return Err(Diagnostic::eval(
                        line,
                        format!("{name}() expects 1 to 2 argument(s)"),
                    ));
                }
                self.expr(rt, args[0], env, ops)?;
                if let Some(&arg) = args.get(1) {
                    self.expr(rt, arg, env, ops)?;
                } else {
                    ops.push(Step::Number(f.threshold()));
                }
                Step::Binary(Op::Smooth(f))
            }
            Expr::Call(name, args) if matches!(name.as_str(), "ncpvupow" | "ncpvusin") => {
                if !(2..=3).contains(&args.len()) {
                    return Err(Diagnostic::eval(
                        line,
                        format!("{name}() expects 2 to 3 argument(s)"),
                    ));
                }
                for &child in args {
                    self.expr(rt, child, env, ops)?;
                }
                if args.len() == 2 {
                    ops.push(Step::Number(0.));
                }
                Step::SmoothMin(name == "ncpvusin")
            }
            Expr::Call(name, args)
                if name == "ifthen" && args.len() == 3 && self.varying[args[0]] =>
            {
                return self.ifthen(rt, args, env, ops);
            }
            Expr::Call(name, args) if name == "ifthen" && args.len() == 3 => {
                let branch = if self.decision(rt, args[0], env, ops)? {
                    args[1]
                } else {
                    args[2]
                };
                return self.expr(rt, branch, env, ops);
            }
            Expr::Call(name, args) if self.expand(rt, env, name, args, line, ops)? => {
                if crate::arithmetic::DataFunction::from_call(name, args.len()).is_some()
                    || crate::calendar::arguments(name).is_some()
                    || name == "mapval"
                {
                    self.template_ok = false;
                }
                return Ok(());
            }
            Expr::Call(name, args)
                if matches!(
                    name.as_str(),
                    "power" | "rpower" | "signpower" | "arctan2" | "binomial" | "vcpower"
                ) && args.len() == 2 =>
            {
                self.expr(rt, args[0], env, ops)?;
                if name == "power" && !self.varying[args[1]] {
                    let n = self.numeric(rt, args[1], env)?;
                    if n.is_finite() && n.fract() != 0. {
                        return Err(Diagnostic::eval(
                            line,
                            format!(
                                "power(x,{n:?}): the exponent must be an integer. For other exponents write x**({n:?})"
                            ),
                        ));
                    }
                }
                self.expr(rt, args[1], env, ops)?;
                Step::Binary(match name.as_str() {
                    "signpower" => Op::SignPow,
                    "arctan2" => Op::Atan2,
                    "binomial" => Op::Binomial,
                    _ => Op::Pow,
                })
            }
            Expr::Call(name, args)
                if args.len() == 1
                    && let Some(fun) = unary(name) =>
            {
                if matches!(fun, "sign" | "floor" | "ceil" | "round" | "trunc" | "frac")
                    && self.varying[args[0]]
                {
                    return Err(self.endogenous(rt, args[0]));
                }
                self.expr(rt, args[0], env, ops)?;
                Step::Function(fun)
            }
            Expr::Call(name, args)
                if !args.is_empty()
                    && !matches!(name.as_str(), "ord" | "card" | "sameas" | "diag") =>
            {
                if let Some(&arg) = args.iter().find(|&&arg| self.varying[arg]) {
                    return Err(self.endogenous(rt, arg));
                }
                if name == "poly" {
                    self.template_ok = false;
                    return rt.eval(id, env).map(|n| ops.push(Step::Number(n)));
                }
                return Err(Diagnostic::gap(
                    line,
                    format!("unfolded equation function {name}"),
                ));
            }
            _ => {
                if !matches!(
                    &node.expr,
                    Expr::Call(name, _) if matches!(name.as_str(), "ord" | "card" | "sameas" | "diag")
                ) {
                    self.template_ok = false;
                }
                Step::Number(rt.eval(id, env)?)
            }
        };
        ops.push(step);
        Ok(())
    }
    /// The reference compiles both sides before visiting a single row.
    /// A refused literal is a compilation error even under a false guard.
    fn prepare(&mut self, rt: &'a Runtime<'_>, eq: &Equation) -> Result<Domain> {
        rt.check_equation(eq, &self.varying)?;
        let mut head = Domain::build(rt, &eq.head.args, &Env::new(), false, eq.head.line)?;
        head.filters.extend(eq.condition);
        self.reads.clear();
        self.var_reads.clear();
        // Only explicit controls prevent a nested relation from binding
        // the same name. Planning needs their names, never actual labels.
        let scope = |outer: &Env, domain: &Domain| {
            let mut env = outer.clone();
            for name in &domain.axes {
                env.bind(name, Vec::new(), false);
            }
            env
        };
        let mut scopes = vec![scope(&Env::new(), &head)];
        let mut todo: Vec<(Id, usize, bool)> = vec![(eq.right, 0, false), (eq.left, 0, false)];
        if let Some(cond) = eq.condition {
            todo.push((cond, 0, true));
        }
        todo.extend(eq.head.args.iter().rev().map(|&a| (a, 0, true)));
        while let Some((id, frame, in_cond)) = todo.pop() {
            let node = &rt.program.exprs[id];
            if let Expr::Call(name, args) = &node.expr
                && template::reads_more(rt, name, args)
            {
                self.template_ok = false;
            }
            match &node.expr {
                Expr::Call(name, _) if name == "$undf" => {
                    return Err(Diagnostic::eval(node.line, "UNDF needs $onUndf"));
                }
                Expr::Ref(r) => {
                    if self.varying[id] {
                        let vid = self.var_id(&r.name);
                        if let Some(vr) = reads::VarRead::resolve(rt, r, vid) {
                            self.var_reads.insert(id, vr);
                        }
                        if self.capture {
                            self.vars_fixed_read.insert(r.name.clone());
                        }
                    } else {
                        if let Some(read) = reads::Read::resolve(rt, r) {
                            self.reads.insert(id, read);
                        }
                        if self.capture {
                            if r.attr.is_empty() && rt.params.contains_key(&r.name) {
                                self.params_struct_read.insert(r.name.clone());
                                if in_cond {
                                    self.params_value_read.insert(r.name.clone());
                                }
                            } else if let Some(vs) = rt.vars.get(&r.name) {
                                if let Ok(Some(field)) = vs.which(&r.name, &r.attr, node.line) {
                                    self.var_fields_struct_read.insert((r.name.clone(), field));
                                    if in_cond {
                                        self.var_fields_value_read.insert((r.name.clone(), field));
                                    }
                                } else {
                                    self.template_ok = false;
                                }
                            } else if !(r.attr.is_empty()
                                && (rt.set(&r.name).is_some()
                                    || rt.aliases.contains_key(&r.name)
                                    || rt.program.acronyms.contains(&r.name)))
                            {
                                self.template_ok = false;
                            }
                        }
                    }
                    todo.extend(r.args.iter().rev().map(|&a| (a, frame, true)));
                }
                Expr::Call(name, args)
                    if self.varying[id]
                        && args.len() == 2
                        && matches!(name.as_str(), "sum" | "prod" | "smin" | "smax")
                        && let Ok(domain) = Domain::build(
                            rt,
                            &[args[0]],
                            &scopes[frame],
                            true,
                            rt.program.exprs[id].line,
                        ) =>
                {
                    let child = scopes.len();
                    scopes.push(scope(&scopes[frame], &domain));
                    self.planner.prepare(rt, id, name, domain, args[1]);
                    todo.push((args[1], child, in_cond));
                    todo.push((args[0], child, true));
                }
                Expr::Call(name, args)
                    if args.len() == 2
                        && matches!(name.as_str(), "sum" | "prod" | "smin" | "smax") =>
                {
                    todo.push((args[1], frame, in_cond));
                    todo.push((args[0], frame, true));
                }
                Expr::Call(name, args) if name == "ifthen" && args.len() == 3 => {
                    todo.push((args[2], frame, in_cond));
                    todo.push((args[1], frame, in_cond));
                    todo.push((args[0], frame, true));
                }
                Expr::Call(name, args) if name == "power" && args.len() == 2 => {
                    todo.push((args[1], frame, true));
                    todo.push((args[0], frame, in_cond));
                }
                // The number of records is a matter of the structure.
                Expr::Call(name, args) if name == "card" => {
                    todo.extend(args.iter().rev().map(|&a| (a, frame, false)));
                }
                // Their results enter the rows as numbers without a source.
                Expr::Call(name, args)
                    if conditions::boolean(&node.expr)
                        || matches!(name.as_str(), "ord" | "sameas" | "diag") =>
                {
                    todo.extend(args.iter().rev().map(|&a| (a, frame, true)));
                }
                Expr::Tuple(args) | Expr::Call(_, args) => {
                    todo.extend(args.iter().rev().map(|&a| (a, frame, in_cond)))
                }
                Expr::Neg(a) => todo.push((*a, frame, in_cond)),
                Expr::Not(a) => todo.push((*a, frame, true)),
                Expr::Binary(Op::When, a, c) => {
                    todo.push((*c, frame, true));
                    todo.push((*a, frame, in_cond));
                }
                Expr::Binary(op, a, b) => {
                    let cond = in_cond
                        || matches!(
                            op,
                            Op::Eq
                                | Op::Ne
                                | Op::Lt
                                | Op::Le
                                | Op::Gt
                                | Op::Ge
                                | Op::And
                                | Op::Or
                                | Op::Xor
                                | Op::Imp
                                | Op::Eqv
                        );
                    todo.extend([(*b, frame, cond), (*a, frame, cond)]);
                }
                Expr::Chain(chain) => {
                    let cond = in_cond || chain.logical();
                    todo.extend(chain.operands().rev().map(|a| (a, frame, cond)));
                }
                _ => (),
            }
        }
        Ok(head)
    }

    fn equation(
        &mut self,
        rt: &'a Runtime<'_>,
        eq: &Equation,
        flip: bool,
        matched: bool,
    ) -> Result<()> {
        let head = &eq.head;
        let name = &head.name;
        let line = head.line;
        let f = rt
            .eqs
            .get(name)
            .ok_or_else(|| Diagnostic::gap(line, "missing equation"))?;
        let mut plan = self.prepare(rt, eq)?;
        // A row that a rounded condition adds or removes makes another
        // model, so its sign needs the same proof as one in a sum.
        let checks = conditions::deferred(rt, &mut plan);
        let validate = rt.key_check(name, &f.domain, line, true);
        let has_lags = head.args.iter().any(|&a| {
            matches!(
                rt.program.exprs[a].expr,
                Expr::Binary(Op::Add | Op::Sub | Op::Lead | Op::Lag, ..)
            )
        });
        let check_dups = has_lags || !plan.one_to_one(rt, &head.args);
        let mut seen = crate::store::FastSet::default();
        plan.walk(rt, &Env::new(), &mut |env| {
            if !self.all(rt, &checks, env, &mut Vec::new())? {
                return Ok(());
            }
            let Some(key) = rt.key(&head.args, env)? else {
                return Ok(());
            };
            validate(&key)?;
            if check_dups && !seen.insert(crate::store::InlineKey::from_slice(&key)) {
                return Err(Diagnostic::eval(
                    line,
                    format!(
                        "The lags in the head of equation '{name}' give '{}' twice",
                        rt.labels.key(&key).join(".")
                    ),
                ));
            }
            let mut expression = Vec::with_capacity(16);
            self.reductions.clear();
            self.row_slots.clear();
            self.row_zero_guards.clear();
            self.undefined_row = false;
            self.branches.columns.clear();
            // Drop only the infinite side of a bound. Keep the finite
            // expression for the reported activity and its domain checks.
            let mut sense = eq.relation;
            let limit = match sense {
                "l" => Some(f64::INFINITY),
                "g" => Some(f64::NEG_INFINITY),
                _ => None,
            };
            let mut side = |id: Id, other: Id, limit: Option<f64>, ops: &mut Vec<Step>| {
                if let Some(inf) = limit
                    && !self.varying[id]
                    && self.varying[other]
                    && rt.eval(id, env)? == inf
                {
                    if matched {
                        return Err(Diagnostic::eval(
                            line,
                            "An infinite side is not possible in an equation that is matched with a variable",
                        ));
                    }
                    ops.push(Step::Number(0.));
                    sense = "n";
                    Ok(())
                } else {
                    self.expr(rt, id, env, ops)
                }
            };
            let built = side(eq.left, eq.right, limit.map(|x| -x), &mut expression)
                .map(|()| expression.len())
                .and_then(|split| side(eq.right, eq.left, limit, &mut expression).map(|()| split));
            let split =
                built.map_err(|why| self.earlier_error(&expression, line).unwrap_or(why))?;
            let rhs = match &expression[split..] {
                [Step::Number(n)] => *n,
                ops if !self.varying[eq.right] => algebra::activity::constant(ops, line)?,
                ops if self.vanished.from(split)
                    && !ops.iter().any(|op| matches!(op, Step::Column(_))) =>
                {
                    algebra::activity::value(ops, &[], line)?
                }
                _ => 0.,
            };
            if flip {
                sense = match sense {
                    "l" => "g",
                    "g" => "l",
                    s => s,
                };
                expression.insert(split, Step::Neg);
                self.vanished.insert_negation(split);
                for (pos, _) in &mut self.reductions {
                    if *pos >= split {
                        *pos += 1;
                    }
                }
                for (pos, _) in &mut self.row_slots {
                    if *pos >= split {
                        *pos += 1;
                    }
                }
                for (g_start, g_end, _) in &mut self.row_zero_guards {
                    if *g_start >= split {
                        *g_start += 1;
                        *g_end += 1;
                    }
                }
                expression.push(Step::Neg);
            }
            expression.push(Step::Binary(Op::Sub));
            let had_vanished = self.vanished.from(0);
            if had_vanished || sense == "n" || self.undefined_row {
                self.template_ok = false;
            }
            let (affine, folded) = algebra::fold_marked(&expression, line, &self.reductions, 0)?;
            let expression = self.vanished.restore(expression, 0);
            let rhs = if let Some(a) = &affine {
                if !a.constant.is_finite() || a.terms.values().any(|x| !x.is_finite()) {
                    return Err(Diagnostic::eval(
                        line,
                        format!("Overflow in equation {}", full(&rt.labels, name, &key)),
                    ));
                }
                // An equation without variables is no part of the model. One
                // that is off by more than the tolerance of GAMS stays, and
                // the solution decides.
                if a.terms.is_empty()
                    && !matched
                    && self.branches.columns.is_empty()
                    && (self.hold || !self.undefined_row)
                {
                    self.template_ok = false;
                    if sense == "n" || self.undefined_row {
                        return Ok(());
                    }
                    let name = full(&rt.labels, name, &key);
                    let checked = self.eliminated(expression.clone(), sense, line, &name);
                    if checked.is_err() && self.hold {
                        return checked.map(|_| ());
                    }
                    self.constants.computed(sense, a.constant, &name);
                    if let Ok(off) = checked {
                        let allowed = self.p.options.get("tolinfeas").filter(|&&x| x != 0.);
                        if off <= allowed.copied().unwrap_or(10. * f64::EPSILON) {
                            return Ok(());
                        }
                        self.p.off.get_or_insert((0, name, off)).0 += 1;
                        if self.hold {
                            return Ok(());
                        }
                    }
                }
                if a.constant == 0.0 { 0.0 } else { -a.constant }
            } else if flip {
                -rhs
            } else {
                rhs
            };
            let level_shift = if affine.is_some() {
                0.
            } else {
                algebra::activity::level_shift(&folded, rhs, line)?
            };
            if self.p.rows.len() >= 2_000_000 {
                return Err(Diagnostic::gap(line, "row count limit"));
            }
            self.finish_branches();
            if self.template_ok {
                self.row_templates.push(template::RowTemplate {
                    name: name.clone(),
                    key: key.clone(),
                    sense,
                    line,
                    split,
                    right_is_const: !self.varying[eq.right],
                    flip,
                    was_affine: affine.is_some(),
                    affine_terms: affine.as_ref().map_or(0, |a| a.terms.len()),
                    expression: expression.clone(),
                    slot_positions: std::mem::take(&mut self.row_slots),
                    zero_guards: std::mem::take(&mut self.row_zero_guards),
                    reductions: self.reductions.clone(),
                });
            }
            self.p.rows.push(Row {
                name: name.clone(),
                key,
                sense,
                expression,
                folded,
                level_shift,
                affine,
                rhs,
                line,
                pair: None,
            });
            Ok(())
        })
    }
}
/// The first error of a data operand, in the order of data statements.
/// Its value itself is an error unless it is finite.
fn data_error(rt: &Runtime<'_>, id: Id, env: &Env, line: usize) -> Option<Diagnostic> {
    match rt.eval(id, env) {
        Ok(x) if x.is_finite() => None,
        Ok(x) => Some(algebra::activity::nonfinite(x, line)),
        Err(why) => Some(why),
    }
}
pub(crate) fn endogenous(r: &Reference) -> Diagnostic {
    Diagnostic::eval(
        r.line,
        format!(
            "Decision variable '{}' cannot appear in an endogenous condition or unsupported function inside an equation. To switch between two formulas, use min, max or abs where possible, or ifthen in a DNLP model",
            r.name
        ),
    )
}

/// Whether variables may appear in the arguments of a function.
pub(crate) fn symbolic(name: &str, count: usize, line: usize) -> Result<bool> {
    let (low, high) = match name {
        "centropy" => return Ok((2..=3).contains(&count)),
        "poly" => return Ok((4..=22).contains(&count)),
        "edist" => return Ok(count > 0),
        "div" | "div0" | "beta" | "logbeta" => return Ok(count == 2),
        "logit" => return Ok(count == 1),
        "sign" | "floor" | "ceil" | "round" | "trunc" | "frac" | "fact" => return Ok(false),
        "min" | "max" => (1, 99),
        "ncpvupow" | "ncpvusin" => (2, 3),
        "signpower" | "power" | "rpower" | "vcpower" | "arctan2" | "binomial" => (2, 2),
        _ if crate::arithmetic::Smoothing::from_name(name).is_some() => (1, 2),
        _ if unary(name).is_some() => (1, 1),
        _ => return Ok(false),
    };
    if (low..=high).contains(&count) {
        return Ok(true);
    }
    let expected = if low == high {
        low.to_string()
    } else {
        format!("{low} to {high}")
    };
    Err(Diagnostic::eval(
        line,
        format!("{name}() expects {expected} argument(s)"),
    ))
}

fn unary(name: &str) -> Option<&'static str> {
    [
        "sqr", "sqrt", "exp", "log", "log10", "log2", "sin", "cos", "tan", "abs", "arctan",
        "arcsin", "arccos", "sinh", "cosh", "tanh", "sigmoid", "entropy", "gamma", "loggamma",
        "errorf", "fact", "sign", "floor", "ceil", "round", "trunc", "frac",
    ]
    .into_iter()
    .find(|&n| n == name)
}

#[cfg(all(test, feature = "native"))]
pub fn generate(rt: &Runtime<'_>, s: &Solve) -> Result<(Problem, crate::proof::Decisions)> {
    generate_at(rt, s, branches::Point::new()).map(|(p, constants, _)| (p, constants))
}
/// The model with the branches of `ifthen` that hold at a point.
pub(crate) fn generate_at(
    rt: &Runtime<'_>,
    s: &Solve,
    point: branches::Point,
) -> Result<(Problem, crate::proof::Decisions, branches::Branches)> {
    let name = &s.name;
    let m = rt
        .models
        .list
        .get(name)
        .ok_or_else(|| model_error(s, format!("Undeclared model '{name}'")))?;
    let mut options = rt.settings.clone();
    options.extend(m.options.clone());
    // Zero cancels an inherited node limit. Preserve the setting on
    // the model, but every solver and independent retry sees no limit.
    if options.get("nodlim") == Some(&0.) {
        options.remove("nodlim");
    }
    let hold = options.get("holdfixed").is_some_and(|&v| v != 0.0)
        && !crate::grid::ignore_fixed_options(&options);
    let can_cache = point.is_empty() && !rt.check_only && s.kind != "mcp";
    let should_capture = if can_cache {
        let (hit, capture) = rt.model_cache.try_instantiate(rt, s, hold, &options);
        if let Some(p) = hit {
            let mut constants = crate::proof::Decisions::default();
            constants.check(&p, !s.objective.is_empty(), |r| {
                full(&rt.labels, &r.name, &r.key)
            });
            return Ok((p, constants, Default::default()));
        }
        capture
    } else {
        false
    };
    let mut b = Builder {
        varying: rt.program.exprs.varying(|name| rt.vars.contains_key(name)),
        branches: branches::Branches {
            point,
            refused: (s.kind != "dnlp").then(|| s.kind.to_ascii_uppercase()),
            ..Default::default()
        },
        capture: should_capture,
        template_ok: should_capture,
        ..Builder::default()
    };
    b.p.options = options;
    b.hold = hold;
    if !s.objective.is_empty() {
        let obj = &s.objective;
        let Some(v) = rt.vars.get(obj) else {
            return Err(model_error(
                s,
                format!("Objective variable '{obj}' is not declared"),
            ));
        };
        if !v.domain.is_empty() {
            return Err(model_error(
                s,
                format!("Objective variable '{obj}' must be a scalar variable"),
            ));
        }
        if b.capture {
            b.vars_fixed_read.insert(obj.clone());
        }
        b.column(rt, obj, vec![], true, s.line, 0)?;
    }
    for eq in &m.excluded {
        if !rt.eqs.contains_key(eq) {
            return Err(model_error(
                s,
                format!("Model '{name}' excludes unknown equation '{eq}'"),
            ));
        }
    }
    let equations = if !m.defined {
        &rt.models.order
    } else {
        &m.equations
    };
    for eq in equations {
        if m.excluded.contains(eq) {
            continue;
        }
        if !rt.eqs.contains_key(eq) {
            return Err(model_error(
                s,
                format!("Model '{name}' references unknown equation '{eq}'"),
            ));
        }
        let Some(def) = rt.models.definitions.get(eq) else {
            if !m.defined {
                continue;
            }
            return Err(model_error(
                s,
                format!("Equation '{eq}' declared but never defined with '..'"),
            ));
        };
        let pair = m.pairs.get(eq).filter(|_| s.kind == "mcp");
        b.equation(rt, def, pair.is_some_and(|p| p.flipped), pair.is_some())?;
        b.constants.name_doubt(eq);
    }
    b.p.open = b.constants.open();
    b.restore_columns(s.line)?;
    let objective = !s.objective.is_empty();
    if s.kind != "mcp" && !rt.check_only {
        b.constants
            .check(&b.p, objective, |r| full(&rt.labels, &r.name, &r.key));
    }
    let cols_before_drop = b.p.cols.len();
    b.p.drop_unused(objective);
    if b.p.cols.len() != cols_before_drop {
        b.template_ok = false;
    }
    if matches!(s.kind.as_str(), "rmip" | "rminlp" | "rmiqcp") {
        for col in &mut b.p.cols {
            col.integer = false;
        }
    }
    if s.kind == "mcp" {
        b.p.match_pairs(rt, s, &m.pairs)?;
        let mut rank = HashMap::new();
        for stmt in &rt.program.statements {
            if let Statement::Declare(items) = stmt {
                for item in items.iter().filter(|d| d.kind == SymbolKind::Var) {
                    let i = rank.len();
                    rank.entry(&item.name).or_insert(i);
                }
            }
        }
        let cols = &b.p.cols;
        b.p.mcp_columns = (0..cols.len()).collect();
        b.p.mcp_columns.sort_by_key(|&j| {
            (
                rank.get(&cols[j].name).copied().unwrap_or(usize::MAX),
                &cols[j].key,
            )
        });
        if !rt.check_only {
            b.constants
                .check(&b.p, false, |r| full(&rt.labels, &r.name, &r.key));
        }
    }
    b.p.validate(rt, s)?;
    if b.capture {
        b.keep_template(rt, s);
    }
    Ok((b.p, b.constants, b.branches))
}

impl Builder<'_> {
    /// Stores the template of this solve, or only what it read if it has none.
    fn keep_template(&mut self, rt: &Runtime<'_>, s: &Solve) {
        let fits = self.template_ok
            && self.p.branches.is_empty()
            && self.p.omitted.is_empty()
            && self.p.off.is_none()
            && self.constants.is_clean()
            && self.row_templates.len() == self.p.rows.len();
        let structure = template::Structure {
            options: self.p.options.clone(),
            defs_version: rt.defs_version,
            labels_len: rt.labels.spelling.len(),
            sets: rt
                .sets
                .iter()
                .map(|(n, set)| (n.clone(), set.version))
                .collect(),
            params_struct: self
                .params_struct_read
                .iter()
                .filter_map(|n| Some((n.clone(), rt.params.get(n)?.structure_version)))
                .collect(),
            params_value: self
                .params_value_read
                .iter()
                .filter_map(|n| Some((n.clone(), rt.params.get(n)?.value_version)))
                .collect(),
            vars_fixed: self
                .vars_fixed_read
                .iter()
                .filter_map(|n| Some((n.clone(), rt.vars.get(n)?.fixed_version)))
                .collect(),
            var_fields_struct: self
                .var_fields_struct_read
                .iter()
                .filter_map(|(n, f)| {
                    Some((n.clone(), *f, rt.vars.get(n)?.field_structure_version[*f]))
                })
                .collect(),
            var_fields_value: self
                .var_fields_value_read
                .iter()
                .filter_map(|(n, f)| Some((n.clone(), *f, rt.vars.get(n)?.field_value_version[*f])))
                .collect(),
        };
        let cols = self.p.cols.iter().map(|c| template::ColTemplate {
            name: c.name.clone(),
            key: c.key.clone(),
            integer: c.integer,
        });
        let template = fits.then(|| template::ModelTemplate {
            slots: std::mem::take(&mut self.slots),
            cols: cols.collect(),
            held: std::mem::take(&mut self.held_slots),
            rows: std::mem::take(&mut self.row_templates),
        });
        let key = template::CacheKey {
            model: s.name.clone(),
            kind: s.kind.clone(),
            objective: s.objective.clone(),
            maximize: s.maximize,
            line: s.line,
            hold: self.hold,
        };
        rt.model_cache.insert(&key, structure, template);
    }
}

impl Problem {
    fn validate(&self, rt: &Runtime<'_>, s: &Solve) -> Result<()> {
        let name = &s.name;
        let kind = s.kind.to_ascii_uppercase();
        let labels = &rt.labels;
        if s.kind == "mcp" {
            self.validate_matching(labels, s)?;
        }
        if s.kind == "cns" {
            let eq = self.rows.iter().filter(|r| r.sense == "e").count();
            let free = self.cols.iter().filter(|v| v.lo != v.up).count();
            if eq != free || eq == 0 {
                return Err(model_error(
                    s,
                    format!(
                        "CNS model '{name}' is not square: {eq} equality equation(s) but {free} unfixed variable(s)"
                    ),
                ));
            }
        }
        if matches!(s.kind.as_str(), "lp" | "mip" | "rmip") {
            let nl = self
                .rows
                .iter()
                .filter(|r| r.affine.is_none())
                .take(5)
                .map(|r| full(labels, &r.name, &r.key))
                .collect::<Vec<_>>();
            if !nl.is_empty() {
                return Err(model_error(
                    s,
                    format!(
                        "Model '{name}' solved as {kind} contains nonlinear equation(s): {}. Use 'using NLP' instead.",
                        nl.join(", ")
                    ),
                ));
            }
        }
        if matches!(
            s.kind.as_str(),
            "lp" | "nlp" | "qcp" | "dnlp" | "mcp" | "cns"
        ) {
            let discrete = self
                .cols
                .iter()
                .filter(|c| c.integer)
                .take(5)
                .map(|v| full(labels, &v.name, &v.key))
                .collect::<Vec<_>>();
            if !discrete.is_empty() {
                let hint = if s.kind == "lp" {
                    "Use 'using MIP' or 'using RMIP'"
                } else {
                    "Discrete variables are not supported in continuous NLP/QCP/DNLP/MCP/CNS; use MINLP or MIQCP, or RMINLP or RMIQCP to relax them"
                };
                return Err(model_error(
                    s,
                    format!(
                        "Model '{name}' solved as {kind} contains discrete variable(s): {}. {hint}.",
                        discrete.join(", ")
                    ),
                ));
            }
        }
        for v in &self.cols {
            if let Some(reason) = v.invalid() {
                let name = full(labels, &v.name, &v.key);
                return Err(model_error(s, format!("Variable {name} has {reason}")));
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, Options, run};
    use serde_json::json;
    #[test]
    fn sparse_equation_checks_computed_indices_without_a_coefficient_record() {
        for term in ["p(i)*x(i+1/(ord(i)-2))", "x(i+1/(ord(i)-2))*p(i)"] {
            let out = run(&Job {
                source: format!(
                    "set i/i1*i30/; parameter p(i)/i1 2/;
                    variables x(i),z; equation e;
                    e.. z=e=sum(i,{term}); model m/all/;solve m using lp min z;"
                ),
                options: Options {
                    check_only: true,
                    ..Default::default()
                },
            });
            assert_eq!(out["error"]["message"], "Division by zero", "{term}: {out}");
            assert_eq!(out["error"]["line"], 3, "{term}: {out}");
        }
    }
    #[test]
    fn a_zero_coefficient_still_checks_lags_and_complete_data_operands() {
        let check = |term: &str| {
            run(&Job {
                source: format!(
                    "set i/a,b/; parameter p(i)/a 1/, c(i)/a 2,b inf/;
                 variables x(i),z; equation f; f.. z=e=sum(i,p(i)*{term});
                 model m/all/; solve m using nlp min z;"
                ),
                options: Options {
                    check_only: true,
                    ..Default::default()
                },
            })
        };
        for term in ["x(i+(1/p(i)))", "(1*x(i+(1/p(i))))"] {
            let out = check(term);
            assert_eq!(out["error"]["message"], "Division by zero", "{term}: {out}");
        }
        let out = check("((c(i)-c(i)+1)*x(i))");
        assert!(out["state"].is_object(), "{out}");
        let out = check("(c(i)+x(i))");
        assert_eq!(out["error"]["kind"], "EvaluationError", "{out}");
    }
    #[test]
    fn infinite_divisors_leave_the_rest_of_the_equation_for_verification() {
        for (rhs, status) in [
            ("1/inf", 1),
            ("-2/(-inf)", 1),
            ("5/inf + ((1e16 + 1)-1e16)", 5),
        ] {
            let out = run(&Job {
                source: format!(
                    "positive variable x; equation e; e.. -x =n= {rhs};
                     model m/e.x/; solve m using mcp;"
                ),
                ..Job::default()
            });
            assert_eq!(out["solves"][0]["model_status"], status, "{rhs}: {out}");
        }
    }
    #[test]
    fn wrong_way_infinite_bounds_report_the_column_at_solve_time() {
        for (attr, value, reason) in [
            ("lo", "inf", "invalid lower bound +INF"),
            ("up", "-inf", "invalid upper bound -INF"),
        ] {
            let out = run(&Job {
                source: format!(
                    "set i/a/; variables z,x(i); x.{attr}(i)={value};\n\
                     equation cost; cost..z=e=sum(i,x(i)); model m/all/;\n\
                     solve m using lp min z;"
                ),
                ..Job::default()
            });
            let error = &out["error"];
            assert_eq!(error["kind"], "ModelError", "{out}");
            assert_eq!(error["line"], 3);
            assert_eq!(error["message"], format!("Variable x(a) has {reason}"));
        }
    }
    #[test]
    fn data_quotients_and_symbolic_products_round_at_different_steps() {
        use super::{Builder, Env, Op, Step, algebra};
        use crate::{parser, runtime::Runtime, source};
        let job = Job {
            source: "scalar p /3/, q /10/; variables z,x; equations a,b,c;
                a.. z=e=p/q; b.. z=e=x*(p/q); c.. z=e=x*p/q; model m/all/;"
                .into(),
            ..Job::default()
        };
        let src = source::preprocess(&job).unwrap();
        let program = parser::parse(&src).unwrap();
        let mut rt = Runtime::new(&program, &src, &job.options);
        rt.run().unwrap();
        let direct = 3.0_f64 / 10.;
        let scaled = 3.0 * (1.0 / 10.);
        assert_ne!(direct, scaled);
        for (name, expected) in [("a", direct), ("b", direct), ("c", scaled)] {
            let eq = rt.models.definitions[name];
            let mut b = Builder {
                varying: program.exprs.varying(|name| rt.vars.contains_key(name)),
                ..Builder::default()
            };
            b.prepare(&rt, eq).unwrap();
            let mut ops = Vec::new();
            b.expr(&rt, eq.right, &Env::new(), &mut ops).unwrap();
            assert!(ops.contains(&Step::Binary(Op::Div)));
            let a = b.collect(&ops, 0, 1).unwrap().unwrap();
            assert_eq!(a.terms.get(&0).copied().unwrap_or(a.constant), expected);
            assert_eq!(algebra::activity::value(&ops, &[1.], 1).unwrap(), direct);
        }
    }

    #[test]
    fn a_rounded_data_difference_cannot_insert_a_spurious_column() {
        let out = run(&Job {
            source: "variables z,x; equation e; e.. z=e=(3/10-0.3)*x; model m/all/;
            solve m using lp min z;"
                .into(),
            options: Options {
                check_only: true,
                ..Options::default()
            },
        });
        assert_eq!(
            out["solves"][0]["columns"].as_array().map(Vec::len),
            Some(1),
            "{out}"
        );
    }

    #[test]
    fn compile_refused_literals_before_evaluating_factors() {
        for expr in ["(x-x)/eps=e=undf", "x=e=undf$0"] {
            let out = run(&Job {
                source: format!(
                    "variable x;equation e;
e..{expr};model m/e.x/;solve m using mcp;"
                ),
                ..Job::default()
            });
            assert_eq!(out["error"]["line"], 2, "{out}");
            assert_eq!(out["error"]["message"], "UNDF needs $onUndf", "{out}");
        }
    }

    #[test]
    fn extrema_in_rows_and_vacuous_infinite_bounds() {
        let run_checked = |body: &str| {
            run(&Job {
                source: format!(
                    "set i/1*3/; variables z,x(i); equations def,lim; def..z=e=1; lim..{body};model m/all/;solve m using dnlp min z;"
                ),
                options: Options {
                    check_only: true,
                    ..Default::default()
                },
            })
        };
        let empty = run_checked("z=g=smin(i$(ord(i)>3),x(i))");
        assert_eq!(
            empty["error"]["message"],
            "smin() over an empty domain in an equation"
        );
        let binary = run_checked("z=g=smax(i,x(i))");
        assert_eq!(binary["solves"][0]["columns"].as_array().unwrap().len(), 4);
        for body in [
            "z=l=smin(i$(ord(i)>3),1)",
            "smax(i$(ord(i)>3),1)=l=z",
            "z=l=2*inf",
            "min(inf,4)=g=z",
        ] {
            let out = run_checked(body);
            assert_eq!(
                out["solves"][0]["rows"].as_array().map(Vec::len),
                Some(2),
                "{body} {out}"
            );
        }
    }

    #[test]
    fn zero_variable_products_disappear_inside_nonlinear_rows() {
        for expr in ["x*y$t", "x*w", "x*(y-y)", "(x+y)*y$t", "x*y$t+v+x"] {
            let job = Job {
                source: format!(
                    "scalar t/0/;variable x,y,z,v,w;w.fx=0;equation e;e..z=e=sqr(y)+{expr};model m/all/;m.holdfixed=1;solve m using nlp min z;"
                ),
                options: Options {
                    check_only: true,
                    ..Default::default()
                },
            };
            let out = run(&job);
            let mut expected = vec![("z", vec![] as Vec<String>), ("y", vec![])];
            if expr.ends_with("+v+x") {
                expected.extend([("x", vec![]), ("v", vec![])]);
            }
            assert_eq!(
                out["solves"][0]["columns"],
                json!(expected),
                "{expr}: {out}"
            );
        }
    }
    #[test]
    fn a_zero_coefficient_leaves_out_a_fixed_column_but_no_data() {
        for (term, fails) in [
            ("t*w**(-1)", false),
            ("t*x*log(w)", false),
            ("t*(1/w+x)", false),
            ("t*log(t*x)", false),
            ("t*log(x-x)", false),
            ("t*x/(x$t)", false),
            ("(1e16+1-1e16)*log(t*x)", false),
            ("t*log(t)*x", true),
            ("t*(x+log(t))", true),
            ("(1e16+1-1e16)*log(t)*x", true),
            ("t*x/t", true),
            ("(1+t)*x*w**(-1)", true),
        ] {
            let out = run(&Job {
                source: format!(
                    "scalar t/0/;variable x,z,w;w.fx=0;equation e;e..z=e=x+{term};model m/all/;m.holdfixed=1;solve m using nlp min z;"
                ),
                options: Options {
                    check_only: true,
                    ..Default::default()
                },
            });
            assert_eq!(out["error"].is_object(), fails, "{term}: {out}");
        }
    }
    #[test]
    fn discontinuous_functions_must_be_exogenous() {
        for arg in ["p", "p+z"] {
            let job = Job {
                source: format!(
                    "scalar p/-2/; variable z; equation e; e.. z=e=sign({arg}); model m/all/; solve m using lp min z;"
                ),
                options: Options {
                    check_only: true,
                    ..Default::default()
                },
            };
            let out = run(&job);
            if arg == "p" {
                assert_eq!(out["solves"][0]["columns"], json!([["z", []]]), "{out}");
            } else {
                assert_eq!(
                    out["error"]["message"],
                    "Decision variable 'z' cannot appear in an endogenous condition or unsupported function inside an equation. To switch between two formulas, use min, max or abs where possible, or ifthen in a DNLP model",
                    "{out}"
                );
            }
        }
    }
    #[test]
    fn exact_zero_must_not_erase_a_nonzero_solver_coefficient() {
        for factor in [
            "(1e16+1-1e16-1)",
            "ncpvupow(0.1875,0.1875,0.5+((1e16+0.5)-1e16))",
        ] {
            let out = run(&Job {
                source: format!(
                    "variables z,x; equation e;e..z=e=x*{factor};model m/all/;solve m using lp min z;"
                ),
                options: Options {
                    check_only: true,
                    ..Options::default()
                },
            });
            assert_eq!(
                out["solves"][0]["columns"].as_array().map(Vec::len),
                Some(2),
                "{out}"
            );
        }
    }

    #[test]
    fn zero_factors_do_not_reserve_column_positions() {
        for expr in ["0*x", "x*0", "x*2*0", "x/2*0", "0*(x+y)"] {
            let job = Job {
                source: format!(
                    "variables z,x,y; equations a,b;a..z=e={expr}+y; b..x=g=1; model m/all/; solve m using lp min z;"
                ),
                options: Options {
                    check_only: true,
                    ..Options::default()
                },
            };
            let out = run(&job);
            assert_eq!(
                out["solves"][0]["columns"],
                json!([["z", []], ["y", []], ["x", []]]),
                "{out}"
            );
        }
    }
}
