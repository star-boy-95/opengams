//! Sparse Gaussian elimination for Newton systems. A row is an ordered
//! list, so fill-ins are appended without changing back-substitution order.
use super::{Budget, Stop};
pub(crate) mod dominant;
mod members;
pub(crate) mod qdldl;
use members::Members;

pub(crate) type Row = Vec<(usize, f64)>;

pub(super) use crate::arithmetic::compensated as sum;

fn insert_len(lengths: &mut Vec<Members>, min_len: &mut usize, len: usize, row: usize) {
    if len >= lengths.len() {
        lengths.resize_with(len + 1, Members::default);
    }
    lengths[len].insert(row);
    if len < *min_len {
        *min_len = len;
    }
}

fn choose(
    rows: &[Row],
    columns: &[Members],
    lengths: &[Members],
    min_len: &mut usize,
) -> Option<(usize, usize)> {
    while *min_len < lengths.len() && lengths[*min_len].len() == 0 {
        *min_len += 1;
    }
    // Markowitz fill estimate over up to six short rows. Reject small
    // pivots relative to the row norm before comparing prospective fill.
    let mut best = None;
    for i in lengths[*min_len..]
        .iter()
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

/// One pivot. Its row leaves the matrix and `below` lists the rows it was
/// subtracted from, with the factors.
struct Pivot {
    row: usize,
    col: usize,
    value: f64,
    entries: Row,
    below: Row,
}

/// An elimination that can be repeated for other right-hand sides.
pub(crate) struct Factors(Vec<Pivot>);

/// Eliminate a square matrix. None means that it is singular.
pub(crate) fn factor(mut rows: Vec<Row>, budget: &Budget) -> Result<Option<Factors>, Stop> {
    let n = rows.len();
    let mut columns = vec![Members::default(); n];
    let mut lengths: Vec<Members> = Vec::new();
    let mut min_len = usize::MAX;
    for (i, row) in rows.iter().enumerate() {
        insert_len(&mut lengths, &mut min_len, row.len(), i);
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
        let Some((i, col)) = choose(&rows, &columns, &lengths, &mut min_len) else {
            return Ok(None);
        };
        let row = std::mem::take(&mut rows[i]);
        lengths[row.len()].remove(i);
        let mut pivot = 0.;
        for &(j, a) in &row {
            columns[j].remove(i);
            if j == col {
                pivot = a;
            }
        }
        let targets = std::mem::take(&mut columns[col]);
        let mut below = Vec::with_capacity(targets.len());
        for k in targets.iter() {
            let other = &mut rows[k];
            lengths[other.len()].remove(k);
            let Some(at) = other.iter().position(|&(j, _)| j == col) else {
                return Ok(None);
            };
            let factor = other.remove(at).1 / pivot;
            if row.len() > 1 {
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
                for &(j, _) in other.iter() {
                    position[j] = usize::MAX;
                }
            }
            below.push((k, factor));
            insert_len(&mut lengths, &mut min_len, other.len(), k);
        }
        done.push(Pivot {
            row: i,
            col,
            value: pivot,
            entries: row,
            below,
        });
    }
    Ok(Some(Factors(done)))
}

impl Factors {
    pub(crate) fn solve(&self, mut rhs: Vec<f64>) -> Option<Vec<f64>> {
        if rhs.len() != self.0.len() {
            return None;
        }
        for p in &self.0 {
            for &(k, factor) in &p.below {
                rhs[k] -= factor * rhs[p.row];
            }
        }
        let mut x = vec![0.; rhs.len()];
        for p in self.0.iter().rev() {
            let others = p.entries.iter().filter(|(j, _)| *j != p.col);
            let used = sum(others.map(|&(j, a)| a * x[j]));
            x[p.col] = (rhs[p.row] - used) / p.value;
        }
        x.iter().all(|v| v.is_finite()).then_some(x)
    }

    /// Solve with the transposed matrix.
    pub(crate) fn solve_transposed(&self, mut rhs: Vec<f64>) -> Option<Vec<f64>> {
        if rhs.len() != self.0.len() {
            return None;
        }
        let mut x = vec![0.; rhs.len()];
        for p in &self.0 {
            let v = rhs[p.col] / p.value;
            for &(j, a) in p.entries.iter().filter(|(j, _)| *j != p.col) {
                rhs[j] -= a * v;
            }
            x[p.row] = v;
        }
        for p in self.0.iter().rev() {
            for &(k, factor) in &p.below {
                x[p.row] -= factor * x[k];
            }
        }
        x.iter().all(|v| v.is_finite()).then_some(x)
    }
}

pub(super) fn solve(
    rows: Vec<Row>,
    rhs: Vec<f64>,
    budget: &Budget,
) -> Result<Option<Vec<f64>>, Stop> {
    if rhs.len() != rows.len() {
        return Ok(None);
    }
    Ok(factor(rows, budget)?.and_then(|f| f.solve(rhs)))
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
        // The elimination serves other right-hand sides as well.
        let rows = vec![vec![(0, 2.), (1, 1.)], vec![(0, 4.), (1, -1.)]];
        let factors = factor(rows, &budget).unwrap().unwrap();
        assert_eq!(factors.solve(vec![4., 2.]).unwrap(), [1., 2.]);
        assert_eq!(factors.solve(vec![3., 3.]).unwrap(), [1., 1.]);
        assert_eq!(factors.solve_transposed(vec![10., -1.]).unwrap(), [1., 2.]);
        assert!(factors.solve(vec![3.]).is_none());
        assert_eq!(sum([1e16, 1., -1e16].into_iter()), 1.);
    }
}
