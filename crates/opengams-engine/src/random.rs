//! Per-job MT19937 with the same integer seeding, float construction
//! and rejection sampling as the reference. Solver restarts use a
//! separate stream so they never consume draws from the model.
use crate::error::{Diagnostic, Result};
const N: usize = 624;
const M: usize = 397;
#[derive(Debug)]
pub struct Generator {
    words: [u32; N],
    pos: usize,
    normal: Option<f64>,
    /// Draws made by this generator.
    pub(crate) draws: u64,
}

/// A place in a stream.
#[derive(Debug, Default, serde::Serialize, serde::Deserialize)]
pub(crate) struct Place {
    words: Vec<u32>,
    pos: usize,
    normal: Option<f64>,
}

impl Generator {
    pub(crate) fn place(&self) -> Place {
        Place {
            words: self.words.to_vec(),
            pos: self.pos,
            normal: self.normal,
        }
    }
    pub(crate) fn at(place: &Place) -> Option<Self> {
        Some(Self {
            words: place.words.as_slice().try_into().ok()?,
            pos: (place.pos <= N).then_some(place.pos)?,
            normal: place.normal,
            draws: 0,
        })
    }
    pub fn new(seed: u64) -> Self {
        let keys = [seed as u32, (seed >> 32) as u32];
        let count = if keys[1] != 0 { 2 } else { 1 };
        let mut a = [0u32; N];
        a[0] = 19650218;
        let mix = |v: u32, k: u32| (v ^ (v >> 30)).wrapping_mul(k);
        for i in 1..N {
            a[i] = mix(a[i - 1], 1812433253).wrapping_add(i as u32);
        }
        let mut i = 1;
        for t in 0..(2 * N - 1) {
            let j = t % count;
            a[i] = if t < N {
                (a[i] ^ mix(a[i - 1], 1664525))
                    .wrapping_add(keys[j])
                    .wrapping_add(j as u32)
            } else {
                (a[i] ^ mix(a[i - 1], 1566083941)).wrapping_sub(i as u32)
            };
            i += 1;
            if i == N {
                a[0] = a[N - 1];
                i = 1;
            }
        }
        a[0] = 1 << 31;
        Self {
            words: a,
            pos: N,
            normal: None,
            draws: 0,
        }
    }

    fn word(&mut self) -> u32 {
        if self.pos == N {
            let a = &mut self.words;
            for k in 0..N {
                let bits = (a[k] & 0x80000000) | (a[(k + 1) % N] & 0x7fffffff);
                a[k] = a[(k + M) % N] ^ (bits >> 1) ^ if bits & 1 == 1 { 0x9908b0df } else { 0 };
            }
            self.pos = 0;
        }
        let mut x = self.words[self.pos];
        self.pos += 1;
        x ^= x >> 11;
        x ^= (x << 7) & 0x9d2c5680;
        x ^= (x << 15) & 0xefc60000;
        x ^ (x >> 18)
    }

    pub fn unit(&mut self) -> f64 {
        let a = (self.word() >> 5) as u64;
        let b = (self.word() >> 6) as u64;
        ((a << 26) | b) as f64 / (1u64 << 53) as f64
    }

    pub fn below(&mut self, n: u64) -> Option<u64> {
        if n == 0 {
            return None;
        }
        let bits = 64 - n.leading_zeros();
        loop {
            let value = if bits <= 32 {
                u64::from(self.word() >> (32 - bits))
            } else {
                u64::from(self.word()) | (u64::from(self.word() >> (64 - bits)) << 32)
            };
            if value < n {
                return Some(value);
            }
        }
    }

    fn standard_normal(&mut self) -> f64 {
        if let Some(v) = self.normal.take() {
            return v;
        }
        let angle = self.unit() * std::f64::consts::TAU;
        let length = (-2. * (1. - self.unit()).ln()).sqrt();
        self.normal = Some(angle.sin() * length);
        angle.cos() * length
    }

    pub fn draw(&mut self, name: &str, args: &[f64], line: usize) -> Result<f64> {
        self.draws += 1;
        if let Some(count) = arity(name)
            && args.len() != count
        {
            return Err(Diagnostic::eval(
                line,
                format!("{name}() expects {count} argument(s), got {}", args.len()),
            ));
        }
        match (name, args) {
            ("uniform", &[a, b]) => Ok(a + (b - a) * self.unit()),
            ("uniformint", &[a, b]) => {
                if !(a.abs() < i64::MAX as f64 && b.abs() < i64::MAX as f64) {
                    return Err(Diagnostic::gap(
                        line,
                        "uniformInt bounds outside integer range",
                    ));
                }
                let (lo, hi) = (a.ceil() as i128, b.floor() as i128);
                let value = u64::try_from(hi - lo + 1)
                    .ok()
                    .and_then(|n| self.below(n))
                    .ok_or_else(|| Diagnostic::eval(line, "Empty uniformInt range"))?;
                Ok((lo + value as i128) as f64)
            }
            ("normal", &[a, b]) => Ok(a + b * self.standard_normal()),
            ("randtriangle", &[mut a, m, mut b]) => {
                let mut u = self.unit();
                if a == b {
                    return Ok(a);
                }
                let mut c = (m - a) / (b - a);
                if u > c {
                    u = 1. - u;
                    c = 1. - c;
                    std::mem::swap(&mut a, &mut b);
                }
                Ok(a + (b - a) * (u * c).sqrt())
            }
            _ => Err(Diagnostic::gap(line, "unknown distribution")),
        }
    }
}

pub fn distribution(name: &str) -> bool {
    arity(name).is_some()
}

pub fn arity(name: &str) -> Option<usize> {
    match name {
        "uniform" | "uniformint" | "normal" => Some(2),
        "randtriangle" => Some(3),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, run};
    #[test]
    fn seeded_draws_and_rejections() {
        for (seed, a, b, expected) in [
            (
                0,
                0.8444218515250481,
                0.7579544029403025,
                [1, 0, 1, 2, 1, 1],
            ),
            (
                3141,
                0.3671508232783861,
                0.21565873891392207,
                [1, 0, 2, 0, 1, 1],
            ),
            (
                35184372088833,
                0.5802501435322736,
                0.5760990199069322,
                [1, 1, 0, 0, 1, 2],
            ),
        ] {
            let mut rng = Generator::new(seed);
            assert_eq!((rng.unit(), rng.unit()), (a, b));
            assert_eq!(expected.map(|_| rng.below(3).unwrap()), expected);
        }
    }

    #[test]
    fn runtime_seed_resets_the_normal_cache() {
        let src = "scalar a,b,c,d,e; a=uniform(2,3); b=normal(0,1); c=uniformint(1,4); d=randtriangle(0,1,2); execseed=3141; a=uniform(2,3); e=normal(0,1);";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        for (name, value) in [
            ("a", 2.367150823278386),
            ("b", 0.23601964119009586),
            ("c", 1.),
            ("d", 1.2263295408102786),
            ("e", 0.23601964119009586),
        ] {
            assert_eq!(
                out["state"]["params"][name]["records"][0][1], value,
                "{out}"
            );
        }
    }
}
