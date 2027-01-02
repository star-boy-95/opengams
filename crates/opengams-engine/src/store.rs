//! Sparse records use numeric label ids. Their lexicographic order is the
//! entry order, independent of the order in which the records were written.
mod membership;
use crate::arithmetic::{UNDF, is_na, number, truth};
use crate::ast::{Key, Labels};
use crate::error::Result;
use serde_json::{Value, json};
use std::borrow::Borrow;
use std::cell::{OnceCell, RefCell};
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::hash::{BuildHasherDefault, Hash, Hasher};
use std::ops::Bound::{Included, Unbounded};
use std::rc::Rc;

/// Fast multiplicative hasher for short `u32` label slices.
#[derive(Default, Clone, Copy)]
pub(crate) struct KeyHasher(u64);

impl Hasher for KeyHasher {
    #[inline]
    fn write(&mut self, bytes: &[u8]) {
        let (chunks, rem) = bytes.as_chunks::<4>();
        for &chunk in chunks {
            self.write_u32(u32::from_ne_bytes(chunk));
        }
        for &b in rem {
            let prod = u128::from(self.0 ^ u64::from(b)) * 0x9e37_79b9_7f4a_7c15;
            self.0 = prod as u64 ^ (prod >> 64) as u64;
        }
    }
    #[inline]
    fn write_u32(&mut self, i: u32) {
        let prod = u128::from(self.0 ^ u64::from(i)) * 0x9e37_79b9_7f4a_7c15;
        self.0 = prod as u64 ^ (prod >> 64) as u64;
    }
    #[inline]
    fn write_usize(&mut self, i: usize) {
        let prod = u128::from(self.0 ^ (i as u64)) * 0x9e37_79b9_7f4a_7c15;
        self.0 = prod as u64 ^ (prod >> 64) as u64;
    }
    #[inline]
    fn finish(&self) -> u64 {
        self.0
    }
}

/// Inline key storage avoiding heap allocations for up to 4 labels (the common
/// case across all GAMS tables), while supporting `&[u32]` lookups via `Borrow`.
#[derive(Clone, Debug)]
pub(crate) enum InlineKey {
    Inline { len: u8, data: [u32; 4] },
    Heap(Box<[u32]>),
}

impl InlineKey {
    #[inline]
    pub(crate) fn from_slice(key: &[u32]) -> Self {
        if key.len() <= 4 {
            let mut data = [0u32; 4];
            data[..key.len()].copy_from_slice(key);
            Self::Inline {
                len: key.len() as u8,
                data,
            }
        } else {
            Self::Heap(key.into())
        }
    }
    #[inline]
    pub(crate) fn as_slice(&self) -> &[u32] {
        match self {
            Self::Inline { len, data } => &data[..usize::from(*len)],
            Self::Heap(b) => b,
        }
    }
}

impl Borrow<[u32]> for InlineKey {
    #[inline]
    fn borrow(&self) -> &[u32] {
        self.as_slice()
    }
}

impl PartialEq for InlineKey {
    #[inline]
    fn eq(&self, other: &Self) -> bool {
        self.as_slice() == other.as_slice()
    }
}
impl Eq for InlineKey {}

impl Hash for InlineKey {
    #[inline]
    fn hash<H: Hasher>(&self, state: &mut H) {
        self.as_slice().hash(state);
    }
}

pub(crate) type FastMap<V> = HashMap<InlineKey, V, BuildHasherDefault<KeyHasher>>;
pub(crate) type FastSet = HashSet<InlineKey, BuildHasherDefault<KeyHasher>>;

const FAST_THRESHOLD: usize = 16;

/// Lazy secondary indexes for the common cases where the remaining
/// free position is not the final one. Existing indexes receive point
/// updates in the same commit as the primary parameter records.
#[derive(Debug, Default)]
pub struct Reverse {
    binary: OnceCell<BTreeSet<[u32; 2]>>,
    ternary: [OnceCell<BTreeSet<[u32; 3]>>; 2],
    wide: OnceCell<Box<Index>>,
    distinct: RefCell<(usize, Rc<[usize]>)>,
}

/// The keys of any other selection, with the chosen positions first.
/// Each selection that a program uses adds one index to the chain.
#[derive(Debug)]
struct Index {
    positions: Vec<usize>,
    keys: BTreeSet<Key>,
    next: OnceCell<Box<Index>>,
}

impl Index {
    fn arrange(positions: &[usize], key: &[u32]) -> Key {
        let chosen = positions.iter().filter_map(|&n| key.get(n));
        let rest = key.iter().enumerate();
        let rest = rest.filter(|(n, _)| !positions.contains(n));
        chosen
            .chain(rest.map(|(_, label)| label))
            .copied()
            .collect()
    }
}

fn starting<'a>(
    keys: impl Iterator<Item = &'a [u32]>,
    fixed: &[u32],
    visit: &mut dyn FnMut(&[u32]) -> Result<bool>,
) -> Result<()> {
    for key in keys {
        let Some(tail) = key.strip_prefix(fixed) else {
            break;
        };
        if !visit(tail)? {
            break;
        }
    }
    Ok(())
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
    /// Visit the keys with the given labels at `positions`, which ascend,
    /// in label order until `visit` returns false. It gets the labels at
    /// the other positions.
    pub(crate) fn matching<V>(
        &self,
        rows: &BTreeMap<Key, V>,
        width: usize,
        positions: &[usize],
        fixed: &[u32],
        visit: &mut dyn FnMut(&[u32]) -> Result<bool>,
    ) -> Result<()> {
        if positions.iter().enumerate().all(|(n, &p)| n == p) {
            let keys = rows.range::<[u32], _>((Included(fixed), Unbounded));
            return starting(keys.map(|(k, _)| k.as_slice()), fixed, visit);
        }
        let axis = match (width, positions) {
            (2, [1]) | (3, [1, 2]) => Some(0),
            (3, [0, 2]) => Some(1),
            _ => None,
        };
        if let Some(axis) = axis
            && let Some(labels) = self.remaining(rows, axis, fixed)
        {
            for label in labels {
                if !visit(&[label])? {
                    break;
                }
            }
            return Ok(());
        }
        let mut place = &self.wide;
        loop {
            let index = place.get_or_init(|| {
                Box::new(Index {
                    positions: positions.to_vec(),
                    keys: rows.keys().map(|k| Index::arrange(positions, k)).collect(),
                    next: OnceCell::new(),
                })
            });
            if index.positions == positions {
                let keys = index.keys.range::<[u32], _>((Included(fixed), Unbounded));
                return starting(keys.map(Vec::as_slice), fixed, visit);
            }
            place = &index.next;
        }
    }
    /// The number of different labels at each position. It steers the join
    /// order, and is counted again once the size has doubled or halved.
    pub(crate) fn distinct<V>(&self, rows: &BTreeMap<Key, V>, width: usize) -> Rc<[usize]> {
        let mut known = self.distinct.borrow_mut();
        let (size, n) = (known.0, rows.len());
        if known.1.len() != width || size > 2 * n || 2 * n > 4 * size {
            let mut last = vec![None; width];
            let mut seen = vec![HashSet::new(); width];
            for key in rows.keys() {
                for ((labels, last), &label) in seen.iter_mut().zip(&mut last).zip(key) {
                    if last.replace(label) != Some(label) {
                        labels.insert(label);
                    }
                }
            }
            *known = (n, seen.iter().map(|labels| labels.len().max(1)).collect());
        }
        known.1.clone()
    }
    pub fn invalidate(&mut self) {
        self.wide.take();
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
        let mut place = &mut self.wide;
        while let Some(index) = place.get_mut() {
            set_member(
                &mut index.keys,
                Index::arrange(&index.positions, key),
                present,
            );
            place = &mut index.next;
        }
    }
}

#[derive(Debug, Default)]
pub struct Parameter {
    pub reverse: Reverse,
    pub description: String,
    pub domain: Vec<String>,
    pub values: BTreeMap<Key, f64>,
    pub(crate) fast: OnceCell<FastMap<f64>>,
    pub data: bool,
    pub given: bool,
    pub scalar: bool,
    pub inferred: bool,
    // Conservative after overwrites. A full reset makes it exact again.
    pub special: bool,
    /// Bumped on any value write.
    pub(crate) value_version: u64,
    /// Bumped when key presence, zero/EPS status, or finiteness changes.
    pub(crate) structure_version: u64,
}

impl Parameter {
    #[inline]
    pub fn get(&self, key: &[u32]) -> f64 {
        if self.values.is_empty() {
            return 0.0;
        }
        if self.values.len() >= FAST_THRESHOLD {
            let map = self.fast.get_or_init(|| {
                let mut m =
                    FastMap::with_capacity_and_hasher(self.values.len(), Default::default());
                for (k, &v) in &self.values {
                    m.insert(InlineKey::from_slice(k), v);
                }
                m
            });
            return map.get(key).copied().unwrap_or(0.0);
        }
        self.values.get(key).copied().unwrap_or(0.0)
    }
    #[inline]
    pub(crate) fn contains_key(&self, key: &[u32]) -> bool {
        if self.values.len() >= FAST_THRESHOLD {
            let map = self.fast.get_or_init(|| {
                let mut m =
                    FastMap::with_capacity_and_hasher(self.values.len(), Default::default());
                for (k, &v) in &self.values {
                    m.insert(InlineKey::from_slice(k), v);
                }
                m
            });
            return map.contains_key(key);
        }
        self.values.contains_key(key)
    }
    pub(crate) fn invalidate_fast(&mut self) {
        self.fast.take();
    }
    pub fn clear(&mut self) {
        self.reverse.invalidate();
        self.fast.take();
        self.values.clear();
        self.special = false;
        self.value_version = self.value_version.wrapping_add(1);
        self.structure_version = self.structure_version.wrapping_add(1);
    }
    pub fn replace(&mut self, mut values: BTreeMap<Key, f64>) {
        self.reverse.invalidate();
        self.fast.take();
        values.retain(|_, v| truth(*v));
        self.special = values.values().any(|x| !x.is_finite());
        self.values = values;
        self.given = true;
        self.value_version = self.value_version.wrapping_add(1);
        self.structure_version = self.structure_version.wrapping_add(1);
    }
    pub fn set(&mut self, key: Key, value: f64) {
        self.value_version = self.value_version.wrapping_add(1);
        let present = truth(value);
        self.reverse.update(&key, present);
        if let Some(map) = self.fast.get_mut() {
            if present {
                map.insert(InlineKey::from_slice(&key), value);
            } else {
                map.remove(key.as_slice());
            }
        }
        self.special |= !value.is_finite();
        let structural = if present {
            let new_special = !value.is_finite() || value == 0.0;
            match self.values.insert(key, value) {
                Some(old) => new_special || !old.is_finite() || old == 0.0,
                None => true,
            }
        } else {
            self.values.remove(&key).is_some()
        };
        if structural {
            self.structure_version = self.structure_version.wrapping_add(1);
        }
    }
    pub fn snapshot(&self, labels: &Labels, packed: bool) -> Value {
        let mut out = json!({"description":self.description,"domain":self.domain});
        out["records"] = table(labels, &self.values, packed);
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
    first_records(labels, values, usize::MAX)
}
pub(crate) fn first_records(
    labels: &Labels,
    values: &BTreeMap<Key, f64>,
    limit: usize,
) -> Vec<Value> {
    values
        .iter()
        .take(limit)
        .map(|(key, &x)| record(labels, key, x))
        .collect()
}
/// The records of a symbol, for a host in packed form: a nested list needs
/// about ten times the memory, here and where it is read.
pub(crate) fn table(labels: &Labels, values: &BTreeMap<Key, f64>, packed: bool) -> Value {
    packed
        .then(|| packed_keys(values))
        .flatten()
        .map(|mut out| {
            // An undefined value has one form on both sides.
            let value = |x: &f64| if x.is_nan() && !is_na(*x) { UNDF } else { *x };
            out["values"] = base64(values.values().flat_map(|x| value(x).to_le_bytes())).into();
            out
        })
        .unwrap_or_else(|| Value::Array(records(labels, values)))
}
/// Label numbers of all keys, one key after the other. None if they differ in length.
fn packed_keys<T>(rows: &BTreeMap<Key, T>) -> Option<Value> {
    let dim = rows.keys().next().map_or(0, Vec::len);
    rows.keys().all(|key| key.len() == dim).then(|| {
        json!({"count":rows.len(),
            "keys":base64(rows.keys().flatten().flat_map(|id| id.to_le_bytes()))})
    })
}
fn base64(bytes: impl Iterator<Item = u8>) -> String {
    const DIGITS: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::new();
    let (mut bits, mut n) = (0_u32, 0);
    for byte in bytes {
        bits = bits << 8 | u32::from(byte);
        n += 8;
        while n >= 6 {
            n -= 6;
            out.push(DIGITS[(bits >> n) as usize & 63] as char);
        }
    }
    if n > 0 {
        out.push(DIGITS[(bits << (6 - n)) as usize & 63] as char);
    }
    while !out.len().is_multiple_of(4) {
        out.push('=');
    }
    out
}
pub(crate) fn record(labels: &Labels, key: &Key, x: f64) -> Value {
    Value::Array(vec![key_value(labels, key), number(x)])
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn packed_records() {
        for (bytes, text) in [
            ("", ""),
            ("a", "YQ=="),
            ("ab", "YWI="),
            ("abc", "YWJj"),
            ("a~?>", "YX4/Pg=="),
        ] {
            assert_eq!(base64(bytes.bytes()), text);
        }
        let labels = Labels::default();
        let rows = BTreeMap::from([(vec![1, 2], 1.5), (vec![1, 3], -f64::NAN)]);
        let out = table(&labels, &rows, true);
        assert_eq!(out["count"], 2);
        assert_eq!(out["keys"], "AQAAAAIAAAABAAAAAwAAAA==");
        assert_eq!(out["values"], "AAAAAAAA+D8AAAAAAAD4fw==");
        let scalar = table(&labels, &BTreeMap::from([(vec![], 1.0)]), true);
        assert_eq!(scalar, json!({"count":1,"keys":"","values":"AAAAAAAA8D8="}));
    }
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
    #[test]
    fn fast_hash_index_tracks_parameter_updates_and_invalidation() {
        let mut p = Parameter::default();
        for i in 0..32u32 {
            p.set(vec![i, i + 1], f64::from(i + 1));
        }
        // Trigger lazy FastMap build and verify exact lookups.
        for i in 0..32u32 {
            assert_eq!(p.get(&[i, i + 1]), f64::from(i + 1));
            assert!(p.contains_key(&[i, i + 1]));
        }
        assert_eq!(p.get(&[99, 100]), 0.0);
        // Point overwrite, EPS write, and zero removal update FastMap in-place.
        p.set(vec![5, 6], -0.0);
        assert_eq!(p.get(&[5, 6]).to_bits(), (-0.0_f64).to_bits());
        assert!(p.contains_key(&[5, 6]));
        p.set(vec![5, 6], 0.0);
        assert!(!p.contains_key(&[5, 6]));
        assert_eq!(p.get(&[5, 6]), 0.0);
        // Wide keys (> 4 labels) use Heap variant cleanly.
        let wide = vec![1, 2, 3, 4, 5];
        p.set(wide.clone(), 42.0);
        assert_eq!(p.get(&wide), 42.0);
        p.clear();
        assert_eq!(p.get(&[0, 1]), 0.0);
        assert_eq!(p.get(&wide), 0.0);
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
    pub(crate) fast_members: OnceCell<FastSet>,
    pub(crate) parents: membership::Parents,
    /// Goes up with every change that can add members, by which a loop
    /// notices that more tuples may meet its condition.
    pub(crate) grown: u64,
    /// Goes up on every membership change (addition, removal, or replacement).
    pub(crate) version: u64,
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
        self.grown += 1;
        self.version = self.version.wrapping_add(1);
        self.renumber();
    }
    fn renumber(&mut self) {
        self.positions.take();
        self.ordered.take();
        self.membership.take();
        self.fast_members.take();
        self.parents = Default::default();
    }
    /// Add or remove one member and keep the secondary indexes.
    pub(crate) fn put(&mut self, key: Key, member: bool) {
        if self.elements.contains_key(&key) == member {
            return;
        }
        self.renumber();
        self.reverse.update(&key, member);
        self.version = self.version.wrapping_add(1);
        if member {
            self.grown += 1;
            self.elements.insert(key, String::new());
        } else {
            self.elements.remove(&key);
        }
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
    pub fn snapshot(&self, labels: &Labels, packed: bool) -> Value {
        let nested = || {
            self.elements
                .iter()
                .map(|(key, text)| {
                    Value::Array(vec![key_value(labels, key), Value::String(text.clone())])
                })
                .collect()
        };
        let records = packed
            .then(|| packed_keys(&self.elements))
            .flatten()
            .map(|mut out| {
                let texts = self.elements.values().enumerate();
                out["texts"] = texts
                    .filter(|(_, text)| !text.is_empty())
                    .map(|(n, text)| json!([n, text]))
                    .collect();
                out
            })
            .unwrap_or_else(nested);
        let mut out = json!({"description":self.description,"domain":self.domain,"singleton":self.singleton,"unordered":self.unordered});
        out["records"] = records;
        out
    }
}
