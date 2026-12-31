//! Strings cross the ABI. A host exchange can request symbols only during invoke.
use opengams_engine::{
    Job,
    host::Host,
    log::{Listener, Recorder},
};
use pyo3::{exceptions::PyValueError, prelude::*};
use serde_json::Value;

#[derive(Debug)]
struct Bridge(Py<PyAny>);

impl Host for Bridge {
    fn invoke(
        &self,
        request: &Value,
        lookup: &dyn Fn(&str, bool) -> Value,
    ) -> Result<Value, String> {
        let mut message = request.to_string();
        loop {
            let response: String =
                Python::attach(|py| self.0.call1(py, (message,))?.extract::<String>(py))
                    .map_err(|e| e.to_string())?;
            let reply: Value = serde_json::from_str(&response).map_err(|e| e.to_string())?;
            let Some(name) = reply["get"].as_str() else {
                return Ok(reply);
            };
            message = lookup(name, reply["records"].as_bool().unwrap_or(true)).to_string();
        }
    }
}

/// Passes messages on without an answer. A message that cannot be shown must not end a run.
#[derive(Debug)]
struct Say(Py<PyAny>);

impl Listener for Say {
    fn say(&self, text: &str, warning: bool) {
        Python::attach(|py| {
            if let Err(e) = self.0.call1(py, (text, warning)) {
                e.write_unraisable(py, None);
            }
        });
    }
}

/// Hands over the records of solves. One that the caller cannot take stays in the reply.
#[derive(Debug)]
struct Solved(Py<PyAny>);

impl Recorder for Solved {
    fn solved(&self, record: &Value) -> bool {
        let text = record.to_string();
        Python::attach(|py| match self.0.call1(py, (text,)) {
            Ok(_) => true,
            Err(e) => {
                e.write_unraisable(py, None);
                false
            }
        })
    }
}

#[pyfunction]
#[pyo3(signature = (payload, exchange=None, say=None, solved=None))]
fn run(
    py: Python<'_>,
    payload: String,
    exchange: Option<Py<PyAny>>,
    say: Option<Py<PyAny>>,
    solved: Option<Py<PyAny>>,
) -> PyResult<String> {
    py.detach(move || {
        let mut job: Job =
            serde_json::from_str(&payload).map_err(|e| PyValueError::new_err(e.to_string()))?;
        let bridge = exchange.map(|x| std::rc::Rc::new(Bridge(x)));
        if job.options.allow_exec && job.options.allow_file_io {
            job.options.host = bridge.clone().map(|x| x as _);
        }
        job.options.caller = bridge.map(|x| x as _);
        job.options.listener = say.map(|x| std::rc::Rc::new(Say(x)) as _);
        job.options.recorder = solved.map(|x| std::rc::Rc::new(Solved(x)) as _);
        let mut out = opengams_engine::run(&job);
        out.as_object_mut().unwrap().remove("before");
        Ok(out.to_string())
    })
}

use opengams_native::precise::{Binary, Direction, Real, Unary, decimal_function};

// Binary64 endpoints for x = 3/4 and y = 3, independently evaluated
// with system MPFR at 53 bits. Exercise each entry in the loaded ABI.
fn certified() -> Option<()> {
    let a = Real::new(0.75, 53)?;
    let b = Real::new(3., 53)?;
    if a.is_integer()
        || !b.is_integer()
        || !a.compare(&b).is_lt()
        || decimal_function("2", Unary::Sqrt, 10)? != ("1414213562".into(), -9)
    {
        return None;
    }
    for (op, lo, hi) in [
        (Unary::Neg, 0xbfe8000000000000, 0xbfe8000000000000),
        (Unary::Abs, 0x3fe8000000000000, 0x3fe8000000000000),
        (Unary::Sqrt, 0x3febb67ae8584caa, 0x3febb67ae8584cab),
        (Unary::Exp, 0x4000ef9db467dcf7, 0x4000ef9db467dcf8),
        (Unary::Log, 0xbfd269621134db93, 0xbfd269621134db92),
        (Unary::Log10, 0xbfbffbfc2bbc7804, 0xbfbffbfc2bbc7803),
        (Unary::Log2, 0xbfda8ff971810a5f, 0xbfda8ff971810a5e),
        (Unary::Sin, 0x3fe5cffc16bf8f0d, 0x3fe5cffc16bf8f0e),
        (Unary::Cos, 0x3fe769fec655211e, 0x3fe769fec655211f),
        (Unary::Tan, 0x3fedcfa36110eeeb, 0x3fedcfa36110eeec),
        (Unary::Asin, 0x3feb235315c680dc, 0x3feb235315c680dd),
        (Unary::Acos, 0x3fe720a392c1d954, 0x3fe720a392c1d955),
        (Unary::Atan, 0x3fe4978fa3269ee1, 0x3fe4978fa3269ee2),
        (Unary::Sinh, 0x3fea506b2dd3c68f, 0x3fea506b2dd3c690),
        (Unary::Cosh, 0x3ff4b705d1e5d6a7, 0x3ff4b705d1e5d6a8),
        (Unary::Tanh, 0x3fe45323e552f228, 0x3fe45323e552f229),
        (Unary::Floor, 0x0000000000000000, 0x0000000000000000),
        (Unary::Ceil, 0x3ff0000000000000, 0x3ff0000000000000),
        (Unary::Round, 0x3ff0000000000000, 0x3ff0000000000000),
        (Unary::Trunc, 0x0000000000000000, 0x0000000000000000),
        (Unary::Erf, 0x3fe6c1c9759d0e5f, 0x3fe6c1c9759d0e60),
        (Unary::Erfc, 0x3fd27c6d14c5e341, 0x3fd27c6d14c5e342),
        (Unary::Gamma, 0x3ff39b4e8b50f62c, 0x3ff39b4e8b50f62d),
        (Unary::LogGamma, 0x3fca051c372609ed, 0x3fca051c372609ee),
        (Unary::Digamma, 0xbff15fafa86b04dc, 0xbff15fafa86b04db),
    ] {
        for (dir, bits) in [(Direction::Down, lo), (Direction::Up, hi)] {
            if a.unary(op, dir)?.double(dir).to_bits() != bits {
                return None;
            }
        }
    }
    for (op, lo, hi) in [
        (Binary::Add, 0x400e000000000000, 0x400e000000000000),
        (Binary::Sub, 0xc002000000000000, 0xc002000000000000),
        (Binary::Mul, 0x4002000000000000, 0x4002000000000000),
        (Binary::Div, 0x3fd0000000000000, 0x3fd0000000000000),
        (Binary::Atan2, 0x3fcf5b75f92c80dd, 0x3fcf5b75f92c80de),
        (Binary::Pow, 0x3fdb000000000000, 0x3fdb000000000000),
        (Binary::Min, 0x3fe8000000000000, 0x3fe8000000000000),
        (Binary::Max, 0x4008000000000000, 0x4008000000000000),
    ] {
        for (dir, bits) in [(Direction::Down, lo), (Direction::Up, hi)] {
            if a.binary(op, &b, dir)?.double(dir).to_bits() != bits {
                return None;
            }
        }
    }
    Some(())
}

#[pyfunction]
fn _configure(path: std::path::PathBuf) -> bool {
    // SAFETY: the installed package supplies its trusted MPFR 4 library.
    (unsafe { opengams_native::precise::configure(&path) }) && certified().is_some()
}

#[pyfunction]
fn set_temporary_folder(path: std::path::PathBuf) -> bool {
    opengams_engine::set_temporary_folder(path)
}

#[pymodule]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("ABI_VERSION", 6)?;
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add_function(wrap_pyfunction!(_configure, m)?)?;
    m.add_function(wrap_pyfunction!(set_temporary_folder, m)?)?;
    m.add("HAS_HIGHS", opengams_native::HAS_HIGHS)?;
    m.add_function(wrap_pyfunction!(run, m)?)
}
