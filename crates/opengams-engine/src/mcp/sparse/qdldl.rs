//! Sparse symmetric quasi-definite LDL^T factorization (QDLDL) with AMD ordering.
//!
//! Used by `newton.rs` for damped augmented least-squares systems `[I, B; B^T, -eps*I]`.
//! By Vanderbei's theorem every symmetric permutation of an SQD matrix is strongly
//! factorizable with nonzero diagonal pivots; any degenerate pivot or excessive fill
//! returns `Ok(None)` leaving `rows` intact so the caller falls back cleanly to LU.
use super::{Budget, Row, Stop};

const MAX_L_NNZ: usize = 50_000_000;

/// Reusable symbolic ordering and L column layout across Newton steps with
/// identical augmented sparsity pattern.
pub(crate) struct QdldlSymbolic {
    adj_ptr: Vec<i32>,
    adj_idx: Vec<i32>,
    perm: Vec<usize>,
    inv_perm: Vec<usize>,
    etree: Vec<usize>,
    l_p: Vec<usize>,
}

pub(crate) struct Qdldl {
    rows: Vec<Row>,
    perm: Vec<usize>,
    l_p: Vec<usize>,
    l_i: Vec<usize>,
    l_x: Vec<f64>,
    d_inv: Vec<f64>,
}

fn build_adj(rows: &[Row]) -> Option<(Vec<i32>, Vec<i32>)> {
    let n = rows.len();
    let mut adj_ptr = Vec::with_capacity(n + 1);
    let mut adj_idx = Vec::new();
    adj_ptr.push(0i32);
    let mut col_tmp = Vec::new();
    for (i, row) in rows.iter().enumerate() {
        col_tmp.clear();
        for &(j, v) in row {
            if j >= n || !v.is_finite() {
                return None;
            }
            if j != i {
                col_tmp.push(j as i32);
            }
        }
        col_tmp.sort_unstable();
        col_tmp.dedup();
        adj_idx.extend_from_slice(&col_tmp);
        adj_ptr.push(adj_idx.len() as i32);
    }
    Some((adj_ptr, adj_idx))
}

fn build_upper_csc(
    rows: &[Row],
    perm: &[usize],
    inv: &[usize],
) -> (Vec<usize>, Vec<usize>, Vec<f64>) {
    let (mut a_p, mut a_i, mut a_x, mut entries) = (
        Vec::with_capacity(perm.len() + 1),
        Vec::new(),
        Vec::new(),
        Vec::new(),
    );
    a_p.push(0);
    for (new_k, &old_k) in perm.iter().enumerate() {
        entries.clear();
        entries.extend(
            rows[old_k]
                .iter()
                .filter_map(|&(j, v)| (inv[j] <= new_k).then_some((inv[j], v))),
        );
        entries.sort_unstable_by_key(|&(i, _)| i);
        entries.dedup_by(|b, a| {
            if a.0 == b.0 {
                a.1 += b.1;
                true
            } else {
                false
            }
        });
        for &(r, v) in &entries {
            a_i.push(r);
            a_x.push(v);
        }
        a_p.push(a_i.len());
    }
    (a_p, a_i, a_x)
}

impl Qdldl {
    /// Factor a symmetric quasi-definite matrix stored in full row-list form,
    /// reusing the AMD symbolic ordering in `cache` when the sparsity pattern matches.
    pub(crate) fn factor(
        rows: &mut Vec<Row>,
        budget: &Budget,
        cache: &mut Option<QdldlSymbolic>,
    ) -> Result<Option<Self>, Stop> {
        let n = rows.len();
        if n == 0 {
            return Ok(None);
        }
        let Some((adj_ptr, adj_idx)) = build_adj(rows) else {
            return Ok(None);
        };
        let cache_hit = cache
            .as_ref()
            .is_some_and(|s| s.adj_ptr == adj_ptr && s.adj_idx == adj_idx);
        let (a_p, a_i, a_x) = if cache_hit {
            let s = cache.as_ref().unwrap();
            build_upper_csc(rows, &s.perm, &s.inv_perm)
        } else {
            let perm: Vec<usize> = if adj_idx.is_empty() {
                (0..n).collect()
            } else {
                let Ok((perm_i32, _, _)) =
                    amd::order(n as i32, &adj_ptr, &adj_idx, &Default::default())
                else {
                    return Ok(None);
                };
                perm_i32.into_iter().map(|p| p as usize).collect()
            };
            let mut inv_perm = vec![0usize; n];
            for (new_i, &old_i) in perm.iter().enumerate() {
                inv_perm[old_i] = new_i;
            }
            let (a_p, a_i, a_x) = build_upper_csc(rows, &perm, &inv_perm);
            let mut etree = vec![usize::MAX; n];
            let mut l_nz = vec![0usize; n];
            let mut work = vec![usize::MAX; n];
            for k in 0..n {
                if k % 256 == 0 {
                    budget.time()?;
                }
                work[k] = k;
                for &i_init in &a_i[a_p[k]..a_p[k + 1]] {
                    let mut i = i_init;
                    if i >= k {
                        continue;
                    }
                    while work[i] != k {
                        if etree[i] == usize::MAX {
                            etree[i] = k;
                        }
                        l_nz[i] += 1;
                        work[i] = k;
                        i = etree[i];
                        if i == usize::MAX {
                            break;
                        }
                    }
                }
            }
            let mut l_p = Vec::with_capacity(n + 1);
            let mut total_nnz = 0usize;
            l_p.push(0);
            for &cnt in &l_nz {
                total_nnz = match total_nnz.checked_add(cnt) {
                    Some(v) if v <= MAX_L_NNZ => v,
                    _ => return Ok(None),
                };
                l_p.push(total_nnz);
            }
            *cache = Some(QdldlSymbolic {
                adj_ptr,
                adj_idx,
                perm,
                inv_perm,
                etree,
                l_p,
            });
            (a_p, a_i, a_x)
        };
        let sym = cache.as_ref().unwrap();
        let total_nnz = sym.l_p[n];
        let mut l_i = vec![0usize; total_nnz];
        let mut l_x = vec![0.0f64; total_nnz];
        let mut d_inv = vec![0.0f64; n];
        let mut l_next = sym.l_p[..n].to_vec();
        let mut y_vals = vec![0.0f64; n];
        let mut y_idx = vec![0usize; n];
        let mut elim_buf = vec![0usize; n];
        let mut flag = vec![usize::MAX; n];

        for k in 0..n {
            if k % 64 == 0 {
                budget.time()?;
            }
            let mut top = n;
            let mut d_k = 0.0;
            for p in a_p[k]..a_p[k + 1] {
                let i = a_i[p];
                if i == k {
                    d_k = a_x[p];
                    continue;
                }
                y_vals[i] = a_x[p];
                let mut len = 0usize;
                let mut j = i;
                while j < k && flag[j] != k {
                    elim_buf[len] = j;
                    len += 1;
                    flag[j] = k;
                    j = sym.etree[j];
                    if j == usize::MAX {
                        break;
                    }
                }
                while len > 0 {
                    len -= 1;
                    top -= 1;
                    y_idx[top] = elim_buf[len];
                }
            }
            for &i in &y_idx[top..n] {
                let yi = y_vals[i];
                y_vals[i] = 0.0;
                let p_end = l_next[i];
                for p in sym.l_p[i]..p_end {
                    y_vals[l_i[p]] -= l_x[p] * yi;
                }
                let l_ki = yi * d_inv[i];
                if !l_ki.is_finite() {
                    return Ok(None);
                }
                l_i[p_end] = k;
                l_x[p_end] = l_ki;
                l_next[i] = p_end + 1;
                d_k -= l_ki * yi;
            }
            if !d_k.is_finite() || d_k.abs() <= 1e-15 {
                return Ok(None);
            }
            d_inv[k] = 1.0 / d_k;
        }
        Ok(Some(Self {
            rows: std::mem::take(rows),
            perm: sym.perm.clone(),
            l_p: sym.l_p.clone(),
            l_i,
            l_x,
            d_inv,
        }))
    }

    fn solve_raw(&self, rhs: &[f64], out: &mut [f64], z: &mut [f64]) {
        let n = self.perm.len();
        for (zi, &old) in z.iter_mut().zip(&self.perm) {
            *zi = rhs[old];
        }
        for j in 0..n {
            let zj = z[j];
            if zj != 0.0 {
                for p in self.l_p[j]..self.l_p[j + 1] {
                    z[self.l_i[p]] -= self.l_x[p] * zj;
                }
            }
        }
        for (zj, &di) in z.iter_mut().zip(&self.d_inv) {
            *zj *= di;
        }
        for j in (0..n).rev() {
            let mut zj = z[j];
            for p in self.l_p[j]..self.l_p[j + 1] {
                zj -= self.l_x[p] * z[self.l_i[p]];
            }
            z[j] = zj;
        }
        for (&old, &val) in self.perm.iter().zip(z.iter()) {
            out[old] = val;
        }
    }

    pub(crate) fn solve(&self, rhs: &[f64]) -> Option<Vec<f64>> {
        let n = self.perm.len();
        if rhs.len() != n {
            return None;
        }
        let mut x = vec![0.0; n];
        let mut z = vec![0.0; n];
        self.solve_raw(rhs, &mut x, &mut z);
        if !x.iter().all(|v| v.is_finite()) {
            return None;
        }
        let rhs_norm = rhs.iter().map(|v| v.abs()).fold(0.0_f64, f64::max).max(1.0);
        let mut res = vec![0.0; n];
        let mut dx = vec![0.0; n];
        for _ in 0..2 {
            let mut max_res = 0.0_f64;
            for (i, row) in self.rows.iter().enumerate() {
                let r = rhs[i] - row.iter().map(|&(j, v)| v * x[j]).sum::<f64>();
                res[i] = r;
                max_res = max_res.max(r.abs());
            }
            if max_res <= 1e-13 * rhs_norm {
                break;
            }
            self.solve_raw(&res, &mut dx, &mut z);
            if !dx.iter().all(|v| v.is_finite()) {
                break;
            }
            for (xi, d) in x.iter_mut().zip(&dx) {
                *xi += d;
            }
        }
        x.iter().all(|v| v.is_finite()).then_some(x)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn qdldl_matches_sparse_lu_and_reuses_symbolic_cache() {
        let (m, n, eps) = (24usize, 20usize, 1e-10);
        let mut aug = vec![Vec::new(); m + n];
        for i in 0..m {
            aug[i].push((i, 1.0));
            let mut row = vec![
                (i % n, 2.0 + 0.1 * i as f64),
                ((i * 3 + 5) % n, -0.7),
                ((i * 7 + 1) % n, 0.35),
            ];
            row.sort_unstable_by_key(|&(j, _)| j);
            row.dedup_by(|b, a| {
                if a.0 == b.0 {
                    a.1 += b.1;
                    true
                } else {
                    false
                }
            });
            for (j, v) in row.into_iter().filter(|&(j, _)| j != 3) {
                aug[i].push((m + j, v));
                aug[m + j].push((i, v));
            }
        }
        for j in 0..n {
            aug[m + j].push((m + j, if j == 3 { 1.0 } else { -eps }));
        }
        let rhs: Vec<f64> = (0..m + n)
            .map(|i| if i < m { (i as f64 + 1.0) * 0.25 } else { 0.0 })
            .collect();
        let (budget, mut cache) = (Budget::new(5., 100), None);
        for scale in [1.0, 1.7] {
            let mut scaled = aug.clone();
            for (i, row) in scaled.iter_mut().enumerate() {
                for (j, v) in row.iter_mut() {
                    if (i < m) != (*j < m) {
                        *v *= scale;
                    }
                }
            }
            let mut qd_in = scaled.clone();
            let x_qd = Qdldl::factor(&mut qd_in, &budget, &mut cache)
                .unwrap()
                .unwrap()
                .solve(&rhs)
                .unwrap();
            let x_lu = super::super::factor(scaled, &budget)
                .unwrap()
                .unwrap()
                .solve(rhs.clone())
                .unwrap();
            for (a, b) in x_qd.iter().zip(&x_lu) {
                assert!((a - b).abs() <= 1e-10 * b.abs().max(1.0), "{a} vs {b}");
            }
        }
        for mut singular in [
            vec![vec![(0, 0.0)], vec![(1, 1.0)]],
            vec![vec![(0, 1.0), (1, 1.0)], vec![(0, 1.0), (1, 1.0)]],
        ] {
            assert!(
                Qdldl::factor(&mut singular, &budget, &mut cache)
                    .unwrap()
                    .is_none()
                    && singular.len() == 2
            );
        }
    }
}
