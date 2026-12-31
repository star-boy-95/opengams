//! Minimal HiGHS 1.x C ABI. The build checks that HighsInt is a 32-bit int.
use crate::{Candidate, Limits, Linear, Result};
use std::ffi::{CStr, c_char, c_void};
use std::ptr::NonNull;

type Ptr = *mut c_void;
unsafe extern "C" {
    fn Highs_create() -> Ptr;
    fn Highs_destroy(h: Ptr);
    fn Highs_setBoolOptionValue(h: Ptr, k: *const c_char, v: i32) -> i32;
    fn Highs_setIntOptionValue(h: Ptr, k: *const c_char, v: i32) -> i32;
    fn Highs_setDoubleOptionValue(h: Ptr, k: *const c_char, v: f64) -> i32;
    fn Highs_setStringOptionValue(h: Ptr, k: *const c_char, v: *const c_char) -> i32;
    fn Highs_passMip(
        h: Ptr,
        n: i32,
        m: i32,
        nnz: i32,
        format: i32,
        sense: i32,
        offset: f64,
        cost: *const f64,
        lo: *const f64,
        up: *const f64,
        rlo: *const f64,
        rup: *const f64,
        start: *const i32,
        index: *const i32,
        value: *const f64,
        integer: *const i32,
    ) -> i32;
    fn Highs_changeColsBoundsByRange(
        h: Ptr,
        from: i32,
        to: i32,
        lo: *const f64,
        up: *const f64,
    ) -> i32;
    fn Highs_run(h: Ptr) -> i32;
    #[cfg(has_highs_thread_scheduler)]
    fn Highs_resetThreadScheduler(blocking: i32);
    fn Highs_getModelStatus(h: Ptr) -> i32;
    fn Highs_getObjectiveValue(h: Ptr) -> f64;
    fn Highs_getSolution(h: Ptr, x: *mut f64, rc: *mut f64, level: *mut f64, dual: *mut f64)
    -> i32;
    fn Highs_getDoubleInfoValue(h: Ptr, k: *const c_char, v: *mut f64) -> i32;
    fn Highs_getIntInfoValue(h: Ptr, k: *const c_char, v: *mut i32) -> i32;
    fn Highs_getInt64InfoValue(h: Ptr, k: *const c_char, v: *mut i64) -> i32;
}

struct Instance(NonNull<c_void>);
impl Drop for Instance {
    fn drop(&mut self) {
        // SAFETY: exactly one Instance owns this non-null Highs_create result.
        unsafe { Highs_destroy(self.0.as_ptr()) }
    }
}
fn ok(status: i32) -> Result<()> {
    if status < 0 {
        Err("HiGHS rejected a call")
    } else {
        Ok(())
    }
}

/// Rust's pointer to an empty slice is dangling. Pass C a null instead.
fn input<T>(values: &[T]) -> *const T {
    if values.is_empty() {
        std::ptr::null()
    } else {
        values.as_ptr()
    }
}
fn output<T>(values: &mut [T]) -> *mut T {
    if values.is_empty() {
        std::ptr::null_mut()
    } else {
        values.as_mut_ptr()
    }
}

/// The bit of the rule "aggregator" in the option `presolve_rule_off`.
const AGGREGATOR: i32 = 1 << 12;
/// Entries that this rule may change before it takes about five seconds.
const SLOW: usize = 30_000_000;
/// Fewer entries in a row are never slow.
const LONG: usize = 100;
/// The rule stops at blocks with more gaps, because they would fill in.
const GAPS: usize = 8;

/// Whether rows with nearly the same columns, as in a complete input-output
/// table, form blocks so large that the aggregator takes minutes. It
/// replaces one row after the other in all others, and looks at the clock
/// only every 1024 replacements. The simplex method needs a second for such
/// a model.
fn has_large_blocks(p: &Linear) -> bool {
    // Every row is compared with the first one of each block. If most rows
    // differ, that would take longer than the solve.
    let mut steps = 10_000_000 + 20 * p.values.len();
    find_large_blocks(p, &mut steps) == Some(true)
}

/// None if the steps do not suffice.
fn find_large_blocks(p: &Linear, steps: &mut usize) -> Option<bool> {
    let row = |i: usize| &p.indices[p.starts[i] as usize..p.starts[i + 1] as usize];
    let mut rows: Vec<_> = (0..p.row_lower.len())
        .filter(|&i| row(i).len() >= LONG)
        .collect();
    // The longest rows make the slowest blocks.
    rows.sort_by_key(|&i| std::cmp::Reverse(row(i).len()));
    let mut work = 0usize;
    let mut marks = vec![usize::MAX; p.cost.len()];
    while let Some(&first) = rows.first() {
        let size = row(first).len();
        *steps = steps.checked_sub(size)?;
        for &j in row(first) {
            marks[j as usize] = first;
        }
        let mut count = 0;
        let mut others = Vec::with_capacity(rows.len());
        for &i in &rows {
            // Its own columns and those that only the first row has.
            let mut own = 0;
            let mut seen = 0;
            for &j in row(i) {
                seen += 1;
                own += usize::from(marks[j as usize] != first);
                if own > GAPS {
                    break;
                }
            }
            *steps = steps.checked_sub(seen)?;
            if own <= GAPS && size + 2 * own <= row(i).len() + GAPS {
                count += 1;
            } else {
                others.push(i);
            }
        }
        rows = others;
        work = work.saturating_add((count * size).saturating_mul(count.min(size)));
        if work >= SLOW {
            return Some(true);
        }
    }
    Some(false)
}

/// Before 1.16 all instances share one scheduler, so they take turns.
#[cfg(not(has_highs_thread_scheduler))]
static TURN: std::sync::Mutex<()> = std::sync::Mutex::new(());

pub(super) fn run(p: &Linear, limits: &Limits) -> Result<Candidate> {
    #[cfg(not(has_highs_thread_scheduler))]
    let _turn = crate::turn::wait(|| TURN.lock()).unwrap_or_else(|e| e.into_inner());
    load(p, limits)?.execute()
}

/// One loaded model. Its next solve starts from the last basis.
pub(super) struct Loaded {
    h: Instance,
    columns: usize,
    rows: usize,
    integer: bool,
}

impl Loaded {
    pub(super) fn new(p: &Linear, limits: &Limits) -> Result<Self> {
        #[cfg(not(has_highs_thread_scheduler))]
        let _turn = crate::turn::wait(|| TURN.lock()).unwrap_or_else(|e| e.into_inner());
        load(p, limits)
    }

    /// The caller has checked the length and the order of the bounds.
    pub(super) fn solve(&mut self, lower: &[f64], upper: &[f64]) -> Result<Candidate> {
        #[cfg(not(has_highs_thread_scheduler))]
        let _turn = crate::turn::wait(|| TURN.lock()).unwrap_or_else(|e| e.into_inner());
        assert!(lower.len() == self.columns && upper.len() == self.columns);
        // SAFETY: the model has this many columns, at least one, and the
        // library copies both arrays.
        unsafe {
            ok(Highs_changeColsBoundsByRange(
                self.h.0.as_ptr(),
                0,
                self.columns as i32 - 1,
                lower.as_ptr(),
                upper.as_ptr(),
            ))?;
        }
        self.execute()
    }
}

fn load(p: &Linear, limits: &Limits) -> Result<Loaded> {
    // SAFETY: constructor takes no pointers. A null result is never passed on.
    let h =
        Instance(NonNull::new(unsafe { Highs_create() }).ok_or("cannot create HiGHS instance")?);
    let ptr = h.0.as_ptr();
    let n = p.cost.len();
    let m = p.row_lower.len();
    let mip = p.integer.contains(&1);
    let requested = limits.threads.unwrap_or(1);
    let threads = if cfg!(has_highs_thread_scheduler) {
        requested
    } else if requested == 0 || requested == 1 {
        1
    } else {
        return Err("selecting HiGHS worker counts requires a per-thread scheduler");
    };
    if threads < 0
        || (threads > 1
            && threads as usize > std::thread::available_parallelism().map_or(1, |n| n.get()))
    {
        return Err("invalid HiGHS worker count");
    }
    // SAFETY: the owner lives until the end of this call. Keys and string
    // values are static nul-terminated C strings. No callbacks are registered.
    unsafe {
        ok(Highs_setBoolOptionValue(ptr, c"output_flag".as_ptr(), 0))?;
        ok(Highs_setIntOptionValue(ptr, c"threads".as_ptr(), threads))?;
        let real = |key: &CStr, v| ok(Highs_setDoubleOptionValue(ptr, key.as_ptr(), v));
        if !limits.default_feasibility {
            real(c"primal_feasibility_tolerance", 1e-9)?;
            real(c"dual_feasibility_tolerance", 1e-9)?;
            real(c"mip_feasibility_tolerance", 1e-9)?;
        }
        if !limits.default_small_matrix {
            real(c"small_matrix_value", 1e-12)?;
        }
        if let Some(t) = limits.time {
            real(c"time_limit", t)?;
        }
        if let Some(g) = limits.relative_gap {
            real(c"mip_rel_gap", g)?;
        }
        if let Some(g) = limits.absolute_gap {
            real(c"mip_abs_gap", g)?;
        }
        if let Some(n) = limits.iterations {
            ok(Highs_setIntOptionValue(
                ptr,
                c"simplex_iteration_limit".as_ptr(),
                n,
            ))?;
        }
        if let Some(n) = limits.nodes {
            ok(Highs_setIntOptionValue(ptr, c"mip_max_nodes".as_ptr(), n))?;
        }
        if limits.disable_presolve {
            ok(Highs_setStringOptionValue(
                ptr,
                c"presolve".as_ptr(),
                c"off".as_ptr(),
            ))?;
        } else if has_large_blocks(p) {
            let key = c"presolve_rule_off".as_ptr();
            ok(Highs_setIntOptionValue(ptr, key, AGGREGATOR))?;
        }
    }
    // SAFETY: Linear::validate checked every length, i32 conversion, CSR
    // offset and column before entry. The borrowed arrays outlive the solve.
    unsafe {
        ok(Highs_passMip(
            ptr,
            n as i32,
            m as i32,
            p.values.len() as i32,
            2,
            if p.maximize { -1 } else { 1 },
            0.0,
            input(&p.cost),
            input(&p.lower),
            input(&p.upper),
            input(&p.row_lower),
            input(&p.row_upper),
            input(&p.starts),
            input(&p.indices),
            input(&p.values),
            input(&p.integer),
        ))?;
    }
    Ok(Loaded {
        h,
        columns: n,
        rows: m,
        integer: mip,
    })
}

impl Loaded {
    fn execute(&self) -> Result<Candidate> {
        let ptr = self.h.0.as_ptr();
        let (n, m, mip) = (self.columns, self.rows, self.integer);
        // SAFETY: the instance owns a complete model.
        unsafe {
            let status = Highs_run(ptr);
            // SAFETY: Highs_run is synchronous. We are still on its calling
            // thread, outside any run, presolve or worker callback. The
            // scheduler belongs to this thread, not to the solver instance.
            // Release it even after a failed run so the next problem can
            // request another size and no worker survives its owning job.
            #[cfg(has_highs_thread_scheduler)]
            Highs_resetThreadScheduler(1);
            // A numerical failure during presolve, solve or postsolve
            // terminates the search. HiGHS may still have an incumbent and
            // a bound. Only continue to read those for explicit non-success
            // model statuses. A failed API call can never authorize a claim.
            // HiGHS can also stop before it sets one (0), and an
            // iteration limit can end the search that would tell an
            // unbounded model from an infeasible one (9).
            if status < 0 && !matches!(Highs_getModelStatus(ptr), 0 | 3..=5 | 9 | 15) {
                return Err("HiGHS failed without a solver termination status");
            }
        }
        let mut primal = vec![0.0; n];
        let mut reduced = vec![0.0; n];
        let mut levels = vec![0.0; m];
        let mut duals = vec![0.0; m];
        let mut iterations = 0;
        let mut nodes = 0;
        let mut gap = f64::NAN;
        let mut bound = 0.0;
        let mut feasible = 0;
        // SAFETY: each output buffer is distinct, initialized, and sized to the
        // original columns or rows. Native info calls write one typed scalar.
        let (status, objective) = unsafe {
            let status = Highs_getModelStatus(ptr);
            ok(Highs_getIntInfoValue(
                ptr,
                c"primal_solution_status".as_ptr(),
                &mut feasible,
            ))?;
            // With values of 1e8, rounding alone can exceed the tolerance of
            // HiGHS. The checks of an LP then decide about its optimum.
            if feasible == 2 || !mip && status == 7 && feasible == 1 {
                ok(Highs_getSolution(
                    ptr,
                    output(&mut primal),
                    output(&mut reduced),
                    output(&mut levels),
                    output(&mut duals),
                ))?;
            } else {
                primal.clear();
                reduced.clear();
                levels.clear();
                duals.clear();
            }
            ok(Highs_getIntInfoValue(
                ptr,
                c"simplex_iteration_count".as_ptr(),
                &mut iterations,
            ))?;
            if mip {
                ok(Highs_getDoubleInfoValue(ptr, c"mip_gap".as_ptr(), &mut gap))?;
                ok(Highs_getInt64InfoValue(
                    ptr,
                    c"mip_node_count".as_ptr(),
                    &mut nodes,
                ))?;
                ok(Highs_getDoubleInfoValue(
                    ptr,
                    c"mip_dual_bound".as_ptr(),
                    &mut bound,
                ))?;
            }
            (status, Highs_getObjectiveValue(ptr))
        };
        let bound = (mip && bound.is_finite()).then_some(bound);
        let gap = if gap.is_finite() {
            Some(gap.max(0.0))
        } else {
            // Even a numerical stop can retain finite objective and dual
            // estimates while omitting the relative gap. This is diagnostic
            // information only. The model status still records the stop.
            bound.filter(|_| objective.is_finite()).and_then(|b| {
                let diff = (objective - b).abs();
                let ratio = if diff <= 1e-12 {
                    0.
                } else {
                    diff / objective.abs().max(1e-10)
                };
                ratio.is_finite().then_some(ratio)
            })
        };
        Ok(Candidate {
            status,
            primal,
            reduced,
            levels,
            duals,
            objective,
            bound,
            gap,
            iterations,
            nodes,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// x(i) = sum(j, a(i,j)*x(j)) + 1 in blocks, with some gaps in each row.
    fn table(n: usize, blocks: usize, gaps: usize) -> Linear {
        let all = n * blocks;
        let mut p = Linear {
            cost: vec![1.; all],
            lower: vec![0.; all],
            upper: vec![100.; all],
            integer: vec![0; all],
            row_lower: vec![1.; all],
            row_upper: vec![1.; all],
            starts: vec![0],
            ..Default::default()
        };
        for i in 0..all {
            let start = i / n * n;
            for j in (start..start + n).filter(|j| i == *j || (i + n - j) % n > gaps) {
                let a = (0.3 + ((i * 7 + j * 13) % 11) as f64 / 20.) / n as f64;
                p.indices.push(j as i32);
                p.values.push(f64::from(i == j) - a);
            }
            p.starts.push(p.indices.len() as i32);
        }
        p
    }

    #[test]
    fn only_large_complete_blocks_are_slow() {
        assert!(!has_large_blocks(&table(250, 1, 0)));
        assert!(has_large_blocks(&table(400, 1, 0)));
        assert!(has_large_blocks(&table(400, 1, 2)));
        assert!(!has_large_blocks(&table(400, 1, 40)));
        // Several blocks add up, wherever they are.
        assert!(has_large_blocks(&table(250, 2, 0)));
        assert!(!has_large_blocks(&table(20, 100, 0)));
    }

    /// Adds rows of the same length, each with other columns.
    fn with_different_rows(mut p: Linear, count: usize) -> Linear {
        let n = p.cost.len();
        for i in 0..count {
            let first = i * 37 % n;
            let mut columns: Vec<_> = (0..LONG).map(|k| ((first + k * 3) % n) as i32).collect();
            columns.sort_unstable();
            p.indices.extend(columns);
            p.values.extend([1.; LONG]);
            p.starts.push(p.indices.len() as i32);
            p.row_lower.push(0.);
            p.row_upper.push(f64::INFINITY);
        }
        p
    }

    #[test]
    fn the_search_for_blocks_has_a_limit() {
        // Rows that all differ make it quadratic.
        let p = with_different_rows(table(20, 200, 0), 3000);
        let mut steps = 100_000_000;
        assert_eq!(find_large_blocks(&p, &mut steps), Some(false));
        let all = 100_000_000 - steps;
        assert!(all > 20 * p.values.len(), "{all}");
        let mut steps = 10 * p.values.len();
        assert_eq!(find_large_blocks(&p, &mut steps), None);
        // They do not hide a large block of longer rows.
        let p = with_different_rows(table(400, 1, 0), 3000);
        let mut steps = 2 * p.values.len();
        assert_eq!(find_large_blocks(&p, &mut steps), Some(true));
    }

    #[test]
    fn a_complete_table_does_not_exceed_its_time() {
        let p = table(500, 1, 0);
        let limits = Limits {
            time: Some(20.),
            ..Default::default()
        };
        let start = std::time::Instant::now();
        let found = p.solve(&limits).unwrap();
        assert_eq!(found.status, 7);
        assert!(start.elapsed().as_secs() < 20);
    }
}
