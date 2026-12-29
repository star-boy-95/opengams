//! Single-use worker instance. Its memory is discarded after the reply.
use std::cell::RefCell;
thread_local! {
    static BUFFER: RefCell<Vec<u8>> = const { RefCell::new(Vec::new()) };
}
#[unsafe(no_mangle)]
pub extern "C" fn reserve(len: usize) -> *mut u8 {
    BUFFER.with_borrow_mut(|b| {
        b.resize(len, 0);
        b.as_mut_ptr()
    })
}
#[unsafe(no_mangle)]
pub extern "C" fn execute(seconds: u32) -> *const u8 {
    BUFFER.with_borrow_mut(|b| {
        let mut job: opengams_engine::Job = serde_json::from_slice(b).unwrap();
        job.options.allow_file_io = cfg!(target_os = "wasi");
        job.options.allow_exec = false;
        if seconds == 300 {
            job.options.default_reslim = Some(seconds);
        }
        job.options.display_limit = Some(500);
        *b = serde_json::to_vec(&opengams_engine::run(&job)).unwrap();
        b.as_ptr()
    })
}
#[unsafe(no_mangle)]
pub extern "C" fn length() -> usize {
    BUFFER.with_borrow(Vec::len)
}
