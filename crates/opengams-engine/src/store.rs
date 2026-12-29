//! Sparse records use numeric label ids. Their lexicographic order is the
//! entry order, independent of the order in which the records were written.
use crate::arithmetic::{number, truth};
use crate::ast::{Key, Labels};
use serde_json::{Value, json};
use std::cell::OnceCell;
use std::collections::{BTreeMap, HashMap};

#[derive(Debug, Default)]
pub struct Parameter {
    pub description: String,
    pub domain: Vec<String>,
    pub values: BTreeMap<Key, f64>,
    pub data: bool,
    pub given: bool,
    pub scalar: bool,
}

impl Parameter {
    pub fn get(&self, key: &[u32]) -> f64 {
        self.values.get(key).copied().unwrap_or(0.0)
    }
    pub fn set(&mut self, key: Key, value: f64) {
        if truth(value) {
            self.values.insert(key, value);
        } else {
            self.values.remove(&key);
        }
    }
    pub fn snapshot(&self, labels: &Labels) -> Value {
        json!({"description":self.description,"domain":self.domain,"records":records(labels,&self.values)})
    }
}
pub fn records(labels: &Labels, values: &BTreeMap<Key, f64>) -> Vec<Value> {
    values
        .iter()
        .map(|(key, &x)| json!([labels.key(key), number(x)]))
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
            .map(|(key, text)| json!([labels.key(key), text]))
            .collect();
        json!({"description":self.description,"domain":self.domain,"singleton":self.singleton,"unordered":self.unordered,"records":records})
    }
}
