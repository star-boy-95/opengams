//! Markowitz pivot selection visits just six rows. Their order affects
//! roundoff in every later Newton update. Use the reference interpreter's
//! integer set layout here, for row numbers in 0..n only. Each slot is
//! either an index, a tombstone or empty. Removing a pivot never shrinks
//! a table and inserting a fill-in can reuse a tombstone.
const FREE: usize = usize::MAX;
const DELETED: usize = FREE - 1;

#[derive(Default, Clone)]
pub(super) struct Members {
    slots: Vec<usize>,
    used: usize,
    occupied: usize,
    /// No row is in a slot before this one. Without it, a search in a large
    /// table would pass all rows that were removed from its front.
    first: usize,
}
impl Members {
    pub fn len(&self) -> usize {
        self.used
    }
    pub fn iter(&self) -> impl Iterator<Item = usize> + '_ {
        self.slots[self.first..]
            .iter()
            .copied()
            .filter(|&v| v < DELETED)
    }
    fn position(&self, row: usize) -> usize {
        // Small nonnegative integers hash to themselves. Search ten
        // adjacent slots if they fit, then perturb the next probe with
        // the high bits of the same hash.
        let mask = self.slots.len() - 1;
        let mut i = row & mask;
        let mut high = row;
        let mut vacant = None;
        loop {
            let end = if i + 9 <= mask { i + 9 } else { i };
            for slot in i..=end {
                match self.slots[slot] {
                    FREE => return vacant.unwrap_or(slot),
                    DELETED => vacant = Some(slot),
                    key if key == row => return slot,
                    _ => {}
                }
            }
            high >>= 5;
            i = (i * 5 + 1 + high) & mask;
        }
    }
    pub fn insert(&mut self, row: usize) -> bool {
        if self.slots.is_empty() {
            self.slots.resize(8, FREE);
        }
        let i = self.position(row);
        let empty = self.slots[i] == FREE;
        if self.slots[i] == row {
            return false;
        }
        self.slots[i] = row;
        self.first = self.first.min(i);
        self.used += 1;
        if empty {
            self.occupied += 1;
            if self.occupied * 5 >= (self.slots.len() - 1) * 3 {
                // As in the reference below 50,000 members. Larger tables
                // have no counterpart there.
                let cap = (self.used * 4 + 1).next_power_of_two();
                let old = std::mem::replace(&mut self.slots, vec![FREE; cap]);
                for key in old.into_iter().filter(|&k| k < DELETED) {
                    let at = self.position(key);
                    self.slots[at] = key;
                }
                self.occupied = self.used;
                self.first = self
                    .slots
                    .iter()
                    .position(|&k| k < DELETED)
                    .unwrap_or_default();
            }
        }
        true
    }
    pub fn remove(&mut self, row: usize) {
        if self.used == 0 {
            return;
        }
        let i = self.position(row);
        if self.slots[i] == row {
            self.slots[i] = DELETED;
            self.used -= 1;
            while self.used > 0 && self.slots[self.first] >= DELETED {
                self.first += 1;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn pivot_order_after_collisions_resize_and_fill() {
        let mut v = Members::default();
        for n in [2, 10, 26, 34, 42, 50, 82, 130, 178, 250] {
            assert!(v.insert(n));
        }
        assert_eq!(
            v.iter().collect::<Vec<_>>(),
            [2, 34, 130, 10, 42, 250, 50, 82, 178, 26]
        );
        for n in [42, 2, 250] {
            v.remove(n);
        }
        for n in [98, 130, 146, 170, 234] {
            v.insert(n);
        }
        assert_eq!(v.len(), 11);
        assert_eq!(
            v.iter().collect::<Vec<_>>(),
            [98, 34, 130, 10, 234, 170, 50, 82, 178, 146, 26]
        );
    }
}
