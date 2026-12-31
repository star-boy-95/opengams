//! Synchronous IPOPT callbacks. Nothing borrowed by C survives IpoptSolve.
//! Only a candidate is returned, never a feasibility or optimality verdict.
mod api;
mod threads;

use self::api::{Api, Ptr, api};
pub(crate) use self::threads::Session;
use crate::Result;
use crate::nonlinear::{AT_ROUNDING, Candidate, Evaluate, Options, Problem, Setting};
use std::ffi::CString;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::Mutex;
use std::time::Instant;

static BUSY: Mutex<()> = Mutex::new(());
/// The dense routines of the same libraries, and exclusive use of them.
/// They must not be called from within an IPOPT callback.
pub(super) fn lapack() -> Result<Option<(&'static crate::dense::Lapack, Session)>> {
    let api = api()?;
    let Some(lapack) = api.lapack.as_ref() else {
        return Ok(None);
    };
    Ok(Some((lapack, session(api)?)))
}

fn session(api: &'static Api) -> Result<Session> {
    let busy = crate::turn::wait(|| BUSY.lock()).map_err(|_| "IPOPT session unavailable")?;
    Ok(Session::new(&api.runtimes, busy))
}
pub(super) fn ready() -> Result<()> {
    api().map(|_| ())
}

struct Instance(&'static Api, Ptr);
impl Drop for Instance {
    fn drop(&mut self) {
        // SAFETY: the unique owner frees its non-null handle exactly once.
        unsafe { (self.0.free)(self.1) }
    }
}

struct Context<'a> {
    problem: &'a Problem,
    eval: &'a mut dyn Evaluate,
    scratch: Vec<f64>,
    started: Instant,
    seconds: f64,
    tol: f64,
    iterations: i32,
    regularization: f64,
    restoration: Option<Restoration>,
    failed: bool,
    rounding: Option<Rounding>,
}

/// What rounding does to the rows at the last point with derivatives.
#[derive(Default)]
struct Rounding {
    /// Points of the last values and of the last derivatives.
    at: [Vec<f64>; 2],
    values: Vec<f64>,
    /// For every row the sum of its slopes times its levels.
    sizes: Vec<f64>,
    /// Iterations in a row that ended there.
    count: u8,
    reached: bool,
}

impl Rounding {
    /// Units of the last digit that the terms of a row may add up to.
    const DIGITS: f64 = 16.;

    fn slopes(&mut self, p: &Problem, x: &[f64], jacobian: &[f64]) {
        self.sizes.clear();
        self.sizes.resize(p.row_lower.len(), 0.);
        for (&[i, j], v) in p.jacobian.iter().zip(jacobian) {
            self.sizes[i as usize] += (v * x[j as usize]).abs();
        }
        self.at[1].clear();
        self.at[1].extend(x);
    }

    /// Whether some row misses the tolerance, and all by no more than the
    /// rounding of their levels.
    fn holds(&self, p: &Problem, violation: f64, tol: f64) -> bool {
        let miss = |size: f64| Self::DIGITS * f64::EPSILON * size;
        let most = self.sizes.iter().fold(0f64, |a, &v| a.max(v));
        let limits = p.row_lower.iter().zip(&p.row_upper);
        let mut each = self.values.iter().zip(limits).zip(&self.sizes);
        violation > tol
            && violation <= miss(most)
            && !self.values.is_empty()
            && self.at[0] == self.at[1]
            && each.all(|((v, (lo, up)), size)| (lo - v).max(v - up) <= tol.max(miss(*size)))
    }
}

/// IPOPT can spend the rest of the solve restoring the same infeasible
/// point. Compare with the start of the interval so small steps accumulate.
#[derive(Default)]
struct Restoration {
    iteration: i32,
    since: f64,
    primal: f64,
    dual: f64,
}

impl Restoration {
    fn stalled(&mut self, mode: i32, k: i32, seconds: f64, primal: f64, dual: f64) -> bool {
        // Only consecutive restoration steps, well away from feasibility.
        if mode != 1 || !primal.is_finite() || primal < 1e-5 || !dual.is_finite() {
            *self = Self::default();
            return false;
        }
        if (primal - self.primal).abs() > 1e-8 * self.primal
            || (dual - self.dual).abs() > 1e-5 * self.dual.abs()
        {
            *self = Self {
                iteration: k,
                since: seconds,
                primal,
                dual,
            };
        }
        seconds - self.since >= 8. && k - self.iteration >= 1000
    }
}

// SAFETY invariant shared by the following callbacks: after creation the
// library calls them synchronously with the unique context passed to
// IpoptSolve. Check each declared dimension against the Rust object before
// accessing C memory. The API supplies contiguous input and output buffers
// of those lengths. Outputs can be uninitialized, so only write to them.
unsafe fn callback(data: Ptr, f: impl FnOnce(&mut Context<'_>) -> bool) -> bool {
    // SAFETY: see the callback invariant above. Never retain this reference.
    let Some(ctx) = (unsafe { data.cast::<Context<'_>>().as_mut() }) else {
        return false;
    };
    if ctx.failed {
        return false;
    }
    match catch_unwind(AssertUnwindSafe(|| f(ctx))) {
        Ok(ok) => ok,
        Err(_) => {
            ctx.failed = true;
            false
        }
    }
}
enum Request {
    Cost,
    Gradient,
    Rows,
    Jacobian,
    Hessian(*const f64, f64),
}
impl Context<'_> {
    unsafe fn values(&mut self, n: i32, x: *const f64, out: *mut f64, request: Request) -> bool {
        let p = self.problem;
        if x.is_null() || n as usize != p.lower.len() {
            return false;
        }
        // SAFETY: x is an input vector of n initialized numbers.
        let x = unsafe { std::slice::from_raw_parts(x, n as usize) };
        let (len, ok) = match request {
            Request::Cost => {
                self.scratch[0] = match p.objective {
                    Some((j, sign)) => sign * x[j],
                    None => match self.eval.cost(x) {
                        Some(value) => value,
                        None => return false,
                    },
                };
                (1, true)
            }
            Request::Gradient => {
                self.scratch[..x.len()].fill(0.);
                if let Some((j, sign)) = p.objective {
                    self.scratch[j] = sign;
                } else if !self.eval.gradient(x, &mut self.scratch[..x.len()]) {
                    return false;
                }
                (x.len(), true)
            }
            Request::Rows => {
                let len = p.row_lower.len();
                let ok = self.eval.constraints(x, &mut self.scratch[..len]);
                if let Some(r) = &mut self.rounding {
                    r.values.clear();
                    r.values.extend(&self.scratch[..len]);
                    r.at[0].clear();
                    r.at[0].extend(x);
                }
                (len, ok)
            }
            Request::Jacobian => {
                let len = p.jacobian.len();
                let ok = self.eval.jacobian(x, &mut self.scratch[..len]);
                if let Some(r) = &mut self.rounding {
                    r.slopes(p, x, &self.scratch[..len]);
                }
                (len, ok)
            }
            Request::Hessian(lambda, factor) => {
                let lambda = if p.row_lower.is_empty() {
                    &[]
                } else if lambda.is_null() {
                    return false;
                } else {
                    // SAFETY: a Hessian value request supplies one dual per row.
                    unsafe { std::slice::from_raw_parts(lambda, p.row_lower.len()) }
                };
                let len = p.hessian.len();
                (
                    len,
                    self.eval
                        .lagrangian(x, factor, lambda, &mut self.scratch[..len]),
                )
            }
        };
        if !ok || len == 0 {
            return ok;
        }
        if out.is_null() {
            return false;
        }
        // SAFETY: this is an output buffer of the checked length; the private
        // scratch allocation does not overlap any memory provided by C.
        unsafe { std::ptr::copy_nonoverlapping(self.scratch.as_ptr(), out, len) };
        true
    }
}
unsafe fn pattern(pairs: &[[i32; 2]], row: *mut i32, col: *mut i32) -> bool {
    if pairs.is_empty() {
        return true;
    }
    if row.is_null() || col.is_null() {
        return false;
    }
    for (i, &[r, c]) in pairs.iter().enumerate() {
        // SAFETY: the caller checked the nonzero count for both output arrays.
        unsafe {
            row.add(i).write(r);
            col.add(i).write(c);
        }
    }
    true
}

unsafe extern "C" fn cost(n: i32, x: *mut f64, _: bool, v: *mut f64, data: Ptr) -> bool {
    // SAFETY: IPOPT supplies its registered context and a scalar output.
    unsafe { callback(data, |c| c.values(n, x, v, Request::Cost)) }
}
unsafe extern "C" fn gradient(n: i32, x: *mut f64, _: bool, v: *mut f64, data: Ptr) -> bool {
    // SAFETY: the registered cost-gradient callback writes n entries.
    unsafe { callback(data, |c| c.values(n, x, v, Request::Gradient)) }
}
unsafe extern "C" fn constraints(
    n: i32,
    x: *mut f64,
    _: bool,
    m: i32,
    v: *mut f64,
    data: Ptr,
) -> bool {
    // SAFETY: check m before requesting the row output.
    unsafe {
        callback(data, |c| {
            m as usize == c.problem.row_lower.len() && c.values(n, x, v, Request::Rows)
        })
    }
}
unsafe extern "C" fn jacobian(
    n: i32,
    x: *mut f64,
    _: bool,
    m: i32,
    count: i32,
    row: *mut i32,
    col: *mut i32,
    v: *mut f64,
    data: Ptr,
) -> bool {
    // SAFETY: null values request the checked sparsity layout without x.
    unsafe {
        callback(data, |c| {
            let p = c.problem;
            if n as usize != p.lower.len()
                || m as usize != p.row_lower.len()
                || count as usize != p.jacobian.len()
            {
                return false;
            }
            if v.is_null() {
                pattern(&p.jacobian, row, col)
            } else {
                c.values(n, x, v, Request::Jacobian)
            }
        })
    }
}
unsafe extern "C" fn hessian(
    n: i32,
    x: *mut f64,
    _: bool,
    factor: f64,
    m: i32,
    lambda: *mut f64,
    _: bool,
    count: i32,
    row: *mut i32,
    col: *mut i32,
    v: *mut f64,
    data: Ptr,
) -> bool {
    // SAFETY: a structure request never reads x or the multiplier vector.
    unsafe {
        callback(data, |c| {
            let p = c.problem;
            if n as usize != p.lower.len()
                || m as usize != p.row_lower.len()
                || count as usize != p.hessian.len()
            {
                return false;
            }
            if v.is_null() {
                pattern(&p.hessian, row, col)
            } else {
                c.values(n, x, v, Request::Hessian(lambda, factor))
            }
        })
    }
}
unsafe extern "C" fn progress(
    mode: i32,
    k: i32,
    _: f64,
    primal: f64,
    dual: f64,
    barrier: f64,
    _: f64,
    reg: f64,
    _: f64,
    _: f64,
    _: i32,
    data: Ptr,
) -> bool {
    // SAFETY: only the registered context is accessed.
    unsafe {
        callback(data, |c| {
            c.iterations = k;
            c.regularization = reg;
            // All that is left to do is out of reach for these levels.
            let settled = mode == 0 && dual <= c.tol && barrier <= 10. * c.tol;
            let tol = c.tol;
            if let Some(r) = &mut c.rounding {
                let here = settled && r.holds(c.problem, primal, tol);
                r.count = if here { r.count + 1 } else { 0 };
                r.reached = r.count == 2;
                if r.reached {
                    return false;
                }
            }
            let elapsed = c.started.elapsed().as_secs_f64();
            elapsed < c.seconds
                && !c
                    .restoration
                    .as_mut()
                    .is_some_and(|r| r.stalled(mode, k, elapsed, primal, dual))
        })
    }
}

impl Instance {
    fn configure(&self, o: Options, settings: &[(CString, Setting)]) -> Result<()> {
        let push = if o.near_bound { f64::EPSILON } else { 1e-6 };
        let Self(a, h) = *self;
        // SAFETY: the instance is live and every option string is a static
        // nul-terminated C string. IPOPT receives no borrowed option buffers.
        let ok = unsafe {
            (a.integer)(h, c"print_level".as_ptr(), 0)
                && (a.string)(h, c"sb".as_ptr(), c"yes".as_ptr())
                && (a.string)(h, c"option_file_name".as_ptr(), c"".as_ptr())
                && (a.number)(h, c"tol".as_ptr(), o.tol)
                && (a.number)(h, c"constr_viol_tol".as_ptr(), o.constr_viol_tol)
                && (a.number)(h, c"dual_inf_tol".as_ptr(), 1e-4)
                && (a.number)(h, c"compl_inf_tol".as_ptr(), 1e-6)
                && (a.number)(h, c"bound_relax_factor".as_ptr(), o.bound_relax)
                && (a.integer)(h, c"acceptable_iter".as_ptr(), 0)
                && (a.string)(h, c"check_derivatives_for_naninf".as_ptr(), c"yes".as_ptr())
                && (!o.strict
                    || (a.number)(h, c"gamma_phi".as_ptr(), 0.9)
                        && (a.number)(h, c"resto.gamma_phi".as_ptr(), 1e-8))
                && (!(o.local || o.near_bound)
                    || (a.number)(h, c"mu_init".as_ptr(), push)
                        && (a.number)(h, c"bound_push".as_ptr(), push)
                        && (a.number)(h, c"bound_frac".as_ptr(), push))
                && (a.integer)(h, c"max_iter".as_ptr(), o.iterations)
                && (a.intermediate)(h, progress)
        };
        // A later value replaces an earlier one.
        let ok = ok
            && settings.iter().all(|(name, value)| {
                // SAFETY: as above. IPOPT copies the name and the text.
                unsafe {
                    match value {
                        // A retry without room at the bounds keeps to them.
                        Setting::Number(_) | Setting::Integer(_)
                            if name.as_c_str() == c"bound_relax_factor" && o.bound_relax == 0. =>
                        {
                            true
                        }
                        Setting::Integer(v) if name.as_c_str() == c"max_iter" => {
                            (a.integer)(h, name.as_ptr(), o.iterations.min(*v))
                        }
                        Setting::Text(v) => (a.string)(h, name.as_ptr(), v.as_ptr()),
                        Setting::Integer(v) => (a.integer)(h, name.as_ptr(), *v),
                        Setting::Number(v) => (a.number)(h, name.as_ptr(), *v),
                    }
                }
            });
        if ok {
            Ok(())
        } else {
            Err("IPOPT rejected solver options")
        }
    }
}

fn input(v: &[f64]) -> *const f64 {
    if v.is_empty() {
        std::ptr::null()
    } else {
        v.as_ptr()
    }
}

/// Rows without any column, evaluated once and then left out.
struct Constant<'a> {
    eval: &'a mut dyn Evaluate,
    rows: usize,
}
impl Evaluate for Constant<'_> {
    fn cost(&mut self, x: &[f64]) -> Option<f64> {
        self.eval.cost(x)
    }
    fn gradient(&mut self, x: &[f64], out: &mut [f64]) -> bool {
        self.eval.gradient(x, out)
    }
    fn lagrangian(&mut self, x: &[f64], factor: f64, _: &[f64], values: &mut [f64]) -> bool {
        self.eval
            .lagrangian(x, factor, &vec![0.; self.rows], values)
    }
    fn constraints(&mut self, _: &[f64], _: &mut [f64]) -> bool {
        true
    }
    fn jacobian(&mut self, _: &[f64], _: &mut [f64]) -> bool {
        true
    }
    fn hessian(&mut self, x: &[f64], _: &[f64], values: &mut [f64]) -> bool {
        self.eval.hessian(x, &vec![0.; self.rows], values)
    }
}

/// IPOPT refuses rows with an empty Jacobian. They hold everywhere or
/// nowhere, so solve for the bounds of the columns alone.
fn without_rows(
    p: &Problem,
    x: &[f64],
    eval: &mut dyn Evaluate,
    options: Options,
) -> Result<Candidate> {
    let rows = p.row_lower.len();
    let mut values = vec![0.; rows];
    if !eval.constraints(x, &mut values) {
        return Err("IPOPT cannot evaluate a constant row");
    }
    let holds = values
        .iter()
        .zip(p.row_lower.iter().zip(&p.row_upper))
        .all(|(v, (l, u))| (l - v).max(v - u) <= options.constr_viol_tol);
    let mut out = if holds {
        let free = Problem {
            lower: p.lower.clone(),
            upper: p.upper.clone(),
            objective: p.objective,
            hessian: p.hessian.clone(),
            settings: p.settings.clone(),
            ..Problem::default()
        };
        run(&free, x, &mut Constant { eval, rows }, options)?
    } else {
        Candidate {
            status: 2, // converged to a point of local infeasibility
            primal: x.to_vec(),
            lower_dual: vec![0.; x.len()],
            upper_dual: vec![0.; x.len()],
            multipliers: vec![],
            iterations: 0,
            regularization: 0.,
        }
    };
    out.multipliers = vec![0.; rows];
    Ok(out)
}

fn create(api: &'static Api, p: &Problem) -> Result<Instance> {
    let n = p.lower.len();
    let m = p.row_lower.len();
    // SAFETY: Problem::validate checks each array length, integer conversion,
    // row/column index and Hessian orientation. The bounds are inputs only.
    let handle = unsafe {
        (api.create)(
            n as i32,
            p.lower.as_ptr(),
            p.upper.as_ptr(),
            m as i32,
            input(&p.row_lower),
            input(&p.row_upper),
            p.jacobian.len() as i32,
            p.hessian.len() as i32,
            0,
            cost,
            constraints,
            gradient,
            jacobian,
            hessian,
        )
    };
    if handle.is_null() {
        return Err("cannot create IPOPT instance");
    }
    Ok(Instance(api, handle))
}

/// IPOPT itself knows the names, types and values of its options.
pub(super) fn accepts(setting: (CString, Setting)) -> Result<bool> {
    let api = api()?;
    let _session = session(api)?;
    let p = Problem {
        lower: vec![0.],
        upper: vec![1.],
        settings: vec![setting],
        ..Problem::default()
    };
    let instance = create(api, &p)?;
    instance.configure(Options::default(), &[])?;
    Ok(instance.configure(Options::default(), &p.settings).is_ok())
}

pub(super) fn run(
    p: &Problem,
    x: &[f64],
    eval: &mut dyn Evaluate,
    options: Options,
) -> Result<Candidate> {
    if p.jacobian.is_empty() && !p.row_lower.is_empty() {
        return without_rows(p, x, eval, options);
    }
    let api = api()?;
    let _session = session(api)?;
    let n = x.len();
    let m = p.row_lower.len();
    let instance = create(api, p)?;
    instance.configure(options, &p.settings)?;
    let mut primal = x.to_vec();
    let mut values = vec![0.; m.max(1)];
    let mut objective = 0.;
    let mut multipliers = vec![0.; m.max(1)];
    let mut lower_dual = vec![0.; n];
    let mut upper_dual = vec![0.; n];
    let mut ctx = Context {
        problem: p,
        eval,
        scratch: vec![0.; n.max(m).max(p.jacobian.len()).max(p.hessian.len())],
        started: Instant::now(),
        seconds: options.seconds,
        tol: options.tol,
        restoration: options.stop_stalled_restoration.then(Restoration::default),
        iterations: 0,
        regularization: 0.,
        failed: false,
        rounding: options.hand_over.then(Rounding::default),
    };
    // SAFETY: each output buffer and the unique callback context remain
    // valid for this entire synchronous call. The handle is freed on return.
    let status = unsafe {
        (api.solve)(
            instance.1,
            primal.as_mut_ptr(),
            values.as_mut_ptr(),
            &mut objective,
            multipliers.as_mut_ptr(),
            lower_dual.as_mut_ptr(),
            upper_dual.as_mut_ptr(),
            std::ptr::from_mut(&mut ctx).cast(),
        )
    };
    if ctx.failed {
        return Err("IPOPT callback failed");
    }
    multipliers.truncate(m);
    let reached = ctx.rounding.is_some_and(|r| r.reached);
    Ok(Candidate {
        status: if reached { AT_ROUNDING } else { status },
        primal,
        multipliers,
        lower_dual,
        upper_dual,
        iterations: ctx.iterations,
        regularization: ctx.regularization,
    })
}

#[cfg(test)]
mod tests {
    use super::Restoration;

    #[test]
    fn a_stalled_repair_needs_both_time_and_iterations() {
        let mut r = Restoration::default();
        assert!(!r.stalled(1, 75, 0.1, 0.002898, 47527.));
        assert!(!r.stalled(1, 975, 9., 0.002898, 47527.));
        assert!(r.stalled(1, 1075, 10., 0.002898 - 1e-15, 47526.95));
        assert!(!r.stalled(0, 1076, 11., 0.002898, 47527.));
        assert!(!r.stalled(1, 1077, 12., 0.002898, 47527.));
        assert!(!r.stalled(1, 5077, 13., 0.002898, 47527.));
    }

    #[test]
    fn progress_in_either_residual_keeps_the_repair_alive() {
        let mut r = Restoration::default();
        for i in 0..20 {
            let primal = 1. - 2e-9 * f64::from(i);
            assert!(!r.stalled(1, 1000 * i, f64::from(i), primal, 1.));
        }
        assert!(!r.stalled(1, 30_000, 30., 1. - 4e-8, 0.5));
        assert!(!r.stalled(1, 40_000, 40., 1e-8, 0.5));
        assert!(!r.stalled(1, 50_000, 50., 1e-8, 0.5));
    }
}
