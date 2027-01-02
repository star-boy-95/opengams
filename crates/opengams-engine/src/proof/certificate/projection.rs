//! A short exact check for small mixed integer models. Intersect the
//! original rows with a strict objective improvement. Eliminate continuous
//! variables by Fourier–Motzkin, then test the finite integer slices. Only
//! exhaustion of every slice certifies the incumbent.
use super::{Certificate, Line, Q, Range};
use crate::clock::Instant;
use num_bigint::BigInt;
use num_integer::Integer;
use num_traits::{One, Signed, ToPrimitive, Zero};

const MAX_ROWS: usize = 256;
const MAX_SLICES: usize = 10_000;
const MAX_BITS: u64 = 4096;

/// a*x <= b, or a*x < b. Clearing denominators is exact even when some
/// coordinates are continuous. Strictness is retained until all are integral.
#[derive(Clone)]
struct Row {
    a: Vec<BigInt>,
    b: BigInt,
    strict: bool,
}

impl Row {
    fn new(n: usize, terms: &Line, rhs: &Q, strict: bool) -> Option<Self> {
        let mut d = rhs.denom();
        for v in terms.values() {
            d = d.lcm(&v.denom());
            if d.bits() > MAX_BITS {
                return None;
            }
        }
        let scaled = |v: &Q| {
            let z = v.numer() * (&d / v.denom());
            (z.bits() <= MAX_BITS).then_some(z)
        };
        let mut a = vec![BigInt::zero(); n];
        for (&j, v) in terms {
            *a.get_mut(j)? = scaled(v)?;
        }
        Some(Self {
            a,
            b: scaled(rhs)?,
            strict,
        })
    }

    fn reversed(mut self) -> Self {
        self.b = -self.b;
        for v in &mut self.a {
            *v = -&*v;
        }
        self
    }

    /// Positive multipliers preserve both inequality directions and the
    /// strict cut. The shared column cancels exactly.
    fn combine(&self, lower: &Self, j: usize) -> Option<Self> {
        let gcd = self.a[j].gcd(&lower.a[j]);
        let m = -&lower.a[j] / &gcd;
        let n = &self.a[j] / gcd;
        let sum = |x: &BigInt, y: &BigInt| {
            let z = &m * x + &n * y;
            (z.bits() <= MAX_BITS).then_some(z)
        };
        let a = self
            .a
            .iter()
            .zip(&lower.a)
            .map(|(x, y)| sum(x, y))
            .collect::<Option<_>>()?;
        Some(Self {
            a,
            b: sum(&self.b, &lower.b)?,
            strict: self.strict || lower.strict,
        })
    }
}

/// Project out the column with the fewest pairs first. When all constraints
/// are one-sided, a free choice in the other direction satisfies them.
fn project(mut rows: Vec<Row>, mut columns: Vec<usize>, deadline: Instant) -> Option<Vec<Row>> {
    while !columns.is_empty() {
        let (&j, pairs) = columns
            .iter()
            .map(|j| {
                let pos = rows.iter().filter(|r| r.a[*j].is_positive()).count();
                let neg = rows.iter().filter(|r| r.a[*j].is_negative()).count();
                (j, pos * neg)
            })
            .min_by_key(|(_, count)| *count)?;
        columns.retain(|&col| col != j);
        let mut lower = Vec::new();
        let mut upper = Vec::new();
        let mut rest = Vec::new();
        for r in rows {
            if r.a[j].is_positive() {
                upper.push(r);
            } else if r.a[j].is_negative() {
                lower.push(r);
            } else {
                rest.push(r);
            }
        }
        if rest.len() + pairs > MAX_ROWS {
            return None;
        }
        for u in &upper {
            if Instant::now() >= deadline {
                return None;
            }
            for l in &lower {
                rest.push(u.combine(l, j)?);
            }
        }
        rows = rest;
    }
    for r in &mut rows {
        if r.strict {
            r.b -= 1;
        }
    }
    Some(rows)
}

struct Domain {
    col: usize,
    lo: i64,
    hi: i64,
}

/// All but the widest integer range are fixed in a slice. Intersect the
/// remaining one-dimensional inequalities using signed floor and ceiling.
fn excluded(rows: &[Row], fixed: &[(usize, i64)], last: &Domain) -> bool {
    let mut lo = BigInt::from(last.lo);
    let mut hi = BigInt::from(last.hi);
    for row in rows {
        let mut rhs = row.b.clone();
        for &(j, v) in fixed {
            rhs -= &row.a[j] * v;
        }
        let a = &row.a[last.col];
        if a.is_positive() {
            hi = hi.min(rhs.div_floor(a));
        } else if a.is_negative() {
            lo = lo.max(rhs.div_ceil(a));
        } else if rhs.is_negative() {
            return true;
        }
        if lo > hi {
            return true;
        }
    }
    false
}

impl Certificate {
    pub(super) fn excludes_improvement(
        &self,
        x: &[Q],
        bounds: &[Range],
        deadline: Instant,
    ) -> Option<()> {
        if !self.feasible(x) {
            return None;
        }
        self.excludes_below(Some(&(&self.sign * x.first()?)), bounds, deadline)
    }

    /// Exclude all points strictly below a signed bound, or all feasible
    /// points if no bound was supplied. The bound can come from an outer
    /// relaxation, so no putative primal point is required.
    pub(super) fn excludes_below(
        &self,
        target: Option<&Q>,
        bounds: &[Range],
        deadline: Instant,
    ) -> Option<()> {
        let n = self.bounds.len();
        if n > 12 || self.rows.len() > 96 || bounds.len() != n {
            return None;
        }
        let mut ints = Vec::new();
        let mut continuous = Vec::new();
        let mut rows = Vec::new();
        if let Some(target) = target {
            rows.push(Row::new(
                n,
                &Line::from([(0, self.sign.clone())]),
                target,
                true,
            )?);
        }
        for (j, r) in bounds.iter().enumerate() {
            if r.integer {
                let lo = r.lower.as_ref()?.ceil().to_integer().to_i64()?;
                let hi = r.upper.as_ref()?.floor().to_integer().to_i64()?;
                if lo > hi {
                    return None;
                }
                ints.push(Domain { col: j, lo, hi });
            } else {
                continuous.push(j);
                let terms = Line::from([(j, Q::one())]);
                if let Some(hi) = &r.upper {
                    rows.push(Row::new(n, &terms, hi, false)?);
                }
                if let Some(lo) = &r.lower {
                    rows.push(Row::new(n, &terms, lo, false)?.reversed());
                }
            }
        }
        ints.sort_by_key(|v| v.hi.abs_diff(v.lo));
        let last = ints.pop();
        let mut slices = 1usize;
        for d in &ints {
            let count = usize::try_from(d.hi.abs_diff(d.lo)).ok()?.checked_add(1)?;
            slices = slices.checked_mul(count)?;
            if slices > MAX_SLICES {
                return None;
            }
        }
        for cut in &self.rows {
            if cut.sense == "n" {
                continue;
            }
            let r = Row::new(n, &cut.form.coefficients, &(-&cut.form.offset), false)?;
            match cut.sense {
                "e" => {
                    rows.push(r.clone());
                    rows.push(r.reversed());
                }
                "l" => rows.push(r),
                "g" => rows.push(r.reversed()),
                _ => return None,
            }
        }
        let rows = project(rows, continuous, deadline)?;
        let Some(last) = last else {
            // All columns have been eliminated. A negative RHS means
            // the remaining constant inequality is impossible.
            return rows.iter().any(|r| r.b.is_negative()).then_some(());
        };
        let mut fixed: Vec<_> = ints.iter().map(|d| (d.col, d.lo)).collect();
        for _ in 0..slices {
            if Instant::now() >= deadline || !excluded(&rows, &fixed, &last) {
                return None;
            }
            for ((_, v), d) in fixed.iter_mut().zip(&ints) {
                if *v < d.hi {
                    *v += 1;
                    break;
                }
                *v = d.lo;
            }
        }
        Some(())
    }
}

#[cfg(test)]
mod tests {
    use super::super::{Cut, Exact};
    use super::*;
    use std::time::Duration;

    fn q(v: i64) -> Q {
        Q::from_integer(v.into())
    }

    fn row(sense: &'static str, offset: i64, entries: &[(usize, i64)]) -> Cut {
        Cut {
            sense,
            form: Exact {
                offset: q(offset),
                coefficients: entries.iter().map(|&(i, a)| (i, q(a))).collect(),
            },
        }
    }

    #[test]
    fn exact_slices_agree_with_every_point_in_a_small_integer_box() {
        // t = 2*i - j. The objective above i and j is the larger of
        // (1+t)/3 and (2-t)/5, so both faces include fractional values.
        let integer = Range {
            lower: Some(q(-2)),
            upper: Some(q(2)),
            integer: true,
        };
        let mut cert = Certificate {
            rows: vec![
                row("e", 0, &[(1, 1), (2, -2), (3, 1)]),
                row("g", -1, &[(0, 3), (1, -1)]),
                row("l", 2, &[(0, -5), (1, -1)]),
            ],
            bounds: vec![Range::default(), Range::default(), integer.clone(), integer],
            sign: Q::one(),
            strict: true,
            tolerance: Q::zero(),
            excess: Q::zero(),
            unit: None,
            small_problem: true,
        };
        let mut points = Vec::new();
        for i in -2..=2 {
            for j in -2..=2 {
                let t = 2 * i - j;
                let z = (q(1 + t) / q(3)).max(q(2 - t) / q(5));
                points.push(vec![z, q(t), q(i), q(j)]);
            }
        }
        let best = points.iter().map(|p| p[0].clone()).min().unwrap();
        for p in &points {
            assert!(cert.feasible(p));
            let deadline = Instant::now() + Duration::from_secs(1);
            let proven = cert
                .excludes_improvement(p, &cert.bounds, deadline)
                .is_some();
            assert_eq!(proven, p[0] == best, "{p:?}");
        }
        let candidate = points.iter().find(|p| p[0] == best).unwrap();
        assert!(
            cert.excludes_improvement(candidate, &cert.bounds, Instant::now())
                .is_none()
        );
        cert.sign = -Q::one();
        // Maximization is unbounded, hence a one-sided projection must
        // not turn a finite candidate into an optimum.
        assert!(
            cert.excludes_improvement(
                candidate,
                &cert.bounds,
                Instant::now() + Duration::from_secs(1)
            )
            .is_none()
        );
    }

    #[test]
    fn an_interrupted_or_oversized_proof_leaves_the_relaxation_bound_open() {
        use super::super::IntegerVerdict;
        use crate::generate::Problem;
        let mut cert = Certificate {
            rows: vec![row("g", -1, &[(0, 2)])],
            bounds: vec![Range {
                lower: Some(q(0)),
                upper: Some(q(10)),
                integer: true,
            }],
            sign: Q::one(),
            strict: true,
            tolerance: Q::zero(),
            excess: Q::zero(),
            unit: None,
            small_problem: true,
        };
        let mut p = Problem::default();
        let relaxation = q(1) / q(2);
        // z >= 1/2 is tight in the continuous relaxation. The only integer
        // attaining the best value is 1. Use the same candidate throughout.
        let check = |cert: &Certificate, p: &Problem, x: &[Q]| {
            cert.integer_verdict(
                p,
                (x, &cert.bounds),
                false,
                |_| Some(relaxation.clone()),
                |_, _| None,
                |_, _| None,
            )
        };
        assert!(matches!(
            check(&cert, &p, &[q(1)]),
            Some(IntegerVerdict::Optimal)
        ));
        p.options.insert("nodlim".into(), 1.);
        assert!(
            matches!(check(&cert, &p, &[q(1)]), Some(IntegerVerdict::Open(Some(v))) if v == relaxation)
        );
        p.options.clear();
        p.options.insert("reslim".into(), 0.);
        assert!(
            matches!(check(&cert, &p, &[q(1)]), Some(IntegerVerdict::Open(Some(v))) if v == relaxation)
        );
        p.options.clear();
        let huge = Range {
            lower: Some(q(i64::MIN)),
            upper: Some(q(i64::MAX)),
            integer: true,
        };
        cert.bounds.extend([huge.clone(), huge]);
        assert!(
            matches!(check(&cert, &p, &[q(1),q(0),q(0)]), Some(IntegerVerdict::Open(Some(v))) if v == relaxation)
        );
    }

    #[test]
    fn tiny_improvement_survives_elimination_and_signed_integer_division() {
        let scale = q(10).pow(40);
        let mut link = row("e", 0, &[(0, 1), (1, -1)]);
        link.form.coefficients.insert(0, scale.clone());
        let cert = Certificate {
            rows: vec![link],
            bounds: vec![
                Range::default(),
                Range {
                    lower: Some(q(-3)),
                    upper: Some(q(-1)),
                    integer: true,
                },
            ],
            sign: -Q::one(),
            strict: true,
            tolerance: Q::zero(),
            excess: Q::zero(),
            unit: None,
            small_problem: true,
        };
        for i in [-3, -2, -1] {
            let x = [q(i) / &scale, q(i)];
            let result = cert.excludes_improvement(
                &x,
                &cert.bounds,
                Instant::now() + Duration::from_secs(1),
            );
            assert_eq!(result.is_some(), i == -1);
        }
    }
}
