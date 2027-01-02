//! Sparse defaults for constant assignments over whole domains. Their
//! representation is observable, including explicit base values kept as
//! exceptions. See Field.cover and _blanket in the 0.6.3 interpreter.
use super::{Fields, LEVEL, LOWER, UPPER};
use crate::arithmetic::neg;
use crate::ast::{Expr, Id, Key, Reference};
use crate::error::{Diagnostic, Result};
use crate::index::Domain;
use crate::runtime::Runtime;

const BLANKET_SIZE: usize = 100_000;

pub(super) struct Update {
    exceptions: Vec<Key>,
    fields: Vec<usize>,
    value: f64,
}

fn literal(rt: &Runtime<'_>, id: Id) -> Option<f64> {
    match rt.program.exprs[id].expr {
        Expr::Number(x) if x.is_finite() => Some(x),
        Expr::Neg(arg) => Some(neg(literal(rt, arg)?)),
        _ => None,
    }
}

fn index<'a>(rt: &'a Runtime<'_>, id: Id) -> Option<&'a str> {
    match &rt.program.exprs[id].expr {
        Expr::Ref(r) if r.args.is_empty() && r.attr.is_empty() => Some(&r.name),
        _ => None,
    }
}

pub(super) fn prepare(
    rt: &Runtime<'_>,
    plan: &Domain,
    target: &Reference,
    which: Option<usize>,
    value: Id,
) -> Option<Update> {
    let value = literal(rt, value)?;
    let f = rt.field(&target.name)?;
    if plan.axes.is_empty()
        || target.args.len() != f.domain.len()
        || plan.axes.len() != target.args.len()
    {
        return None;
    }
    let mut size = 1_usize;
    let mut axes = Vec::new();
    for ((&id, axis), name) in target.args.iter().zip(&plan.axes).zip(&f.domain) {
        let set = rt.set(axis)?;
        if set.dim != 1 || index(rt, id)? != axis || rt.root(name) != rt.root(axis) {
            return None;
        }
        size = size.saturating_mul(set.elements.len());
        axes.push(set);
    }
    if size < BLANKET_SIZE {
        return None;
    }
    let exceptions = match plan.filters.as_slice() {
        [] => Vec::new(),
        [cond] => {
            let Expr::Not(id) = rt.program.exprs[*cond].expr else {
                return None;
            };
            let Expr::Ref(r) = &rt.program.exprs[id].expr else {
                return None;
            };
            if !r.attr.is_empty() || r.args.len() != axes.len() {
                return None;
            }
            let order = plan
                .axes
                .iter()
                .map(|name| r.args.iter().position(|&a| index(rt, a) == Some(name)))
                .collect::<Option<Vec<_>>>()?;
            let records: Box<dyn Iterator<Item = &Key>> = if let Some(p) = rt.params.get(&r.name) {
                if p.values.values().any(|x| x.is_nan()) {
                    return None;
                }
                Box::new(p.values.keys())
            } else {
                Box::new(rt.set(&r.name)?.elements.keys())
            };
            let mut keys = Vec::new();
            for row in records {
                if row.len() != axes.len() {
                    return None;
                }
                if order
                    .iter()
                    .zip(&axes)
                    .all(|(&j, axis)| axis.contains(&row[j..=j]))
                {
                    keys.push(order.iter().map(|&j| row[j]).collect());
                }
            }
            keys
        }
        _ => return None,
    };
    Some(Update {
        exceptions,
        fields: which.map_or_else(|| vec![LOWER, UPPER, LEVEL], |i| vec![i]),
        value,
    })
}

impl Update {
    pub fn apply(self, out: &mut Fields) {
        for n in self.fields {
            if out.equation {
                out.assigned[n].cover(&self.exceptions);
            }
            let keep_base = self.value.to_bits() != out.base[n].to_bits();
            out.values[n] = self
                .exceptions
                .iter()
                .filter_map(|k| {
                    let x = out.get(n, k);
                    (keep_base || x.to_bits() != out.base[n].to_bits()).then(|| (k.clone(), x))
                })
                .collect();
            out.defaults[n] = self.value;
            out.bump_field_structure(n);
        }
    }
}

impl Fields {
    pub fn covered(&self, n: usize) -> bool {
        self.base[n].to_bits() != self.defaults[n].to_bits()
    }
    pub fn clear(&mut self, n: usize) {
        self.defaults[n] = self.base[n];
        self.nonfinite[n] = false;
        self.values[n].clear();
        self.bump_field_structure(n);
    }
    pub fn reset(&mut self, n: usize, key: &Key) {
        let old = self.get(n, key);
        if self.covered(n) {
            if let Some(map) = self.fast[n].get_mut() {
                map.insert(crate::store::InlineKey::from_slice(key), self.base[n]);
            }
            self.values[n].insert(key.clone(), self.base[n]);
        } else {
            if let Some(map) = self.fast[n].get_mut() {
                map.remove(key.as_slice());
            }
            self.values[n].remove(key);
        }
        let new = self.get(n, key);
        self.note_point_write(n, key, old, new);
    }
}

impl Runtime<'_> {
    /// Numeric expressions see an immutable runtime during a staged
    /// assignment. Count the same records as expand_fields, then materialize
    /// them at the statement boundary, before any subsequent observation.
    pub(crate) fn field_count(&self, name: &str, f: &Fields, line: usize) -> Result<f64> {
        if let Some(&size) = self.card_expansions.borrow().get(name) {
            return Ok(size as f64);
        }
        let covered: Vec<_> = (0..5).filter(|&n| f.covered(n)).collect();
        if covered.is_empty() {
            return Ok(f.keys().len() as f64);
        }
        let axes = f
            .domain
            .iter()
            .map(|d| {
                self.set(d)
                    .ok_or_else(|| Diagnostic::gap(line, "cannot expand field domain"))
            })
            .collect::<Result<Vec<_>>>()?;
        let mut size = axes
            .iter()
            .fold(1_usize, |n, axis| n.saturating_mul(axis.elements.len()));
        if size.saturating_mul(covered.len()) > 5_000_000 {
            return Err(Diagnostic::gap(line, "field expansion record limit"));
        }
        // Every key of the product has a record unless all its defaults
        // were explicitly undone. Keys outside the product can also exist.
        for key in f.keys() {
            let inside =
                key.len() == axes.len() && axes.iter().zip(key).all(|(s, &x)| s.contains(&[x]));
            let kept = f.values.iter().enumerate().any(|(n, values)| {
                if f.covered(n) {
                    values
                        .get(key)
                        .map_or(inside, |v| v.to_bits() != f.base[n].to_bits())
                } else {
                    values.contains_key(key)
                }
            });
            match (inside, kept) {
                (true, false) => size = size.saturating_sub(1),
                (false, true) => size += 1,
                _ => (),
            }
        }
        self.card_expansions
            .borrow_mut()
            .insert(name.to_string(), size);
        Ok(size as f64)
    }
    pub(crate) fn flush_expansions(&mut self, line: usize) -> Result<()> {
        if self.card_expansions.get_mut().is_empty() {
            return Ok(());
        }
        for name in std::mem::take(self.card_expansions.get_mut()).into_keys() {
            self.expand_fields(&name, line)?;
        }
        Ok(())
    }

    /// Output and card expose explicit records and restore type defaults.
    pub(crate) fn expand_fields(&mut self, name: &str, line: usize) -> Result<()> {
        let Some(f) = self.field(name) else {
            return Ok(());
        };
        let covered: Vec<_> = (0..5).filter(|&i| f.covered(i)).collect();
        if covered.is_empty() {
            return Ok(());
        }
        let mut size = 1_usize;
        let mut axes = Vec::new();
        for domain in &f.domain {
            let set = self
                .set(domain)
                .ok_or_else(|| Diagnostic::gap(line, "cannot expand field domain"))?;
            size = size.saturating_mul(set.elements.len());
            axes.push(
                set.elements
                    .keys()
                    .filter_map(|k| k.first().copied())
                    .collect::<Vec<_>>(),
            );
        }
        if size.saturating_mul(covered.len()) > 5_000_000 {
            return Err(Diagnostic::gap(line, "field expansion record limit"));
        }
        if axes.iter().any(Vec::is_empty) {
            size = 0;
        }
        let Some(out) = self.vars.get_mut(name).or_else(|| self.eqs.get_mut(name)) else {
            return Ok(());
        };
        let mut key = vec![0; axes.len()];
        for i in 0..size {
            let mut k = i;
            for (slot, axis) in key.iter_mut().zip(&axes).rev() {
                *slot = axis[k % axis.len()];
                k /= axis.len();
            }
            for &n in &covered {
                out.values[n].entry(key.clone()).or_insert(out.defaults[n]);
            }
        }
        for n in covered {
            out.defaults[n] = out.base[n];
            out.values[n].retain(|_, x| x.to_bits() != out.base[n].to_bits());
            out.bump_field_structure(n);
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;
    fn run(tail: &str) -> serde_json::Value {
        let source = format!(
            "set i /i1*i400/, j /j1*j250/; parameter p(j,i) /j2.i1 1,j4.i3 eps/; positive variable x(i,j); x.l(i,j)=-2; x.fx(i,j)$(not p(j,i))=0; {tail}"
        );
        crate::run(&crate::Job {
            source,
            ..Default::default()
        })
    }

    #[test]
    fn complement_preserves_exceptions_and_positive_defaults() {
        let out = run("scalar s;s=x.l('i1','j2')+x.l('i3','j4')+x.l('i4','j1');");
        let state = &out["state"];
        assert_eq!(state["params"]["s"]["records"][0][1], -4., "{out}");
        let x = &state["vars"]["x"];
        assert_eq!(
            x["upper"],
            json!([[["i1", "j2"], "INF"], [["i3", "j4"], "INF"]])
        );
        assert_eq!(x["lower"], json!([]));
        assert_eq!(x["defaults"], json!([0., 0., 0., 0., 1.]));
    }
    #[test]
    fn card_restores_the_explicit_records() {
        let out = run("x.l(i,j)=0; scalar s;s=card(x);");
        let s = &out["state"];
        assert_eq!(s["params"]["s"]["records"][0][1], 99998.);
        assert_eq!(s["vars"]["x"]["defaults"][3], "INF");
        assert_eq!(s["vars"]["x"]["upper"].as_array().unwrap().len(), 99998);
    }

    #[test]
    fn clear_and_recover_types() {
        let out = run("option clear=x.up; x.l(i,j)=eps; x.l('i1','j2')=0;");
        let x = &out["state"]["vars"]["x"];
        assert_eq!(x["upper"], json!([]), "{out}");
        assert_eq!(x["defaults"], json!(["EPS", 0., 0., "INF", 1.]));
        assert_eq!(x["level"], json!([[["i1", "j2"], 0.]]));
    }
}
