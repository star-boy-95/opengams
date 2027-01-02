//! Fast membership tests on single-label domains. Iteration and ordinal
//! position still come from the ordered records. A set edit clears all
//! derived indexes together, including this one.
use super::Set;
use crate::ast::Label;
use std::cell::{OnceCell, RefCell};
use std::sync::atomic::{AtomicU64, Ordering};

#[derive(Debug)]
pub(crate) struct Members {
    first: Label,
    last: Label,
    // An empty bitmap denotes a complete interval.
    words: Vec<u64>,
}

impl Members {
    fn build(set: &Set) -> Option<Self> {
        let first = *set.elements.first_key_value()?.0.first()?;
        let last = *set.elements.last_key_value()?.0.first()?;
        let span = (last - first) as usize;
        // Avoid allocating by the universe size for sparse subsets.
        // At most two bytes per member, rounded up to a whole word.
        if span >= set.elements.len().saturating_mul(16) {
            return None;
        }
        let mut words = if span == set.elements.len() - 1 {
            Vec::new()
        } else {
            vec![0; span / 64 + 1]
        };
        for key in set.elements.keys() {
            let &[id] = key.as_slice() else { return None };
            if !words.is_empty() {
                let bit = (id - first) as usize;
                words[bit / 64] |= 1_u64 << (bit % 64);
            }
        }
        Some(Self { first, last, words })
    }

    fn contains(&self, id: Label) -> bool {
        if !(self.first..=self.last).contains(&id) {
            return false;
        }
        let bit = (id - self.first) as usize;
        self.words.is_empty() || self.words[bit / 64] & (1_u64 << (bit % 64)) != 0
    }
}

/// Every plan for an indexed walk asks whether one set lies in another.
/// Remember the answer for the present members of both. No two states
/// of any set share a version, so it stands for the parent as well.
#[derive(Debug, Default)]
pub(crate) struct Parents {
    version: OnceCell<u64>,
    known: RefCell<Vec<(u64, bool)>>,
}

impl Parents {
    fn version(&self) -> u64 {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        *self
            .version
            .get_or_init(|| NEXT.fetch_add(1, Ordering::Relaxed))
    }
}

impl Set {
    /// Whether the parent has all current members of this set.
    pub(crate) fn within(&self, parent: &Set) -> bool {
        if std::ptr::eq(self, parent) {
            return true;
        }
        if self.elements.len() > parent.elements.len() {
            return false;
        }
        let version = parent.parents.version();
        let mut known = self.parents.known.borrow_mut();
        if let Some(&(_, inside)) = known.iter().find(|&&(v, _)| v == version) {
            return inside;
        }
        let inside = self.elements.keys().all(|key| parent.contains(key));
        // A parent that changes in a loop leaves its old versions behind.
        if known.len() == 32 {
            known.clear();
        }
        known.push((version, inside));
        inside
    }

    /// The position in a set without gaps follows from the label alone.
    pub(super) fn interval_position(&self, key: &[Label]) -> Option<Option<usize>> {
        let &[id] = key else { return None };
        if self.dim != 1 || self.elements.len() < 8 {
            return None;
        }
        let index = self.membership.get_or_init(|| Members::build(self));
        let index = index.as_ref().filter(|m| m.words.is_empty())?;
        Some(index.contains(id).then(|| (id - index.first) as usize))
    }

    pub(crate) fn contains(&self, key: &[Label]) -> bool {
        if let &[id] = key
            && self.dim == 1
            && self.elements.len() >= 8
            && let Some(index) = self.membership.get_or_init(|| Members::build(self))
        {
            return index.contains(id);
        }
        if self.elements.len() >= 16 {
            let set = self.fast_members.get_or_init(|| {
                let mut m = crate::store::FastSet::with_capacity_and_hasher(
                    self.elements.len(),
                    Default::default(),
                );
                for k in self.elements.keys() {
                    m.insert(crate::store::InlineKey::from_slice(k));
                }
                m
            });
            return set.contains(key);
        }
        self.elements.contains_key(key)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn membership_tracks_holes_and_replacements() {
        let mut set = Set::default();
        for stride in [1, 3, 2, 1] {
            set.replace(
                (0..133)
                    .step_by(stride)
                    .map(|id| (vec![18 + id], String::new()))
                    .collect(),
            );
            for id in 0..200 {
                let key = [id];
                assert_eq!(
                    set.contains(&key),
                    set.elements.contains_key(key.as_slice())
                );
            }
            assert_eq!(
                set.membership
                    .get()
                    .unwrap()
                    .as_ref()
                    .unwrap()
                    .words
                    .is_empty(),
                stride == 1
            );
        }
        set.invalidate();
        set.elements.remove(&vec![19]);
        assert!(!set.contains(&[19]));
        assert!(set.contains(&[20]));
    }

    #[test]
    fn containment_and_positions_follow_every_edit_of_either_set() {
        let set = |ids: &[u32]| {
            let mut set = Set::default();
            set.replace(ids.iter().map(|&id| (vec![id], String::new())).collect());
            set
        };
        let mut child = set(&[4, 6, 8]);
        let mut parent = set(&(3..20).collect::<Vec<_>>());
        for _ in 0..2 {
            assert!(child.within(&parent) && child.within(&child));
            assert!(!parent.within(&child));
        }
        assert_eq!(parent.position(&[3]), Some(0));
        assert_eq!(parent.position(&[19]), Some(16));
        assert_eq!(parent.position(&[20]), None);
        parent.invalidate();
        parent.elements.remove(&vec![6]);
        assert!(!child.within(&parent));
        assert_eq!(parent.position(&[7]), Some(3));
        assert_eq!(parent.position(&[6]), None);
        child.invalidate();
        child.elements.remove(&vec![6]);
        assert!(child.within(&parent));
        for id in 100..150 {
            parent.invalidate();
            parent.elements.insert(vec![id], String::new());
            assert!(child.within(&parent) && !set(&[2]).within(&parent));
        }
    }

    #[test]
    fn sparse_and_tuple_membership_use_the_ordered_records() {
        let mut set = Set::default();
        set.replace(
            (0..9)
                .chain([u32::MAX])
                .map(|id| (vec![id], String::new()))
                .collect(),
        );
        assert!(set.contains(&[u32::MAX]));
        assert!(set.membership.get().unwrap().is_none());
        set.replace((0..19).map(|id| (vec![id, 1], String::new())).collect());
        assert!(set.contains(&[7, 1]));
        assert!(!set.contains(&[7]));
        assert!(set.membership.get().is_none());
    }
}
