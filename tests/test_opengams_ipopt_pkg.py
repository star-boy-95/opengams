"""Tests for the companion opengams-ipopt package, bundler script, and wheel workflow."""

from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import pathlib
import re
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
PKG_ROOT = REPO_ROOT / "packages" / "opengams-ipopt"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "build-ipopt-wheels.yml"

# Load opengams_ipopt and bundle_ipopt cleanly without mutating global install state.
with mock.patch.object(sys, "path", [str(PKG_ROOT), *sys.path]), mock.patch.dict(sys.modules):
    sys.modules.pop("opengams_ipopt", None)
    sys.modules.pop("opengams_ipopt._version", None)
    import opengams_ipopt

from opengams._version import __version__ as ROOT_VERSION  # noqa: E402


def _load_bundle_module():
    script_path = PKG_ROOT / "scripts" / "bundle_ipopt.py"
    spec = importlib.util.spec_from_file_location("opengams_bundle_ipopt", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


bundle_ipopt = _load_bundle_module()

# Realistic verbatim-length sample license texts (>= 80 bytes) for unit testing.
EPL_TEXT = (
    "Eclipse Public License - v 2.0\n\n"
    "THE ACCOMPANYING PROGRAM IS PROVIDED UNDER THE TERMS OF THIS ECLIPSE "
    "PUBLIC LICENSE (\"AGREEMENT\"). ANY USE, REPRODUCTION OR DISTRIBUTION "
    "OF THE PROGRAM CONSTITUTES RECIPIENT'S ACCEPTANCE OF THIS AGREEMENT.\n"
)
CECILL_C_TEXT = (
    "CeCILL-C FREE SOFTWARE LICENSE AGREEMENT\n\n"
    "This Agreement is a Free Software license agreement that is the result of "
    "discussions between its authors in order to ensure compliance with French "
    "and international copyright law for MUMPS.\n"
)
BSD_OPENBLAS_TEXT = (
    "OpenBLAS BSD-3-Clause License\n\n"
    "Redistribution and use in source and binary forms, with or without "
    "modification, are permitted provided that the following conditions are met:\n"
    "1. Redistributions of source code must retain the above copyright notice.\n"
)
APACHE_METIS_TEXT = (
    "Apache License\nVersion 2.0, January 2004\n\n"
    "Licensed under the Apache License, Version 2.0 (the \"License\"); "
    "you may not use METIS except in compliance with the License.\n"
)
GPL3_TEXT = (
    "GNU GENERAL PUBLIC LICENSE\nVersion 3, 29 June 2007\n\n"
    "Copyright (C) 2007 Free Software Foundation, Inc. Everyone is permitted "
    "to copy and distribute verbatim copies of this license document.\n\n"
    "TERMS AND CONDITIONS\n\n"
    "0. Definitions.\n"
)
GCC_RUNTIME_EXCEPTION_TEXT = (
    "GCC RUNTIME LIBRARY EXCEPTION\nVersion 3.1, 31 March 2009\n\n"
    "This GCC Runtime Library Exception (\"Exception\") is an additional "
    "permission under section 7 of the GNU General Public License, version 3 (\"GPLv3\").\n"
    "When you use GCC to compile a program, GCC may combine portions of certain "
    "GCC header files and runtime libraries with the compiled program.\n"
)


def _make_minimal_pe32plus(
    dll_names: list[str],
    *,
    export_forwarders: list[str] | None = None,
) -> bytes:
    """Construct a minimal syntactically valid PE32+ binary with imports and optional export forwarders."""
    e_lfanew = 0x80
    # Layout: DOS header (0x80), PE sig (4) + COFF (20) + OptHeader64 (240) + 1 section (40) = 0x1B8
    # Single section .rdata at RVA 0x1000, file offset 0x200 containing optional import + export tables.
    sec_rva = 0x1000
    sec_raw = 0x200
    section_data = bytearray()

    import_rva = 0
    import_size = 0
    if dll_names:
        import_rva = sec_rva + len(section_data)
        num_descs = len(dll_names) + 1  # null terminator descriptor
        desc_bytes_len = num_descs * 20
        name_table = bytearray()
        descs = bytearray()
        for dll in dll_names:
            name_rva = import_rva + desc_bytes_len + len(name_table)
            name_table.extend(dll.encode("ascii") + b"\x00")
            descs.extend(struct.pack("<IIIII", 0, 0, 0, name_rva, 0))
        descs.extend(b"\x00" * 20)
        idata = bytes(descs) + bytes(name_table)
        import_size = len(idata)
        section_data.extend(idata)

    export_rva = 0
    export_size = 0
    if export_forwarders:
        while len(section_data) % 4 != 0:
            section_data.append(0)
        export_rva = sec_rva + len(section_data)
        # IMAGE_EXPORT_DIRECTORY (40 bytes) + AddressOfFunctions table + forwarder ASCII strings
        funcs_rva = export_rva + 40
        strings_start_rva = funcs_rva + 4 * len(export_forwarders)
        fwd_strings = bytearray()
        func_rvas: list[int] = []
        for fwd in export_forwarders:
            func_rvas.append(strings_start_rva + len(fwd_strings))
            fwd_strings.extend(fwd.encode("ascii") + b"\x00")
        exp_dir = bytearray(40)
        struct.pack_into("<I", exp_dir, 20, len(export_forwarders))  # NumberOfFunctions
        struct.pack_into("<I", exp_dir, 28, funcs_rva)  # AddressOfFunctions
        exp_blob = bytes(exp_dir) + b"".join(struct.pack("<I", rva) for rva in func_rvas) + bytes(fwd_strings)
        export_size = len(exp_blob)
        section_data.extend(exp_blob)

    buf = bytearray(sec_raw + len(section_data))
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, e_lfanew)
    buf[e_lfanew : e_lfanew + 4] = b"PE\x00\x00"
    # COFF: Machine=AMD64, NumberOfSections=1, SizeOfOptionalHeader=240
    struct.pack_into("<HHIIIHH", buf, e_lfanew + 4, 0x8664, 1, 0, 0, 0, 240, 0x2022)
    opt_off = e_lfanew + 24
    struct.pack_into("<H", buf, opt_off, 0x20B)  # PE32+
    struct.pack_into("<I", buf, opt_off + 108, 16)  # NumberOfRvaAndSizes
    # DataDirectory[0] (Export Table) is at opt_off + 112
    struct.pack_into("<II", buf, opt_off + 112, export_rva, export_size)
    # DataDirectory[1] (Import Table) is at opt_off + 112 + 8
    struct.pack_into("<II", buf, opt_off + 120, import_rva, import_size)
    # Section header at opt_off + 240
    sec_off = opt_off + 240
    buf[sec_off : sec_off + 8] = b".rdata\x00\x00"
    struct.pack_into("<IIII", buf, sec_off + 8, len(section_data), sec_rva, len(section_data), sec_raw)
    buf[sec_raw : sec_raw + len(section_data)] = section_data
    return bytes(buf)


def _create_synthetic_conda_prefix(
    root: pathlib.Path,
    *,
    platform_tag: str = "manylinux_2_28_x86_64",
    include_metis: bool = True,
    include_gfortran: bool = True,
    omit_license_pkg: str | None = None,
    pure_gpl_pkg: bool = False,
) -> tuple[pathlib.Path, pathlib.Path, dict[str, list[str]]]:
    """Build a synthetic conda-forge prefix + pkgs cache for end-to-end bundler tests."""
    prefix = root / "prefix"
    pkgs_dir = root / "pkgs"
    meta_dir = prefix / "conda-meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    pkgs_dir.mkdir(parents=True, exist_ok=True)

    spec = bundle_ipopt.infer_platform_spec(platform_tag)
    lib_dir = prefix / spec.lib_subdirs[0]
    lib_dir.mkdir(parents=True, exist_ok=True)

    if spec.os_family == "darwin":
        names = {
            "ipopt": "libipopt.3.dylib",
            "ipopt_real": "libipopt.3.14.17.dylib",
            "mumps": "libdmumps_seq.dylib",
            "mpiseq": "libmpiseq_seq.dylib",
            "openblas": "libopenblas.0.dylib",
            "blas_link": "libblas.3.dylib",
            "metis": "libmetis.dylib",
            "gfortran": "libgfortran.5.dylib",
        }
        sys_dep = "/usr/lib/libSystem.B.dylib"
    elif spec.os_family == "windows":
        names = {
            "ipopt": "ipopt-3.dll",
            "ipopt_real": "ipopt-3.dll",
            "mumps": "dmumps_seq.dll",
            "mpiseq": "mpiseq_seq.dll",
            "openblas": "openblas.dll",
            "blas_link": "openblas.dll",
            "metis": "metis.dll",
            "gfortran": "libgfortran-5.dll",
        }
        sys_dep = "KERNEL32.dll"
    else:
        names = {
            "ipopt": "libipopt.so.3",
            "ipopt_real": "libipopt.so.3.14.17",
            "mumps": "libdmumps_seq.so.5.7",
            "mpiseq": "libmpiseq_seq.so.5.7",
            "openblas": "libopenblas.so.0",
            "blas_link": "libblas.so.3",
            "metis": "libmetis.so",
            "gfortran": "libgfortran.so.5",
        }
        sys_dep = "libc.so.6"

    rel_sub = spec.lib_subdirs[0]

    def _write_lib(fname: str, payload: bytes = b"\x7fELF-synthetic-lib") -> pathlib.Path:
        p = lib_dir / fname
        p.write_bytes(payload)
        return p

    # Create primary ipopt (as symlink on POSIX to test symlink dereferencing)
    if names["ipopt"] != names["ipopt_real"]:
        _write_lib(names["ipopt_real"], b"IPOPT-REAL-BINARY")
        (lib_dir / names["ipopt"]).symlink_to(names["ipopt_real"])
    else:
        _write_lib(names["ipopt"], b"IPOPT-REAL-BINARY")

    _write_lib(names["mumps"], b"MUMPS-SEQ-BINARY")
    _write_lib(names["mpiseq"], b"MPISEQ-SEQ-BINARY")
    _write_lib(names["openblas"], b"OPENBLAS-BINARY")
    if names["blas_link"] != names["openblas"]:
        (lib_dir / names["blas_link"]).symlink_to(names["openblas"])

    ipopt_deps = [sys_dep, names["mumps"], names["blas_link"]]
    mumps_deps = [sys_dep, names["mpiseq"], names["blas_link"]]
    dep_map: dict[str, list[str]] = {
        names["ipopt"]: ipopt_deps,
        names["mumps"]: mumps_deps,
        names["mpiseq"]: [sys_dep],
        names["openblas"]: [sys_dep],
        names["blas_link"]: [sys_dep],
    }

    pkg_specs: list[tuple[str, str, str, list[str], dict[str, str]]] = [
        (
            "ipopt",
            "3.14.17",
            "EPL-2.0",
            sorted({f"{rel_sub}/{names['ipopt']}", f"{rel_sub}/{names['ipopt_real']}"}),
            {"LICENSE": EPL_TEXT},
        ),
        (
            "mumps-seq",
            "5.7.3",
            "CeCILL-C",
            [f"{rel_sub}/{names['mumps']}", f"{rel_sub}/{names['mpiseq']}"],
            {"LICENSE": CECILL_C_TEXT},
        ),
        (
            "libopenblas",
            "0.3.28",
            "BSD-3-Clause",
            [f"{rel_sub}/{names['openblas']}"],
            {"LICENSE": BSD_OPENBLAS_TEXT},
        ),
        # Empty metapackage wrapper (like conda-forge libblas/libgcc-ng) with no license file of its own.
        (
            "libblas",
            "3.9.0",
            "BSD-3-Clause",
            [f"{rel_sub}/{names['blas_link']}"] if names["blas_link"] != names["openblas"] else [],
            {},
        ),
    ]

    if include_metis:
        _write_lib(names["metis"], b"METIS-BINARY")
        mumps_deps.append(names["metis"])
        dep_map[names["metis"]] = [sys_dep]
        pkg_specs.append(
            (
                "metis",
                "5.1.0",
                "GPL-3.0-only" if pure_gpl_pkg else "Apache-2.0",
                [f"{rel_sub}/{names['metis']}"],
                {"LICENSE.txt": APACHE_METIS_TEXT},
            )
        )

    if include_gfortran:
        _write_lib(names["gfortran"], b"GFORTRAN-BINARY")
        mumps_deps.append(names["gfortran"])
        dep_map[names["openblas"]].append(names["gfortran"])
        dep_map[names["gfortran"]] = [sys_dep]
        pkg_specs.append(
            (
                "libgfortran5",
                "14.2.0",
                "GPL-3.0-or-later WITH GCC-exception-3.1",
                [f"{rel_sub}/{names['gfortran']}"],
                {
                    "COPYING3": GPL3_TEXT,
                    "COPYING.RUNTIME": GCC_RUNTIME_EXCEPTION_TEXT,
                },
            )
        )

    for pkg_name, ver, spdx, files, lic_map in pkg_specs:
        stem = f"{pkg_name}-{ver}-0"
        extracted = pkgs_dir / stem
        lic_dir = extracted / "info" / "licenses"
        if pkg_name != omit_license_pkg and lic_map:
            lic_dir.mkdir(parents=True, exist_ok=True)
            for fname, body in lic_map.items():
                (lic_dir / fname).write_text(body, encoding="utf-8")
        meta = {
            "name": pkg_name,
            "version": ver,
            "build": "0",
            "license": spdx,
            "extracted_package_dir": str(extracted),
            "files": files,
        }
        (meta_dir / f"{stem}.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    return prefix, pkgs_dir, dep_map


class TestOpengamsIpoptMetadata(unittest.TestCase):
    """Verify PEP 639 metadata and package layout for packages/opengams-ipopt/."""

    def test_pyproject_is_pep639_compliant_and_zero_dep(self) -> None:
        pyproject = (PKG_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('name = "opengams-ipopt"', pyproject)
        self.assertIn('license = "MIT"', pyproject)
        self.assertIn('license-files = ["LICENSE", "THIRD_PARTY_LICENSES", "licenses/*"]', pyproject)
        self.assertIn('requires-python = ">=3.10"', pyproject)
        self.assertIn("dependencies = []", pyproject)
        self.assertIn('requires = ["setuptools>=77"]', pyproject)

        # The package keeps its version while its library does not change.
        # OpenGAMS asks for exactly this version or a newer one.
        version = opengams_ipopt.__version__
        self.assertEqual(bundle_ipopt.read_package_version(PKG_ROOT), version)
        wanted = re.findall(r'"opengams-ipopt>=([^;]+);', (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(wanted, [version] * 3)
        self.assertLessEqual([int(n) for n in version.split(".")], [int(n) for n in ROOT_VERSION.split(".")])

    def test_license_and_readme_hygiene(self) -> None:
        self.assertTrue((PKG_ROOT / "LICENSE").is_file())
        self.assertTrue((PKG_ROOT / "THIRD_PARTY_LICENSES").is_file())
        readme = (PKG_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("not affiliated with or\nendorsed by", readme)
        self.assertNotIn("World Bank", readme)


class TestOpengamsIpoptDiscoveryAPI(unittest.TestCase):
    """Verify opengams_ipopt public discovery and preload API."""

    def test_unstaged_checkout_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_libs = pathlib.Path(tmp) / "_libs"
            empty_libs.mkdir()
            (empty_libs / ".gitkeep").write_text("", encoding="utf-8")
            with mock.patch.object(opengams_ipopt, "libs_dir", return_value=empty_libs):
                with self.assertRaises(FileNotFoundError):
                    opengams_ipopt.library_path()
                meta = opengams_ipopt.info()
                self.assertEqual(
                    set(meta.keys()),
                    {"package_version", "ipopt_version", "platform", "library_path", "bundled_libs"},
                )
                self.assertEqual(meta["package_version"], opengams_ipopt.__version__)
                self.assertIsNone(meta["ipopt_version"])
                self.assertIsNone(meta["library_path"])
                self.assertEqual(meta["bundled_libs"], [])
                # Safe no-op on empty directory
                opengams_ipopt.preload_dependencies()

    def test_staged_discovery_manifest_and_platform_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            libs = pathlib.Path(tmp) / "_libs"
            libs.mkdir()
            (libs / "libipopt.so.3").write_bytes(b"fake-ipopt")
            (libs / "libdmumps_seq.so.5.7").write_bytes(b"fake-mumps")
            (libs / ".gitkeep").write_text("", encoding="utf-8")
            (libs / "_manifest.json").write_text(
                json.dumps(
                    {
                        "ipopt_version": "3.14.17",
                        "platform": "manylinux_2_28_x86_64",
                        "library_filename": "libipopt.so.3",
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(opengams_ipopt, "libs_dir", return_value=libs):
                found = opengams_ipopt.library_path()
                self.assertEqual(found, (libs / "libipopt.so.3").resolve())
                meta = opengams_ipopt.info()
                self.assertEqual(meta["ipopt_version"], "3.14.17")
                self.assertEqual(meta["platform"], "manylinux_2_28_x86_64")
                self.assertEqual(meta["library_path"], str(found))
                self.assertEqual(meta["bundled_libs"], ["libdmumps_seq.so.5.7", "libipopt.so.3"])

    def test_manifest_traversal_filename_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "outside.so").write_bytes(b"outside")
            libs = root / "_libs"
            libs.mkdir()
            (libs / "libipopt.3.dylib").write_bytes(b"inside")
            (libs / "_manifest.json").write_text(
                json.dumps({"library_filename": "../outside.so"}),
                encoding="utf-8",
            )
            found = opengams_ipopt._find_ipopt_library(
                libs, opengams_ipopt._load_manifest(libs), platform_name="darwin"
            )
            self.assertEqual(found, (libs / "libipopt.3.dylib").resolve())

    def test_preload_dependencies_sets_single_thread_defaults_and_windows_dll_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            libs = pathlib.Path(tmp) / "_libs"
            libs.mkdir()
            (libs / "openblas.dll").write_bytes(b"fake")
            (libs / "dmumps_seq.dll").write_bytes(b"fake")
            (libs / "_manifest.json").write_text(
                json.dumps({"preload_order": ["openblas.dll", "../evil.dll", "dmumps_seq.dll"]}),
                encoding="utf-8",
            )

            fake_dll_handle = object()
            fake_cdll_calls: list[str] = []

            def fake_cdll(path: str, *args, **kwargs):
                fake_cdll_calls.append(pathlib.Path(path).name)
                return mock.MagicMock()

            env_patch = {"PATH": "C:\\Windows\\System32", "OMP_NUM_THREADS": "4"}
            with (
                mock.patch.dict(os.environ, env_patch, clear=True),
                mock.patch.object(opengams_ipopt, "libs_dir", return_value=libs),
                mock.patch.object(opengams_ipopt, "_DLL_DIR_HANDLES", {}),
                mock.patch.object(opengams_ipopt, "_PRELOADED_HANDLES", {}),
                mock.patch.object(sys, "platform", "win32"),
                mock.patch.object(os, "add_dll_directory", create=True, return_value=fake_dll_handle) as add_dir,
                mock.patch.object(ctypes, "CDLL", side_effect=fake_cdll),
            ):
                opengams_ipopt.preload_dependencies()
                opengams_ipopt.preload_dependencies()  # Idempotent second call

                # User-provided OMP_NUM_THREADS is preserved; unset defaults become "1".
                self.assertEqual(os.environ["OMP_NUM_THREADS"], "4")
                self.assertEqual(os.environ["OPENBLAS_NUM_THREADS"], "1")
                self.assertEqual(os.environ["MKL_NUM_THREADS"], "1")
                self.assertEqual(os.environ["VECLIB_MAXIMUM_THREADS"], "1")

                add_dir.assert_called_once_with(str(libs))
                self.assertTrue(os.environ["PATH"].startswith(str(libs)))
                # Traversal entry skipped; legitimate deps preloaded once in order.
                self.assertEqual(fake_cdll_calls, ["openblas.dll", "dmumps_seq.dll"])


class TestWheelTagsAndBundler(unittest.TestCase):
    """Verify wheel tag generation, staging, relocation, and PE/GLIBC checks."""

    def test_wheel_tag_and_filename_generation(self) -> None:
        for plat in (
            "macosx_14_0_arm64",
            "macosx_11_0_x86_64",
            "manylinux_2_28_x86_64",
            "manylinux_2_28_aarch64",
            "win_amd64",
        ):
            self.assertEqual(bundle_ipopt.make_wheel_tag(plat), f"py3-none-{plat}")
            self.assertEqual(
                bundle_ipopt.make_wheel_filename("0.4.0", plat),
                f"opengams_ipopt-0.4.0-py3-none-{plat}.whl",
            )

        for bad in ("", "any", "ANY", "linux-x86_64", "../win_amd64", "macosx_14_0_ARM64"):
            with self.assertRaises(bundle_ipopt.BundleError, msg=f"Should reject {bad!r}"):
                bundle_ipopt.validate_platform_tag(bad)

    def test_mpi_library_guard_allows_mpiseq_and_rejects_real_mpi(self) -> None:
        self.assertFalse(bundle_ipopt.is_forbidden_mpi_library("libmpiseq_seq.so.5.7"))
        self.assertFalse(bundle_ipopt.is_forbidden_mpi_library("mpiseq_seq.dll"))
        self.assertFalse(bundle_ipopt.is_forbidden_mpi_library("libdmumps_seq.dylib"))

        for forbidden in (
            "libmpi.so.40",
            "libmpich.so.12",
            "libopen-pal.so.40",
            "msmpi.dll",
            "libdmumps_mpi.so",
            "libptscotch.so.7",
        ):
            self.assertTrue(
                bundle_ipopt.is_forbidden_mpi_library(forbidden),
                f"Should flag {forbidden!r} as forbidden parallel MPI",
            )

    def test_parse_pe_imports_on_synthetic_pe32plus(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dll = pathlib.Path(tmp) / "ipopt-3.dll"
            dll.write_bytes(_make_minimal_pe32plus(["KERNEL32.dll", "dmumps_seq.dll", "openblas.dll"]))
            self.assertEqual(
                bundle_ipopt.parse_pe_imports(dll),
                ["KERNEL32.dll", "dmumps_seq.dll", "openblas.dll"],
            )

    def test_parse_pe_export_forwarders_discovers_openblas_and_recurses(self) -> None:
        """Windows libblas.dll / liblapack.dll forward exports to openblas.dll via Export Directory."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bin_dir = root / "prefix" / "Library" / "bin"
            bin_dir.mkdir(parents=True)
            # ipopt-3.dll imports libblas.dll; libblas.dll has NO imports, ONLY export forwarders to openblas.dll;
            # openblas.dll imports libomp.dll.
            (bin_dir / "ipopt-3.dll").write_bytes(_make_minimal_pe32plus(["KERNEL32.dll", "libblas.dll"]))
            (bin_dir / "libblas.dll").write_bytes(
                _make_minimal_pe32plus(
                    [],
                    export_forwarders=["openblas.dgemm_", "openblas.daxpy_", "KERNEL32.Sleep"],
                )
            )
            (bin_dir / "openblas.dll").write_bytes(_make_minimal_pe32plus(["KERNEL32.dll", "libomp.dll"]))
            (bin_dir / "libomp.dll").write_bytes(_make_minimal_pe32plus(["KERNEL32.dll"]))

            self.assertEqual(
                bundle_ipopt.parse_pe_imports(bin_dir / "libblas.dll"),
                ["openblas.dll", "KERNEL32.dll"],
            )

            spec = bundle_ipopt.infer_platform_spec("win_amd64")
            staged = bundle_ipopt.stage_libraries(root / "prefix", root / "out_libs", spec)
            self.assertEqual(
                sorted(staged.staged_files),
                ["ipopt-3.dll", "libblas.dll", "libomp.dll", "openblas.dll"],
            )
            # Colocation verification also uses parse_pe_imports and succeeds when all forwarded DLLs are present.
            bundle_ipopt.relocate_libraries(root / "out_libs", spec)

    def test_manylinux_glibc_ceiling_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            libs = pathlib.Path(tmp) / "_libs"
            libs.mkdir()
            (libs / "libipopt.so.3").write_bytes(b"elf")

            ok_readelf = "0x0010:   Name: GLIBC_2.17\n0x0020:   Name: GLIBC_2.28\n"
            max_ver = bundle_ipopt.verify_manylinux_glibc_ceiling(
                libs,
                "manylinux_2_28_x86_64",
                cmd_runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout=ok_readelf, stderr=""),
            )
            self.assertEqual(max_ver, (2, 28))

            bad_readelf = "0x0010:   Name: GLIBC_2.28\n0x0020:   Name: GLIBC_2.34\n"
            with self.assertRaises(bundle_ipopt.RelocationError) as ctx:
                bundle_ipopt.verify_manylinux_glibc_ceiling(
                    libs,
                    "manylinux_2_28_x86_64",
                    cmd_runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout=bad_readelf, stderr=""),
                )
            self.assertIn("GLIBC_2.34", str(ctx.exception))

    def test_relocate_macos_invokes_install_name_tool_and_codesign(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            libs = pathlib.Path(tmp) / "_libs"
            libs.mkdir()
            (libs / "libipopt.3.dylib").write_bytes(b"macho")
            (libs / "libdmumps_seq.dylib").write_bytes(b"macho")

            dep_map = {
                "libipopt.3.dylib": ["/usr/lib/libSystem.B.dylib", "@rpath/libdmumps_seq.dylib"],
                "libdmumps_seq.dylib": ["/usr/lib/libSystem.B.dylib"],
            }
            recorded_cmds: list[list[str]] = []

            def fake_runner(cmd):
                recorded_cmds.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            spec = bundle_ipopt.infer_platform_spec("macosx_14_0_arm64")
            bundle_ipopt.relocate_libraries(
                libs,
                spec,
                dependency_inspector=lambda p, _os: dep_map[p.name],
                cmd_runner=fake_runner,
            )

            self.assertTrue(
                any(
                    c[:3] == ["install_name_tool", "-change", "@rpath/libdmumps_seq.dylib"]
                    and c[3] == "@loader_path/libdmumps_seq.dylib"
                    for c in recorded_cmds
                ),
                recorded_cmds,
            )
            codesign_targets = [pathlib.Path(c[-1]).name for c in recorded_cmds if c[0] == "codesign"]
            self.assertEqual(sorted(codesign_targets), ["libdmumps_seq.dylib", "libipopt.3.dylib"])

    def test_stage_libraries_rejects_mpi_dependency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            prefix, _, dep_map = _create_synthetic_conda_prefix(root, platform_tag="manylinux_2_28_x86_64")
            (prefix / "lib" / "libmpi.so.40").write_bytes(b"mpi")
            dep_map["libdmumps_seq.so.5.7"].append("libmpi.so.40")
            spec = bundle_ipopt.infer_platform_spec("manylinux_2_28_x86_64")
            with self.assertRaises(bundle_ipopt.BundleError) as ctx:
                bundle_ipopt.stage_libraries(
                    prefix,
                    root / "out_libs",
                    spec,
                    dependency_inspector=lambda p, _os: dep_map.get(p.name, []),
                )
            self.assertIn("MPI", str(ctx.exception))


class TestLicenseBundleValidator(unittest.TestCase):
    """Verify strict third-party license bundle validation catches every gap."""

    def _write_full_licenses(self, lic_dir: pathlib.Path) -> None:
        lic_dir.mkdir(parents=True, exist_ok=True)
        (lic_dir / "ipopt--LICENSE").write_text(EPL_TEXT, encoding="utf-8")
        (lic_dir / "mumps-seq--LICENSE").write_text(CECILL_C_TEXT, encoding="utf-8")
        (lic_dir / "libopenblas--LICENSE").write_text(BSD_OPENBLAS_TEXT, encoding="utf-8")
        (lic_dir / "metis--LICENSE.txt").write_text(APACHE_METIS_TEXT, encoding="utf-8")
        (lic_dir / "libgfortran5--COPYING3").write_text(GPL3_TEXT, encoding="utf-8")
        (lic_dir / "libgfortran5--COPYING.RUNTIME").write_text(GCC_RUNTIME_EXCEPTION_TEXT, encoding="utf-8")

    def test_complete_license_bundle_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lic_dir = pathlib.Path(tmp) / "licenses"
            self._write_full_licenses(lic_dir)
            bundled = [
                "libipopt.so.3",
                "libdmumps_seq.so.5.7",
                "libopenblas.so.0",
                "libmetis.so",
                "libgfortran.so.5",
            ]
            report = bundle_ipopt.validate_license_bundle(lic_dir, bundled, strict=True)
            self.assertTrue(report.ok)
            self.assertEqual(
                set(report.matched_categories.keys()),
                {"ipopt", "mumps", "blas_lapack", "metis", "gcc_runtime"},
            )

    def test_missing_any_required_license_fails_strict(self) -> None:
        bundled = [
            "libipopt.so.3",
            "libdmumps_seq.so.5.7",
            "libopenblas.so.0",
            "libmetis.so",
            "libgfortran.so.5",
        ]
        cases = [
            ("ipopt--LICENSE", "ipopt"),
            ("mumps-seq--LICENSE", "mumps"),
            ("libopenblas--LICENSE", "blas_lapack"),
            ("metis--LICENSE.txt", "metis"),
            ("libgfortran5--COPYING.RUNTIME", "gcc_runtime"),
            ("libgfortran5--COPYING3", "gcc_runtime"),
        ]
        for filename_to_remove, expected_missing in cases:
            with self.subTest(removed=filename_to_remove):
                with tempfile.TemporaryDirectory() as tmp:
                    lic_dir = pathlib.Path(tmp) / "licenses"
                    self._write_full_licenses(lic_dir)
                    (lic_dir / filename_to_remove).unlink()
                    with self.assertRaises(bundle_ipopt.LicenseBundleError) as ctx:
                        bundle_ipopt.validate_license_bundle(lic_dir, bundled, strict=True)
                    self.assertIn(expected_missing, str(ctx.exception))

    def test_placeholder_notice_and_stub_files_fail_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lic_dir = pathlib.Path(tmp) / "licenses"
            lic_dir.mkdir()
            (lic_dir / "NOTICE.txt").write_text("placeholder only\n" * 20, encoding="utf-8")
            report = bundle_ipopt.validate_license_bundle(lic_dir, ["libipopt.so.3"], strict=False)
            self.assertFalse(report.ok)
            self.assertEqual(set(report.missing_categories), {"ipopt", "mumps", "blas_lapack"})

            # Truncated stub file (< 80 bytes) must be flagged as empty/truncated.
            self._write_full_licenses(lic_dir)
            (lic_dir / "ipopt--LICENSE").write_text("EPL-2.0", encoding="utf-8")
            report2 = bundle_ipopt.validate_license_bundle(lic_dir, ["libipopt.so.3"], strict=False)
            self.assertFalse(report2.ok)
            self.assertIn("ipopt--LICENSE", report2.empty_files)

    def test_gcc_runtime_exception_alone_without_full_gpl3_fails_strict(self) -> None:
        """Supplying ONLY RUNTIME.LIBRARY.EXCEPTION (which mentions 'GNU General Public License') must FAIL."""
        with tempfile.TemporaryDirectory() as tmp:
            lic_dir = pathlib.Path(tmp) / "licenses"
            self._write_full_licenses(lic_dir)
            (lic_dir / "libgfortran5--COPYING3").unlink()
            # Ensure the exception file itself contains the phrase "GNU General Public License".
            self.assertIn("GNU General Public License", GCC_RUNTIME_EXCEPTION_TEXT)
            bundled = [
                "libipopt.so.3",
                "libdmumps_seq.so.5.7",
                "libopenblas.so.0",
                "libmetis.so",
                "libgfortran.so.5",
            ]
            with self.assertRaises(bundle_ipopt.LicenseBundleError) as ctx:
                bundle_ipopt.validate_license_bundle(lic_dir, bundled, strict=True)
            self.assertIn("gcc_runtime", str(ctx.exception))

    def test_conda_meta_files_license_discovery_and_gpl3_fallback(self) -> None:
        """libgcc/libgfortran5/libstdcxx store licenses in conda-meta 'files' under share/licenses/<other>/."""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            prefix, pkgs_dir, dep_map = _create_synthetic_conda_prefix(
                root,
                platform_tag="manylinux_2_28_x86_64",
                include_gfortran=False,
            )
            # Add libgcc + libgfortran5 with NO info/licenses dir, only share/licenses/<alt>/RUNTIME.LIBRARY.EXCEPTION
            (prefix / "lib" / "libgcc_s.so.1").write_bytes(b"GCC-BINARY")
            (prefix / "lib" / "libgfortran.so.5").write_bytes(b"GFORTRAN-BINARY")
            gcc_exc = prefix / "share" / "licenses" / "gcc-libs" / "RUNTIME.LIBRARY.EXCEPTION"
            gcc_exc.parent.mkdir(parents=True, exist_ok=True)
            gcc_exc.write_text(GCC_RUNTIME_EXCEPTION_TEXT, encoding="utf-8")
            gf_exc = prefix / "share" / "licenses" / "libgfortran" / "RUNTIME.LIBRARY.EXCEPTION"
            gf_exc.parent.mkdir(parents=True, exist_ok=True)
            gf_exc.write_text(GCC_RUNTIME_EXCEPTION_TEXT + "\n(libgfortran)\n", encoding="utf-8")

            for pkg_name, lib_file, lic_rel in (
                ("libgcc", "lib/libgcc_s.so.1", "share/licenses/gcc-libs/RUNTIME.LIBRARY.EXCEPTION"),
                ("libgfortran5", "lib/libgfortran.so.5", "share/licenses/libgfortran/RUNTIME.LIBRARY.EXCEPTION"),
            ):
                meta = {
                    "name": pkg_name,
                    "version": "16.2.0",
                    "build": "0",
                    "license": "GPL-3.0-only WITH GCC-exception-3.1",
                    "extracted_package_dir": str(pkgs_dir / f"{pkg_name}-16.2.0-0"),
                    "files": [lib_file, lic_rel],
                }
                (prefix / "conda-meta" / f"{pkg_name}-16.2.0-0.json").write_text(
                    json.dumps(meta, indent=2), encoding="utf-8"
                )

            staged_map = {
                "libipopt.so.3": prefix / "lib" / "libipopt.so.3",
                "libdmumps_seq.so.5.7": prefix / "lib" / "libdmumps_seq.so.5.7",
                "libopenblas.so.0": prefix / "lib" / "libopenblas.so.0",
                "libmetis.so": prefix / "lib" / "libmetis.so",
                "libgcc_s.so.1": prefix / "lib" / "libgcc_s.so.1",
                "libgfortran.so.5": prefix / "lib" / "libgfortran.so.5",
            }
            dest_lic = root / "collected_licenses"
            collected = bundle_ipopt.collect_licenses(prefix, staged_map, dest_lic, pkgs_dir=pkgs_dir)
            self.assertTrue(collected.package_license_map.get("libgcc"))
            self.assertTrue(collected.package_license_map.get("libgfortran5"))
            self.assertTrue(any("COPYING3-GPL-3.0" in p.name for p in collected.collected_files))
            report = bundle_ipopt.validate_license_bundle(
                dest_lic,
                list(staged_map.keys()),
                package_license_map=collected.package_license_map,
                contributing_packages=collected.contributing_packages,
                strict=True,
            )
            self.assertTrue(report.ok)
            self.assertIn("gcc_runtime", report.matched_categories)

    def test_disallowed_pure_gpl_package_fails(self) -> None:
        self.assertTrue(bundle_ipopt.is_disallowed_copyleft_license("GPL-3.0-only"))
        self.assertTrue(bundle_ipopt.is_disallowed_copyleft_license("GPL-2.0-or-later"))
        self.assertTrue(bundle_ipopt.is_disallowed_copyleft_license("AGPL-3.0-only"))
        self.assertFalse(bundle_ipopt.is_disallowed_copyleft_license("GPL-3.0-or-later WITH GCC-exception-3.1"))
        self.assertFalse(bundle_ipopt.is_disallowed_copyleft_license("LGPL-2.1-or-later"))
        self.assertFalse(bundle_ipopt.is_disallowed_copyleft_license("EPL-2.0"))
        self.assertFalse(bundle_ipopt.is_disallowed_copyleft_license("CeCILL-C"))

    def test_find_license_files_in_micromamba_210_nested_https_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            prefix = root / "prefix"
            prefix.mkdir()
            pkgs_dir = root / "pkgs"
            nested_lic_dir = (
                pkgs_dir
                / "https"
                / "conda.anaconda.org"
                / "conda-forge"
                / "linux-64"
                / "ipopt-3.14.19-h12345_0"
                / "info"
                / "licenses"
            )
            nested_lic_dir.mkdir(parents=True)
            (nested_lic_dir / "LICENSE").write_text("Eclipse Public License - v 2.0\n" + "x" * 200, encoding="utf-8")
            pkg = bundle_ipopt.CondaPackageInfo(
                name="ipopt",
                version="3.14.19",
                build="h12345_0",
                license="EPL-2.0",
                extracted_package_dir=None,
                files=(),
                meta_stem="ipopt-3.14.19-h12345_0",
            )
            found = bundle_ipopt._find_package_license_files(pkg, prefix, pkgs_dir, None)
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0][0].name, "LICENSE")


class TestEndToEndWheelBuildAndVerification(unittest.TestCase):
    """Test complete synthetic wheel build, retagging, RECORD checks, and license bundling."""

    def test_end_to_end_build_and_verify_linux_macos_windows(self) -> None:
        for plat in ("manylinux_2_28_x86_64", "macosx_14_0_arm64", "win_amd64"):
            with self.subTest(platform_tag=plat):
                with tempfile.TemporaryDirectory() as tmp:
                    root = pathlib.Path(tmp)
                    prefix, pkgs_dir, dep_map = _create_synthetic_conda_prefix(root, platform_tag=plat)
                    out_dir = root / "dist"
                    report = bundle_ipopt.bundle_ipopt_wheel(
                        prefix=prefix,
                        pkgs_dir=pkgs_dir,
                        platform_tag=plat,
                        output_dir=out_dir,
                        builder="stdlib",
                        skip_relocate=True,
                        run_twine=False,
                        dependency_inspector=lambda p, _os: dep_map.get(p.name, []),
                    )
                    self.assertEqual(report.wheel_tag, f"py3-none-{plat}")
                    self.assertTrue(report.wheel_path.name.endswith(f"-py3-none-{plat}.whl"))
                    self.assertIn("LICENSE", report.license_files)
                    self.assertIn("THIRD_PARTY_LICENSES", report.license_files)
                    self.assertTrue(any("ipopt--LICENSE" in f for f in report.license_files))
                    self.assertTrue(any("mumps-seq--LICENSE" in f for f in report.license_files))
                    self.assertTrue(any("libopenblas--LICENSE" in f for f in report.license_files))

                    # Verify manifest inside the wheel records exact version & preload_order.
                    with zipfile.ZipFile(report.wheel_path, "r") as zf:
                        manifest = json.loads(zf.read("opengams_ipopt/_libs/_manifest.json").decode("utf-8"))
                        self.assertEqual(manifest["ipopt_version"], "3.14.17")
                        self.assertEqual(manifest["platform"], plat)
                        self.assertNotIn(manifest["library_filename"], manifest["preload_order"])
                        self.assertNotIn("opengams_ipopt/_libs/.gitkeep", zf.namelist())

    def test_bundler_fails_if_contributing_package_lacks_license_or_is_pure_gpl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            prefix, pkgs_dir, dep_map = _create_synthetic_conda_prefix(
                root, omit_license_pkg="mumps-seq"
            )
            with self.assertRaises(bundle_ipopt.LicenseBundleError):
                bundle_ipopt.bundle_ipopt_wheel(
                    prefix=prefix,
                    pkgs_dir=pkgs_dir,
                    platform_tag="manylinux_2_28_x86_64",
                    output_dir=root / "dist",
                    builder="stdlib",
                    skip_relocate=True,
                    run_twine=False,
                    dependency_inspector=lambda p, _os: dep_map.get(p.name, []),
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            prefix, pkgs_dir, dep_map = _create_synthetic_conda_prefix(root, pure_gpl_pkg=True)
            with self.assertRaises(bundle_ipopt.LicenseBundleError) as ctx:
                bundle_ipopt.bundle_ipopt_wheel(
                    prefix=prefix,
                    pkgs_dir=pkgs_dir,
                    platform_tag="manylinux_2_28_x86_64",
                    output_dir=root / "dist",
                    builder="stdlib",
                    skip_relocate=True,
                    run_twine=False,
                    dependency_inspector=lambda p, _os: dep_map.get(p.name, []),
                )
            self.assertIn("pure GPL", str(ctx.exception))

    def test_retag_wheel_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            prefix, pkgs_dir, dep_map = _create_synthetic_conda_prefix(
                root, platform_tag="manylinux_2_28_x86_64"
            )
            out_dir = root / "dist"
            report = bundle_ipopt.bundle_ipopt_wheel(
                prefix=prefix,
                pkgs_dir=pkgs_dir,
                platform_tag="manylinux_2_28_x86_64",
                output_dir=out_dir,
                builder="stdlib",
                skip_relocate=True,
                run_twine=False,
                dependency_inspector=lambda p, _os: dep_map.get(p.name, []),
            )

            # Retag to aarch64 and re-verify RECORD integrity.
            retagged = bundle_ipopt.retag_wheel(
                report.wheel_path,
                "manylinux_2_28_aarch64",
                output_dir=root / "retagged",
            )
            verified = bundle_ipopt.verify_wheel(retagged, "manylinux_2_28_aarch64", run_twine=False)
            self.assertEqual(verified.wheel_tag, "py3-none-manylinux_2_28_aarch64")

            # Tamper with a file inside the zip without updating RECORD -> must fail verification.
            tampered = root / "tampered.whl"
            with zipfile.ZipFile(retagged, "r") as zin, zipfile.ZipFile(tampered, "w") as zout:
                for info in zin.infolist():
                    data = zin.read(info.filename)
                    if info.filename == "opengams_ipopt/_version.py":
                        data += b"\n# tampered\n"
                    zout.writestr(info, data)
            tampered_named = root / retagged.name
            tampered.replace(tampered_named)
            with self.assertRaises(bundle_ipopt.WheelVerificationError) as ctx:
                bundle_ipopt.verify_wheel(tampered_named, "manylinux_2_28_aarch64", run_twine=False)
            self.assertIn("RECORD checksum/size mismatch", str(ctx.exception))


class TestBuildIpoptWheelsWorkflow(unittest.TestCase):
    """Static security and allowlist checks for .github/workflows/build-ipopt-wheels.yml."""

    ALLOWED_ACTIONS = frozenset(
        {
            "actions/checkout",
            "actions/setup-python",
            "actions/upload-artifact",
            "actions/download-artifact",
        }
    )

    def test_workflow_actions_are_sha_pinned_and_allowlisted(self) -> None:
        self.assertTrue(WORKFLOW_PATH.is_file(), f"Missing {WORKFLOW_PATH}")
        text = WORKFLOW_PATH.read_text(encoding="utf-8")

        # Collect canonical SHAs from publish.yml (which uses all 4 GitHub-owned actions)
        publish_text = (REPO_ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
        canonical_shas: dict[str, str] = {}
        for ref in re.findall(r"^\s*-?\s*uses:\s*([^\s#]+)", publish_text, re.MULTILINE):
            if "@" in ref:
                act, sha = ref.split("@", 1)
                if act in self.ALLOWED_ACTIONS:
                    canonical_shas[act] = sha
        self.assertEqual(set(canonical_shas.keys()), set(self.ALLOWED_ACTIONS))

        uses_refs = re.findall(r"^\s*-?\s*uses:\s*([^\s#]+)", text, re.MULTILINE)
        self.assertGreaterEqual(len(uses_refs), 4)
        for ref in uses_refs:
            self.assertIn("@", ref, f"Action not pinned to SHA: {ref}")
            action, sha = ref.split("@", 1)
            self.assertRegex(sha, r"^[0-9a-f]{40}$", f"Action {action} not pinned to 40-char SHA: {sha}")
            self.assertIn(action, self.ALLOWED_ACTIONS, f"Disallowed third-party action: {action}")
            self.assertEqual(sha, canonical_shas[action], f"SHA mismatch vs publish.yml for {action}")

    def test_workflow_hardening_matrix_and_no_pypi_publish(self) -> None:
        text = WORKFLOW_PATH.read_text(encoding="utf-8")

        # Never auto-publishes to PyPI.
        self.assertNotIn("gh-action-pypi-publish", text)
        self.assertNotIn("twine upload", text)
        self.assertNotIn("id-token: write", text)

        # Checkout hardening and explicit job timeouts.
        self.assertIn("persist-credentials: false", text)
        self.assertIn("timeout-minutes: 30", text)
        self.assertIn("workflow_dispatch:", text)

        # All 5 target systems and wheel platform tags.
        for required in (
            "macos-15",
            "CONDA_OVERRIDE_OSX: ${{ matrix.macos || '14.0' }}",
            "macosx_14_0_arm64",
            "macos-15-intel",
            "macosx_11_0_x86_64",
            "ubuntu-24.04",
            "manylinux_2_28_x86_64",
            "ubuntu-24.04-arm",
            "manylinux_2_28_aarch64",
            "windows-2022",
            "win_amd64",
            "1e-9",
            "mumps-seq",
            "bundle_ipopt.py",
        ):
            self.assertIn(required, text, f"Workflow missing expected token {required!r}")


class TestPublishIpoptWorkflow(unittest.TestCase):
    """Static checks for .github/workflows/publish-ipopt.yml."""

    def test_dispatch_only_pinned_scoped_and_checks_the_build_run(self) -> None:
        workflows = REPO_ROOT / ".github" / "workflows"
        text = (workflows / "publish-ipopt.yml").read_text(encoding="utf-8")
        publish_text = (workflows / "publish.yml").read_text(encoding="utf-8")

        triggers = text.split("\non:\n", 1)[1].split("\npermissions: {}\n", 1)[0]
        self.assertEqual(re.findall(r"^  (\w+):", triggers, re.MULTILINE), ["workflow_dispatch"])

        uses = re.compile(r"uses:\s*(\S+@[0-9a-f]{40} # \S+)")
        self.assertEqual(len(uses.findall(text)), text.count("uses:"))
        self.assertLessEqual(set(uses.findall(text)), set(uses.findall(publish_text)))

        verify, publish = text.split("\n  publish:\n")
        self.assertNotIn("id-token", verify.split("\njobs:\n")[1])
        self.assertIn("    permissions:\n      id-token: write\n    steps:", publish)
        self.assertIn("needs: verify", publish)
        self.assertIn("name: pypi", publish)

        self.assertEqual(text.count("${{ inputs.run_id }}"), 2)  # env + artifact run-id, never shell
        for required in (
            "RUN_ID: ${{ inputs.run_id }}",
            "=~ ^[0-9]+$",
            ".repository.full_name == $repo",
            '.path == ".github/workflows/build-ipopt-wheels.yml"',
            '.conclusion == "success"',
            '.head_branch == "main"',
            '.event == "workflow_dispatch"',
            '[[ "${GITHUB_REF}" == refs/tags/v* ]]',
            '/compare/${head_sha}...${GITHUB_SHA}',
            '.status == "identical" or .status == "ahead"',
            "length < 300",
            'startswith("packages/opengams-ipopt/")',
            '. == ".github/workflows/build-ipopt-wheels.yml"',
            'if tag != "v" + found[0][1]:',
            "twine check --strict",
        ):
            self.assertIn(required, verify)
        self.assertNotIn('.event == "push"', verify)


class TestIpoptExtraMarkers(unittest.TestCase):
    """Every platform gets exactly one of the opengams-ipopt wheel or cyipopt."""

    def test_markers_partition_platforms_in_all_three_extras(self) -> None:
        text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        wheels = re.findall(r'"opengams-ipopt>=([^;]+); (.+)",', text)
        fallbacks = re.findall(r'"cyipopt>=1\.4; (.+)",', text)
        self.assertEqual((len(wheels), len(fallbacks)), (3, 3))
        version = (REPO_ROOT / "packages" / "opengams-ipopt" / "opengams_ipopt" / "_version.py").read_text(encoding="utf-8")
        with_wheel = {("darwin", "arm64"), ("darwin", "x86_64"), ("linux", "x86_64"), ("linux", "aarch64"), ("win32", "AMD64")}
        others = {("darwin", "ppc64"), ("linux", "ppc64le"), ("win32", "ARM64"), ("freebsd14", "amd64")}
        for (floor, wheel), fallback in zip(wheels, fallbacks):
            self.assertIn(f'__version__ = "{floor}"', version)
            for system, machine in with_wheel | others:
                env = {"sys_platform": system, "platform_machine": machine}
                # These PEP 508 markers are also valid Python expressions.
                got = (eval(wheel, {}, env), eval(fallback, {}, env))
                expected = (system, machine) in with_wheel
                self.assertEqual(got, (expected, not expected), env)


if __name__ == "__main__":
    unittest.main()
