//! Parametric structural template cache for repeated loop solves (#92).
//!
//! Captures the instantiated equation/column structure and replaces numeric
//! parameter, variable-field, and `holdFixed` leaves with slot indices.
//! Subsequent solves with identical structure update only numeric slot arrays,
//! bounds, and initial levels in-place while reconstructing exact source
//! `row.expression` sequences for original-equation verification (`Originals`).
//! Any structural change (`holdFixed` changes, `$` condition toggling, set
//! membership edits, `0.0 <-> nonzero` parameter flips, `EPS`/`INF`/`NA`
//! writes, or equation/model redefinitions) automatically invalidates the
//! cache or falls back cleanly to full instantiation.

use super::{Column, Problem, Row};
use crate::algebra::{self, Reduction, Step};
use crate::ast::{Expr, Id, Key, Solve};
use crate::fields::{LEVEL, LOWER, UPPER};
use crate::runtime::Runtime;
use std::cell::RefCell;
use std::collections::{BTreeMap, HashMap};

const MAX_CACHED_MODELS: usize = 8;

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub(super) enum SlotSource {
    Param {
        name: String,
        key: Key,
        was_zero: bool,
    },
    VarField {
        name: String,
        field: usize,
        key: Key,
        was_zero: bool,
    },
    HeldVar {
        name: String,
        key: Key,
    },
}

#[derive(Clone, Debug)]
pub(super) struct ColTemplate {
    pub name: String,
    pub key: Key,
    pub integer: bool,
}

#[derive(Clone, Debug)]
pub(super) struct RowTemplate {
    pub name: String,
    pub key: Key,
    pub sense: &'static str,
    pub line: usize,
    pub split: usize,
    pub right_is_const: bool,
    pub flip: bool,
    pub was_affine: bool,
    pub affine_terms: usize,
    pub expression: Vec<Step>,
    pub slot_positions: Vec<(usize, usize)>,
    pub zero_guards: Vec<(usize, usize, bool)>,
    pub reductions: Vec<(usize, Reduction)>,
}

#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub(super) struct CacheKey {
    pub model: String,
    pub kind: String,
    pub objective: String,
    pub maximize: bool,
    pub line: usize,
    pub hold: bool,
}

/// Whether a call reads what has no version: random numbers, the clock, the state
/// of the run, or how many records a variable or equation has.
pub(super) fn reads_more(rt: &Runtime<'_>, name: &str, args: &[Id]) -> bool {
    args.is_empty()
        || crate::random::distribution(name)
        || crate::grid::function(name)
        || name == "card"
            && matches!(&rt.program.exprs[args[0]].expr, Expr::Ref(r) if rt.field(&r.name).is_some())
}

/// The data that the equations of a model read, as versions: those of the values
/// if they decide about rows and terms, otherwise those of the zeros.
pub(super) struct Structure {
    pub options: BTreeMap<String, f64>,
    pub defs_version: u64,
    pub labels_len: usize,
    pub sets: Vec<(String, u64)>,
    pub params_struct: Vec<(String, u64)>,
    pub params_value: Vec<(String, u64)>,
    pub vars_fixed: Vec<(String, u64)>,
    pub var_fields_struct: Vec<(String, usize, u64)>,
    pub var_fields_value: Vec<(String, usize, u64)>,
}

impl Structure {
    /// Takes over the present state. Returns whether it is that of the last call.
    fn refresh(&mut self, rt: &Runtime<'_>, options: &BTreeMap<String, f64>) -> bool {
        let same = self.matches(rt, options);
        if same {
            return true;
        }
        if self.options != *options {
            self.options.clone_from(options);
        }
        self.defs_version = rt.defs_version;
        self.labels_len = rt.labels.spelling.len();
        self.sets = rt
            .sets
            .iter()
            .map(|(name, set)| (name.clone(), set.version))
            .collect();
        for (all, value) in [
            (&mut self.params_struct, false),
            (&mut self.params_value, true),
        ] {
            for (name, ver) in all {
                if let Some(p) = rt.params.get(name) {
                    *ver = if value {
                        p.value_version
                    } else {
                        p.structure_version
                    };
                }
            }
        }
        for (name, ver) in &mut self.vars_fixed {
            if let Some(v) = rt.vars.get(name) {
                *ver = v.fixed_version;
            }
        }
        for (all, value) in [
            (&mut self.var_fields_struct, false),
            (&mut self.var_fields_value, true),
        ] {
            for (name, field, ver) in all {
                if let Some(v) = rt.vars.get(name) {
                    *ver = if value {
                        v.field_value_version[*field]
                    } else {
                        v.field_structure_version[*field]
                    };
                }
            }
        }
        false
    }

    fn matches(&self, rt: &Runtime<'_>, options: &BTreeMap<String, f64>) -> bool {
        if self.defs_version != rt.defs_version
            || self.labels_len != rt.labels.spelling.len()
            || self.options != *options
            || self.sets.len() != rt.sets.len()
        {
            return false;
        }
        for (name, ver) in &self.sets {
            if rt.sets.get(name).is_none_or(|s| s.version != *ver) {
                return false;
            }
        }
        for (name, ver) in &self.params_struct {
            if rt
                .params
                .get(name)
                .is_none_or(|p| p.structure_version != *ver)
            {
                return false;
            }
        }
        for (name, ver) in &self.params_value {
            if rt.params.get(name).is_none_or(|p| p.value_version != *ver) {
                return false;
            }
        }
        for (name, ver) in &self.vars_fixed {
            if rt.vars.get(name).is_none_or(|v| v.fixed_version != *ver) {
                return false;
            }
        }
        for (name, field, ver) in &self.var_fields_struct {
            if rt
                .vars
                .get(name)
                .is_none_or(|v| v.field_structure_version[*field] != *ver)
            {
                return false;
            }
        }
        for (name, field, ver) in &self.var_fields_value {
            if rt
                .vars
                .get(name)
                .is_none_or(|v| v.field_value_version[*field] != *ver)
            {
                return false;
            }
        }
        true
    }
}

pub(super) struct ModelTemplate {
    pub slots: Vec<SlotSource>,
    pub cols: Vec<ColTemplate>,
    pub held: Vec<(String, Key, usize)>,
    pub rows: Vec<RowTemplate>,
}

impl ModelTemplate {
    pub(super) fn instantiate(
        &self,
        rt: &Runtime<'_>,
        s: &Solve,
        hold: bool,
        options: &BTreeMap<String, f64>,
    ) -> Option<Problem> {
        let mut slot_values = Vec::with_capacity(self.slots.len());
        for slot in &self.slots {
            let v = match slot {
                SlotSource::Param {
                    name,
                    key,
                    was_zero,
                } => {
                    let v = rt.params.get(name)?.get(key);
                    if !v.is_finite() || (v == 0.0) != *was_zero {
                        return None;
                    }
                    v
                }
                SlotSource::VarField {
                    name,
                    field,
                    key,
                    was_zero,
                } => {
                    let vs = rt.vars.get(name)?;
                    let v = match *field {
                        LOWER => vs.bounds(key).0,
                        UPPER => vs.bounds(key).1,
                        f => vs.get(f, key),
                    };
                    if !v.is_finite() || (v == 0.0) != *was_zero {
                        return None;
                    }
                    v
                }
                SlotSource::HeldVar { name, key } => {
                    let (lo, up) = rt.vars.get(name)?.bounds(key);
                    if lo != up || !lo.is_finite() {
                        return None;
                    }
                    lo
                }
            };
            slot_values.push(v);
        }

        let objective = !s.objective.is_empty();
        let mut cols = Vec::with_capacity(self.cols.len());
        for (idx, ct) in self.cols.iter().enumerate() {
            let vs = rt.vars.get(&ct.name)?;
            let (lo, up) = vs.bounds(&ct.key);
            if hold && (!objective || idx > 0) && lo == up {
                return None;
            }
            let mut initial = vs.get(LEVEL, &ct.key);
            if lo.is_finite() && initial < lo {
                initial = lo;
            }
            if up.is_finite() && initial > up {
                initial = up;
            }
            let col = Column {
                name: ct.name.clone(),
                key: ct.key.clone(),
                lo,
                up,
                initial,
                integer: ct.integer,
            };
            if col.invalid().is_some() {
                return None;
            }
            cols.push(col);
        }

        let mut held: BTreeMap<String, BTreeMap<Key, f64>> = BTreeMap::new();
        for (name, key, slot_idx) in &self.held {
            held.entry(name.clone())
                .or_default()
                .insert(key.clone(), slot_values[*slot_idx]);
        }

        let mut rows = Vec::with_capacity(self.rows.len());
        for rtmpl in &self.rows {
            let mut expression = rtmpl.expression.clone();
            for &(op_idx, slot_idx) in &rtmpl.slot_positions {
                expression[op_idx] = Step::Number(slot_values[slot_idx]);
            }
            for &(g_start, g_end, was_zero) in &rtmpl.zero_guards {
                let v =
                    algebra::activity::constant(&expression[g_start..g_end], rtmpl.line).ok()?;
                if !v.is_finite() || (v == 0.0) != was_zero {
                    return None;
                }
            }
            let right_slice = if rtmpl.flip {
                &expression[rtmpl.split + 1..expression.len() - 2]
            } else {
                &expression[rtmpl.split..expression.len() - 1]
            };
            let rhs_raw = match right_slice {
                [Step::Number(n)] => *n,
                ops if rtmpl.right_is_const => algebra::activity::constant(ops, rtmpl.line).ok()?,
                _ => 0.,
            };
            let (affine, folded) =
                algebra::fold_marked(&expression, rtmpl.line, &rtmpl.reductions, 0).ok()?;
            if affine.is_some() != rtmpl.was_affine {
                return None;
            }
            let (rhs, level_shift) = if let Some(a) = &affine {
                if !a.constant.is_finite()
                    || a.terms.values().any(|x| !x.is_finite())
                    || a.terms.len() != rtmpl.affine_terms
                {
                    return None;
                }
                (if a.constant == 0.0 { 0.0 } else { -a.constant }, 0.)
            } else {
                let r = if rtmpl.flip { -rhs_raw } else { rhs_raw };
                let shift = algebra::activity::level_shift(&folded, r, rtmpl.line).ok()?;
                (r, shift)
            };
            rows.push(Row {
                name: rtmpl.name.clone(),
                key: rtmpl.key.clone(),
                sense: rtmpl.sense,
                expression,
                folded,
                level_shift,
                affine,
                rhs,
                line: rtmpl.line,
                pair: None,
            });
        }

        let p = Problem {
            cols,
            rows,
            options: options.clone(),
            held,
            ..Problem::default()
        };
        let mut used = vec![false; p.cols.len()];
        if objective && let Some(x) = used.first_mut() {
            *x = true;
        }
        for j in p.rows.iter().flat_map(Row::columns) {
            used[j] = true;
        }
        if used.contains(&false) {
            return None;
        }
        if p.validate(rt, s).is_err() {
            return None;
        }
        Some(p)
    }
}

/// The solves of one statement and the template for them.
struct Site {
    /// What the last captured solve read, in its state at the last solve.
    last: Option<Structure>,
    template: Option<ModelTemplate>,
    worth: Worth,
}

/// Whether to capture a template. Capturing takes more time than it saves unless a
/// later solve uses it, and that needs the same structure again.
#[derive(Debug)]
struct Worth {
    /// How many solves in a row had the present structure.
    run: u32,
    /// There is a template for it.
    captured: bool,
    /// That template is of the first of these solves and has not served so far.
    vain: bool,
    /// How many new structures may still be captured at once.
    credit: u32,
    /// Templates since the last use that did not fit although their structure came
    /// again, and how many such solves to let pass before the next template.
    misfits: u32,
    wait: u32,
}

impl Default for Worth {
    fn default() -> Self {
        // As if a structure had come twice before, so that the first solve captures.
        Self {
            run: 2,
            captured: false,
            vain: false,
            credit: 0,
            misfits: 0,
            wait: 0,
        }
    }
}

impl Worth {
    fn used(&mut self) {
        self.run = self.run.saturating_add(1);
        (self.vain, self.misfits, self.wait) = (false, 0, 0);
    }

    /// Whether to capture at a solve without a fitting template. New structures are
    /// worth it if at least one in five comes again at the next solve. Otherwise
    /// wait for the second solve with the same structure.
    fn capture(&mut self, same: bool) -> bool {
        if same {
            self.run = self.run.saturating_add(1);
            if self.captured {
                if self.wait > 0 {
                    self.wait -= 1;
                    return false;
                }
                // Then let 0, 1, 3, 7 and from then on 15 such solves pass.
                self.wait = (1 << self.misfits.min(4)) - 1;
                self.misfits = self.misfits.saturating_add(1);
            }
            self.captured = true;
        } else {
            if self.run > 1 && !self.vain {
                self.credit = (self.credit + 5).min(10);
            }
            self.run = 1;
            self.captured = self.credit > 0;
            self.credit = self.credit.saturating_sub(1);
            self.vain = self.captured;
        }
        self.captured
    }
}

#[derive(Default)]
pub(crate) struct ModelCache {
    sites: RefCell<HashMap<CacheKey, Site>>,
    hits: RefCell<usize>,
}

impl ModelCache {
    pub(crate) fn invalidate(&mut self) {
        self.sites.get_mut().clear();
    }

    #[cfg(test)]
    pub(crate) fn hits(&self) -> usize {
        *self.hits.borrow()
    }

    /// Returns `(Some(problem), _)` on cache hit, or `(None, should_capture)` on miss.
    pub(super) fn try_instantiate(
        &self,
        rt: &Runtime<'_>,
        s: &Solve,
        hold: bool,
        options: &BTreeMap<String, f64>,
    ) -> (Option<Problem>, bool) {
        let key = CacheKey {
            model: s.name.clone(),
            kind: s.kind.clone(),
            objective: s.objective.clone(),
            maximize: s.maximize,
            line: s.line,
            hold,
        };
        let mut sites = self.sites.borrow_mut();
        let site = sites.entry(key).or_insert_with(|| Site {
            last: None,
            template: None,
            worth: Worth::default(),
        });
        let same = site.last.as_mut().is_some_and(|x| x.refresh(rt, options));
        if !same {
            site.template = None;
        }
        if let Some(problem) = site
            .template
            .as_ref()
            .and_then(|t| t.instantiate(rt, s, hold, options))
        {
            *self.hits.borrow_mut() += 1;
            site.worth.used();
            return (Some(problem), false);
        }
        (None, site.worth.capture(same))
    }

    /// Keeps what a capturing solve read, and its template if it has one.
    pub(super) fn insert(
        &self,
        key: &CacheKey,
        structure: Structure,
        template: Option<ModelTemplate>,
    ) {
        let mut sites = self.sites.borrow_mut();
        let others = || {
            sites
                .iter()
                .filter(|(k, x)| *k != key && x.template.is_some())
        };
        if template.is_some() && others().count() >= MAX_CACHED_MODELS {
            for site in sites.values_mut().filter(|x| x.template.is_some()) {
                site.template = None;
                (site.worth.captured, site.worth.vain) = (false, false);
            }
        }
        if let Some(site) = sites.get_mut(key) {
            site.last = Some(structure);
            site.template = template;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::Worth;
    use crate::{Job, Options, run};

    /// The solves that capture if the structure is `state(i)` at solve `i` and a
    /// template fits all solves with its structure, and how many solves use one.
    fn captured(solves: usize, state: impl Fn(usize) -> usize) -> (Vec<usize>, usize) {
        let (mut worth, mut last, mut template) = (Worth::default(), None, None);
        let (mut all, mut hits) = (Vec::new(), 0);
        for i in 1..=solves {
            let now = Some(state(i));
            if template == now {
                worth.used();
                hits += 1;
            } else if worth.capture(last == now) {
                template = now;
                all.push(i);
            }
            last = now;
        }
        (all, hits)
    }

    #[test]
    fn templates_are_captured_for_structures_that_come_again() {
        // One structure throughout, and a new one at each solve.
        assert_eq!(captured(100, |_| 0), (vec![1], 99));
        assert_eq!(captured(100, |i| i), (vec![1, 2, 3, 4, 5], 0));
        // The first solve differs, and the structure settles after 87 solves.
        assert_eq!(captured(100, |i| i.min(2)), (vec![1, 2], 98));
        assert_eq!(captured(340, |i| i.min(87)).1, 252);
        // One change after many solves, and a single other solve among many.
        assert_eq!(captured(100, |i| i / 50), (vec![1, 50, 100], 97));
        assert_eq!(
            captured(100, |i| usize::from(i == 50)),
            (vec![1, 50, 51], 97)
        );
        // Each structure comes n times, or only the last of n comes again.
        for n in 2..6 {
            assert_eq!(captured(60 * n, |i| (i - 1) / n).1, 60 * (n - 1), "{n}");
            assert_eq!(
                captured(60 * n, |i| i - usize::from(i % n == 0)).1,
                60,
                "{n}"
            );
        }
    }

    #[test]
    fn templates_that_never_fit_are_captured_ever_more_rarely() {
        let mut worth = Worth::default();
        let all: Vec<_> = (1..=200).filter(|&i| worth.capture(i > 1)).collect();
        assert_eq!(all[..8], [1, 2, 3, 5, 9, 17, 33, 49]);
    }

    fn run_gams(source: &str) -> serde_json::Value {
        run(&Job {
            source: source.into(),
            options: Options::default(),
        })
    }

    #[test]
    fn loop_template_reuse_matches_fresh_instantiation_and_derivatives() {
        // Direct differential test on Runtime + generate_at + tape compilation across
        // a multi-period parameter sweep (including exact 0.0 flips) comparing cached
        // template instantiation against fresh uncached instantiation.
        let source = r#"
set i /a, b, c/;
parameter alpha(i) /a 1.5, b 2.2, c 0.8/;
parameter beta(i)  /a 0.4, b 0.7, c 1.1/;
parameter rhs(i)   /a 5.0, b 6.0, c 4.0/;
positive variable x(i);
x.l(i) = 1.5;
equation bal(i), tot;
bal(i).. alpha(i) * sqr(x(i)) + beta(i) * x(i) =e= rhs(i);
tot..    sum(i, beta(i) * x(i)) =e= sum(i, beta(i) * 1.5);
model m /bal/;
"#;
        let job = Job {
            source: source.into(),
            options: Options::default(),
        };
        let src = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&src).unwrap();
        let mut rt_cached = crate::runtime::Runtime::new(&program, &src, &job.options);
        let mut rt_fresh = crate::runtime::Runtime::new(&program, &src, &job.options);
        rt_cached.run().unwrap();
        rt_fresh.run().unwrap();

        let solve = crate::ast::Solve {
            name: "m".into(),
            kind: "cns".into(),
            objective: String::new(),
            maximize: false,
            line: 11,
        };

        let keys: Vec<_> = ["a", "b", "c"]
            .into_iter()
            .map(|k| vec![rt_cached.labels.to_mut().intern(k)])
            .collect();
        for k in ["a", "b", "c"] {
            rt_fresh.labels.to_mut().intern(k);
        }

        // Sweep nonzero perturbations (must hit template cache) and exact 0.0 flips (must invalidate).
        let sweeps = [
            ([1.5, 2.2, 0.8], [0.4, 0.7, 1.1], [5.0, 6.0, 4.0], false),
            ([2.1, 1.7, 1.3], [0.9, 0.3, 1.4], [7.2, 4.8, 6.1], true),
            ([0.7, 3.4, 2.6], [1.2, 0.5, 0.2], [3.5, 9.1, 5.4], true),
            // Exact 0.0 flip on beta('b') -> must automatically invalidate and match fresh!
            ([0.7, 3.4, 2.6], [1.2, 0.0, 0.2], [3.5, 9.1, 5.4], false),
            // Flip back from 0.0 -> nonzero -> must invalidate and match fresh!
            ([1.8, 2.5, 0.9], [0.6, 0.8, 1.5], [4.4, 8.2, 3.9], false),
            // Next nonzero sweep -> hits rebuilt template cache again!
            ([2.4, 1.9, 1.1], [0.5, 1.1, 0.7], [6.0, 5.5, 4.2], true),
        ];

        let mut expected_hits = 0usize;
        for (alpha, beta, rhs, expect_hit) in sweeps {
            for rt in [&mut rt_cached, &mut rt_fresh] {
                for idx in 0..3 {
                    rt.params
                        .get_mut("alpha")
                        .unwrap()
                        .set(keys[idx].clone(), alpha[idx]);
                    rt.params
                        .get_mut("beta")
                        .unwrap()
                        .set(keys[idx].clone(), beta[idx]);
                    rt.params
                        .get_mut("rhs")
                        .unwrap()
                        .set(keys[idx].clone(), rhs[idx]);
                }
            }
            rt_fresh.model_cache.invalidate();
            let (p_cached, _, _) =
                crate::generate::generate_at(&rt_cached, &solve, Default::default()).unwrap();
            let (p_fresh, _, _) =
                crate::generate::generate_at(&rt_fresh, &solve, Default::default()).unwrap();
            if expect_hit {
                expected_hits += 1;
            }
            assert_eq!(rt_cached.model_cache.hits(), expected_hits);
            assert_eq!(p_cached.cols.len(), p_fresh.cols.len());
            assert_eq!(p_cached.rows.len(), p_fresh.rows.len());
            for (c1, c2) in p_cached.cols.iter().zip(&p_fresh.cols) {
                assert_eq!(
                    (&c1.name, &c1.key, c1.lo, c1.up),
                    (&c2.name, &c2.key, c2.lo, c2.up)
                );
            }
            for (r1, r2) in p_cached.rows.iter().zip(&p_fresh.rows) {
                assert_eq!((&r1.name, &r1.key, r1.sense), (&r2.name, &r2.key, r2.sense));
                assert_eq!(r1.expression, r2.expression);
                assert!((r1.rhs - r2.rhs).abs() < 1e-14);
            }

            // Compile tapes and verify constraints, Jacobian, and Hessian match to < 1e-14.
            let mut b1 = crate::tape::Builder::new(p_cached.cols.len()).unwrap();
            let mut b2 = crate::tape::Builder::new(p_fresh.cols.len()).unwrap();
            for r in &p_cached.rows {
                if let Some(a) = &r.affine {
                    b1.affine(a.constant, a.terms.iter().map(|(&j, &c)| (j, c)))
                        .unwrap();
                } else {
                    b1.expression(&r.folded).unwrap();
                }
            }
            for r in &p_fresh.rows {
                if let Some(a) = &r.affine {
                    b2.affine(a.constant, a.terms.iter().map(|(&j, &c)| (j, c)))
                        .unwrap();
                } else {
                    b2.expression(&r.folded).unwrap();
                }
            }
            let mut t1 = b1.finish().unwrap();
            let mut t2 = b2.finish().unwrap();
            let x = [1.2, 2.3, 0.9];
            let mut r1 = vec![0.; t1.rows()];
            let mut r2 = vec![0.; t2.rows()];
            assert!(t1.constraints(&x, &mut r1));
            assert!(t2.constraints(&x, &mut r2));
            for (u, v) in r1.iter().zip(&r2) {
                assert!((u - v).abs() < 1e-14, "row mismatch: {u} vs {v}");
            }
            assert_eq!(t1.jacobian_pattern(), t2.jacobian_pattern());
            let mut j1 = vec![0.; t1.jacobian_pattern().len()];
            let mut j2 = vec![0.; t2.jacobian_pattern().len()];
            assert!(t1.jacobian(&x, &mut j1));
            assert!(t2.jacobian(&x, &mut j2));
            for (u, v) in j1.iter().zip(&j2) {
                assert!((u - v).abs() < 1e-14, "jac mismatch: {u} vs {v}");
            }
            assert_eq!(t1.hessian_pattern(), t2.hessian_pattern());
            let mut h1 = vec![0.; t1.hessian_pattern().len()];
            let mut h2 = vec![0.; t2.hessian_pattern().len()];
            assert!(t1.hessian(&x, &[1.0, -0.5, 2.0], &mut h1));
            assert!(t2.hessian(&x, &[1.0, -0.5, 2.0], &mut h2));
            for (u, v) in h1.iter().zip(&h2) {
                assert!((u - v).abs() < 1e-14, "hess mismatch: {u} vs {v}");
            }
        }
        assert!(rt_cached.model_cache.hits() >= 3);
    }

    #[test]
    fn loop_dynamic_changes_invalidate_cache_without_stale_equations() {
        // Exercises inside loop(...):
        // 1. exact 0.0 <-> nonzero coefficient flips
        // 2. holdFixed toggling (0 <-> 1) and x.fx / unfixing
        // 3. $ condition toggling (truthiness + numeric threshold)
        // 4. set membership edits (active(i) = no / yes)
        let source = r#"
set t /t1*t6/;
set i /a, b, c/;
set active(i) /a, b, c/;
parameter a(i) /a 2, b 3, c 4/;
parameter thresh /1/;
parameter out_x(t, i);
variable x(i), z;
equation eq(i), obj;
eq(i)$(active(i) and (a(i) > thresh)).. a(i) * x(i) =g= 12;
obj.. z =e= sum(i$active(i), sqr(x(i) - 1));
model m /all/;

loop(t,
    if(ord(t) = 2,
        a('a') = 0;
        m.holdfixed = 1;
        x.fx('c') = 5;
    elseif ord(t) = 3,
        a('a') = 6;
        thresh = 3;
        x.lo('c') = -inf;
        x.up('c') = inf;
    elseif ord(t) = 4,
        active('b') = no;
        m.holdfixed = 0;
    elseif ord(t) = 5,
        active('b') = yes;
        thresh = 1;
        a('b') = 4;
    elseif ord(t) = 6,
        a('a') = 3;
        a('b') = 6;
    );
    solve m using nlp min z;
    out_x(t, i) = x.l(i);
);
"#;
        let out = run_gams(source);
        assert!(out.get("error").is_none(), "{out}");
        let solves = out["solves"].as_array().unwrap();
        assert_eq!(solves.len(), 6);
        for (idx, s) in solves.iter().enumerate() {
            assert!(
                matches!(s["model_status"].as_u64(), Some(1 | 2)),
                "solve {idx} failed: {s}"
            );
        }
        let recs: std::collections::HashMap<(String, String), f64> =
            out["state"]["params"]["out_x"]["records"]
                .as_array()
                .unwrap()
                .iter()
                .map(|r| {
                    let k = r[0].as_array().unwrap();
                    (
                        (
                            k[0].as_str().unwrap().to_string(),
                            k[1].as_str().unwrap().to_string(),
                        ),
                        r[1].as_f64().unwrap(),
                    )
                })
                .collect();
        // t1: a=(2,3,4), thresh=1, active=(a,b,c) -> x = (6, 4, 3)
        assert!((recs[&("t1".into(), "a".into())] - 6.0).abs() < 1e-6);
        assert!((recs[&("t1".into(), "b".into())] - 4.0).abs() < 1e-6);
        assert!((recs[&("t1".into(), "c".into())] - 3.0).abs() < 1e-6);
        // t2: a('a')=0 (eq('a') dropped -> x('a')=1), holdfixed=1 & x.fx('c')=5 -> x = (1, 4, 5)
        assert!((recs[&("t2".into(), "a".into())] - 1.0).abs() < 1e-6);
        assert!((recs[&("t2".into(), "b".into())] - 4.0).abs() < 1e-6);
        assert!((recs[&("t2".into(), "c".into())] - 5.0).abs() < 1e-6);
        // t3: a('a')=6, thresh=3 (eq('b') dropped since 3 > 3 is false -> x('b')=1), x('c') unfixed -> x = (2, 1, 3)
        assert!((recs[&("t3".into(), "a".into())] - 2.0).abs() < 1e-6);
        assert!((recs[&("t3".into(), "b".into())] - 1.0).abs() < 1e-6);
        assert!((recs[&("t3".into(), "c".into())] - 3.0).abs() < 1e-6);
        // t4: active('b')=no, holdfixed=0 -> x('a')=2, x('c')=3
        assert!((recs[&("t4".into(), "a".into())] - 2.0).abs() < 1e-6);
        assert!((recs[&("t4".into(), "c".into())] - 3.0).abs() < 1e-6);
        // t5: active('b')=yes, thresh=1, a=(6,4,4) -> x = (2, 3, 3)
        assert!((recs[&("t5".into(), "a".into())] - 2.0).abs() < 1e-6);
        assert!((recs[&("t5".into(), "b".into())] - 3.0).abs() < 1e-6);
        assert!((recs[&("t5".into(), "c".into())] - 3.0).abs() < 1e-6);
        // t6: template cache hit! a=(3,6,4) -> x = (4, 2, 3)
        assert!((recs[&("t6".into(), "a".into())] - 4.0).abs() < 1e-6);
        assert!((recs[&("t6".into(), "b".into())] - 2.0).abs() < 1e-6);
        assert!((recs[&("t6".into(), "c".into())] - 3.0).abs() < 1e-6);
    }

    #[test]
    fn loop_exact_original_verification_uses_current_iteration_parameters() {
        if !opengams_native::precise::available() {
            return;
        }
        // Iteration 1 solves an ordinary CNS row with p=1;
        // Iteration 2 changes p to 1e16 so the written equation `p + x - p =e= 1`
        // still has exact solution x = 1, while iteration 3 shifts rhs so the
        // current iteration's exact expression must be verified (never stale iter 1).
        let source = r#"
set t /t1*t3/;
scalar p /1/, rhs /2/;
parameter sol(t);
variable x;
x.l = 2;
equation e;
e.. (p + x) - p =e= rhs;
model m /e/;
loop(t,
    if(ord(t) = 2,
        p = 1000;
        rhs = 5;
    elseif ord(t) = 3,
        p = 1e16;
        rhs = 7;
    );
    solve m using cns;
    sol(t) = x.l;
);
"#;
        let out = run_gams(source);
        assert!(out.get("error").is_none(), "{out}");
        let solves = out["solves"].as_array().unwrap();
        assert_eq!(solves.len(), 3);
        // t1 and t2 solve cleanly to exact rhs (2 and 5).
        assert_eq!(solves[0]["model_status"].as_u64(), Some(16), "{out}");
        assert_eq!(solves[1]["model_status"].as_u64(), Some(16), "{out}");
        let recs: std::collections::HashMap<String, f64> = out["state"]["params"]["sol"]["records"]
            .as_array()
            .unwrap()
            .iter()
            .map(|r| {
                (
                    r[0][0].as_str().unwrap().to_string(),
                    r[1].as_f64().unwrap(),
                )
            })
            .collect();
        assert!((recs["t1"] - 2.0).abs() < 1e-10);
        assert!((recs["t2"] - 5.0).abs() < 1e-10);
        // At t3, p = 1e16 cancels x in float64 unless exact MPFR catches it;
        // verify it solves to exact rhs = 7.0 (never stale iter 2).
        assert_eq!(solves[2]["model_status"].as_u64(), Some(16), "{out}");
        assert!((recs["t3"] - 7.0).abs() < 1e-10);

        // Now verify exact original-equation verification on a cancelled
        // expression where iteration 2 introduces 1e16 + 0.1 - 1e16 (= 0 in f64,
        // != 0 in exact 448-bit MPFR): iteration 1 solves (16), iteration 2 MUST
        // reflect the current parameter and reject/withhold the spurious f64 root!
        let cancel_src = r#"
set t /t1, t2/;
scalar big /0/, c /0/;
variable x;
x.l = 0;
equation e;
e.. (big + x + c) - big =e= 0;
model m /e/;
loop(t,
    if(ord(t) = 2,
        big = 1e16;
        c = 0.25;
    );
    solve m using cns;
);
"#;
        let cancel_out = run_gams(cancel_src);
        assert!(cancel_out.get("error").is_none(), "{cancel_out}");
        let csolves = cancel_out["solves"].as_array().unwrap();
        assert_eq!(
            csolves[0]["model_status"].as_u64(),
            Some(16),
            "{cancel_out}"
        );
        // On iter 2, exact root is x = -0.25 (NOT stale x = 0.0!).
        if csolves[1]["model_status"].as_u64() == Some(16) {
            let x2 = csolves[1]["primal"][0].as_f64().unwrap();
            assert!((x2 + 0.25).abs() < 1e-10, "expected -0.25, got {x2}");
        }
    }

    #[test]
    fn loop_compound_zero_coefficients_both_directions() {
        // 1a. z =e= x + (1-a)*x across a = 1 (zero), 0.5 (nonzero), 0.25 (hit), 1.0 (back to zero)
        let s1 = r#"
set t /t1*t4/;
parameter aval(t) /t1 1, t2 0.5, t3 0.25, t4 1/;
scalar a /1/;
parameter res(t);
positive variable x;
variable z;
x.lo = 2;
equation obj;
obj.. z =e= x + (1 - a) * x;
model m /all/;
loop(t,
    a = aval(t);
    solve m using lp min z;
    res(t) = z.l;
);
"#;
        let out = run_gams(s1);
        assert!(out.get("error").is_none(), "{out}");
        let recs: std::collections::HashMap<String, f64> = out["state"]["params"]["res"]["records"]
            .as_array()
            .unwrap()
            .iter()
            .map(|r| (r[0][0].as_str().unwrap().into(), r[1].as_f64().unwrap()))
            .collect();
        // z = (2 - a) * 2 = (2.0, 3.0, 3.5, 2.0)
        assert!((recs["t1"] - 2.0).abs() < 1e-8, "{recs:?}");
        assert!((recs["t2"] - 3.0).abs() < 1e-8, "{recs:?}");
        assert!((recs["t3"] - 3.5).abs() < 1e-8, "{recs:?}");
        assert!((recs["t4"] - 2.0).abs() < 1e-8, "{recs:?}");

        // 1b. max(0, a - b(i)) * x(i) crossing zero in both directions
        let s2 = r#"
set t /t1*t4/;
set i /i1, i2/;
parameter b(i) /i1 1, i2 3/;
parameter aval(t) /t1 0.5, t2 2, t3 4, t4 2/;
scalar a /0.5/;
parameter res(t);
positive variable x(i);
variable z;
x.lo(i) = 1;
x.up(i) = 5;
equation obj;
obj.. z =e= sum(i, max(0, a - b(i)) * x(i)) + sum(i, x(i));
model m /all/;
loop(t,
    a = aval(t);
    solve m using lp min z;
    res(t) = z.l;
);
"#;
        let out2 = run_gams(s2);
        assert!(out2.get("error").is_none(), "{out2}");
        let recs2: std::collections::HashMap<String, f64> =
            out2["state"]["params"]["res"]["records"]
                .as_array()
                .unwrap()
                .iter()
                .map(|r| (r[0][0].as_str().unwrap().into(), r[1].as_f64().unwrap()))
                .collect();
        // x.l = (1, 1) always; z = 2 + max(0, a-1) + max(0, a-3) = (2, 3, 6, 3)
        assert!((recs2["t1"] - 2.0).abs() < 1e-8, "{recs2:?}");
        assert!((recs2["t2"] - 3.0).abs() < 1e-8, "{recs2:?}");
        assert!((recs2["t3"] - 6.0).abs() < 1e-8, "{recs2:?}");
        assert!((recs2["t4"] - 3.0).abs() < 1e-8, "{recs2:?}");

        // 1c. CNS p*p + (tax - sub)*p =e= 1 crossing zero in both directions
        let s3 = r#"
set t /t1*t4/;
parameter taxv(t) /t1 0.2, t2 0.5, t3 0.8, t4 0.3/;
parameter subv(t) /t1 0.2, t2 0.2, t3 0.2, t4 0.3/;
scalar tax /0.2/, sub /0.2/;
parameter psol(t);
positive variable p;
p.l = 1;
equation eq;
eq.. p * p + (tax - sub) * p =e= 1;
model m /eq/;
loop(t,
    tax = taxv(t);
    sub = subv(t);
    solve m using cns;
    psol(t) = p.l;
);
"#;
        let out3 = run_gams(s3);
        assert!(out3.get("error").is_none(), "{out3}");
        let recs3: std::collections::HashMap<String, f64> =
            out3["state"]["params"]["psol"]["records"]
                .as_array()
                .unwrap()
                .iter()
                .map(|r| (r[0][0].as_str().unwrap().into(), r[1].as_f64().unwrap()))
                .collect();
        for (k, d) in [("t1", 0.0_f64), ("t2", 0.3), ("t3", 0.6), ("t4", 0.0)] {
            let expected = (-d + (d * d + 4.0).sqrt()) / 2.0;
            assert!(
                (recs3[k] - expected).abs() < 1e-8,
                "{k}: got {}, expected {expected}",
                recs3[k]
            );
        }

        // 1d. (1 - a)*log(x) flipping nonzero -> zero must omit column x identically to fresh build
        let s4 = r#"
set t /t1*t2/;
scalar a /0.5/;
variable z, x, y;
x.l = 2; y.l = 2;
equation e, b;
e.. z =e= y + (1 - a) * log(x);
b.. y =g= 1;
model m /all/;
loop(t,
    if(ord(t) = 2, a = 1;);
    solve m using nlp min z;
);
"#;
        let out4 = run_gams(s4);
        assert!(out4.get("error").is_none(), "{out4}");
        let solves = out4["solves"].as_array().unwrap();
        assert_eq!(solves[0]["columns"].as_array().unwrap().len(), 3, "{out4}");
        assert_eq!(solves[1]["columns"].as_array().unwrap().len(), 2, "{out4}");
    }

    #[test]
    fn loop_dropped_variable_free_constant_rows_rechecked() {
        // 2a. Direct scalar constant row `c.. p =e= q`
        let s1 = r#"
set t /t1, t2/;
scalar p /2/, q /2/;
variable z, x;
equation obj, c;
obj.. z =e= x;
c.. p =e= q;
x.lo = 1;
model m /all/;
loop(t,
    if(ord(t) = 2, q = 5;);
    solve m using lp min z;
);
"#;
        let out1 = run_gams(s1);
        assert!(out1.get("error").is_none(), "{out1}");
        let solves1 = out1["solves"].as_array().unwrap();
        assert_eq!(solves1[0]["model_status"].as_u64(), Some(1), "{out1}");
        assert_eq!(solves1[1]["model_status"].as_u64(), Some(4), "{out1}");

        // 2b. Sum constant inequality `sum(i, s(i)) =g= sum(i, d(i))`
        let s2 = r#"
set t /t1, t2/;
set i /a, b/;
parameter s(i) /a 3, b 4/;
parameter d(i) /a 2, b 3/;
variable z, x;
equation obj, c;
obj.. z =e= x;
c.. sum(i, s(i)) =g= sum(i, d(i));
x.lo = 1;
model m /all/;
loop(t,
    if(ord(t) = 2, d('b') = 10;);
    solve m using lp min z;
);
"#;
        let out2 = run_gams(s2);
        assert!(out2.get("error").is_none(), "{out2}");
        let solves2 = out2["solves"].as_array().unwrap();
        assert_eq!(solves2[0]["model_status"].as_u64(), Some(1), "{out2}");
        assert_eq!(solves2[1]["model_status"].as_u64(), Some(4), "{out2}");

        // 2c. holdfixed = 1 with fixed-only row `y.fx = 2; c.. y =e= q`
        let s3 = r#"
set t /t1, t2/;
scalar q /2/;
variable z, x, y;
y.fx = 2;
x.lo = 1;
equation obj, c;
obj.. z =e= x;
c.. y =e= q;
model m /all/;
m.holdfixed = 1;
loop(t,
    if(ord(t) = 2, q = 9;);
    solve m using lp min z;
);
"#;
        let out3 = run_gams(s3);
        let fresh3 = run_gams(
            &s3.replace("set t /t1, t2/;", "set t /t2/;")
                .replace("ord(t) = 2", "1"),
        );
        assert_eq!(
            out3["error"]["message"], fresh3["error"]["message"],
            "{out3}"
        );
        assert!(
            out3["error"]["message"]
                .as_str()
                .unwrap_or("")
                .contains("infeasible by 7"),
            "{out3}"
        );
    }

    #[test]
    fn loop_power_integer_exponent_revalidated() {
        let source = r#"
set t /t1*t3/;
parameter nv(t) /t1 2, t2 3, t3 2.5/;
scalar n /2/;
variable z, x;
x.lo = 2;
equation obj;
obj.. z =e= power(x, n);
model m /all/;
loop(t,
    n = nv(t);
    solve m using nlp min z;
);
"#;
        let out = run_gams(source);
        let msg = out["error"]["message"].as_str().unwrap_or("");
        assert!(
            msg.contains("the exponent must be an integer"),
            "expected integer exponent error on iter 3, got: {out}"
        );
    }

    #[test]
    fn loop_fixed_only_row_runs_constants_check() {
        let source = r#"
set t /t1*t3/;
parameter qv(t) /t1 1, t2 1.0000001, t3 2/;
scalar q /1/;
variable z, x, y;
y.fx = 1;
x.lo = 3;
equation obj, eq;
obj.. z =e= x;
eq.. y =e= q;
model m /all/;
loop(t,
    q = qv(t);
    solve m using lp min z;
);
"#;
        let out = run_gams(source);
        assert!(out.get("error").is_none(), "{out}");
        let solves = out["solves"].as_array().unwrap();
        assert_eq!(solves.len(), 3);
        assert_eq!(solves[0]["model_status"].as_u64(), Some(1), "{out}");
        assert_eq!(solves[0]["solve_status"].as_u64(), Some(1), "{out}");
        // q = 1.0000001 is within 1e-6 -> constants.check must free the fixed-only row so status stays 1/1 (not 7/4).
        assert_eq!(solves[1]["model_status"].as_u64(), Some(1), "{out}");
        assert_eq!(solves[1]["solve_status"].as_u64(), Some(1), "{out}");
        // q = 2.0 violates y =e= q -> infeasible (4/1).
        assert_eq!(solves[2]["model_status"].as_u64(), Some(4), "{out}");
    }

    #[test]
    fn loop_division_by_literal_infinity_keeps_zero_literal() {
        let source = r#"
set t /t1*t3/;
parameter pv(t) /t1 5, t2 99, t3 123/;
parameter qv(t) /t1 2, t2 7, t3 11/;
scalar p /5/, q /2/;
parameter out_x(t);
variable z, x;
equation obj, e;
obj.. z =e= x;
e.. x =e= p / inf + q;
model m /all/;
loop(t,
    p = pv(t);
    q = qv(t);
    solve m using lp min z;
    out_x(t) = x.l;
);
"#;
        let out = run_gams(source);
        assert!(out.get("error").is_none(), "{out}");
        let recs: std::collections::HashMap<String, f64> =
            out["state"]["params"]["out_x"]["records"]
                .as_array()
                .unwrap()
                .iter()
                .map(|r| (r[0][0].as_str().unwrap().into(), r[1].as_f64().unwrap()))
                .collect();
        assert!((recs["t1"] - 2.0).abs() < 1e-8, "{recs:?}");
        assert!((recs["t2"] - 7.0).abs() < 1e-8, "{recs:?}");
        assert!((recs["t3"] - 11.0).abs() < 1e-8, "{recs:?}");
    }

    #[test]
    fn loop_boolean_predicate_call_invalidates_on_argument_change() {
        let source = r#"
set t /t1*t3/;
parameter pv(t) /t1 1, t2 2, t3 0.5/;
scalar p /1/;
parameter out_x(t);
variable z, x;
equation obj, e;
obj.. z =e= x;
e.. x =e= rel_gt(p, 1) + 2;
model m /all/;
loop(t,
    p = pv(t);
    solve m using lp min z;
    out_x(t) = x.l;
);
"#;
        let out = run_gams(source);
        assert!(out.get("error").is_none(), "{out}");
        let recs: std::collections::HashMap<String, f64> =
            out["state"]["params"]["out_x"]["records"]
                .as_array()
                .unwrap()
                .iter()
                .map(|r| (r[0][0].as_str().unwrap().into(), r[1].as_f64().unwrap()))
                .collect();
        assert!((recs["t1"] - 2.0).abs() < 1e-8, "{recs:?}");
        assert!((recs["t2"] - 3.0).abs() < 1e-8, "{recs:?}");
        assert!((recs["t3"] - 2.0).abs() < 1e-8, "{recs:?}");
    }

    #[test]
    fn a_loop_sees_what_an_equation_reads_other_than_values() {
        let values = |equation: &str, change: &str| {
            let out = run_gams(&format!(
                "sets t /t1*t4/, i /a, b/; scalar p /1/; parameter q(i) /a 1/;
                 variables z, x(i); x.l('a') = 1; equations e, f;
                 f.. z =g= 0;
                 {equation}
                 model m /all/;
                 loop(t, if(ord(t) = 3, {change};); solve m using lp min z;);"
            ));
            assert!(out.get("error").is_none(), "{out}");
            let solves = out["solves"].as_array().unwrap().clone();
            let objective = |s: &serde_json::Value| s["objective"].as_f64().unwrap();
            solves.iter().map(objective).collect::<Vec<_>>()
        };
        for (equation, change, before, after) in [
            ("e$(card(x) > 1).. z =g= 2;", "x.l('b') = 1", 0., 2.),
            ("e.. z =g= card(x);", "x.l('b') = 1", 1., 2.),
            ("e.. z =g= sum(i$(card(x) > 1), 1);", "x.l('b') = 1", 0., 2.),
            ("e.. z =g= card(q);", "q('b') = 1", 1., 2.),
            ("e.. z =g= ord('ABC', p);", "p = 2", 65., 66.),
            ("e$(ord('ABC', p) > 65).. z =g= 2;", "p = 2", 0., 2.),
        ] {
            let found = values(equation, change);
            assert_eq!(found, [before, before, after, after], "{equation}");
        }
    }

    #[test]
    fn a_loop_still_evaluates_the_data_of_an_omitted_term() {
        for term in ["x + 1/(p + 1)", "x + log(p)", "x + y*sqrt(p)", "log(y.l)*x"] {
            let out = run_gams(&format!(
                "set t /t1*t3/; scalar p /2/, a /0/; variables x, y, z; y.l = 1;
                 equation e; e.. z =e= 1 + (1$a)*({term});
                 model m /all/;
                 loop(t, if(ord(t) = 3, p = -1; y.l = -1;); solve m using lp min z;);"
            ));
            assert_eq!(out["solves"].as_array().unwrap().len(), 2, "{term}: {out}");
            assert!(out["error"]["message"].is_string(), "{term}: {out}");
        }
    }

    #[test]
    fn loop_binary_variable_bound_slot_respects_clipping() {
        let source = r#"
set t /t1*t3/;
parameter pv(t) /t1 1, t2 2, t3 3/;
scalar p /1/;
parameter out_x(t);
binary variable b;
b.up = 2;
variable z, x;
equation obj, e;
obj.. z =e= x + b;
e.. x =e= b.up + p;
model m /all/;
loop(t,
    p = pv(t);
    solve m using mip min z;
    out_x(t) = x.l;
);
"#;
        let out = run_gams(source);
        assert!(out.get("error").is_none(), "{out}");
        let recs: std::collections::HashMap<String, f64> =
            out["state"]["params"]["out_x"]["records"]
                .as_array()
                .unwrap()
                .iter()
                .map(|r| (r[0][0].as_str().unwrap().into(), r[1].as_f64().unwrap()))
                .collect();
        // b.up is clipped to 1 for binary variable b (never raw 2).
        assert!((recs["t1"] - 2.0).abs() < 1e-8, "{recs:?}");
        assert!((recs["t2"] - 3.0).abs() < 1e-8, "{recs:?}");
        assert!((recs["t3"] - 4.0).abs() < 1e-8, "{recs:?}");
    }

    #[test]
    fn loop_out_of_range_lead_does_not_reuse_previous_slot_key() {
        let source = r#"
set t /t1*t3/;
set i /a, b/;
parameter pv(t) /t1 1, t2 2, t3 2/;
scalar p /1/;
parameter out_x(t, i);
variable z, x(i), y(i);
y.scale('b') = 3;
equation obj, e(i);
obj.. z =e= sum(i, x(i));
e(i).. x(i) =e= y.scale(i+1) + p;
model m /all/;
loop(t,
    p = pv(t);
    if(ord(t) = 3, y.scale('b') = 5;);
    solve m using lp min z;
    out_x(t, i) = x.l(i);
);
"#;
        let out = run_gams(source);
        assert!(out.get("error").is_none(), "{out}");
        let recs: std::collections::HashMap<(String, String), f64> =
            out["state"]["params"]["out_x"]["records"]
                .as_array()
                .unwrap()
                .iter()
                .map(|r| {
                    let k = r[0].as_array().unwrap();
                    (
                        (k[0].as_str().unwrap().into(), k[1].as_str().unwrap().into()),
                        r[1].as_f64().unwrap(),
                    )
                })
                .collect();
        // x('a') = y.scale('b') + p -> (4, 5, 7)
        assert!(
            (recs[&("t1".into(), "a".into())] - 4.0).abs() < 1e-8,
            "{recs:?}"
        );
        assert!(
            (recs[&("t2".into(), "a".into())] - 5.0).abs() < 1e-8,
            "{recs:?}"
        );
        assert!(
            (recs[&("t3".into(), "a".into())] - 7.0).abs() < 1e-8,
            "{recs:?}"
        );
        // x('b') = out-of-range default (1.0) + p -> (2, 3, 3), NEVER stale y.scale('b')!
        assert!(
            (recs[&("t1".into(), "b".into())] - 2.0).abs() < 1e-8,
            "{recs:?}"
        );
        assert!(
            (recs[&("t2".into(), "b".into())] - 3.0).abs() < 1e-8,
            "{recs:?}"
        );
        assert!(
            (recs[&("t3".into(), "b".into())] - 3.0).abs() < 1e-8,
            "{recs:?}"
        );
    }

    #[test]
    fn loop_cns_cancelling_columns_in_nonlinear_rows_match_fresh() {
        // Case A: slotted possible_zero factor containing Step::Column:
        // e.. sqr(y) + x*((y+a)-(y+1)) =e= 1; f.. y =e= 1; as a changes 2 -> 1.
        let src_a = r#"
set t /t1, t2/;
parameter av(t) /t1 2, t2 1/;
scalar a /2/;
variable x, y;
x.l = 0; y.l = 1;
equation e, f;
e.. sqr(y) + x * ((y + a) - (y + 1)) =e= 1;
f.. y =e= 1;
model m /e, f/;
loop(t,
    a = av(t);
    solve m using cns;
);
"#;
        let out_a = run_gams(src_a);
        let fresh_a = run_gams(
            r#"
scalar a /1/;
variable x, y;
x.l = 0; y.l = 1;
equation e, f;
e.. sqr(y) + x * ((y + a) - (y + 1)) =e= 1;
f.. y =e= 1;
model m /e, f/;
solve m using cns;
"#,
        );
        assert_eq!(
            out_a["error"]["message"], fresh_a["error"]["message"],
            "{out_a} vs {fresh_a}"
        );
        assert_eq!(
            out_a["solves"][0]["model_status"].as_u64(),
            Some(16),
            "{out_a}"
        );
        if out_a.get("error").is_none() {
            assert_eq!(
                out_a["solves"][1]["columns"],
                fresh_a["solves"][0]["columns"]
            );
            assert_eq!(
                out_a["solves"][1]["model_status"],
                fresh_a["solves"][0]["model_status"]
            );
        }

        // Case B: linear cancellation inside a nonlinear row dropping column x:
        // e.. sqr(y) + (a*x - b*x) =e= 4; f.. y =e= 2; across (2,1) -> (3,1) -> (2,2).
        let src_b = r#"
set t /t1*t3/;
parameter av(t) /t1 2, t2 3, t3 2/;
parameter bv(t) /t1 1, t2 1, t3 2/;
scalar a /2/, b /1/;
variable x, y;
x.l = 0; y.l = 2;
equation e, f;
e.. sqr(y) + (a * x - b * x) =e= 4;
f.. y =e= 2;
model m /e, f/;
loop(t,
    a = av(t);
    b = bv(t);
    solve m using cns;
);
"#;
        let out_b = run_gams(src_b);
        let fresh_b = run_gams(
            r#"
scalar a /2/, b /2/;
variable x, y;
x.l = 0; y.l = 2;
equation e, f;
e.. sqr(y) + (a * x - b * x) =e= 4;
f.. y =e= 2;
model m /e, f/;
solve m using cns;
"#,
        );
        assert_eq!(
            out_b["error"]["message"], fresh_b["error"]["message"],
            "{out_b} vs {fresh_b}"
        );
        assert_eq!(
            out_b["solves"][0]["model_status"].as_u64(),
            Some(16),
            "{out_b}"
        );
        assert_eq!(
            out_b["solves"][1]["model_status"].as_u64(),
            Some(16),
            "{out_b}"
        );
        if out_b.get("error").is_none() {
            assert_eq!(
                out_b["solves"][2]["columns"],
                fresh_b["solves"][0]["columns"]
            );
            assert_eq!(
                out_b["solves"][2]["model_status"],
                fresh_b["solves"][0]["model_status"]
            );
        }

        // Case C: sum(i, c(i)*x) cancelling to zero inside a nonlinear row:
        let src_c = r#"
set t /t1*t3/;
set i /i1, i2/;
parameter c(i) /i1 2, i2 -1/;
variable x, y;
x.l = 0; y.l = 2;
equation e, f;
e.. sqr(y) + sum(i, c(i) * x) =e= 4;
f.. y =e= 2;
model m /e, f/;
loop(t,
    if(ord(t) = 2, c('i1') = 3;);
    if(ord(t) = 3, c('i1') = 1;);
    solve m using cns;
);
"#;
        let out_c = run_gams(src_c);
        let fresh_c = run_gams(
            r#"
set i /i1, i2/;
parameter c(i) /i1 1, i2 -1/;
variable x, y;
x.l = 0; y.l = 2;
equation e, f;
e.. sqr(y) + sum(i, c(i) * x) =e= 4;
f.. y =e= 2;
model m /e, f/;
solve m using cns;
"#,
        );
        assert_eq!(
            out_c["error"]["message"], fresh_c["error"]["message"],
            "{out_c} vs {fresh_c}"
        );
        assert_eq!(
            out_c["solves"][0]["model_status"].as_u64(),
            Some(16),
            "{out_c}"
        );
        assert_eq!(
            out_c["solves"][1]["model_status"].as_u64(),
            Some(16),
            "{out_c}"
        );
        if out_c.get("error").is_none() {
            assert_eq!(
                out_c["solves"][2]["columns"],
                fresh_c["solves"][0]["columns"]
            );
            assert_eq!(
                out_c["solves"][2]["model_status"],
                fresh_c["solves"][0]["model_status"]
            );
        }
    }
}
