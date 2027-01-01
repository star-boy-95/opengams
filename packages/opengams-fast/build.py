"""Build the pinned static C++ solver and a single audited extension wheel."""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
URL = (
    "https://files.pythonhosted.org/packages/9f/b1/040e791d2413db80fe232c090ccc3b95abf090818fff2cbd896f1353527c/"
    "highspy-1.16.1.tar.gz"
)
SHA256 = "09d0f85d61ca8b1caa0b7bcaa02e75a51d11aaa5ff789b9d19637a99db6c56d4"

# Two faults of HiGHS 1.16.1 with badly scaled integer models. In all other
# cases the search stays the same, to the last digit.
PATCHES = [
    # HiGHS scales the rows of a MIP. An entry, a row side or a cost can then
    # pass the largest value that an LP of the user may have. HiGHS rejects its
    # own LP, goes on with an empty one, and ends with a memory error or a
    # wrong optimum.
    (
        "highs/mip/HighsLpRelaxation.cpp",
        '  lpsolver.setOptionValue("random_seed", mipsolver.options_mip_->random_seed);\n',
        '  lpsolver.setOptionValue("random_seed", mipsolver.options_mip_->random_seed);\n'
        '  lpsolver.setOptionValue("large_matrix_value", kHighsInf);\n'
        '  lpsolver.setOptionValue("infinite_bound", kHighsInf);\n'
        '  lpsolver.setOptionValue("infinite_cost", kHighsInf);\n',
    ),
    # Rounding can keep this loop from getting on, and it does not look at the
    # time. The row then stays as it is. Usually a few passes per entry do.
    (
        "highs/presolve/HPresolveStrengthenIneq.cpp",
        "    while (true) {\n      if (maxviolation",
        "    for (size_t pass = 0;; ++pass) {\n"
        "      if (pass > 1000 + 10 * positions.size()) {\n"
        "        indices.clear();\n"
        "        break;\n"
        "      }\n"
        "      if (maxviolation",
    ),
]


def patch(source):
    for name, old, new in PATCHES:
        file = source / name
        text = file.read_text(encoding="utf-8")
        if text.count(old) != 1:
            raise ValueError(f"The correction does not fit {name}")
        file.write_text(text.replace(old, new), encoding="utf-8", newline="\n")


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
    patch(source)
    # The sdist omits the CLI and pkg-config template. Neither is built.
    (source / "app").mkdir()
    (source / "app/CMakeLists.txt").touch()
    (source / "highs.pc.in").touch()
    build = work / "build"
    run(
        "cmake",
        "-S",
        source,
        "-B",
        build,
        "-DCMAKE_BUILD_TYPE=Release",
        "-DBUILD_SHARED_LIBS=OFF",
        "-DBUILD_SHARED_EXTRAS_LIB=OFF",
        "-DZLIB=OFF",
        "-DBUILD_TESTING=OFF",
        "-DBUILD_EXAMPLES=OFF",
        "-DBUILD_CXX_EXE=OFF",
        "-DCMAKE_POSITION_INDEPENDENT_CODE=ON",
    )
    run(
        "cmake",
        "--build",
        build,
        "--config",
        "Release",
        "--target",
        "highs",
        "highs_extras",
        "--parallel",
        "2",
    )
    (work / "highs").mkdir()
    config = (build / "HConfig.h").read_text(encoding="utf-8")
    # Tells build.rs to test the corrections.
    config += "\n#define OPENGAMS_CORRECTIONS 2\n"
    (work / "highs/HConfig.h").write_text(config, encoding="utf-8")
    for lib in ("highs", "highs_extras"):
        filename = f"{lib}.lib" if os.name == "nt" else f"lib{lib}.a"
        (path,) = build.rglob(filename)
        shutil.copyfile(path, work / filename)


# Only shared libraries and notices are extracted. No CPython code is used.
MATH = {
    ("darwin", "x86_64"): (
        "https://files.pythonhosted.org/packages/39/d5/078a64abd6fdf8266456d3f4c9f86d7ac3376bd6ffcb2eaff907523e2f5c/gmpy2-2.3.2-cp312-cp312-macosx_10_13_x86_64.whl",
        "32140d926db9b220154cf75bc1257c7f124022128ea45f5d1af8b13540414d1b",
    ),
    ("darwin", "arm64"): (
        "https://files.pythonhosted.org/packages/b4/a9/f5fd0102385b1e8b757bd7a7685c2dcbebfa539aa43384407afd5fc40f19/gmpy2-2.3.2-cp312-cp312-macosx_11_0_arm64.whl",
        "063ec72b67018710e95e573f39d2175d139685d88a527b48765f9fb3f9e10a93",
    ),
    ("linux", "aarch64"): (
        "https://files.pythonhosted.org/packages/09/d1/a852022f360ce73bc56a80964dfbc6146b79592252fb1d4cfa680a0d76a0/gmpy2-2.3.2-cp312-cp312-manylinux2014_aarch64.manylinux_2_17_aarch64.manylinux_2_28_aarch64.whl",
        "83838f152e2adef68ae8ec7b81109f9cefca1358adb1cbccc6c7960e8794f25e",
    ),
    ("linux", "x86_64"): (
        "https://files.pythonhosted.org/packages/9c/f8/76dcf2f0ab305725bd6371f4ee6695cefa2aa60d720023dd24493b36f5de/gmpy2-2.3.2-cp312-cp312-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl",
        "c3021ec352e1b26baf4752f99d88adc9e930f115a053162c127d1c1b2f5783c2",
    ),
    ("win32", "amd64"): (
        "https://files.pythonhosted.org/packages/82/93/a6412972ce31c6ed28a09a23aed1809a20f6556907a503dd83186df39645/gmpy2-2.3.2-cp312-cp312-win_amd64.whl",
        "753baf48bf00b391297622cecc4d33fb3e10966fe3e61c2e6e22a3f387fa6446",
    ),
}


def bundle(work):
    url, digest = MATH[sys.platform, platform.machine().lower()]
    archive = work / "math.zip"
    urllib.request.urlretrieve(url, archive)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
        raise ValueError("Unexpected gmpy2 archive")
    dest = HERE / "python/opengams_fast/_libs"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir()
    with zipfile.ZipFile(archive) as wheel:
        for name in wheel.namelist():
            file = Path(name).name
            if (
                name.startswith("gmpy2.libs/")
                and file.startswith(("libmpfr", "libgmp", "libgcc_s", "libwinpthread"))
                or file in ("COPYING", "COPYING.LESSER")
            ):
                (dest / file).write_bytes(wheel.read(name))


@contextmanager
def wheel_metadata():
    # Only the Windows archive carries winpthreads and libgcc_s. Maturin
    # reads the SPDX expression from the adjacent project file.
    if sys.platform != "win32":
        yield
        return
    project = HERE / "pyproject.toml"
    original = project.read_bytes()
    marker = b'BSD-3-Clause"'
    if original.count(marker) != 1:
        raise ValueError("Missing common wheel license expression")
    try:
        project.write_bytes(
            original.replace(
                marker,
                b'BSD-3-Clause AND (GPL-3.0-or-later WITH GCC-exception-3.1)"',
            )
        )
        yield
    finally:
        project.write_bytes(original)


def main():
    for name in ("LICENSE", "THIRD_PARTY_LICENSES"):
        shutil.copyfile(ROOT / name, HERE / name)
    with tempfile.TemporaryDirectory() as tmp:
        bundle(Path(tmp))
        highs(Path(tmp))
        os.environ["OPENGAMS_HIGHS_DIR"] = tmp
        with wheel_metadata():
            run(
                "maturin",
                "build",
                "--release",
                "--locked",
                "-j",
                "2",
                "-m",
                HERE / "Cargo.toml",
                "-o",
                ROOT / "dist",
                *sys.argv[1:],
            )


if __name__ == "__main__":
    main()
