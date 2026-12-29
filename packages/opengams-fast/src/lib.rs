//! Strings cross the ABI. A host exchange can request symbols only during invoke.
use opengams_engine::{Job, host::Host};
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

#[pyfunction]
#[pyo3(signature = (payload, exchange=None))]
fn run(py: Python<'_>, payload: String, exchange: Option<Py<PyAny>>) -> PyResult<String> {
    py.detach(move || {
        let mut job: Job =
            serde_json::from_str(&payload).map_err(|e| PyValueError::new_err(e.to_string()))?;
        if let Some(root) = &mut job.options.io_root {
            *root = root.canonicalize()?;
        }
        if job.options.allow_exec && job.options.allow_file_io {
            job.options.host = exchange.map(|x| std::rc::Rc::new(Bridge(x)) as _);
        }
        let mut out = opengams_engine::run(&job);
        out.as_object_mut().unwrap().remove("before");
        Ok(out.to_string())
    })
}

#[pymodule]
fn opengams_fast(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("ABI_VERSION", 2)?;
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add("HAS_MPFR", opengams_native::precise::available())?;
    m.add("HAS_HIGHS", opengams_native::HAS_HIGHS)?;
    m.add_function(wrap_pyfunction!(run, m)?)
}
