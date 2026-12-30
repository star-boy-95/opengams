//! Equilibration in the units used by the reference HiGHS backend. A
//! discrete column always keeps unit scale, even at extreme magnitudes.
use crate::generate::Problem;

pub struct Scales {
    pub rows: Vec<f64>,
    pub cols: Vec<f64>,
    pub shift: Option<(usize, f64)>,
}

pub fn needs_builtin(p: &Problem) -> bool {
    if p.cols.len() > 250 || p.rows.len() > 250 && (p.cols.len() > 50 || p.rows.len() > 1000) {
        return false;
    }
    let mut lo = f64::INFINITY;
    let mut hi = 0.0_f64;
    let mut rhs = 0.0_f64;
    for r in &p.rows {
        rhs = rhs.max(r.rhs.abs());
        if let Some(a) = &r.affine {
            for x in a.terms.values() {
                lo = lo.min(x.abs());
                hi = hi.max(x.abs());
            }
        }
    }
    lo < 1e-7
        || hi / lo >= 0.999e7
        || rhs > 1e8
        || rhs / lo >= 1e9
        || p.cols.iter().any(|v| {
            [v.lo, v.up]
                .iter()
                .any(|b| b.is_finite() && *b != 0.0 && !(1e-7..=1e8).contains(&b.abs()))
        })
}

fn magnitude((lo, up): (f64, f64)) -> f64 {
    [lo, up]
        .into_iter()
        .filter(|x| x.is_finite())
        .map(f64::abs)
        .fold(0.0, f64::max)
}

pub fn equilibrate(p: &Problem, bounds: &[(f64, f64)]) -> Scales {
    let mut rows = vec![1.0; p.rows.len()];
    let mut cols = vec![1.0; p.cols.len()];
    let mut entries = vec![Vec::<(usize, f64)>::new(); p.cols.len()];
    let mut priority = vec![0; p.cols.len()];
    let mut objective_rows = Vec::new();
    for (i, r) in p.rows.iter().enumerate() {
        if r.sense != "n" && r.affine.as_ref().is_some_and(|a| a.terms.contains_key(&0)) {
            objective_rows.push(i);
        }
    }
    let obj = match objective_rows.as_slice() {
        &[i] if !p.cols[0].integer
            && bounds[0] == (f64::NEG_INFINITY, f64::INFINITY)
            && p.rows[i].sense == "e" =>
        {
            Some(i)
        }
        _ => None,
    };
    let shift = obj.and_then(|i| {
        let a = p.rows[i].affine.as_ref()?.terms.get(&0)?;
        let offset = p.rows[i].rhs / a;
        (offset.abs() > 1e4).then_some((i, offset))
    });
    let mins: Vec<_> = bounds.iter().copied().map(magnitude).collect();
    for (j, &norm) in mins.iter().enumerate() {
        if !p.cols[j].integer && norm > 0.0 && !(1e-4..=1e4).contains(&norm) {
            cols[j] = 1.0 / norm;
        }
    }
    let mut active = Vec::new();
    for (i, r) in p.rows.iter().enumerate() {
        let Some(a) = &r.affine else {
            continue;
        };
        if r.sense == "n" || a.terms.is_empty() {
            continue;
        }
        active.push((i, &a.terms));
        if a.terms.len() == 1
            && let Some((&j, &v)) = a.terms.first_key_value()
        {
            if Some(i) != obj {
                rows[i] = v.abs();
            }
            if r.rhs == 0.0
                && bounds[j].0 >= 0.0
                && (r.sense == "g" && v > 0.0 || r.sense == "l" && v < 0.0)
            {
                continue;
            }
        }
        let rank = if Some(i) == obj {
            1
        } else if a.terms.len() == 1 {
            2
        } else {
            3
        };
        for (&j, &value) in &a.terms {
            if priority[j] < rank {
                entries[j].clear();
                priority[j] = rank;
            }
            if priority[j] == rank {
                entries[j].push((i, value.abs()));
            }
        }
    }
    let update = |rows: &mut [f64], cols: &[f64]| {
        for &(i, terms) in &active {
            let max = terms
                .iter()
                .map(|(&j, x)| x.abs() / (rows[i] * cols[j]))
                .fold(0.0, f64::max);
            if max > 0.0 {
                rows[i] *= max;
            }
        }
    };
    for _ in 0..4 {
        for j in 1..cols.len() {
            if p.cols[j].integer {
                continue;
            }
            let cs = cols[j];
            let lambda = entries[j]
                .iter()
                .map(|&(i, a)| a / (rows[i] * cs))
                .fold(0.0, f64::max);
            if lambda > 0.0 {
                let norm = mins[j];
                let mut next = cs * lambda;
                if norm > 0.0 {
                    if norm * next > 1e11 {
                        next = 1e11 / norm;
                    } else if norm * next < 1e-8 {
                        next = 1e-8 / norm;
                    }
                }
                cols[j] = next;
            }
        }
        update(&mut rows, &cols);
    }
    if let Some(i) = obj
        && let Some(a) = &p.rows[i].affine
    {
        let other = a
            .terms
            .iter()
            .filter(|(j, _)| **j != 0)
            .map(|(&j, x)| x.abs() / cols[j])
            .fold(0.0, f64::max);
        if other > 0.0 {
            cols[0] = a.terms[&0].abs() / other;
        }
    }
    update(&mut rows, &cols);
    let minimum = |rs: &[f64], cs: &[f64]| {
        let mut min = f64::INFINITY;
        for &(i, terms) in &active {
            for (&j, x) in terms {
                min = min.min(x.abs() / (rs[i] * cs[j]));
            }
        }
        min
    };
    let min = minimum(&rows, &cols);
    if min < 1e-11 || !rows.iter().chain(&cols).all(|x| x.is_finite() && *x > 0.0) {
        let mut one = vec![1.0; rows.len()];
        let unit = vec![1.0; cols.len()];
        let raw = minimum(&one, &unit);
        for &(i, terms) in &active {
            one[i] = terms.values().map(|v| v.abs()).fold(0.0, f64::max);
        }
        let row = minimum(&one, &unit);
        if row > min && row >= 1e-11 {
            rows = one;
            cols = unit;
        } else if raw > min || min.is_nan() {
            rows.fill(1.0);
            cols = unit;
        }
    }
    Scales { rows, cols, shift }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::generate::Column;
    #[test]
    fn exact_bound_threshold() {
        let mut p = Problem::default();
        p.cols.push(Column {
            name: "x".into(),
            key: vec![],
            lo: 0.0,
            up: 1e-7,
            initial: 0.0,
            integer: false,
        });
        assert!(!needs_builtin(&p));
        p.cols[0].up = 1e-8;
        assert!(needs_builtin(&p));
        p.cols[0].integer = true;
        assert_eq!(equilibrate(&p, &[(0.0, 1e-8)]).cols, [1.0]);
    }
}
