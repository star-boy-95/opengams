//! The size of a derivative schedule. A small one is always accepted.
//! Beyond that the memory of the machine decides.
use super::LIMIT;

/// Bytes for one entry, with the reserve of a growing list and the copies
/// in the program, and rounded up.
const BYTES: [u64; 5] = [200, 80, 90, 100, 130];

#[derive(Clone, Copy)]
pub(crate) enum Part {
    Nodes,
    Terms,
    Edges,
    Jacobian,
    Pairs,
}

#[derive(Default)]
pub struct Room {
    counts: [usize; 5],
    /// Free memory, read once and only for a large schedule.
    free: Option<u64>,
    refused: bool,
}

fn free() -> u64 {
    #[cfg(feature = "native")]
    let bytes = opengams_native::memory::available();
    #[cfg(not(feature = "native"))]
    let bytes = None;
    bytes.unwrap_or(0)
}

impl Room {
    /// The solver and the factors of its matrices need the other half.
    fn budget(&mut self) -> u64 {
        *self.free.get_or_insert_with(free) / 2
    }

    /// Reserve room for the entries that a part has now in all.
    pub(crate) fn take(&mut self, part: Part, count: usize) -> Option<()> {
        self.counts[part as usize] = count;
        if self.counts.iter().all(|&c| c <= LIMIT) {
            return Some(());
        }
        let need: u64 = self
            .counts
            .iter()
            .zip(BYTES)
            .map(|(&c, b)| b.saturating_mul(c as u64))
            .fold(0, u64::saturating_add);
        // Solvers number the entries with 32 bits.
        let fits = count < i32::MAX as usize && need <= self.budget();
        self.refused |= !fits;
        fits.then_some(())
    }

    /// Why a schedule was refused, if its size is the reason.
    pub(crate) fn refusal(&mut self) -> Option<String> {
        if !self.refused {
            return None;
        }
        let megabytes = |bytes: u64| bytes / 1_000_000;
        Some(match (megabytes(self.budget()), self.free) {
            (budget, Some(free)) if free > 0 => format!(
                "the derivatives of this model need more than {budget} MB of memory, \
                 half of the {} MB that are free",
                megabytes(free)
            ),
            _ => "nonlinear derivative schedule limit".into(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn memory_decides_only_on_a_large_schedule() {
        let mut room = Room {
            free: Some(2_000_000_000),
            ..Room::default()
        };
        for part in [Part::Nodes, Part::Terms, Part::Edges, Part::Jacobian] {
            assert!(room.take(part, LIMIT / 4).is_some());
        }
        assert!(room.take(Part::Edges, LIMIT + 1).is_some());
        assert!(room.refusal().is_none());
        assert!(room.take(Part::Pairs, 2 * LIMIT).is_none());
        assert_eq!(
            room.refusal().unwrap(),
            "the derivatives of this model need more than 1000 MB of memory, \
             half of the 2000 MB that are free"
        );
        // A small one needs no reading of the memory.
        let mut room = Room {
            free: Some(0),
            ..Room::default()
        };
        assert!(room.take(Part::Pairs, LIMIT).is_some());
        assert!(room.take(Part::Pairs, LIMIT + 1).is_none());
        assert_eq!(
            room.refusal().unwrap(),
            "nonlinear derivative schedule limit"
        );
    }
}
