#![cfg(target_arch = "wasm32")]

use opengams_engine::{Job, source::preprocess};

#[test]
fn wasm_has_no_inherited_environment() {
    let p = preprocess(&Job {
        source: "$if not setenv PATH $log %sysenv.PATH%".into(),
        ..Default::default()
    })
    .unwrap();
    assert_eq!(p.log, ["%sysenv.PATH%"]);
}
