//! Fast membership tests on single-label domains. Iteration and ordinal
//! position still come from the ordered records. A set edit clears all
//! derived indexes together, including this one.
use super::Set;
use crate::ast::Label;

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

impl Set {
    pub(crate) fn contains(&self, key: &[Label]) -> bool {
        if let &[id] = key
            && self.dim == 1
            && self.elements.len() >= 8
            && let Some(index) = self.membership.get_or_init(|| Members::build(self))
        {
            return index.contains(id);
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
