//! Link an explicitly supplied C library. Never fetch, build or vendor a solver.
use std::env;
use std::path::PathBuf;

fn main() {
    println!("cargo:rustc-check-cfg=cfg(has_highs)");
    println!("cargo:rustc-check-cfg=cfg(has_highs_thread_scheduler)");
    println!("cargo:rustc-check-cfg=cfg(has_highs_corrections)");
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
        let archive = path.join("libopengams_svml.a");
        assert!(
            path.is_absolute() && archive.is_file(),
            "OPENGAMS_SVML_DIR must be an absolute path containing libopengams_svml.a"
        );
        println!("cargo:rerun-if-changed={}", archive.display());
        println!("cargo:rustc-link-search=native={}", path.display());
        println!("cargo:rustc-link-lib=static=opengams_svml");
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
        let msvc = env::var("CARGO_CFG_TARGET_ENV").as_deref() == Ok("msvc");
        for lib in ["highs", "highs_extras"] {
            let file = path.join(if msvc {
                format!("{lib}.lib")
            } else {
                format!("lib{lib}.a")
            });
            if file.exists() {
                println!("cargo:rerun-if-changed={}", file.display());
                println!("cargo:rustc-link-lib=static={lib}");
            } else if lib == "highs" {
                panic!("OPENGAMS_HIGHS_DIR must contain the static highs library");
            }
        }
        match env::var("CARGO_CFG_TARGET_OS").as_deref() {
            Ok("macos") => println!("cargo:rustc-link-lib=c++"),
            Ok("windows") if msvc => (),
            _ => println!("cargo:rustc-link-lib=stdc++"),
        }
        if header
            .lines()
            .any(|line| line.trim().starts_with("#define ZLIB_FOUND"))
        {
            println!("cargo:rustc-link-lib=z");
        }
        // A per-thread scheduler can be torn down independently of
        // other Rust jobs. Keep older, process-wide schedulers serial.
        let minor = header.lines().find_map(|line| {
            line.trim()
                .strip_prefix("#define HIGHS_VERSION_MINOR ")?
                .trim()
                .parse::<u32>()
                .ok()
        });
        if minor.is_some_and(|version| version >= 16) {
            println!("cargo:rustc-cfg=has_highs_thread_scheduler");
        }
        // Only the library of packages/opengams-fast/build.py has them.
        if header
            .lines()
            .any(|line| line.trim() == "#define OPENGAMS_CORRECTIONS 2")
        {
            println!("cargo:rustc-cfg=has_highs_corrections");
        }
        println!("cargo:rustc-cfg=has_highs");
    }
}
