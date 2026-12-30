//! Jacobi rotations for hosts without LAPACK. They are slower, but as
//! accurate, and need no library.
use super::Basis;

/// Beyond this size a sweep takes too long.
const LARGEST: usize = 400;
/// Convergence is quadratic. Ordinary matrices need fewer than ten.
const SWEEPS: usize = 40;

/// The cosine and sine that remove the entry c between the squared
/// lengths, or the diagonal entries, a and b.
fn angle(a: f64, b: f64, c: f64) -> (f64, f64) {
    let z = (b - a) / (2. * c);
    let t = 1f64.copysign(z) / (z.abs() + z.hypot(1.));
    let cos = 1. / t.hypot(1.);
    (cos, cos * t)
}

/// Turn rows p < q of a matrix with rows of length n.
fn turn(rows: &mut [f64], n: usize, (p, q): (usize, usize), (c, s): (f64, f64)) {
    let (head, tail) = rows.split_at_mut(q * n);
    for (x, y) in head[p * n..][..n].iter_mut().zip(&mut tail[..n]) {
        (*x, *y) = (c * *x - s * *y, s * *x + c * *y);
    }
}

fn identity(n: usize) -> Vec<f64> {
    let mut v = vec![0.; n * n];
    v.iter_mut().step_by(n + 1).for_each(|d| *d = 1.);
    v
}

fn pairs(n: usize) -> impl Iterator<Item = (usize, usize)> {
    (0..n).flat_map(move |p| (p + 1..n).map(move |q| (p, q)))
}

/// Put the values, and the rows of the vectors with them, in order.
fn sorted(values: &[f64], vectors: &[f64], sign: f64) -> Basis {
    let n = values.len();
    let mut order = (0..n).collect::<Vec<_>>();
    order.sort_by(|&i, &j| (sign * values[i]).total_cmp(&(sign * values[j])));
    let rows = order.iter().flat_map(|&i| &vectors[i * n..][..n]);
    Basis {
        values: order.iter().map(|&i| values[i]).collect(),
        vectors: rows.copied().collect(),
    }
}

pub(super) fn symmetric(mut a: Vec<f64>, n: usize) -> Option<Basis> {
    if n > LARGEST {
        return None;
    }
    for (p, q) in pairs(n) {
        a[p * n + q] = a[q * n + p];
    }
    let mut vectors = identity(n);
    let norm = a.iter().fold(0f64, |m, v| m.hypot(*v));
    for _ in 0..SWEEPS {
        let mut settled = true;
        for (p, q) in pairs(n) {
            let c = a[p * n + q];
            if c.abs() <= 0.1 * f64::EPSILON * norm / n as f64 {
                continue;
            }
            settled = false;
            let by = angle(a[p * n + p], a[q * n + q], c);
            turn(&mut a, n, (p, q), by);
            for row in a.chunks_exact_mut(n) {
                (row[p], row[q]) = (by.0 * row[p] - by.1 * row[q], by.1 * row[p] + by.0 * row[q]);
            }
            turn(&mut vectors, n, (p, q), by);
        }
        if settled {
            let values = a.iter().copied().step_by(n + 1).collect::<Vec<_>>();
            return Some(sorted(&values, &vectors, 1.));
        }
    }
    None
}

fn dot(x: &[f64], y: &[f64]) -> f64 {
    x.iter().zip(y).map(|(a, b)| a * b).sum()
}

/// A V = C with orthogonal columns in C. The rows of the fields are the
/// columns of these matrices, and A is divided by its largest entry.
struct Orthogonal {
    unit: f64,
    columns: Vec<f64>,
    vectors: Vec<f64>,
    lengths: Vec<f64>,
}

fn orthogonal(a: &[f64], m: usize, n: usize) -> Option<Orthogonal> {
    if m.max(n) > LARGEST {
        return None;
    }
    // The common factor keeps the squares within the range of doubles.
    let peak = a.iter().fold(0f64, |p, v| p.max(v.abs()));
    let unit = if peak > 0. { peak } else { 1. };
    let mut columns = vec![0.; n * m];
    for (i, row) in a.chunks_exact(n).enumerate() {
        for (j, v) in row.iter().enumerate() {
            columns[j * m + i] = v / unit;
        }
    }
    let mut vectors = identity(n);
    let nothing = 0.1 * f64::EPSILON * dot(&columns, &columns).sqrt();
    for _ in 0..SWEEPS {
        let mut settled = true;
        for (p, q) in pairs(n) {
            let (x, y) = (&columns[p * m..][..m], &columns[q * m..][..m]);
            let (a, b, c) = (dot(x, x), dot(y, y), dot(x, y));
            // A column of rounding alone has no direction to correct.
            let (small, both) = (a.min(b).sqrt(), a.sqrt() * b.sqrt());
            if small <= nothing || c.abs() <= f64::EPSILON * m as f64 * both {
                continue;
            }
            settled = false;
            let by = angle(a, b, c);
            turn(&mut columns, m, (p, q), by);
            turn(&mut vectors, n, (p, q), by);
        }
        if settled {
            let lengths = columns.chunks_exact(m).map(|x| dot(x, x).sqrt());
            return Some(Orthogonal {
                unit,
                lengths: lengths.collect(),
                columns,
                vectors,
            });
        }
    }
    None
}

pub(super) fn right_singular(a: &[f64], m: usize, n: usize) -> Option<Basis> {
    let o = orthogonal(a, m, n)?;
    let values = o.lengths.iter().map(|v| v * o.unit).collect::<Vec<_>>();
    let mut basis = sorted(&values, &o.vectors, -1.);
    basis.values.truncate(m.min(n));
    Some(basis)
}

/// The shortest solution. Singular values within rcond of the largest
/// count as zero.
pub(super) fn least_squares(a: &[f64], rhs: &[f64], n: usize, rcond: f64) -> Option<Vec<f64>> {
    let m = rhs.len();
    let o = orthogonal(a, m, n)?;
    let least = rcond * o.lengths.iter().copied().fold(0., f64::max);
    let mut x = vec![0.; n];
    let parts = o.columns.chunks_exact(m).zip(o.vectors.chunks_exact(n));
    for ((column, vector), &length) in parts.zip(&o.lengths) {
        if length > least {
            let share = dot(column, rhs) / length / length / o.unit;
            x.iter_mut().zip(vector).for_each(|(x, v)| *x += share * v);
        }
    }
    x.iter().all(|v| v.is_finite()).then_some(x)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn close(x: &[f64], y: &[f64]) -> bool {
        x.len() == y.len() && x.iter().zip(y).all(|(a, b)| (a - b).abs() < 1e-12)
    }

    #[test]
    fn rotations_reproduce_the_matrix_and_its_null_space() {
        let n = 7;
        let at = |i: usize, j: usize| ((3 * i + 5 * j + i * j) as f64).sin();
        let a = (0..n * n).map(|k| at(k / n, k % n) + at(k % n, k / n));
        let a = a.collect::<Vec<_>>();
        let b = symmetric(a.clone(), n).unwrap();
        assert!(b.values.is_sorted());
        for (value, v) in b.values.iter().zip(b.vectors.chunks_exact(n)) {
            let image = a.chunks_exact(n).map(|row| dot(row, v)).collect::<Vec<_>>();
            let scaled = v.iter().map(|x| x * value).collect::<Vec<_>>();
            assert!(close(&image, &scaled));
        }
        // Three rows, the last a sum of the others, in huge units.
        let mut wide = a[..2 * n].iter().map(|v| v * 1e200).collect::<Vec<_>>();
        wide.extend((0..n).map(|j| (a[j] + a[n + j]) * 1e200));
        let b = right_singular(&wide, 3, n).unwrap();
        assert!(b.values.len() == 3 && b.values[2] < 1e-14 * b.values[0]);
        for (k, v) in b.vectors.chunks_exact(n).enumerate() {
            let images = wide.chunks_exact(n).map(|row| dot(row, v) / 1e200);
            assert!(k < 2 || images.fold(0., |m: f64, x| m.max(x.abs())) < 1e-13);
            for (l, w) in b.vectors.chunks_exact(n).enumerate() {
                assert!((dot(v, w) - f64::from(k == l)).abs() < 1e-13);
            }
        }
    }

    #[test]
    fn the_shortest_solution_ignores_dependent_columns() {
        let x = least_squares(&[1., 1., 2., 2.], &[2., 4.], 2, 1e-15).unwrap();
        assert!(close(&x, &[1., 1.]));
        let x = least_squares(&[1., 0., 1.], &[6.], 3, 1e-15).unwrap();
        assert!(close(&x, &[3., 0., 3.]));
        let x = least_squares(&[0.; 4], &[1., 1.], 2, 1e-15).unwrap();
        assert_eq!(x, [0.; 2]);
        let b = symmetric(vec![2., 1., 1., 2.], 2).unwrap();
        assert!(close(&b.values, &[1., 3.]));
        assert!(symmetric(vec![0.; 401 * 401], 401).is_none());
    }
}
