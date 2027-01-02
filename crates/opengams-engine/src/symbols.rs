//! Symbols are looked up by name for every record an expression reads.
//! A table finds a name with one hash and one comparison and still lists
//! its entries in name order. A frame holds the few indices in control.
use crate::ast::Key;
use std::collections::HashMap;
use std::hash::{BuildHasherDefault, Hasher};
use std::rc::Rc;

/// Identifiers are short and come from the program that is being run, so
/// a multiplicative hash of whole words replaces the keyed default.
#[derive(Default, Clone, Copy)]
pub(crate) struct NameHasher(u64);

pub(crate) type NameMap<T> = HashMap<String, T, BuildHasherDefault<NameHasher>>;

impl NameHasher {
    fn mix(&mut self, word: u64) {
        let product = u128::from(self.0 ^ word) * 0x9e37_79b9_7f4a_7c15;
        self.0 = product as u64 ^ (product >> 64) as u64;
    }
}

/// Both ends of 4 to 16 bytes. The halves overlap below the full width.
fn ends(bytes: &[u8]) -> Option<(u64, u64)> {
    if let (Some(a), Some(b)) = (bytes.first_chunk(), bytes.last_chunk()) {
        return Some((u64::from_le_bytes(*a), u64::from_le_bytes(*b)));
    }
    let (a, b) = (bytes.first_chunk()?, bytes.last_chunk()?);
    Some((
        u64::from(u32::from_le_bytes(*a)),
        u64::from(u32::from_le_bytes(*b)),
    ))
}

impl Hasher for NameHasher {
    fn write(&mut self, bytes: &[u8]) {
        let split = bytes.len().saturating_sub(1) / 16 * 16;
        let (blocks, tail) = bytes.split_at(split);
        let (a, b) = ends(tail).unwrap_or_else(|| {
            let word = tail.iter().fold(0, |w, &x| w << 8 | u64::from(x));
            (word, 0)
        });
        for block in blocks.as_chunks().0 {
            self.mix(u64::from_le_bytes(*block));
        }
        // Spread the length over the word so no letter can offset it.
        self.0 ^= (bytes.len() as u64).wrapping_mul(0xd6e8_feb8_6659_fd93);
        self.mix(a);
        self.mix(b);
    }
    // Ends every string. The length is already part of its hash.
    fn write_u8(&mut self, _: u8) {}
    fn finish(&self) -> u64 {
        self.0
    }
}

/// Compare short names in place. Most candidates of equal length differ.
fn same(a: &str, b: &str) -> bool {
    let (a, b) = (a.as_bytes(), b.as_bytes());
    a.len() == b.len()
        && match a.len() {
            0..4 => a.iter().eq(b),
            4..=16 => ends(a) == ends(b),
            _ => a == b,
        }
}

#[derive(Clone, Debug)]
pub struct Table<T> {
    index: NameMap<usize>,
    entries: Vec<(String, T)>,
    /// Entries by name, the order of every listing and snapshot.
    order: Vec<usize>,
}

impl<T> Default for Table<T> {
    fn default() -> Self {
        Self {
            index: NameMap::default(),
            entries: Vec::new(),
            order: Vec::new(),
        }
    }
}

impl<T> Table<T> {
    pub fn get(&self, name: &str) -> Option<&T> {
        self.get_key_value(name).map(|(_, value)| value)
    }
    pub fn get_key_value(&self, name: &str) -> Option<(&String, &T)> {
        let (name, value) = &self.entries[*self.index.get(name)?];
        Some((name, value))
    }
    pub fn get_mut(&mut self, name: &str) -> Option<&mut T> {
        Some(&mut self.entries[*self.index.get(name)?].1)
    }
    pub fn contains_key(&self, name: &str) -> bool {
        self.index.contains_key(name)
    }
    pub fn insert(&mut self, name: String, value: T) {
        if let Some(old) = self.get_mut(&name) {
            *old = value;
            return;
        }
        let entry = self.entries.len();
        let at = self.order.partition_point(|&i| self.entries[i].0 < name);
        self.order.insert(at, entry);
        self.index.insert(name.clone(), entry);
        self.entries.push((name, value));
    }
    /// The value of a name, created on first use.
    pub fn slot(&mut self, name: &str, value: impl FnOnce() -> T) -> &mut T {
        let entry = self.index.get(name).copied().unwrap_or_else(|| {
            self.insert(name.into(), value());
            self.entries.len() - 1
        });
        &mut self.entries[entry].1
    }
    pub fn len(&self) -> usize {
        self.entries.len()
    }
    pub fn iter(&self) -> impl Iterator<Item = (&String, &T)> {
        self.order.iter().map(|&i| {
            let (name, value) = &self.entries[i];
            (name, value)
        })
    }
    pub fn keys(&self) -> impl Iterator<Item = &String> {
        self.iter().map(|(name, _)| name)
    }
    /// Names in the order in which they entered the table.
    pub fn declared(&self) -> Vec<&String> {
        self.entries.iter().map(|(name, _)| name).collect()
    }
}

impl<T> std::ops::Index<&str> for Table<T> {
    type Output = T;
    fn index(&self, name: &str) -> &T {
        &self.entries[self.index[name]].1
    }
}

impl<T: serde::Serialize> serde::Serialize for Table<T> {
    fn serialize<S: serde::Serializer>(&self, out: S) -> Result<S::Ok, S::Error> {
        out.collect_map(self.iter())
    }
}

/// A relation filter R(i,j) also binds R to the pair (i,j). A nested
/// reduction may control R afresh. A loop-body assignment inherits it.
#[derive(Clone, Default)]
pub struct Env(Vec<Binding>);

#[derive(Clone)]
struct Binding {
    name: Rc<str>,
    key: Key,
    implied: bool,
}

impl Env {
    pub fn new() -> Self {
        Self::default()
    }
    fn find(&self, name: &str) -> Option<&Binding> {
        self.0.iter().find(|b| same(&b.name, name))
    }
    pub fn controls(&self, name: &str) -> bool {
        self.find(name).is_some_and(|b| !b.implied)
    }
    pub fn bind(&mut self, name: &str, key: Key, implied: bool) {
        if let Some(b) = self.0.iter_mut().find(|b| same(&b.name, name)) {
            b.key = key;
            b.implied = implied;
        } else {
            self.0.push(Binding {
                name: name.into(),
                key,
                implied,
            });
        }
    }
    /// Bind a name whose labels follow. Its place holds until another
    /// name is bound.
    pub(crate) fn place(&mut self, name: &str, width: usize, implied: bool) -> usize {
        self.bind(name, Vec::with_capacity(width), implied);
        let found = self.0.iter().position(|b| same(&b.name, name));
        found.unwrap_or(self.0.len())
    }
    pub(crate) fn key_at(&mut self, place: usize) -> Option<&mut Key> {
        self.0.get_mut(place).map(|b| &mut b.key)
    }
    pub fn get(&self, name: &str) -> Option<&Key> {
        self.find(name).map(|b| &b.key)
    }
    #[inline]
    pub(crate) fn get_cached(&self, name: &str, hint: &std::cell::Cell<usize>) -> Option<&Key> {
        let idx = hint.get();
        if let Some(b) = self.0.get(idx)
            && same(&b.name, name)
        {
            return Some(&b.key);
        }
        for (i, b) in self.0.iter().enumerate() {
            if same(&b.name, name) {
                hint.set(i);
                return Some(&b.key);
            }
        }
        None
    }
    pub fn get_mut(&mut self, name: &str) -> Option<&mut Key> {
        self.0
            .iter_mut()
            .find(|b| same(&b.name, name))
            .map(|b| &mut b.key)
    }
    pub fn contains_key(&self, name: &str) -> bool {
        self.find(name).is_some()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeMap;
    use std::hash::BuildHasher;

    fn names() -> Vec<String> {
        // Every length across the word boundaries, with one differing byte.
        let mut names = vec![String::new()];
        for n in 1..40 {
            for at in 0..n {
                let mut name = vec![b'a'; n];
                name[at] = b'z';
                names.push(String::from_utf8(name).unwrap());
            }
            names.push("a".repeat(n));
        }
        names
    }

    #[test]
    fn a_table_lists_and_finds_the_same_entries_as_an_ordered_map() {
        let mut table = Table::default();
        let mut map = BTreeMap::new();
        for (i, name) in names().into_iter().rev().enumerate() {
            table.insert(name.clone(), i);
            map.insert(name, i);
        }
        table.insert("aaz".into(), 7);
        map.insert("aaz".into(), 7);
        *table.slot("new", || 0) += 3;
        map.insert("new".into(), 3);
        assert!(table.iter().eq(map.iter()));
        assert!(map.iter().all(|(k, v)| table.get(k) == Some(v)));
        assert!(!table.contains_key("missing"));
        assert_eq!(serde_json::json!(table), serde_json::json!(map));
    }

    #[test]
    fn different_names_have_different_hashes_and_never_compare_equal() {
        let names = names();
        let build = BuildHasherDefault::<NameHasher>::default();
        let mut hashes: Vec<_> = names.iter().map(|n| build.hash_one(n)).collect();
        hashes.sort_unstable();
        hashes.dedup();
        assert_eq!(hashes.len(), names.len());
        for a in &names {
            for b in &names {
                assert_eq!(same(a, b), a == b, "{a} {b}");
            }
        }
    }

    #[test]
    fn a_later_binding_replaces_the_key_and_its_control() {
        let mut env = Env::new();
        env.bind("i", vec![1], false);
        env.bind("arc", vec![1, 2], true);
        assert!(env.controls("i") && !env.controls("arc"));
        assert_eq!(env.get("arc"), Some(&vec![1, 2]));
        let outer = env.clone();
        env.bind("arc", vec![3, 4], false);
        env.bind("i", vec![5], true);
        assert!(env.controls("arc") && !env.controls("i"));
        assert_eq!(outer.get("i"), Some(&vec![1]));
        assert!(!env.contains_key("j"));
    }
}
