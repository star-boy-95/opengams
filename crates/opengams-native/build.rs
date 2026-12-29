//! Link an explicitly supplied C library. Never fetch, build or vendor a solver.
use std::env;
use std::path::PathBuf;

fn main() {
    println!("cargo:rustc-check-cfg=cfg(has_highs)");
    println!("cargo:rustc-check-cfg=cfg(has_svml)");
    println!("cargo:rerun-if-env-changed=OPENGAMS_SVML_DIR");
    println!("cargo:rerun-if-env-changed=OPENGAMS_HIGHS_DIR");
    if env::var("CARGO_CFG_TARGET_ARCH").as_deref() == Ok("wasm32") {
        return;
    }
    if env::var("CARGO_CFG_TARGET_ARCH").as_deref() == Ok("x86_64")
        && env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("linux")
        && let Some(dir) = env::var_os("OPENGAMS_SVML_DIR")
    {
        let path = PathBuf::from(dir);
        let archive = path.join("libopengams_power.a");
        assert!(
            path.is_absolute() && archive.is_file(),
            "OPENGAMS_SVML_DIR must be an absolute path containing libopengams_power.a"
        );
        println!("cargo:rerun-if-changed={}", archive.display());
        println!("cargo:rustc-link-search=native={}", path.display());
        println!("cargo:rustc-link-lib=static=opengams_power");
        println!("cargo:rustc-cfg=has_svml");
    }
    if let Some(dir) = env::var_os("OPENGAMS_HIGHS_DIR") {
        let path = PathBuf::from(dir);
        let config = path.join("highs/HConfig.h");
        println!("cargo:rerun-if-changed={}", config.display());
        let header = std::fs::read_to_string(config)
            .expect("OPENGAMS_HIGHS_DIR must contain highs/HConfig.h");
        assert!(
            header
                .lines()
                .any(|line| line.trim() == "#define HIGHS_VERSION_MAJOR 1")
                && !header
                    .lines()
                    .any(|line| line.trim().starts_with("#define HIGHSINT64")),
            "the HiGHS C bridge requires HiGHS 1.x with 32-bit HighsInt"
        );
        println!("cargo:rustc-link-search=native={}", path.display());
        for lib in ["highs", "highs_extras"] {
            let file = path.join(format!("lib{lib}.a"));
            if file.exists() {
                println!("cargo:rerun-if-changed={}", file.display());
                println!("cargo:rustc-link-lib=static={lib}");
            } else if lib == "highs" {
                panic!("OPENGAMS_HIGHS_DIR must contain libhighs.a");
            }
        }
        println!("cargo:rustc-link-lib=stdc++");
        println!("cargo:rustc-link-lib=z");
        println!("cargo:rustc-cfg=has_highs");
    }
}
