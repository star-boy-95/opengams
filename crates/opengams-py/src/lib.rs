use pyo3::prelude::*;

#[pymodule]
fn opengams_fast(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("ABI_VERSION", opengams_core::ABI_VERSION)?;
    module.add("__version__", env!("CARGO_PKG_VERSION"))
}
