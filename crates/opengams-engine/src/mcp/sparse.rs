//! Sparse Gaussian elimination for Newton systems. A row is an ordered
//! list, so fill-ins are appended without changing back-substitution order.
use super::{Budget, Stop};
mod members;
use members::Members;
use std::collections::BTreeMap;

pub(super) type Row = Vec<(usize, f64)>;

/// Compensated sum for dot products, including cancellation in a pivot row.
pub(super) fn sum(values: impl Iterator<Item = f64>) -> f64 {
    let (mut high, mut low) = (0f64, 0f64);
    for value in values {
        let next = high + value;
        low += if high.abs() >= value.abs() {
            (high - next) + value
        } else {
            (value - next) + high
        };
        high = next;
    }
    if low != 0. && low.is_finite() {
        high + low
    } else {
        high
    }
}

fn choose(
    rows: &[Row],
    columns: &[Members],
    lengths: &BTreeMap<usize, Members>,
) -> Option<(usize, usize)> {
    // Markowitz fill estimate over up to six short rows. Reject small
    // pivots relative to the row norm before comparing prospective fill.
    let mut best = None;
    for i in lengths
        .values()
        .filter(|s| s.len() > 0)
        .take(3)
        .flat_map(Members::iter)
        .take(6)
    {
        let max = rows[i].iter().map(|(_, a)| a.abs()).fold(0., f64::max);
        if max <= 1e-13 || !max.is_finite() {
            return None;
        }
        let (height, col) = rows[i]
            .iter()
            .filter(|(_, a)| a.abs() >= 0.1 * max)
            .map(|&(j, _)| (columns[j].len().saturating_sub(1), j))
            .min()?;
        let prospective = (height.saturating_mul(rows[i].len() - 1), i, col);
        best = Some(best.map_or(prospective, |v| prospective.min(v)));
    }
    best.map(|(_, i, j)| (i, j))
}

pub(super) fn solve(
    mut rows: Vec<Row>,
    mut rhs: Vec<f64>,
    budget: &Budget,
) -> Result<Option<Vec<f64>>, Stop> {
    let n = rows.len();
    let mut columns = vec![Members::default(); n];
    let mut lengths = BTreeMap::<usize, Members>::new();
    if rhs.len() != n {
        return Ok(None);
    }
    for (i, row) in rows.iter().enumerate() {
        lengths.entry(row.len()).or_default().insert(i);
        for &(j, v) in row {
            if j >= n || !v.is_finite() || !columns[j].insert(i) {
                return Ok(None);
            }
        }
    }
    let mut done = Vec::with_capacity(n);
    let mut position = vec![usize::MAX; n];
    for step in 0..n {
        if step % 64 == 0 {
            budget.time()?;
        }
        let Some((i, col)) = choose(&rows, &columns, &lengths) else {
            return Ok(None);
        };
        let row = std::mem::take(&mut rows[i]);
        lengths.entry(row.len()).or_default().remove(i);
        let mut pivot = 0.;
        for &(j, a) in &row {
            columns[j].remove(i);
            if j == col {
                pivot = a;
            }
        }
        let targets = std::mem::take(&mut columns[col]);
        for k in targets.iter() {
            let other = &mut rows[k];
            lengths.entry(other.len()).or_default().remove(k);
            let Some(at) = other.iter().position(|&(j, _)| j == col) else {
                return Ok(None);
            };
            let factor = other.remove(at).1 / pivot;
            for (p, &(j, _)) in other.iter().enumerate() {
                position[j] = p;
            }
            for &(j, a) in &row {
                if j == col {
                    continue;
                }
                let p = position[j];
                if p != usize::MAX {
                    other[p].1 -= factor * a;
                } else {
                    other.push((j, -factor * a));
                    columns[j].insert(k);
                }
            }
            rhs[k] -= factor * rhs[i];
            lengths.entry(other.len()).or_default().insert(k);
            for &(j, _) in other.iter() {
                position[j] = usize::MAX;
            }
        }
        done.push((col, rhs[i], pivot, row));
    }
    let mut x = vec![0.; n];
    for (col, b, pivot, row) in done.into_iter().rev() {
        let used = sum(row
            .iter()
            .filter(|(j, _)| *j != col)
            .map(|&(j, a)| a * x[j]));
        x[col] = (b - used) / pivot;
    }
    Ok(x.iter().all(|v| v.is_finite()).then_some(x))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn pivots_fill_and_singular_rows() {
        let budget = Budget::new(1., 10);
        let rows = vec![
            vec![(0, 1e-16), (1, 3.)],
            vec![(2, -2.), (1, 1.)],
            vec![(0, 2.), (2, 1.)],
        ];
        let x = solve(rows, vec![6., -4., 5.], &budget).unwrap().unwrap();
        for (v, want) in x.into_iter().zip([1., 2., 3.]) {
            assert!((v - want).abs() < 1e-12);
        }
        assert!(
            solve(vec![vec![(0, 1.)]; 2], vec![1.; 2], &budget)
                .unwrap()
                .is_none()
        );
        assert!(
            solve(vec![vec![(0, 1e-14)]], vec![1.], &budget)
                .unwrap()
                .is_none()
        );
        assert_eq!(sum([1e16, 1., -1e16].into_iter()), 1.);
    }
}
