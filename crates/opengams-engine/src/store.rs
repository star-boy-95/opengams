//! Sparse records use numeric label ids. Their lexicographic order is the
//! entry order, independent of the order in which the records were written.
mod membership;
use crate::arithmetic::{number, truth};
use crate::ast::{Key, Labels};
use serde_json::{Value, json};
use std::cell::OnceCell;
use std::collections::{BTreeMap, BTreeSet, HashMap};

/// Lazy secondary indexes for the common cases where the remaining
/// free position is not the final one. Existing indexes receive point
/// updates in the same commit as the primary parameter records.
#[derive(Debug, Default)]
pub struct Reverse {
    binary: OnceCell<BTreeSet<[u32; 2]>>,
    ternary: [OnceCell<BTreeSet<[u32; 3]>>; 2],
}

fn permute([a, b, c]: [u32; 3], axis: usize) -> [u32; 3] {
    if axis == 0 { [b, c, a] } else { [a, c, b] }
}
fn set_member<T: Ord>(set: &mut BTreeSet<T>, key: T, present: bool) {
    if present {
        set.insert(key);
    } else {
        set.remove(&key);
    }
}
impl Reverse {
    pub fn remaining<'a, V>(
        &'a self,
        rows: &BTreeMap<Key, V>,
        axis: usize,
        fixed: &[u32],
    ) -> Option<Box<dyn Iterator<Item = u32> + 'a>> {
        match *fixed {
            [column] if axis == 0 => {
                let keys = self.binary.get_or_init(|| {
                    rows.keys()
                        .filter_map(|k| match k.as_slice() {
                            [a, b] => Some([*b, *a]),
                            _ => None,
                        })
                        .collect()
                });
                Some(Box::new(
                    keys.range([column, 0]..=[column, u32::MAX]).map(|k| k[1]),
                ))
            }
            [x, y] => {
                let keys = self.ternary.get(axis)?.get_or_init(|| {
                    rows.keys()
                        .filter_map(|k| Some(permute(k.as_slice().try_into().ok()?, axis)))
                        .collect()
                });
                Some(Box::new(
                    keys.range([x, y, 0]..=[x, y, u32::MAX]).map(|k| k[2]),
                ))
            }
            _ => None,
        }
    }
    pub fn invalidate(&mut self) {
        self.binary.take();
        for index in &mut self.ternary {
            index.take();
        }
    }
    fn update(&mut self, key: &Key, present: bool) {
        match key.as_slice() {
            [a, b] => {
                if let Some(index) = self.binary.get_mut() {
                    set_member(index, [*b, *a], present)
                }
            }
            [a, b, c] => {
                for (axis, index) in self.ternary.iter_mut().enumerate() {
                    if let Some(keys) = index.get_mut() {
                        set_member(keys, permute([*a, *b, *c], axis), present);
                    }
                }
            }
            _ => (),
        }
    }
}

#[derive(Debug, Default)]
pub struct Parameter {
    pub reverse: Reverse,
    pub description: String,
    pub domain: Vec<String>,
    pub values: BTreeMap<Key, f64>,
    pub data: bool,
    pub given: bool,
    pub scalar: bool,
    pub inferred: bool,
    // Conservative after overwrites. A full reset makes it exact again.
    pub special: bool,
}

impl Parameter {
    pub fn get(&self, key: &[u32]) -> f64 {
        self.values.get(key).copied().unwrap_or(0.0)
    }
    pub fn clear(&mut self) {
        self.reverse.invalidate();
        self.values.clear();
        self.special = false;
    }
    pub fn replace(&mut self, mut values: BTreeMap<Key, f64>) {
        self.reverse.invalidate();
        values.retain(|_, v| truth(*v));
        self.special = values.values().any(|x| !x.is_finite());
        self.values = values;
        self.given = true;
    }
    pub fn set(&mut self, key: Key, value: f64) {
        self.reverse.update(&key, truth(value));
        self.special |= !value.is_finite();
        if truth(value) {
            self.values.insert(key, value);
        } else {
            self.values.remove(&key);
        }
    }
    pub fn snapshot(&self, labels: &Labels) -> Value {
        let mut out = json!({"description":self.description,"domain":self.domain});
        out["records"] = Value::Array(records(labels, &self.values));
        out
    }
}
fn key_value(labels: &Labels, key: &Key) -> Value {
    Value::Array(
        key.iter()
            .map(|&id| Value::String(labels.folded[id as usize].clone()))
            .collect(),
    )
}
pub fn records(labels: &Labels, values: &BTreeMap<Key, f64>) -> Vec<Value> {
    values
        .iter()
        .map(|(key, &x)| record(labels, key, x))
        .collect()
}
pub(crate) fn record(labels: &Labels, key: &Key, x: f64) -> Value {
    Value::Array(vec![key_value(labels, key), number(x)])
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_positive_zero_removes_a_record() {
        let mut p = Parameter::default();
        p.set(vec![2], -0.0);
        p.set(vec![1], 3.0);
        assert_eq!(p.values.len(), 2);
        p.set(vec![1], 0.0);
        assert_eq!(p.values.len(), 1);
        assert_eq!(p.get(&[2]).to_bits(), (-0.0_f64).to_bits());
    }
}

#[derive(Default, Debug)]
pub struct Set {
    pub reverse: Reverse,
    pub description: String,
    pub domain: Vec<String>,
    pub elements: BTreeMap<Key, String>,
    pub singleton: bool,
    pub unordered: bool,
    pub dim: usize,
    /// An embedded write can still use the most recently stated width
    /// after a clear removes every record of a domainless set.
    pub stated_dim: Option<usize>,
    pub positions: OnceCell<HashMap<Key, usize>>,
    pub ordered: OnceCell<Vec<Key>>,
    pub(crate) membership: OnceCell<Option<membership::Members>>,
    pub(crate) parents: membership::Parents,
}

impl Set {
    pub fn infer_dimension(&mut self, dim: usize) {
        self.dim = dim;
        self.stated_dim = Some(dim);
        if self.domain.is_empty() && dim > 1 {
            self.domain = vec!["*".into(); dim];
        }
    }
    pub fn replace(&mut self, elements: BTreeMap<Key, String>) {
        self.invalidate();
        // A tuple list alone does not declare a domain. Once cleared,
        // its width is open again until the next indexed assignment.
        if self.domain.is_empty() {
            self.dim = elements.keys().next().map_or(1, Vec::len);
        }
        self.elements = elements;
        self.unordered = false;
    }
    pub fn invalidate(&mut self) {
        self.reverse.invalidate();
        self.positions.take();
        self.ordered.take();
        self.membership.take();
        self.parents = Default::default();
    }
    pub fn position(&self, key: &[u32]) -> Option<usize> {
        if let Some(place) = self.interval_position(key) {
            return place;
        }
        self.positions
            .get_or_init(|| {
                self.elements
                    .keys()
                    .enumerate()
                    .map(|(n, k)| (k.clone(), n))
                    .collect()
            })
            .get(key)
            .copied()
    }
    pub fn at(&self, index: usize) -> Option<&Key> {
        self.ordered
            .get_or_init(|| self.elements.keys().cloned().collect())
            .get(index)
    }
    pub fn snapshot(&self, labels: &Labels) -> Value {
        let records: Vec<_> = self
            .elements
            .iter()
            .map(|(key, text)| {
                Value::Array(vec![key_value(labels, key), Value::String(text.clone())])
            })
            .collect();
        let mut out = json!({"description":self.description,"domain":self.domain,"singleton":self.singleton,"unordered":self.unordered});
        out["records"] = Value::Array(records);
        out
    }
}
