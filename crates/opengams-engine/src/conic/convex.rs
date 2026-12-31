//! Prove a quadratic form positive semidefinite and factor it. Every
//! coupled block is scaled by powers of two before it becomes a matrix of
//! doubles, so that tiny coefficients keep all their digits.
use super::quadratic::{Pairs, hessian};
use super::refused;
use crate::clock::Instant;
use crate::error::{Diagnostic, Result};
use crate::proof::curvature;
use crate::rational::Q;
use num_traits::{One, Signed, ToPrimitive};
use std::collections::BTreeMap;

type Factor = Vec<(usize, f64)>;

struct Block {
    columns: Vec<usize>,
    /// Column k of the matrix is scaled by 2^-shift(k).
    shifts: Vec<i32>,
    matrix: Vec<f64>,
}

fn nonconvex(label: &str) -> Diagnostic {
    refused(format!(
        "Clarabel requires convex quadratic forms; {label} is nonconvex (not PSD)"
    ))
}

fn extreme(label: &str) -> Diagnostic {
    refused(format!(
        "Clarabel cannot represent extreme quadratic scaling in {label}"
    ))
}

fn two_to(k: i32) -> Q {
    (Q::one() + Q::one()).pow(k)
}

/// Rows of the Hessian that hang together, scaled to a diagonal near one.
fn blocks(pairs: &Pairs, label: &str) -> Result<Vec<Block>> {
    let rows = hessian(pairs);
    let mut shift = BTreeMap::new();
    for (&i, row) in &rows {
        let Some(d) = row.get(&i).filter(|d| d.is_positive()) else {
            return Err(nonconvex(label));
        };
        let bits = d.numer().bits() as i64 - d.denom().bits() as i64;
        shift.insert(i, (bits.div_euclid(2)) as i32);
    }
    let mut out = Vec::new();
    let mut seen = std::collections::BTreeSet::new();
    for &start in rows.keys() {
        if !seen.insert(start) {
            continue;
        }
        let mut columns = vec![start];
        let mut next = 0;
        while let Some(&i) = columns.get(next) {
            next += 1;
            for &j in rows[&i].keys() {
                if seen.insert(j) {
                    columns.push(j);
                }
            }
        }
        columns.sort_unstable();
        let n = columns.len();
        if n > 5000 {
            return Err(refused(format!(
                "Clarabel requires proven convex quadratic forms; {label} has a coupled block of {n} variables"
            )));
        }
        let mut matrix = vec![0.; n * n];
        for (a, i) in columns.iter().enumerate() {
            for (j, c) in &rows[i] {
                let b = columns.binary_search(j).map_err(|_| extreme(label))?;
                matrix[a * n + b] = (c * two_to(-shift[i] - shift[j]))
                    .to_f64()
                    .filter(|v| v.is_finite())
                    .ok_or_else(|| extreme(label))?;
            }
        }
        out.push(Block {
            shifts: columns.iter().map(|j| shift[j]).collect(),
            columns,
            matrix,
        });
    }
    Ok(out)
}

enum Definite {
    Yes,
    No,
    Open,
}

/// Elimination in doubles, with a margin above all its rounding errors.
fn definite(b: &Block) -> Definite {
    let n = b.columns.len();
    let margin = 1e-14 * (n * n) as f64;
    let mut m = b.matrix.clone();
    for k in 0..n {
        let pivot = m[k * n + k] - margin;
        if !pivot.is_finite() || pivot <= 0. {
            return if pivot < -1e-6 {
                Definite::No
            } else {
                Definite::Open
            };
        }
        let (head, tail) = m.split_at_mut((k + 1) * n);
        let above = &head[k * n..];
        for (i, row) in (k + 1..n).zip(tail.chunks_exact_mut(n)) {
            let factor = above[i] / pivot;
            if factor != 0. {
                for (a, b) in row[i..].iter_mut().zip(&above[i..]) {
                    *a -= factor * b;
                }
            }
        }
    }
    Definite::Yes
}

fn proven(pairs: &Pairs, label: &str, until: Instant) -> Result<Vec<Block>> {
    let blocks = blocks(pairs, label)?;
    for b in &blocks {
        match definite(b) {
            Definite::Yes => continue,
            Definite::No => return Err(nonconvex(label)),
            Definite::Open => {}
        }
        // Exact elimination decides a singular or nearly singular block.
        let entries = pairs
            .iter()
            .filter(|([i, _], _)| b.columns.binary_search(i).is_ok())
            .map(|(&[i, j], c)| ([i, j], if i == j { c + c } else { c.clone() }));
        if !curvature::nonnegative(entries, || Instant::now() >= until) {
            return Err(if Instant::now() >= until {
                refused(format!(
                    "Clarabel requires proven convex quadratic forms; exact PSD proof timed out on {label}"
                ))
            } else {
                nonconvex(label)
            });
        }
    }
    Ok(blocks)
}

pub(super) fn prove(pairs: &Pairs, label: &str, until: Instant) -> Result<()> {
    proven(pairs, label, until).map(|_| ())
}

/// Rows F with F'F equal to the Hessian, by pivoted elimination.
pub(super) fn factor(pairs: &Pairs, label: &str, until: Instant) -> Result<Vec<Factor>> {
    let mut out = Vec::new();
    for b in proven(pairs, label, until)? {
        let n = b.columns.len();
        let mut m = b.matrix;
        let mut open: Vec<_> = (0..n).collect();
        let largest = (0..n).map(|k| m[k * n + k]).fold(0., f64::max);
        while let Some(at) = (0..open.len()).max_by(|&a, &b| {
            let d = |k: usize| m[open[k] * n + open[k]];
            d(a).total_cmp(&d(b)).then(b.cmp(&a))
        }) {
            let k = open.swap_remove(at);
            let pivot = m[k * n + k];
            if pivot <= 1e-13 * largest {
                break;
            }
            let root = pivot.sqrt();
            let mut row = vec![(k, root)];
            row.extend(open.iter().filter_map(|&j| {
                let v = m[k * n + j] / root;
                (v != 0.).then_some((j, v))
            }));
            for &(i, a) in &row[1..] {
                for &(j, c) in &row[1..] {
                    m[i * n + j] -= a * c;
                }
            }
            let unscaled = row
                .into_iter()
                .map(|(j, v)| {
                    let v = v * 2f64.powi(b.shifts[j]);
                    v.is_finite().then_some((b.columns[j], v))
                })
                .collect::<Option<Factor>>()
                .ok_or_else(|| extreme(label))?;
            if unscaled[0].1 == 0. {
                return Err(extreme(label));
            }
            out.push(unscaled);
        }
    }
    Ok(out)
}
