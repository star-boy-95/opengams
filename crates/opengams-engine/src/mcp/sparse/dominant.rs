//! Sparse LU with a fixed elimination order for strictly diagonally
//! dominant Jacobians. Row and column scaling preserve the existence
//! of the pivots, even though the scaled matrix need not be dominant.
use super::{Budget, Factors, Pivot, Row, Stop};

/// Match each row to its dominant column before column scaling. Order
/// the pairs by approximate minimum degree to keep separators small.
pub(crate) fn order(rows: &[Row]) -> Option<Vec<(usize, usize)>> {
    let n = rows.len();
    let mut matched = vec![usize::MAX; n];
    for (i, row) in rows.iter().enumerate() {
        let &(j, a) = row.iter().max_by(|a, b| a.1.abs().total_cmp(&b.1.abs()))?;
        let rest = row
            .iter()
            .filter(|e| e.0 != j)
            .map(|e| e.1.abs())
            .sum::<f64>();
        if a.abs() <= rest || matched[j] != usize::MAX {
            return None;
        }
        matched[j] = i;
    }
    let mut ptr = vec![0];
    let mut indices = Vec::new();
    for &i in &matched {
        indices.extend(rows[i].iter().map(|e| e.0 as i32));
        ptr.push(indices.len() as i32);
    }
    let (perm, _, info) = amd::order(n as i32, &ptr, &indices, &Default::default()).ok()?;
    // The lower pattern must mirror the upper one, including fill.
    if info.nz_a_plus_at + n != indices.len() {
        return None;
    }
    Some(
        perm.into_iter()
            .map(|j| (matched[j as usize], j as usize))
            .collect(),
    )
}

/// Assemble one row at a time. Each earlier pivot that reaches this
/// column also appears in this row. Keep structural zeros so this stays
/// true after cancellation. Only the pattern needs to be symmetric.
pub(crate) fn factor(
    rows: &[Row],
    order: &[(usize, usize)],
    budget: &Budget,
) -> Result<Option<Factors>, Stop> {
    let n = rows.len();
    let mut pivots: Vec<Pivot> = Vec::with_capacity(n);
    let mut pending = vec![Vec::<usize>::new(); n];
    let mut values = vec![0.; n];
    let mut seen = vec![usize::MAX; n];
    let mut touched = Vec::new();
    for (step, &(i, col)) in order.iter().enumerate() {
        if step % 64 == 0 {
            budget.time()?;
        }
        for &(j, a) in &rows[i] {
            touched.push(j);
            seen[j] = step;
            values[j] = a;
        }
        for k in std::mem::take(&mut pending[col]) {
            let p = &mut pivots[k];
            let f = values[p.col] / p.value;
            values[p.col] = 0.;
            seen[p.col] = usize::MAX;
            p.below.push((i, f));
            for &(j, a) in &p.entries {
                if seen[j] != step {
                    seen[j] = step;
                    touched.push(j);
                }
                values[j] -= f * a;
            }
        }
        let value = values[col];
        if !value.is_finite() || value.abs() <= 1e-13 {
            return Ok(None);
        }
        let mut entries = Vec::new();
        for j in touched.drain(..) {
            let a = std::mem::take(&mut values[j]);
            if j != col && seen[j] == step {
                pending[j].push(step);
                entries.push((j, a));
            }
        }
        pivots.push(Pivot {
            row: i,
            col,
            value,
            below: Vec::with_capacity(entries.len()),
            entries,
        });
    }
    Ok(Some(Factors(pivots)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn permuted_rows_and_unequal_mirror_values() {
        let n = 64;
        let mut rows = Vec::new();
        for j in (0..n).rev() {
            let mut row = vec![(j, 8.)];
            for stride in [1, 8] {
                if j >= stride {
                    row.push((j - stride, -2.));
                }
                if j + stride < n {
                    row.push((j + stride, 1.));
                }
            }
            rows.push(row);
        }
        let order = order(&rows).unwrap();
        let budget = Budget::new(1., 10);
        let factors = factor(&rows, &order, &budget).unwrap().unwrap();
        let mut b = vec![0.; n];
        let mut t = vec![0.; n];
        for (i, row) in rows.iter().enumerate() {
            for &(j, a) in row {
                b[i] += a * j as f64;
                t[j] += a * i as f64;
            }
        }
        for x in [
            factors.solve(b).unwrap(),
            factors.solve_transposed(t).unwrap(),
        ] {
            assert!(
                x.iter()
                    .enumerate()
                    .all(|(j, v)| (v - j as f64).abs() < 1e-12)
            );
        }
    }

    #[test]
    fn unmatched_weak_or_asymmetric_rows_need_pivoting() {
        for second in [vec![(0, 3.)], vec![(0, 1.), (1, 1.)], vec![(1, 3.)]] {
            assert!(order(&[vec![(0, 2.), (1, 1.)], second]).is_none());
        }
    }
}
