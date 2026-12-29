"""Build the pinned static C++ solver and a single audited extension wheel."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
URL = ("https://files.pythonhosted.org/packages/9f/b1/040e791d2413db80fe232c090ccc3b95abf090818fff2cbd896f1353527c/"
       "highspy-1.16.1.tar.gz")
SHA256 = "09d0f85d61ca8b1caa0b7bcaa02e75a51d11aaa5ff789b9d19637a99db6c56d4"


def run(*args):
    subprocess.run(args, check=True)


def highs(work):
    archive = work / "highs.tar.gz"
    urllib.request.urlretrieve(URL, archive)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != SHA256:
        raise ValueError("Unexpected HiGHS source archive")
    with tarfile.open(archive) as tar:
        tar.extractall(work, filter="data")
    source = work / "highspy-1.16.1"
    # The sdist omits the CLI and pkg-config template. Neither is built.
    (source / "app").mkdir()
    (source / "app/CMakeLists.txt").touch()
    (source / "highs.pc.in").touch()
    build = work / "build"
    run("cmake", "-S", source, "-B", build, "-DCMAKE_BUILD_TYPE=Release",
        "-DBUILD_SHARED_LIBS=OFF", "-DBUILD_SHARED_EXTRAS_LIB=OFF", "-DZLIB=OFF",
        "-DBUILD_TESTING=OFF", "-DBUILD_EXAMPLES=OFF", "-DBUILD_CXX_EXE=OFF",
        "-DCMAKE_POSITION_INDEPENDENT_CODE=ON")
    run("cmake", "--build", build, "--config", "Release", "--target", "highs", "highs_extras", "--parallel", "2")
    (work / "highs").mkdir()
    shutil.copyfile(build / "HConfig.h", work / "highs/HConfig.h")
    for lib in ("highs", "highs_extras"):
        filename = f"{lib}.lib" if os.name == "nt" else f"lib{lib}.a"
        path, = build.rglob(filename)
        shutil.copyfile(path, work / filename)


def main():
    for name in ("LICENSE", "THIRD_PARTY_LICENSES"):
        shutil.copyfile(ROOT / name, HERE / name)
    with tempfile.TemporaryDirectory() as tmp:
        highs(Path(tmp))
        os.environ["OPENGAMS_HIGHS_DIR"] = tmp
        run("maturin", "build", "--release", "--locked", "-j", "2", "-m", HERE / "Cargo.toml",
            "-o", ROOT / "dist", *sys.argv[1:])


if __name__ == "__main__":
    main()
