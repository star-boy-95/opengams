//! Sparse records use numeric label ids. Their lexicographic order is the
//! entry order, independent of the order in which the records were written.
use crate::arithmetic::{number, truth};
use crate::ast::{Key, Labels};
use serde_json::{Value, json};
use std::cell::OnceCell;
use std::collections::{BTreeMap, BTreeSet, HashMap};

/// A lazy column index for two-dimensional guards. Existing indexes
/// receive individual parameter updates in the same commit as the rows.
#[derive(Debug, Default)]
pub struct Reverse(OnceCell<BTreeSet<[u32; 2]>>);
impl Reverse {
    pub fn column<'a, V>(
        &'a self,
        rows: &BTreeMap<Key, V>,
        column: u32,
    ) -> impl Iterator<Item = u32> + 'a {
        let keys = self.0.get_or_init(|| {
            rows.keys()
                .filter_map(|k| match k.as_slice() {
                    [a, b] => Some([*b, *a]),
                    _ => None,
                })
                .collect()
        });
        keys.range([column, 0]..=[column, u32::MAX]).map(|k| k[1])
    }
    pub fn invalidate(&mut self) {
        self.0.take();
    }
    fn update(&mut self, key: &Key, present: bool) {
        if let Some(keys) = self.0.get_mut()
            && let [a, b] = key.as_slice()
        {
            if present {
                keys.insert([*b, *a]);
            } else {
                keys.remove(&[*b, *a]);
            }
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
        .map(|(key, &x)| Value::Array(vec![key_value(labels, key), number(x)]))
        .collect()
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
    pub positions: OnceCell<HashMap<Key, usize>>,
    pub ordered: OnceCell<Vec<Key>>,
}

impl Set {
    pub fn invalidate(&mut self) {
        self.reverse.invalidate();
        self.positions.take();
        self.ordered.take();
    }
    pub fn position(&self, key: &[u32]) -> Option<usize> {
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
