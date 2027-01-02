//! Single-use worker instance. Its memory is discarded after the reply.
use std::cell::RefCell;
thread_local! {
    static GDX: RefCell<Vec<u8>> = const { RefCell::new(Vec::new()) };
    static BUFFER: RefCell<Vec<u8>> = const { RefCell::new(Vec::new()) };
}
#[cfg(feature = "progress")]
mod progress {
    #[link(wasm_import_module = "env")]
    unsafe extern "C" {
        /// The host copies the JSON text before it returns.
        fn og_solved(data: *const u8, len: usize);
    }

    #[derive(Debug)]
    pub struct Page;

    impl opengams_engine::log::Progress for Page {
        fn solved(&self, summary: &serde_json::Value) {
            let text = summary.to_string();
            unsafe { og_solved(text.as_ptr(), text.len()) }
        }
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn reserve(len: usize) -> *mut u8 {
    BUFFER.with_borrow_mut(|b| {
        b.resize(len, 0);
        b.as_mut_ptr()
    })
}
#[unsafe(no_mangle)]
pub extern "C" fn execute(seconds: u32, export: bool) -> *const u8 {
    BUFFER.with_borrow_mut(|b| {
        let mut job: opengams_engine::Job = serde_json::from_slice(b).unwrap();
        job.options.allow_file_io = cfg!(target_os = "wasi");
        job.options.allow_exec = false;
        if seconds == 300 {
            job.options.default_reslim = Some(seconds);
        }
        job.options.display_limit = Some(500);
        #[cfg(feature = "progress")]
        {
            job.options.progress = Some(std::rc::Rc::new(progress::Page));
        }
        let result = GDX
            .with_borrow_mut(|bytes| opengams_engine::run_with_gdx(&job, export.then_some(bytes)));
        *b = serde_json::to_vec(&result).unwrap();
        b.as_ptr()
    })
}
#[unsafe(no_mangle)]
pub extern "C" fn length() -> usize {
    BUFFER.with_borrow(Vec::len)
}

#[unsafe(no_mangle)]
pub extern "C" fn gdx_data() -> *const u8 {
    GDX.with_borrow(|b| b.as_ptr())
}
#[unsafe(no_mangle)]
pub extern "C" fn gdx_length() -> usize {
    GDX.with_borrow(Vec::len)
}
