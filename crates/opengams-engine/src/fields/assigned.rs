//! Which records of an equation a program has assigned. Writing a default
//! leaves no record, yet a later program's declaration must not replace it.
use crate::ast::{Key, Labels};
use crate::error::Result;
use std::collections::BTreeSet;

#[derive(Debug, Default)]
pub(super) struct Assigned {
    /// Whether every key is assigned except those listed.
    rest: bool,
    keys: BTreeSet<Key>,
}
#[derive(Debug, Default, serde::Serialize, serde::Deserialize)]
pub(super) struct Note {
    rest: bool,
    keys: Vec<Vec<String>>,
}

impl Assigned {
    pub fn contains(&self, key: &Key) -> bool {
        self.rest != self.keys.contains(key)
    }
    fn set(&mut self, key: &Key, assigned: bool) {
        if self.rest == assigned {
            self.keys.remove(key);
        } else if !self.keys.contains(key) {
            self.keys.insert(key.clone());
        }
    }
    pub fn add(&mut self, key: &Key) {
        self.set(key, true);
    }
    pub fn remove(&mut self, key: &Key) {
        self.set(key, false);
    }
    /// All keys except some were assigned at once.
    pub fn cover(&mut self, exceptions: &[Key]) {
        let old = exceptions.iter().filter(|k| !self.contains(k));
        self.keys = old.cloned().collect();
        self.rest = true;
    }
    pub fn rest(&self) -> bool {
        self.rest
    }
    /// The keys that differ from the rest.
    pub fn listed(&self) -> &BTreeSet<Key> {
        &self.keys
    }
    pub fn note(&self, labels: &Labels) -> Note {
        let key = |key: &Key| labels.key(key).into_iter().map(str::to_owned).collect();
        Note {
            rest: self.rest,
            keys: self.keys.iter().map(key).collect(),
        }
    }
    pub fn resume(note: &Note, key: &dyn Fn(&[String]) -> Result<Key>) -> Result<Self> {
        Ok(Self {
            rest: note.rest,
            keys: note.keys.iter().map(|k| key(k)).collect::<Result<_>>()?,
        })
    }
}
