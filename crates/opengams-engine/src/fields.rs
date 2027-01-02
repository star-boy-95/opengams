//! Variables and equations share five sparse fields. Ordinary writes keep
//! exceptions to the default. Solver records preserve explicit zeroes.
use crate::arithmetic::{self, Op, number};
use crate::source::Mode;
mod assigned;
mod bulk;
mod declaration;
use crate::ast::*;
use crate::error::{Diagnostic, Result};
use crate::index::Domain;
use crate::runtime::{Env, Runtime};
use crate::store::{FastMap, InlineKey, table};
use serde_json::{Value, json};
use std::cell::OnceCell;
use std::collections::{BTreeMap, BTreeSet};

const FAST_FIELD_THRESHOLD: usize = 16;

pub const LEVEL: usize = 0;
pub const MARGINAL: usize = 1;
pub const LOWER: usize = 2;
pub const UPPER: usize = 3;
pub const SCALE: usize = 4;
pub const NAMES: [&str; 5] = ["level", "marginal", "lower", "upper", "scale"];

#[derive(Debug)]
pub struct Fields {
    pub domain: Vec<String>,
    pub description: String,
    pub kind: String,
    pub base: [f64; 5],
    pub defaults: [f64; 5],
    pub values: [BTreeMap<Key, f64>; 5],
    fast: [OnceCell<FastMap<f64>>; 5],
    pub equation: bool,
    pub scalar: bool,
    pub declared_domain: bool,
    pub loaded_type: bool,
    // Whether a record may hold NA, UNDF or an infinity. Overwriting
    // the record does not take this back.
    nonfinite: [bool; 5],
    explicit_bounds: BTreeSet<(usize, Key)>,
    equation_data: BTreeMap<Key, [Option<f64>; 5]>,
    loaded: BTreeSet<Key>,
    /// Rows of an equation with the result of a solve.
    solved: BTreeSet<Key>,
    /// Assignments to the fields of an equation.
    assigned: [assigned::Assigned; 5],
    /// Bumped when variable fixedness (`lo == up`), finiteness, type, or scale changes.
    pub(crate) fixed_version: u64,
    /// Per-field monotonic write counters.
    pub(crate) field_value_version: [u64; 5],
    /// Per-field structural counters (zero/EPS/finiteness or default changes).
    pub(crate) field_structure_version: [u64; 5],
}
/// What the snapshot of a symbol does not show.
#[derive(Debug, Default, serde::Serialize, serde::Deserialize)]
pub(crate) struct Note {
    pub scalar: bool,
    declared_domain: bool,
    loaded_type: bool,
    nonfinite: [bool; 5],
    explicit_bounds: Vec<(usize, Vec<String>)>,
    equation_data: Vec<(Vec<String>, [Option<crate::context::Number>; 5])>,
    loaded: Vec<Vec<String>>,
    #[serde(default)]
    solved: Vec<Vec<String>>,
    #[serde(default)]
    assigned: [assigned::Note; 5],
}

impl Fields {
    pub(crate) fn note(&self, labels: &Labels) -> Note {
        let key = |key: &Key| labels.key(key).into_iter().map(str::to_owned).collect();
        Note {
            scalar: self.scalar,
            declared_domain: self.declared_domain,
            loaded_type: self.loaded_type,
            nonfinite: self.nonfinite,
            explicit_bounds: self
                .explicit_bounds
                .iter()
                .map(|(n, k)| (*n, key(k)))
                .collect(),
            equation_data: self
                .equation_data
                .iter()
                .map(|(k, row)| (key(k), row.map(|x| x.map(crate::context::Number))))
                .collect(),
            loaded: self.loaded.iter().map(key).collect(),
            solved: self.solved.iter().map(key).collect(),
            assigned: std::array::from_fn(|n| self.assigned[n].note(labels)),
        }
    }
    /// The records of an earlier program, with its notes if it had any.
    pub(crate) fn resume(
        equation: bool,
        kind: &str,
        defaults: [f64; 5],
        values: [BTreeMap<Key, f64>; 5],
        note: Option<&Note>,
        key: &dyn Fn(&[String]) -> Result<Key>,
    ) -> Result<Self> {
        let special = |n: usize| values[n].values().any(|x| !x.is_finite());
        let mut out = Self {
            domain: Vec::new(),
            description: String::new(),
            kind: String::new(),
            base: [0., 0., 0., 0., 1.],
            defaults: [0., 0., 0., 0., 1.],
            equation,
            scalar: false,
            declared_domain: true,
            // Without notes the records come from a data file.
            loaded_type: equation,
            nonfinite: std::array::from_fn(special),
            explicit_bounds: Default::default(),
            equation_data: Default::default(),
            loaded: Default::default(),
            solved: Default::default(),
            assigned: Default::default(),
            fixed_version: 0,
            field_value_version: [0; 5],
            field_structure_version: [0; 5],
            fast: Default::default(),
            values,
        };
        out.set_type(kind);
        out.defaults = defaults;
        if let Some(note) = note {
            out.scalar = note.scalar;
            out.declared_domain = note.declared_domain;
            out.loaded_type = note.loaded_type;
            for (new, &old) in out.nonfinite.iter_mut().zip(&note.nonfinite) {
                *new |= old;
            }
            for (n, k) in &note.explicit_bounds {
                if matches!(*n, LOWER | UPPER) {
                    out.explicit_bounds.insert((*n, key(k)?));
                }
            }
            for (k, row) in &note.equation_data {
                out.equation_data
                    .insert(key(k)?, row.map(|x| x.map(|x| x.0)));
            }
            for k in &note.loaded {
                out.loaded.insert(key(k)?);
            }
            for k in &note.solved {
                out.solved.insert(key(k)?);
            }
            for (new, old) in out.assigned.iter_mut().zip(&note.assigned) {
                *new = assigned::Assigned::resume(old, key)?;
            }
        }
        Ok(out)
    }
    pub fn new(item: &Declaration, domain: Vec<String>) -> Self {
        let mut f = Self {
            domain,
            description: item.description.clone(),
            kind: String::new(),
            base: [0.0, 0.0, 0.0, 0.0, 1.0],
            defaults: [0.0, 0.0, 0.0, 0.0, 1.0],
            values: Default::default(),
            fast: Default::default(),
            equation: item.kind == SymbolKind::Eq,
            scalar: false,
            declared_domain: !item.domain.is_empty(),
            loaded_type: false,
            nonfinite: [false; 5],
            explicit_bounds: Default::default(),
            equation_data: Default::default(),
            loaded: Default::default(),
            solved: Default::default(),
            assigned: Default::default(),
            fixed_version: 0,
            field_value_version: [0; 5],
            field_structure_version: [0; 5],
        };
        f.set_type(if item.subtype.is_empty() {
            "free"
        } else {
            &item.subtype
        });
        f
    }
    pub fn set_type(&mut self, kind: &str) {
        let (lo, up) = match kind {
            "positive" | "integer" | "g" => (0.0, f64::INFINITY),
            "negative" | "l" => (f64::NEG_INFINITY, 0.0),
            "binary" => (0.0, 1.0),
            "e" => (0.0, 0.0),
            _ => (f64::NEG_INFINITY, f64::INFINITY),
        };
        self.kind = kind.into();
        self.fixed_version = self.fixed_version.wrapping_add(1);
        for (n, x) in [(LOWER, lo), (UPPER, up)] {
            if !self.covered(n) {
                self.defaults[n] = x;
                self.field_value_version[n] = self.field_value_version[n].wrapping_add(1);
                self.field_structure_version[n] = self.field_structure_version[n].wrapping_add(1);
            }
            self.base[n] = x;
        }
    }
    pub fn discrete(&self) -> bool {
        matches!(self.kind.as_str(), "binary" | "integer")
    }
    pub fn which(&self, name: &str, attr: &str, line: usize) -> Result<Option<usize>> {
        Ok(Some(match attr {
            "l" => LEVEL,
            "m" => MARGINAL,
            "lo" => LOWER,
            "up" => UPPER,
            "scale" => {
                self.check_scale(name, line)?;
                SCALE
            }
            "prior" if self.discrete() => SCALE,
            "prior" => {
                return Err(Diagnostic::eval(
                    line,
                    format!(
                        "{name}.prior: only binary and integer variables have a branching priority"
                    ),
                ));
            }
            _ => return Ok(None),
        }))
    }
    #[inline]
    pub fn get(&self, field: usize, key: &[Label]) -> f64 {
        if self.values[field].is_empty() {
            return self.defaults[field];
        }
        if self.values[field].len() >= FAST_FIELD_THRESHOLD {
            let map = self.fast[field].get_or_init(|| {
                let mut m =
                    FastMap::with_capacity_and_hasher(self.values[field].len(), Default::default());
                for (k, &v) in &self.values[field] {
                    m.insert(InlineKey::from_slice(k), v);
                }
                m
            });
            return map.get(key).copied().unwrap_or(self.defaults[field]);
        }
        self.values[field]
            .get(key)
            .copied()
            .unwrap_or(self.defaults[field])
    }
    #[inline]
    pub(crate) fn contains_key(&self, field: usize, key: &[Label]) -> bool {
        if self.values[field].len() >= FAST_FIELD_THRESHOLD {
            let map = self.fast[field].get_or_init(|| {
                let mut m =
                    FastMap::with_capacity_and_hasher(self.values[field].len(), Default::default());
                for (k, &v) in &self.values[field] {
                    m.insert(InlineKey::from_slice(k), v);
                }
                m
            });
            return map.contains_key(key);
        }
        self.values[field].contains_key(key)
    }
    pub fn bounds(&self, key: &[Label]) -> (f64, f64) {
        let lo = self.get(LOWER, key);
        let up = self.get(UPPER, key);
        if self.kind == "binary" {
            (lo.max(0.0), up.min(1.0))
        } else {
            (lo, up)
        }
    }
    pub(crate) fn bump_all_structure(&mut self) {
        self.fixed_version = self.fixed_version.wrapping_add(1);
        for n in 0..5 {
            self.fast[n].take();
            self.field_value_version[n] = self.field_value_version[n].wrapping_add(1);
            self.field_structure_version[n] = self.field_structure_version[n].wrapping_add(1);
        }
    }
    pub(crate) fn bump_field_structure(&mut self, field: usize) {
        self.fast[field].take();
        if matches!(field, LOWER | UPPER | SCALE) {
            self.fixed_version = self.fixed_version.wrapping_add(1);
        }
        self.field_value_version[field] = self.field_value_version[field].wrapping_add(1);
        self.field_structure_version[field] = self.field_structure_version[field].wrapping_add(1);
    }
    fn clip_bound(&self, field: usize, v: f64) -> f64 {
        if self.kind == "binary" {
            match field {
                LOWER => v.max(0.0),
                UPPER => v.min(1.0),
                _ => v,
            }
        } else {
            v
        }
    }
    pub(crate) fn note_point_write(
        &mut self,
        field: usize,
        key: &[Label],
        old_val: f64,
        new_val: f64,
    ) {
        let needs_fixed = !self.equation && matches!(field, LOWER | UPPER);
        let other_val = if needs_fixed {
            let other = if field == LOWER { UPPER } else { LOWER };
            self.get(other, key)
        } else {
            0.0
        };
        self.note_write_known(field, old_val, new_val, needs_fixed, other_val);
    }
    pub fn write(&mut self, field: usize, key: Key, x: f64) {
        let needs_fixed = !self.equation && matches!(field, LOWER | UPPER);
        let other_val = if needs_fixed {
            let other = if field == LOWER { UPPER } else { LOWER };
            self.get(other, &key)
        } else {
            0.0
        };
        let default = self.defaults[field];
        let old_val = if x.to_bits() == default.to_bits() {
            if let Some(map) = self.fast[field].get_mut() {
                map.remove(key.as_slice());
            }
            self.values[field].remove(&key).unwrap_or(default)
        } else {
            self.nonfinite[field] |= !x.is_finite();
            if let Some(map) = self.fast[field].get_mut() {
                map.insert(InlineKey::from_slice(&key), x);
            }
            self.values[field].insert(key, x).unwrap_or(default)
        };
        self.note_write_known(field, old_val, x, needs_fixed, other_val);
    }
    /// Keep a record even if it equals the default.
    pub(crate) fn keep(&mut self, field: usize, key: Key, x: f64) {
        let needs_fixed = !self.equation && matches!(field, LOWER | UPPER);
        let other_val = if needs_fixed {
            let other = if field == LOWER { UPPER } else { LOWER };
            self.get(other, &key)
        } else {
            0.0
        };
        let default = self.defaults[field];
        self.nonfinite[field] |= !x.is_finite();
        if let Some(map) = self.fast[field].get_mut() {
            map.insert(InlineKey::from_slice(&key), x);
        }
        let old_val = self.values[field].insert(key, x).unwrap_or(default);
        self.note_write_known(field, old_val, x, needs_fixed, other_val);
    }
    fn note_write_known(
        &mut self,
        field: usize,
        old_val: f64,
        new_val: f64,
        needs_fixed: bool,
        other_val: f64,
    ) {
        let old_eff = self.clip_bound(field, old_val);
        let new_eff = self.clip_bound(field, new_val);
        self.field_value_version[field] = self.field_value_version[field].wrapping_add(1);
        if !old_eff.is_finite()
            || old_eff == 0.0
            || !new_eff.is_finite()
            || new_eff == 0.0
            || !old_val.is_finite()
            || !new_val.is_finite()
        {
            self.field_structure_version[field] =
                self.field_structure_version[field].wrapping_add(1);
        }
        if self.equation {
            return;
        }
        if field == SCALE {
            if old_val.to_bits() != new_val.to_bits() {
                self.fixed_version = self.fixed_version.wrapping_add(1);
            }
        } else if needs_fixed {
            let other_field = if field == LOWER { UPPER } else { LOWER };
            let other_eff = self.clip_bound(other_field, other_val);
            let was_fixed = old_eff == other_eff;
            let now_fixed = new_eff == other_eff;
            if was_fixed != now_fixed
                || (was_fixed && now_fixed && (old_eff == 0.0) != (new_eff == 0.0))
                || !old_eff.is_finite() != !new_eff.is_finite()
                || (now_fixed && !new_eff.is_finite())
            {
                self.fixed_version = self.fixed_version.wrapping_add(1);
            }
        }
    }
    pub(crate) fn special(&self, field: usize) -> bool {
        self.nonfinite[field] || !self.defaults[field].is_finite()
    }
    pub fn derived(&self, attr: &str, k: &[Label], line: usize) -> Result<f64> {
        let (lo, up) = self.bounds(k);
        Self::derive(attr, self.get(LEVEL, k), lo, up, line)
    }
    pub(crate) fn derive(attr: &str, level: f64, lo: f64, up: f64, line: usize) -> Result<f64> {
        let excess = |a, b| -> Result<f64> {
            let v = arithmetic::binary(Op::Sub, a, b, line)?;
            Ok(if v > 0.0 || v.is_nan() { v } else { 0.0 })
        };
        match attr {
            "range" => arithmetic::binary(Op::Sub, up, lo, line),
            "slacklo" => excess(level, lo),
            "slackup" => excess(up, level),
            "slack" | "infeas" => {
                let (a, b) = if attr == "slack" {
                    (excess(level, lo)?, excess(up, level)?)
                } else {
                    (excess(lo, level)?, excess(level, up)?)
                };
                Ok(if a.is_nan() {
                    a
                } else if b.is_nan() {
                    b
                } else if attr == "slack" {
                    a.min(b)
                } else {
                    a.max(b)
                })
            }
            _ => Err(Diagnostic::gap(line, "derived field")),
        }
    }
    pub fn keys(&self) -> BTreeSet<&Key> {
        self.values.iter().flat_map(|x| x.keys()).collect()
    }
    pub fn snapshot(&self, labels: &Labels, packed: bool) -> Value {
        let mut obj = json!({"domain":self.domain,"description":self.description,"type":self.kind,"defaults":self.defaults.map(number)});
        for (i, name) in NAMES.iter().enumerate() {
            obj[*name] = table(labels, &self.values[i], packed);
        }
        obj
    }
}

impl Runtime<'_> {
    pub fn field(&self, name: &str) -> Option<&Fields> {
        self.vars.get(name).or_else(|| self.eqs.get(name))
    }
    fn attr<'a>(&self, r: &'a Reference) -> &'a str {
        if r.attr.is_empty() {
            let modes = self.source.modes(r.line);
            if modes.has(Mode::DotScale) {
                return "scale";
            }
            if modes.has(Mode::DotL) {
                return "l";
            }
        }
        &r.attr
    }
    /// Whether a number can be read from the field that a reference names.
    pub(crate) fn readable(&self, r: &Reference, f: &Fields) -> Result<Option<usize>> {
        let name = &r.name;
        if r.attr.is_empty() && !f.equation && self.levels.borrow().is_some() {
            return Ok(Some(LEVEL));
        }
        let attr = self.attr(r);
        let line = r.line;
        if attr.is_empty() {
            let what = if f.equation { "Equation" } else { "Variable" };
            return Err(Diagnostic::eval(
                line,
                format!(
                    "{what} '{name}' cannot be referenced in a numeric expression without an attribute suffix (use {name}.l, {name}.m, {name}.lo, or {name}.up)"
                ),
            ));
        }
        let which = f.which(name, attr, line)?;
        if which.is_none() && !matches!(attr, "range" | "slacklo" | "slackup" | "slack" | "infeas")
        {
            let kind = if f.equation { "equation" } else { "variable" };
            return Err(Diagnostic::eval(
                line,
                format!("Unknown attribute '.{attr}' on {kind} '{name}'"),
            ));
        }
        Ok(which)
    }
    pub fn field_value(&self, r: &Reference, f: &Fields, env: &Env) -> Result<f64> {
        let (name, line) = (&r.name, r.line);
        let which = self.readable(r, f)?;
        let Some(k) = self.key(&r.args, env)? else {
            return Ok(if which == Some(SCALE) { 1.0 } else { 0.0 });
        };
        self.validate_key(name, &f.domain, &k, line, f.declared_domain)?;
        self.field_at(r, f, which, &k)
    }

    /// The caller has already checked the domain. Both prepared reads
    /// and ordinary evaluation must consult pending results first.
    pub(crate) fn field_at(
        &self,
        r: &Reference,
        f: &Fields,
        which: Option<usize>,
        k: &Key,
    ) -> Result<f64> {
        if !r.attr.is_empty()
            && !self.has_pending_grid.get()
            && let Some(n) = which
        {
            return Ok(match n {
                LOWER => f.bounds(k).0,
                UPPER => f.bounds(k).1,
                n => f.get(n, k),
            });
        }
        let name = &r.name;
        if r.attr.is_empty()
            && let Some(levels) = &*self.levels.borrow()
        {
            let (lo, up) = f.bounds(k);
            let level = levels.get(&(name.clone(), k.clone())).copied();
            return Ok(level.unwrap_or_else(|| if lo == up { lo } else { f.get(LEVEL, k) }));
        }
        let attr = self.attr(r);
        let line = r.line;
        let kind = if f.equation { "equation" } else { "variable" };
        if let Some(fields) = self.pending_fields(name, f, k) {
            if let Some(n) = which
                && let Some(&v) = fields.get(n)
            {
                return Ok(v);
            }
            if matches!(attr, "range" | "slacklo" | "slackup" | "slack" | "infeas") {
                return Fields::derive(attr, fields[LEVEL], fields[LOWER], fields[UPPER], line);
            }
        }
        match which {
            Some(LOWER) => Ok(f.bounds(k).0),
            Some(UPPER) => Ok(f.bounds(k).1),
            Some(n) => Ok(f.get(n, k)),
            None if matches!(attr, "range" | "slacklo" | "slackup" | "slack" | "infeas") => {
                f.derived(attr, k, line)
            }
            None => Err(Diagnostic::eval(
                line,
                format!("Unknown attribute '.{attr}' on {kind} '{name}'"),
            )),
        }
    }

    pub fn assign_field(
        &mut self,
        r: &Reference,
        cond: Option<Id>,
        value: Id,
        env: &Env,
    ) -> Result<()> {
        let line = r.line;
        let name = &r.name;
        let attr = self.attr(r);
        if attr.is_empty() {
            return Err(Diagnostic::eval(
                line,
                format!(
                    "Cannot assign directly to variable '{name}'; use {name}.l, .lo, .up, .fx, or .m"
                ),
            ));
        }
        let f = self
            .field(name)
            .ok_or_else(|| Diagnostic::gap(line, "unknown field"))?;
        let kind = if f.equation { "equation" } else { "variable" };
        let which = f.which(name, attr, line)?;
        if which.is_none() && (attr != "fx" || f.equation) {
            return Err(Diagnostic::eval(
                line,
                if attr == "stage" {
                    format!(
                        "'{name}.stage' is not supported. Give the scenarios of a stochastic program an index of their own and solve it as one model"
                    )
                } else {
                    format!("Unknown {kind} attribute '.{attr}' on '{name}'")
                },
            ));
        }
        self.check_assignment(r, cond, value, env)?;
        let mut plan = Domain::build(self, &r.args, env, false, r.line)?;
        plan.filters.extend(cond);
        plan.unordered = true;
        if let Some(bulk) = bulk::prepare(self, &plan, r, which, value) {
            if let Some(out) = self.vars.get_mut(name).or_else(|| self.eqs.get_mut(name)) {
                bulk.apply(out);
            }
            return Ok(());
        }
        let mut staged = Vec::new();
        let validate = self.key_check(name, &f.domain, line, f.declared_domain);
        // A default value needs no record, unless there is one to remove.
        // For an equation the assignment itself is noted, too.
        let sparse =
            which.filter(|_| !f.equation && attr != "scale" && plan.one_to_one(self, &r.args));
        let mut rhs = crate::index::AssignmentValue::prepare(self, &plan, value);
        plan.walk_field(self, env, r, value, &mut |scope| {
            let Some(k) = self.key(&r.args, scope)? else {
                return Ok(());
            };
            validate(&k)?;
            let v = rhs.evaluate(self, scope)?;
            if let Some(n) = sparse
                && v.to_bits() == f.defaults[n].to_bits()
                && !v.is_nan()
                && !f.contains_key(n, &k)
            {
                return Ok(());
            }
            crate::runtime::check_records(staged.len(), line)?;
            staged.push((k, v));
            Ok(())
        })?;
        drop(validate);
        for &(_, v) in &staged {
            if v.is_nan() {
                let field = if attr == "prior" { "scale" } else { attr };
                return Err(Diagnostic::eval(
                    line,
                    format!("NaN is not allowed for {name}.{field}"),
                ));
            }
            if attr == "fx" && !v.is_finite() {
                return Err(Diagnostic::eval(
                    line,
                    format!("Variable bound {name}.fx must be finite, got {v}"),
                ));
            }
        }
        self.flush_grid()?;
        let out = self
            .vars
            .get_mut(name)
            .or_else(|| self.eqs.get_mut(name))
            .ok_or_else(|| Diagnostic::gap(line, "unknown assignment field"))?;
        if out.domain.is_empty() {
            out.scalar = true;
        }
        for (key, x) in staged {
            if let Some(i) = which {
                if out.equation {
                    out.assigned[i].add(&key);
                }
                out.write(i, key, x);
            } else {
                out.write(LOWER, key.clone(), x);
                out.write(UPPER, key.clone(), x);
                out.write(LEVEL, key, x);
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
    #[test]
    fn inferred_arity_survives_writing_defaults() {
        for (src, want) in [
            (
                "variable w; w.l=0; w.m('u')=7;",
                "Index arity mismatch for scalar 'w': expected 0, got 1",
            ),
            (
                "equation e; e.scale('u')=1; e.l=0;",
                "Index arity mismatch for 'e': expected 1, got 0",
            ),
            (
                "set i /u/; variable w(i); w.up=2;",
                "Index arity mismatch for 'w': expected 1, got 0 (GAMS error 148). It is declared as w(i)",
            ),
        ] {
            let v = run(&Job {
                source: src.into(),
                ..Job::default()
            });
            assert_eq!(v["error"]["message"], want, "{v}");
        }
    }
    #[test]
    fn fix_and_remove_default() {
        let v=run(&Job{source:"set i /a,b/; positive variable x(i); x.l(i)=3; x.fx('a')=0; x.lo('b')=2; display x.l,x.up;".into(),..Job::default()});
        let state = &v["state"];
        assert_eq!(state["vars"]["x"]["level"], json!([[["b"], 3.0]]), "{v}");
        assert_eq!(state["vars"]["x"]["lower"], json!([[["b"], 2.0]]));
        assert_eq!(state["displays"][1]["default"], "INF");
    }
    #[test]
    fn nonfinite_assignments_fail_after_evaluating_all_rows() {
        for (src, want) in [
            (
                "set i /a,b/; variable x(i); x.fx(i)=inf;",
                "Variable bound x.fx must be finite, got inf",
            ),
            (
                "integer variable x; x.prior=na;",
                "NaN is not allowed for x.scale",
            ),
            ("equation e; e.l=na;", "NaN is not allowed for e.l"),
            (
                "set i /a,b/; variable x(i); x.l(i)=ifthen(ord(i)=1,na,1/0);",
                "Division by zero",
            ),
        ] {
            let v = run(&Job {
                source: src.into(),
                ..Job::default()
            });
            assert!(
                v["error"]["message"]
                    .as_str()
                    .is_some_and(|s| s.contains(want)),
                "{v}"
            );
        }
    }
    #[test]
    fn discrete_variables_have_no_scale_factor() {
        for source in [
            "integer variable x;x.prior=inf;x.scale=2;",
            "binary variable x;x.scale=5;",
            "binary variable x;scalar r;r=x.scale;",
            "set i/a/;binary variable x(i);x.scale(i)=5;",
            "integer variable x/scale 5/;",
            "integer variable x;display x.scale;",
            "integer variable x;option clear=x.scale;",
            "variable x;x.scale=5;binary variable x;",
            "variable x/scale 5/;binary variable x;",
        ] {
            let v = run(&Job {
                source: source.into(),
                ..Job::default()
            });
            let message = v["error"]["message"].as_str().unwrap_or_default();
            assert!(message.contains("Use .prior"), "{source}: {v}");
        }
    }
    #[test]
    fn fast_field_index_tracks_writes_eps_reset_and_clear() {
        use super::{Fields, LEVEL, LOWER};
        let mut f = Fields::resume(
            false,
            "positive",
            [0.0, 0.0, 0.0, f64::INFINITY, 1.0],
            Default::default(),
            None,
            &|_| Ok(vec![]),
        )
        .unwrap();
        for i in 0..24u32 {
            f.write(LEVEL, vec![i], f64::from(i + 1));
        }
        assert_eq!(f.get(LEVEL, &[5]), 6.0);
        assert!(f.contains_key(LEVEL, &[5]));
        // EPS (-0.0) stays distinct from default 0.0; resetting to 0.0 removes it.
        f.write(LEVEL, vec![5], -0.0);
        assert_eq!(f.get(LEVEL, &[5]).to_bits(), (-0.0_f64).to_bits());
        assert!(f.contains_key(LEVEL, &[5]));
        f.write(LEVEL, vec![5], 0.0);
        assert!(!f.contains_key(LEVEL, &[5]));
        assert_eq!(f.get(LEVEL, &[5]), 0.0);
        f.keep(LOWER, vec![7], 2.5);
        assert_eq!(f.bounds(&[7]).0, 2.5);
        f.reset(LOWER, &vec![7]);
        assert_eq!(f.bounds(&[7]).0, 0.0);
        f.clear(LEVEL);
        assert_eq!(f.get(LEVEL, &[1]), 0.0);
    }
}
