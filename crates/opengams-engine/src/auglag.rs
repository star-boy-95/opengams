//! Built-in Powell–Hestenes–Rockafellar solver for continuous nonlinear
//! models. The inner solver works only with box constraints.
mod box_search;
use crate::generate::Column;
use std::time::Instant;

struct Clock {
    started: Instant,
    seconds: f64,
}

impl Clock {
    fn expired(&self) -> bool {
        self.started.elapsed().as_secs_f64() >= self.seconds
    }
}

struct Bounds<'a> {
    cols: &'a [Column],
    free: Vec<usize>,
}

impl<'a> Bounds<'a> {
    fn new(cols: &'a [Column], eliminated: bool) -> Self {
        let free = cols
            .iter()
            .enumerate()
            .filter_map(|(j, v)| (v.lo < v.up && !(eliminated && j == 0)).then_some(j))
            .collect();
        Self { cols, free }
    }
}

struct Value {
    f: f64,
    g: Vec<f64>,
}

impl Value {
    fn finite(&self) -> bool {
        self.f.is_finite() && self.g.iter().all(|v| v.is_finite())
    }
}
