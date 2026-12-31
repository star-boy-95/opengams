#!/usr/bin/env python3
"""Stage native IPOPT shared libraries, collect third-party licenses, and build a platform wheel.

This script builds self-contained ``py3-none-<platform_tag>.whl`` wheels for
``opengams-ipopt`` from a build prefix (such as a ``conda-forge`` / micromamba
environment containing ``ipopt``, ``mumps-seq``, and single-threaded BLAS/LAPACK).

Because ``opengams-ipopt`` exposes ``libipopt`` via pure Python + ``ctypes``
with zero C-API ABI coupling, one wheel per OS/architecture works across
Python 3.10 through 3.15+.
"""

from __future__ import annotations

import argparse
import base64
import csv
from dataclasses import dataclass, field
import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
from typing import Any, Callable, Mapping, Sequence
import zipfile

PACKAGE_ROOT = pathlib.Path(__file__).resolve().parents[1]
DIST_NAME = "opengams-ipopt"
NORMALIZED_DIST_NAME = "opengams_ipopt"


class BundleError(RuntimeError):
    """Base error for ``opengams-ipopt`` staging and wheel bundling failures."""


class LicenseBundleError(BundleError):
    """Raised when required third-party license texts are missing or invalid."""


class RelocationError(BundleError):
    """Raised when RPATH / install-name / DLL dependency relocation fails."""


class WheelVerificationError(BundleError):
    """Raised when a built wheel fails metadata, RECORD, or license verification."""


@dataclass(frozen=True)
class PlatformSpec:
    """Platform-specific binary staging and relocation configuration."""

    platform_tag: str
    os_family: str  # "darwin" | "linux" | "windows"
    lib_subdirs: tuple[str, ...]
    primary_globs: tuple[str, ...]


SUPPORTED_PLATFORMS: dict[str, PlatformSpec] = {
    "macosx_11_0_x86_64": PlatformSpec(
        platform_tag="macosx_11_0_x86_64",
        os_family="darwin",
        lib_subdirs=("lib",),
        primary_globs=("libipopt.3.dylib", "libipopt.dylib", "libipopt.*.dylib"),
    ),
    "macosx_14_0_arm64": PlatformSpec(
        platform_tag="macosx_14_0_arm64",
        os_family="darwin",
        lib_subdirs=("lib",),
        primary_globs=("libipopt.3.dylib", "libipopt.dylib", "libipopt.*.dylib"),
    ),
    "manylinux_2_28_x86_64": PlatformSpec(
        platform_tag="manylinux_2_28_x86_64",
        os_family="linux",
        lib_subdirs=("lib", "lib64"),
        primary_globs=("libipopt.so.3", "libipopt.so", "libipopt.so.*"),
    ),
    "manylinux_2_28_aarch64": PlatformSpec(
        platform_tag="manylinux_2_28_aarch64",
        os_family="linux",
        lib_subdirs=("lib", "lib64"),
        primary_globs=("libipopt.so.3", "libipopt.so", "libipopt.so.*"),
    ),
    "win_amd64": PlatformSpec(
        platform_tag="win_amd64",
        os_family="windows",
        lib_subdirs=("Library/bin", "bin", "lib"),
        primary_globs=("ipopt-3.dll", "libipopt-3.dll", "ipopt.dll", "libipopt.dll"),
    ),
}

_PLATFORM_TAG_RE = re.compile(
    r"^(macosx_[0-9]+_[0-9]+_[a-z0-9_]+|manylinux_[0-9]+_[0-9]+_[a-z0-9_]+|"
    r"manylinux2014_[a-z0-9_]+|musllinux_[0-9]+_[0-9]+_[a-z0-9_]+|"
    r"linux_[a-z0-9_]+|win32|win_amd64|win_arm64)$"
)
_SO_RE = re.compile(r"\.so(\.[0-9]+)*$")
_DYLIB_RE = re.compile(r"\.dylib(\.[0-9]+)*$")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

# Real MPI libraries must never be bundled (MUMPS must be sequential; libmpiseq is allowed).
_FORBIDDEN_MPI_RE = re.compile(
    r"(^|[^a-z])(libmpi(\.|_|-|$)|libmpich|libopen-pal|libopen-rte|msmpi|impi|"
    r"libdmumps_mpi|libmumps_common_mpi|libptscotch)",
    re.IGNORECASE,
)

_LINUX_SYSTEM_LIBS = {
    "libc.so.6",
    "libm.so.6",
    "libdl.so.2",
    "librt.so.1",
    "libpthread.so.0",
    "libutil.so.1",
    "libresolv.so.2",
    "libnsl.so.1",
    "libcrypt.so.1",
}

_WINDOWS_SYSTEM_DLLS = {
    "advapi32.dll",
    "bcrypt.dll",
    "bcryptprimitives.dll",
    "comdlg32.dll",
    "crypt32.dll",
    "dbghelp.dll",
    "gdi32.dll",
    "imagehlp.dll",
    "imm32.dll",
    "iphlpapi.dll",
    "kernel32.dll",
    "msvcp140.dll",
    "msvcp140_1.dll",
    "msvcrt.dll",
    "netapi32.dll",
    "ntdll.dll",
    "ole32.dll",
    "oleaut32.dll",
    "powrprof.dll",
    "psapi.dll",
    "rpcrt4.dll",
    "sechost.dll",
    "shell32.dll",
    "shlwapi.dll",
    "ucrtbase.dll",
    "user32.dll",
    "userenv.dll",
    "vcruntime140.dll",
    "vcruntime140_1.dll",
    "version.dll",
    "winmm.dll",
    "ws2_32.dll",
}

# Core solver/runtime conda-forge package name prefixes whose licenses are always collected if installed.
_CORE_CONDA_PACKAGE_PREFIXES = (
    "ipopt",
    "mumps-seq",
    "mumps-include",
    "libblas",
    "liblapack",
    "libopenblas",
    "openblas",
    "metis",
    "scotch",
    "ampl-mp",
    "libgfortran",
    "libgcc",
    "libstdcxx",
    "libgomp",
    "llvm-openmp",
    "flang",
    "libflang",
    "m2w64-gcc",
    "m2w64-libwinpthread",
    "mingw",
)

_IGNORED_LICENSE_FILENAMES = {"NOTICE.txt", "LICENSES_MANIFEST.txt", ".gitkeep"}


@dataclass
class StageResult:
    """Result of staging native shared libraries into ``_libs/``."""

    primary_library: str
    staged_files: list[str]
    source_map: dict[str, pathlib.Path]
    preload_order: list[str]
    ipopt_version: str | None


@dataclass
class CondaPackageInfo:
    """Subset of conda-meta package metadata needed for license attribution."""

    name: str
    version: str
    build: str
    license: str
    extracted_package_dir: pathlib.Path | None
    files: tuple[str, ...]
    meta_stem: str


@dataclass
class LicenseCollectionResult:
    """Summary of collected third-party license files."""

    collected_files: list[pathlib.Path]
    package_license_map: dict[str, list[str]]
    manifest_path: pathlib.Path
    contributing_packages: list[CondaPackageInfo] = field(default_factory=list)


@dataclass
class LicenseValidationReport:
    """Outcome of strict third-party license bundle validation."""

    ok: bool
    missing_categories: list[str] = field(default_factory=list)
    uncovered_packages: list[str] = field(default_factory=list)
    empty_files: list[str] = field(default_factory=list)
    disallowed_copyleft: list[str] = field(default_factory=list)
    matched_categories: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class WheelVerificationReport:
    """Outcome of built wheel verification."""

    wheel_path: pathlib.Path
    wheel_tag: str
    bundled_libs: list[str]
    license_files: list[str]
    twine_checked: bool


def read_package_version(package_root: pathlib.Path = PACKAGE_ROOT) -> str:
    """Read ``__version__`` from ``opengams_ipopt/_version.py``."""
    version_file = package_root / "opengams_ipopt" / "_version.py"
    text = version_file.read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    if not match:
        raise BundleError(f"Could not parse __version__ from {version_file}")
    return match.group(1)


def validate_platform_tag(platform_tag: str) -> str:
    """Validate that *platform_tag* is a concrete PEP 425 platform tag (never ``any``)."""
    tag = platform_tag.strip()
    if not tag or tag.lower() == "any":
        raise BundleError(
            f"Invalid platform tag {platform_tag!r}: native wheels must use a concrete "
            "platform tag (e.g. macosx_14_0_arm64, manylinux_2_28_x86_64, win_amd64)."
        )
    if not _PLATFORM_TAG_RE.match(tag):
        raise BundleError(
            f"Unsupported or malformed platform tag {platform_tag!r}; expected PEP 425 "
            "lowercase platform tag such as macosx_14_0_arm64, manylinux_2_28_x86_64, "
            "manylinux_2_28_aarch64, or win_amd64."
        )
    return tag


def infer_platform_spec(platform_tag: str) -> PlatformSpec:
    """Return a :class:`PlatformSpec` for *platform_tag*."""
    tag = validate_platform_tag(platform_tag)
    if tag in SUPPORTED_PLATFORMS:
        return SUPPORTED_PLATFORMS[tag]
    if tag.startswith("macosx_"):
        return PlatformSpec(
            platform_tag=tag,
            os_family="darwin",
            lib_subdirs=("lib",),
            primary_globs=("libipopt.3.dylib", "libipopt.dylib", "libipopt.*.dylib"),
        )
    if tag.startswith("win"):
        return PlatformSpec(
            platform_tag=tag,
            os_family="windows",
            lib_subdirs=("Library/bin", "bin", "lib"),
            primary_globs=("ipopt-3.dll", "libipopt-3.dll", "ipopt.dll", "libipopt.dll"),
        )
    return PlatformSpec(
        platform_tag=tag,
        os_family="linux",
        lib_subdirs=("lib", "lib64"),
        primary_globs=("libipopt.so.3", "libipopt.so", "libipopt.so.*"),
    )


def make_wheel_tag(platform_tag: str) -> str:
    """Return the PEP 425 wheel tag ``py3-none-<platform_tag>``."""
    return f"py3-none-{validate_platform_tag(platform_tag)}"


def make_wheel_filename(
    version: str,
    platform_tag: str,
    *,
    dist_name: str = DIST_NAME,
) -> str:
    """Return the canonical PEP 427 filename ``<dist>-<ver>-py3-none-<platform>.whl``."""
    normalized = re.sub(r"[-_.]+", "_", dist_name)
    return f"{normalized}-{version}-{make_wheel_tag(platform_tag)}.whl"


def is_shared_library_name(name: str, os_family: str | None = None) -> bool:
    """Return True if *name* looks like a shared library filename."""
    lower = name.lower()
    if os_family == "windows":
        return lower.endswith(".dll")
    if os_family == "darwin":
        return bool(_DYLIB_RE.search(name))
    if os_family == "linux":
        return bool(_SO_RE.search(name))
    return lower.endswith(".dll") or bool(_DYLIB_RE.search(name)) or bool(_SO_RE.search(name))


def is_forbidden_mpi_library(name: str) -> bool:
    """Return True if *name* is a parallel MPI library (while allowing sequential ``mpiseq``)."""
    lower = name.lower()
    if "mpiseq" in lower:
        return False
    return bool(_FORBIDDEN_MPI_RE.search(lower))


def is_system_library(dep: str, os_family: str) -> bool:
    """Return True if *dep* is an OS-provided system library that must not be bundled."""
    if os_family == "darwin":
        return dep.startswith("/usr/lib/") or dep.startswith("/System/Library/")
    if os_family == "linux":
        base = pathlib.PurePosixPath(dep).name
        if base in _LINUX_SYSTEM_LIBS:
            return True
        return base.startswith(("ld-linux-", "linux-vdso", "ld-musl-"))
    if os_family == "windows":
        base = pathlib.PureWindowsPath(dep).name.lower()
        if base in _WINDOWS_SYSTEM_DLLS:
            return True
        return base.startswith(("api-ms-win-", "ext-ms-win-"))
    return False


def parse_pe_imports(path: pathlib.Path) -> list[str]:
    """Extract imported and export-forwarded DLL names from a PE32 / PE32+ binary."""
    data = path.read_bytes()
    if len(data) < 0x40 or data[:2] != b"MZ":
        return []
    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_offset + 24 > len(data) or data[pe_offset : pe_offset + 4] != b"PE\x00\x00":
        return []
    num_sections = struct.unpack_from("<H", data, pe_offset + 6)[0]
    opt_header_size = struct.unpack_from("<H", data, pe_offset + 20)[0]
    opt_offset = pe_offset + 24
    if opt_offset + opt_header_size > len(data) or opt_header_size < 2:
        return []
    magic = struct.unpack_from("<H", data, opt_offset)[0]
    if magic == 0x10B:  # PE32
        data_dir_offset = opt_offset + 96
    elif magic == 0x20B:  # PE32+
        data_dir_offset = opt_offset + 112
    else:
        return []

    sections: list[tuple[int, int, int, int]] = []
    sec_offset = opt_offset + opt_header_size
    for idx in range(num_sections):
        entry = sec_offset + idx * 40
        if entry + 40 > len(data):
            break
        vsize, vaddr, raw_size, raw_ptr = struct.unpack_from("<IIII", data, entry + 8)
        sections.append((vaddr, max(vsize, raw_size), raw_ptr, raw_size))

    def rva_to_offset(rva: int) -> int | None:
        for vaddr, span, raw_ptr, raw_size in sections:
            if vaddr <= rva < vaddr + span:
                delta = rva - vaddr
                if delta < raw_size:
                    return raw_ptr + delta
        return None

    deps: list[str] = []
    seen_lower: set[str] = set()

    def _add_dep(dll_name: str) -> None:
        cleaned = dll_name.strip()
        if cleaned and cleaned.lower() not in seen_lower:
            seen_lower.add(cleaned.lower())
            deps.append(cleaned)

    # 1. Import Directory (IMAGE_DIRECTORY_ENTRY_IMPORT, index 1)
    import_dir_entry = data_dir_offset + 8
    if import_dir_entry + 8 <= opt_offset + opt_header_size and import_dir_entry + 8 <= len(data):
        import_rva, import_size = struct.unpack_from("<II", data, import_dir_entry)
        if import_rva != 0 and import_size != 0:
            desc_offset = rva_to_offset(import_rva)
            while desc_offset is not None and desc_offset + 20 <= len(data):
                orig_first, time_date, fwd_chain, name_rva, first_thunk = struct.unpack_from(
                    "<IIIII", data, desc_offset
                )
                if orig_first == 0 and time_date == 0 and fwd_chain == 0 and name_rva == 0 and first_thunk == 0:
                    break
                name_off = rva_to_offset(name_rva)
                if name_off is not None:
                    end = data.find(b"\x00", name_off)
                    if end != -1:
                        _add_dep(data[name_off:end].decode("ascii", errors="ignore"))
                desc_offset += 20

    # 2. Export Directory forwarders (IMAGE_DIRECTORY_ENTRY_EXPORT, index 0)
    #    Windows wrapper DLLs such as conda-forge libblas.dll / liblapack.dll forward
    #    exports to openblas.dll via RVA entries pointing inside [export_rva, export_rva + export_size).
    export_dir_entry = data_dir_offset
    if export_dir_entry + 8 <= opt_offset + opt_header_size and export_dir_entry + 8 <= len(data):
        export_rva, export_size = struct.unpack_from("<II", data, export_dir_entry)
        if export_rva != 0 and export_size != 0:
            export_off = rva_to_offset(export_rva)
            if export_off is not None and export_off + 40 <= len(data):
                num_funcs = struct.unpack_from("<I", data, export_off + 20)[0]
                funcs_rva = struct.unpack_from("<I", data, export_off + 28)[0]
                funcs_off = rva_to_offset(funcs_rva)
                if funcs_off is not None and num_funcs > 0:
                    max_funcs = min(num_funcs, (len(data) - funcs_off) // 4)
                    export_end = export_rva + export_size
                    for idx in range(max_funcs):
                        func_rva = struct.unpack_from("<I", data, funcs_off + idx * 4)[0]
                        if export_rva <= func_rva < export_end:
                            fwd_off = rva_to_offset(func_rva)
                            if fwd_off is None:
                                continue
                            end = data.find(b"\x00", fwd_off)
                            if end == -1:
                                continue
                            fwd_str = data[fwd_off:end].decode("ascii", errors="ignore").strip()
                            dll_stem, sep, _sym = fwd_str.rpartition(".")
                            if sep and dll_stem:
                                dll_name = dll_stem if dll_stem.lower().endswith(".dll") else f"{dll_stem}.dll"
                                _add_dep(dll_name)

    return deps


parse_pe_dependencies = parse_pe_imports


def _run_cmd(cmd: Sequence[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        check=check,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def inspect_dependencies(lib_path: pathlib.Path, os_family: str) -> list[str]:
    """Return direct shared-library dependencies declared by *lib_path*."""
    if os_family == "darwin":
        id_proc = _run_cmd(["otool", "-D", str(lib_path)], check=False)
        self_ids: set[str] = set()
        if id_proc.returncode == 0:
            id_lines = [ln.strip() for ln in id_proc.stdout.splitlines()[1:] if ln.strip()]
            self_ids.update(id_lines)
        proc = _run_cmd(["otool", "-L", str(lib_path)])
        lines = proc.stdout.splitlines()
        deps: list[str] = []
        # First line is "<path>:", second line is the dylib's own LC_ID_DYLIB.
        for idx, raw in enumerate(lines[1:]):
            stripped = raw.strip()
            if not stripped:
                continue
            dep = stripped.split(" (", 1)[0].strip()
            if idx == 0 and (
                dep in self_ids
                or pathlib.PurePosixPath(dep).name in {lib_path.name, lib_path.resolve().name}
            ):
                continue
            deps.append(dep)
        return deps

    if os_family == "linux":
        if shutil.which("patchelf"):
            proc = _run_cmd(["patchelf", "--print-needed", str(lib_path)])
            return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        if shutil.which("readelf"):
            proc = _run_cmd(["readelf", "-d", str(lib_path)])
            deps = []
            for line in proc.stdout.splitlines():
                if "(NEEDED)" in line:
                    m = re.search(r"Shared library:\s*\[([^\]]+)\]", line)
                    if m:
                        deps.append(m.group(1))
            return deps
        raise RelocationError("Neither 'patchelf' nor 'readelf' is available on PATH.")

    if os_family == "windows":
        return parse_pe_imports(lib_path)

    raise BundleError(f"Unsupported OS family: {os_family!r}")


def _search_dirs_for_prefix(prefix: pathlib.Path, spec: PlatformSpec) -> list[pathlib.Path]:
    dirs: list[pathlib.Path] = []
    for sub in spec.lib_subdirs:
        candidate = (prefix / sub).resolve()
        if candidate.is_dir() and candidate not in dirs:
            dirs.append(candidate)
    if not dirs:
        raise BundleError(
            f"None of the expected library directories {spec.lib_subdirs} exist under {prefix}."
        )
    return dirs


def _find_primary_ipopt(search_dirs: Sequence[pathlib.Path], spec: PlatformSpec) -> pathlib.Path:
    for pattern in spec.primary_globs:
        for directory in search_dirs:
            direct = directory / pattern
            if "*" not in pattern and direct.exists():
                return direct
            matches = sorted(p for p in directory.glob(pattern) if p.is_file())
            if matches:
                return matches[0]
    raise BundleError(
        f"Could not find primary libipopt ({spec.primary_globs}) in {[str(d) for d in search_dirs]}"
    )


def _resolve_dep_in_prefix(
    dep: str,
    referrer: pathlib.Path,
    prefix: pathlib.Path,
    search_dirs: Sequence[pathlib.Path],
    os_family: str,
) -> tuple[str, pathlib.Path] | None:
    """Resolve a declared dependency string to ``(target_filename, source_path)`` inside *prefix*."""
    prefix_resolved = prefix.resolve()

    if os_family == "darwin":
        if dep.startswith("@loader_path/"):
            rel = dep[len("@loader_path/") :]
            cand = (referrer.parent / rel).resolve()
            if cand.is_file():
                return pathlib.PurePosixPath(rel).name, cand
        elif dep.startswith("@rpath/"):
            rel = dep[len("@rpath/") :]
            name = pathlib.PurePosixPath(rel).name
            for d in search_dirs:
                cand = d / rel
                if cand.is_file():
                    return name, cand
                cand2 = d / name
                if cand2.is_file():
                    return name, cand2
        elif dep.startswith("/"):
            cand = pathlib.Path(dep)
            name = cand.name
            if cand.is_file():
                try:
                    cand.resolve().relative_to(prefix_resolved)
                    return name, cand
                except ValueError:
                    # Also check if a matching filename exists inside the prefix
                    for d in search_dirs:
                        alt = d / name
                        if alt.is_file():
                            return name, alt
                    return None
        name = pathlib.PurePosixPath(dep).name
        for d in search_dirs:
            cand = d / name
            if cand.is_file():
                return name, cand
        return None

    if os_family == "windows":
        target_name = pathlib.PureWindowsPath(dep).name
        target_lower = target_name.lower()
        for d in search_dirs:
            direct = d / target_name
            if direct.is_file():
                return direct.name, direct
            for item in sorted(d.iterdir()):
                if item.is_file() and item.name.lower() == target_lower:
                    return item.name, item
        return None

    # Linux
    target_name = pathlib.PurePosixPath(dep).name
    for d in search_dirs:
        cand = d / target_name
        if cand.is_file():
            return target_name, cand
    return None


def _detect_ipopt_version(
    prefix: pathlib.Path,
    primary_source: pathlib.Path,
    explicit_version: str | None = None,
) -> str | None:
    if explicit_version:
        return explicit_version.strip()
    for pkg in parse_conda_meta(prefix):
        if pkg.name == "ipopt" and pkg.version:
            return pkg.version
    # Fallback: parse version suffix from resolved filename (e.g. libipopt.so.3.14.17)
    real_name = primary_source.resolve().name
    match = re.search(r"(\d+\.\d+\.\d+)", real_name)
    return match.group(1) if match else None


def stage_libraries(
    prefix: pathlib.Path,
    dest_libs_dir: pathlib.Path,
    spec: PlatformSpec,
    *,
    dependency_inspector: Callable[[pathlib.Path, str], list[str]] | None = None,
    ipopt_version: str | None = None,
) -> StageResult:
    """Copy ``libipopt`` and its transitive non-system dependencies from *prefix* into *dest_libs_dir*."""
    inspector = dependency_inspector or inspect_dependencies
    search_dirs = _search_dirs_for_prefix(prefix, spec)
    primary_source = _find_primary_ipopt(search_dirs, spec)
    primary_name = primary_source.name

    dest_libs_dir.mkdir(parents=True, exist_ok=True)

    # BFS discovery of transitive dependencies inside prefix.
    discovered: dict[str, pathlib.Path] = {primary_name: primary_source}
    dep_graph: dict[str, list[str]] = {}
    queue: list[str] = [primary_name]
    visited: set[str] = set()

    while queue:
        current_name = queue.pop(0)
        if current_name in visited:
            continue
        visited.add(current_name)
        current_source = discovered[current_name]
        if is_forbidden_mpi_library(current_name) or is_forbidden_mpi_library(current_source.resolve().name):
            raise BundleError(
                f"Forbidden parallel MPI library detected ({current_name}); "
                "opengams-ipopt must bundle sequential MUMPS (mumps-seq) only."
            )

        raw_deps = inspector(current_source, spec.os_family)
        resolved_children: list[str] = []
        for dep in raw_deps:
            if is_system_library(dep, spec.os_family):
                continue
            dep_base = (
                pathlib.PureWindowsPath(dep).name
                if spec.os_family == "windows"
                else pathlib.PurePosixPath(dep).name
            )
            if dep_base == current_name:
                continue
            if is_forbidden_mpi_library(dep_base):
                raise BundleError(
                    f"Forbidden parallel MPI dependency {dep!r} required by {current_name}; "
                    "rebuild prefix with sequential mumps-seq."
                )
            resolved = _resolve_dep_in_prefix(dep, current_source, prefix, search_dirs, spec.os_family)
            if resolved is None:
                raise RelocationError(
                    f"Non-system dependency {dep!r} (required by {current_name}) "
                    f"was not found inside prefix {prefix}."
                )
            child_name, child_source = resolved
            if child_name not in discovered:
                discovered[child_name] = child_source
                queue.append(child_name)
            if child_name not in resolved_children:
                resolved_children.append(child_name)
        dep_graph[current_name] = resolved_children

    # Copy dereferenced regular files (no symlinks inside wheel archives).
    for target_name, source_path in sorted(discovered.items()):
        real_src = source_path.resolve()
        dst = dest_libs_dir / target_name
        shutil.copy2(real_src, dst)
        if spec.os_family in {"darwin", "linux"}:
            mode = dst.stat().st_mode
            dst.chmod(mode | stat.S_IWUSR | stat.S_IRUSR | stat.S_IXUSR)

    # Topological post-order (dependencies before dependents), excluding primary_name.
    preload_order: list[str] = []
    seen_topo: set[str] = set()

    def _visit(node: str) -> None:
        if node in seen_topo:
            return
        seen_topo.add(node)
        for child in dep_graph.get(node, []):
            _visit(child)
        if node != primary_name:
            preload_order.append(node)

    _visit(primary_name)

    detected_version = _detect_ipopt_version(prefix, primary_source, explicit_version=ipopt_version)
    return StageResult(
        primary_library=primary_name,
        staged_files=sorted(discovered.keys()),
        source_map=discovered,
        preload_order=preload_order,
        ipopt_version=detected_version,
    )


_GLIBC_VERSION_RE = re.compile(r"\bGLIBC_(\d+)\.(\d+)(?:\.(\d+))?\b")
_MANYLINUX_VERSION_RE = re.compile(r"^manylinux_(\d+)_(\d+)_")


def parse_glibc_versions(readelf_output: str) -> list[tuple[int, ...]]:
    """Extract sorted unique ``GLIBC_X.Y[.Z]`` symbol version tuples from ``readelf`` output."""
    versions: set[tuple[int, ...]] = set()
    for m in _GLIBC_VERSION_RE.finditer(readelf_output):
        major = int(m.group(1))
        minor = int(m.group(2))
        if m.group(3) is not None:
            versions.add((major, minor, int(m.group(3))))
        else:
            versions.add((major, minor))
    return sorted(versions)


def manylinux_glibc_ceiling(platform_tag: str) -> tuple[int, int] | None:
    """Return ``(major, minor)`` GLIBC ceiling for a ``manylinux_X_Y_*`` tag, or ``None``."""
    m = _MANYLINUX_VERSION_RE.match(platform_tag)
    if m:
        return (int(m.group(1)), int(m.group(2)))
    if platform_tag.startswith("manylinux2014_"):
        return (2, 17)
    return None


def verify_manylinux_glibc_ceiling(
    libs_dir: pathlib.Path,
    platform_tag: str,
    *,
    cmd_runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
) -> tuple[int, ...] | None:
    """Verify every ELF library in *libs_dir* requires ``GLIBC <=`` the tag's ceiling."""
    ceiling = manylinux_glibc_ceiling(platform_tag)
    if ceiling is None:
        return None
    runner = cmd_runner or (lambda cmd: _run_cmd(cmd, check=True))
    max_seen: tuple[int, ...] | None = None
    violations: list[str] = []

    for lib in sorted(p for p in libs_dir.iterdir() if p.is_file() and is_shared_library_name(p.name, "linux")):
        proc = runner(["readelf", "--version-info", str(lib)])
        versions = parse_glibc_versions(proc.stdout)
        for ver in versions:
            if max_seen is None or ver > max_seen:
                max_seen = ver
            if ver[:2] > ceiling:
                ver_str = ".".join(str(x) for x in ver)
                violations.append(f"{lib.name} requires GLIBC_{ver_str}")

    if violations:
        ceil_str = f"{ceiling[0]}.{ceiling[1]}"
        raise RelocationError(
            f"ELF binaries exceed {platform_tag} GLIBC_{ceil_str} ceiling: "
            + "; ".join(violations)
        )
    return max_seen


def relocate_libraries(
    libs_dir: pathlib.Path,
    spec: PlatformSpec,
    *,
    dependency_inspector: Callable[[pathlib.Path, str], list[str]] | None = None,
    cmd_runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
) -> list[str]:
    """Relocate RPATHs / install names in *libs_dir* and verify self-containment."""
    inspector = dependency_inspector or inspect_dependencies
    runner = cmd_runner or (lambda cmd: _run_cmd(cmd, check=True))
    staged = sorted(p for p in libs_dir.iterdir() if p.is_file() and is_shared_library_name(p.name, spec.os_family))
    staged_names = {p.name for p in staged}
    staged_lower = {p.name.lower() for p in staged}
    actions: list[str] = []

    if spec.os_family == "darwin":
        for lib in staged:
            runner(["install_name_tool", "-id", f"@loader_path/{lib.name}", str(lib)])
            actions.append(f"install_name_tool -id @loader_path/{lib.name} {lib.name}")
            for dep in inspector(lib, "darwin"):
                if is_system_library(dep, "darwin"):
                    continue
                dep_base = pathlib.PurePosixPath(dep).name
                if dep_base == lib.name:
                    continue
                if dep_base not in staged_names:
                    raise RelocationError(
                        f"macOS relocation failed: {lib.name} depends on {dep!r}, "
                        "which is neither a system library nor staged in _libs/."
                    )
                target_ref = f"@loader_path/{dep_base}"
                if dep != target_ref:
                    runner(["install_name_tool", "-change", dep, target_ref, str(lib)])
                    actions.append(f"install_name_tool -change {dep} {target_ref} {lib.name}")
            # Apple Silicon requires valid (at least ad-hoc) code signatures after Mach-O edits.
            if shutil.which("codesign") or cmd_runner is not None:
                runner(["codesign", "--force", "--sign", "-", str(lib)])
                actions.append(f"codesign --force --sign - {lib.name}")

            # Verify zero un-relocated external references remain when using real tools.
            if cmd_runner is None:
                for dep in inspector(lib, "darwin"):
                    if is_system_library(dep, "darwin"):
                        continue
                    if not dep.startswith("@loader_path/"):
                        raise RelocationError(
                            f"Unrelocated macOS dependency {dep!r} remained in {lib.name}."
                        )
                    ref_name = dep[len("@loader_path/") :]
                    if ref_name not in staged_names:
                        raise RelocationError(
                            f"Relocated macOS dependency {dep!r} in {lib.name} not found in _libs/."
                        )

    elif spec.os_family == "linux":
        for lib in staged:
            runner(["patchelf", "--set-rpath", "$ORIGIN", str(lib)])
            actions.append(f"patchelf --set-rpath $ORIGIN {lib.name}")
            if cmd_runner is None:
                rpath_proc = _run_cmd(["patchelf", "--print-rpath", str(lib)])
                if rpath_proc.stdout.strip() != "$ORIGIN":
                    raise RelocationError(
                        f"Expected RPATH '$ORIGIN' on {lib.name}, got {rpath_proc.stdout.strip()!r}"
                    )
            for dep in inspector(lib, "linux"):
                if is_system_library(dep, "linux"):
                    continue
                dep_base = pathlib.PurePosixPath(dep).name
                if dep_base not in staged_names:
                    raise RelocationError(
                        f"Linux relocation check failed: {lib.name} requires {dep!r}, "
                        "which is missing from _libs/."
                    )
        if manylinux_glibc_ceiling(spec.platform_tag) is not None and (
            cmd_runner is not None or shutil.which("readelf") is not None
        ):
            max_ver = verify_manylinux_glibc_ceiling(libs_dir, spec.platform_tag, cmd_runner=cmd_runner)
            max_str = ".".join(str(x) for x in max_ver) if max_ver else "none"
            actions.append(f"verified GLIBC ceiling <= {spec.platform_tag} (max={max_str})")

    elif spec.os_family == "windows":
        for lib in staged:
            for dep in inspector(lib, "windows"):
                if is_system_library(dep, "windows"):
                    continue
                dep_base = pathlib.PureWindowsPath(dep).name
                if dep_base.lower() not in staged_lower:
                    raise RelocationError(
                        f"Windows DLL colocation check failed: {lib.name} imports {dep!r}, "
                        "which is missing from _libs/."
                    )
            actions.append(f"verified colocated DLL imports for {lib.name}")

    return actions


def parse_conda_meta(prefix: pathlib.Path) -> list[CondaPackageInfo]:
    """Parse ``<prefix>/conda-meta/*.json`` metadata files if present."""
    meta_dir = prefix / "conda-meta"
    if not meta_dir.is_dir():
        return []
    packages: list[CondaPackageInfo] = []
    for meta_file in sorted(meta_dir.glob("*.json")):
        try:
            raw = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name", "")).strip()
        if not name:
            continue
        extracted = raw.get("extracted_package_dir")
        extracted_path = pathlib.Path(extracted) if isinstance(extracted, str) and extracted else None
        raw_files = raw.get("files") or []
        files = tuple(str(f).replace("\\", "/") for f in raw_files if isinstance(f, str))
        packages.append(
            CondaPackageInfo(
                name=name,
                version=str(raw.get("version", "")),
                build=str(raw.get("build", "")),
                license=str(raw.get("license", "")),
                extracted_package_dir=extracted_path,
                files=files,
                meta_stem=meta_file.stem,
            )
        )
    return packages


def _safe_license_dest_name(prefix_label: str, rel_path: pathlib.PurePath) -> str:
    joined = "--".join((prefix_label, *rel_path.parts))
    cleaned = _SAFE_FILENAME_RE.sub("_", joined).strip("._-")
    if not cleaned:
        cleaned = f"{prefix_label}--LICENSE.txt"
    return cleaned


_GCC_RUNTIME_LIB_MARKERS = ("gfortran", "libgcc", "quadmath", "stdc++", "libgomp")
_GPL3_FULL_TEXT_RE = re.compile(
    r"GNU GENERAL PUBLIC LICENSE.*Version\s+3,\s+29\s+June\s+2007.*TERMS\s+AND\s+CONDITIONS",
    re.IGNORECASE | re.DOTALL,
)
_CANONICAL_GPL3_PATH = pathlib.Path(__file__).resolve().parent / "GPL-3.0-verbatim.txt"
_CONDA_META_LICENSE_NAME_RE = re.compile(
    r"(license|licence|copying|notice|runtime\.library\.exception)",
    re.IGNORECASE,
)
_NON_LICENSE_SUFFIXES = {
    ".py",
    ".pyc",
    ".pyo",
    ".so",
    ".dll",
    ".dylib",
    ".a",
    ".lib",
    ".h",
    ".hpp",
    ".c",
    ".cc",
    ".cpp",
    ".f",
    ".f90",
    ".o",
    ".obj",
    ".pc",
    ".cmake",
    ".json",
    ".xml",
    ".png",
    ".svg",
}


def _is_conda_meta_license_relpath(rel: str) -> bool:
    norm = rel.replace("\\", "/").lstrip("/")
    if not norm:
        return False
    pure = pathlib.PurePosixPath(norm)
    if pure.suffix.lower() in _NON_LICENSE_SUFFIXES:
        return False
    lower = norm.lower()
    if lower.startswith("share/licenses/") or "/share/licenses/" in lower:
        return True
    return bool(_CONDA_META_LICENSE_NAME_RE.search(pure.name))


def _find_package_license_files(
    pkg: CondaPackageInfo,
    prefix: pathlib.Path,
    pkgs_dir: pathlib.Path | None,
    extra_licenses_dir: pathlib.Path | None,
) -> list[tuple[pathlib.Path, pathlib.PurePath]]:
    """Locate verbatim license files for *pkg* across conda cache, share dirs, and conda-meta files."""
    candidate_roots: list[pathlib.Path] = []
    if pkg.extracted_package_dir is not None:
        candidate_roots.append(pkg.extracted_package_dir / "info" / "licenses")
    if pkgs_dir is not None:
        stem_names = [pkg.meta_stem]
        if pkg.version and pkg.build:
            alt_stem = f"{pkg.name}-{pkg.version}-{pkg.build}"
            if alt_stem not in stem_names:
                stem_names.append(alt_stem)
        for stem in stem_names:
            candidate_roots.append(pkgs_dir / stem / "info" / "licenses")
        # micromamba >= 2.10 nests extracted cache entries under pkgs/https/<host>/<channel>/<subdir>/<stem>/
        https_root = pkgs_dir / "https"
        if https_root.is_dir():
            for stem in stem_names:
                for match in sorted(https_root.glob(f"*/*/*/{stem}/info/licenses")):
                    candidate_roots.append(match)
    candidate_roots.append(prefix / "share" / "licenses" / pkg.name)
    if extra_licenses_dir is not None:
        candidate_roots.append(extra_licenses_dir / pkg.name)

    found: list[tuple[pathlib.Path, pathlib.PurePath]] = []
    seen_real: set[pathlib.Path] = set()
    seen_digests: set[str] = set()

    def _record(item: pathlib.Path, rel_label: pathlib.PurePath) -> None:
        real = item.resolve()
        if real in seen_real:
            return
        try:
            digest = hashlib.sha256(real.read_bytes()).hexdigest()
        except OSError:
            return
        if digest in seen_digests:
            seen_real.add(real)
            return
        seen_real.add(real)
        seen_digests.add(digest)
        found.append((item, rel_label))

    for root in candidate_roots:
        if not root.is_dir():
            continue
        before = len(found)
        for item in sorted(root.rglob("*")):
            if not item.is_file():
                continue
            _record(item, pathlib.PurePosixPath(item.relative_to(root).as_posix()))
        if len(found) > before:
            break

    # Also read license paths directly from conda-meta/<pkg>.json "files" (e.g. conda-forge
    # libgcc -> share/licenses/gcc-libs/RUNTIME.LIBRARY.EXCEPTION, libgfortran5 -> share/licenses/libgfortran/...).
    prefix_resolved = prefix.resolve()
    for rel in sorted(pkg.files):
        if not _is_conda_meta_license_relpath(rel):
            continue
        norm = rel.replace("\\", "/").lstrip("/")
        candidate = prefix / norm
        if not candidate.is_file():
            continue
        try:
            candidate.resolve().relative_to(prefix_resolved)
        except ValueError:
            continue
        lower = norm.lower()
        if lower.startswith("share/licenses/"):
            rel_label = pathlib.PurePosixPath(norm[len("share/licenses/") :])
        else:
            rel_label = pathlib.PurePosixPath(norm)
        _record(candidate, rel_label)

    return found


def collect_licenses(
    prefix: pathlib.Path,
    staged_source_map: Mapping[str, pathlib.Path],
    dest_licenses_dir: pathlib.Path,
    *,
    pkgs_dir: pathlib.Path | None = None,
    extra_licenses_dir: pathlib.Path | None = None,
    allow_gpl3_fallback: bool = True,
) -> LicenseCollectionResult:
    """Collect third-party license texts into *dest_licenses_dir* (flattened for PEP 639 ``licenses/*``)."""
    dest_licenses_dir.mkdir(parents=True, exist_ok=True)
    # Remove any placeholder notice or stale files before staging real licenses.
    for existing in list(dest_licenses_dir.iterdir()):
        if existing.is_file():
            existing.unlink()

    prefix_resolved = prefix.resolve()
    packages = parse_conda_meta(prefix)
    file_to_pkg: dict[str, CondaPackageInfo] = {}
    for pkg in packages:
        for rel in pkg.files:
            file_to_pkg[rel.lower()] = pkg

    # Identify conda packages that contributed staged shared libraries (prefer real symlink target
    # so metapackage symlink wrappers like libblas -> libopenblas attribute to the real binary package).
    contributing_pkgs: dict[str, CondaPackageInfo] = {}
    active_pkgs: dict[str, CondaPackageInfo] = {}
    lib_to_pkg: dict[str, CondaPackageInfo] = {}
    for staged_name, src_path in sorted(staged_source_map.items()):
        matched_pkg: CondaPackageInfo | None = None
        for candidate in (src_path.resolve(), src_path):
            try:
                rel = candidate.relative_to(prefix_resolved).as_posix().lower()
            except ValueError:
                continue
            if rel in file_to_pkg:
                matched_pkg = file_to_pkg[rel]
                break
        if matched_pkg is not None:
            contributing_pkgs[matched_pkg.name] = matched_pkg
            active_pkgs[matched_pkg.name] = matched_pkg
            lib_to_pkg[staged_name] = matched_pkg

    for pkg in packages:
        if any(pkg.name == p or pkg.name.startswith(f"{p}-") or pkg.name.startswith(f"{p}5") for p in _CORE_CONDA_PACKAGE_PREFIXES):
            active_pkgs.setdefault(pkg.name, pkg)

    collected_files: list[pathlib.Path] = []
    all_package_licenses: dict[str, list[str]] = {}
    contributing_package_license_map: dict[str, list[str]] = {}

    for pkg_name, pkg in sorted(active_pkgs.items()):
        lic_files = _find_package_license_files(pkg, prefix, pkgs_dir, extra_licenses_dir)
        recorded: list[str] = []
        for src_lic, rel_lic in lic_files:
            dest_name = _safe_license_dest_name(pkg_name, rel_lic)
            dest_path = dest_licenses_dir / dest_name
            shutil.copy2(src_lic, dest_path)
            collected_files.append(dest_path)
            recorded.append(dest_name)
        all_package_licenses[pkg_name] = recorded
        if pkg_name in contributing_pkgs:
            contributing_package_license_map[pkg_name] = recorded

    # Also copy any top-level license files directly placed inside extra_licenses_dir (non-conda workflows).
    if extra_licenses_dir is not None and extra_licenses_dir.is_dir():
        for item in sorted(extra_licenses_dir.iterdir()):
            if not item.is_file() or item.name in _IGNORED_LICENSE_FILENAMES:
                continue
            dest_name = _SAFE_FILENAME_RE.sub("_", item.name)
            dest_path = dest_licenses_dir / dest_name
            if not dest_path.exists():
                shutil.copy2(item, dest_path)
                collected_files.append(dest_path)

    # Conda-forge GCC runtime packages (libgcc/libgfortran5/libstdcxx) often ship only
    # RUNTIME.LIBRARY.EXCEPTION without the full GPL-3.0 text. When GCC runtime libs are
    # bundled and no collected file contains the genuine GPL-3.0 full text, source it from
    # the prefix or fall back to the verbatim FSF GPL-3.0 text shipped with this bundler.
    has_gcc_runtime = any(
        k in lib.lower() for lib in staged_source_map.keys() for k in _GCC_RUNTIME_LIB_MARKERS
    )
    if has_gcc_runtime and allow_gpl3_fallback:
        has_gpl3_full = any(
            _GPL3_FULL_TEXT_RE.search(p.read_text(encoding="utf-8", errors="replace"))
            for p in collected_files
            if p.is_file()
        )
        if not has_gpl3_full:
            gpl3_source: pathlib.Path | None = None
            for search_sub in ("share/licenses", "share/doc"):
                search_root = prefix / search_sub
                if not search_root.is_dir():
                    continue
                for cand in sorted(search_root.rglob("*")):
                    if not cand.is_file():
                        continue
                    try:
                        body = cand.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    if _GPL3_FULL_TEXT_RE.search(body):
                        gpl3_source = cand
                        break
                if gpl3_source is not None:
                    break
            if gpl3_source is None and _CANONICAL_GPL3_PATH.is_file():
                gpl3_source = _CANONICAL_GPL3_PATH
            if gpl3_source is not None:
                dest_path = dest_licenses_dir / "gcc-runtime--COPYING3-GPL-3.0.txt"
                shutil.copy2(gpl3_source, dest_path)
                collected_files.append(dest_path)

    # Write human-readable manifest of bundled libs and license attribution.
    manifest_lines = [
        "Bundled Native Libraries and Third-Party License Attribution",
        "============================================================",
        "",
        "Bundled shared libraries:",
    ]
    for staged_name in sorted(staged_source_map.keys()):
        pkg = lib_to_pkg.get(staged_name)
        if pkg is not None:
            lics = ", ".join(all_package_licenses.get(pkg.name, [])) or "(MISSING)"
            manifest_lines.append(
                f"- {staged_name} <- {pkg.name} {pkg.version} ({pkg.license or 'unknown'}) [licenses: {lics}]"
            )
        else:
            manifest_lines.append(f"- {staged_name}")
    manifest_lines.append("")
    manifest_lines.append("Included verbatim license files:")
    for f in sorted(collected_files, key=lambda p: p.name):
        manifest_lines.append(f"- {f.name}")
    manifest_path = dest_licenses_dir / "LICENSES_MANIFEST.txt"
    manifest_path.write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")

    return LicenseCollectionResult(
        collected_files=sorted(collected_files, key=lambda p: p.name),
        package_license_map=contributing_package_license_map,
        manifest_path=manifest_path,
        contributing_packages=sorted(contributing_pkgs.values(), key=lambda p: p.name),
    )


def is_disallowed_copyleft_license(spdx_expr: str) -> bool:
    """Return True if *spdx_expr* declares pure GPL/AGPL without a runtime/linking exception.

    LGPL, CeCILL-C, EPL-2.0, BSD, MIT, Apache-2.0, and GPL with GCC/runtime/linking
    exceptions are permitted.
    """
    text = spdx_expr.strip()
    if not text:
        return False
    # Remove LGPL mentions before scanning for standalone GPL/AGPL tokens.
    without_lgpl = re.sub(r"\bLGPL(?:-[0-9.]+(?:-(?:only|or-later))?|\+)?\b", "", text, flags=re.IGNORECASE)
    if not re.search(r"\bA?GPL\b", without_lgpl, re.IGNORECASE):
        return False
    # Allow GPL when explicitly paired with an exception (e.g. GCC-exception-3.1, Classpath-exception).
    if re.search(r"\bAGPL\b", without_lgpl, re.IGNORECASE):
        return True
    return not bool(re.search(r"(exception|with\s+gcc)", without_lgpl, re.IGNORECASE))


def check_disallowed_copyleft_packages(packages: Sequence[CondaPackageInfo]) -> list[str]:
    """Return descriptions of any contributing packages with pure GPL/AGPL (no runtime exception)."""
    flagged: list[str] = []
    for pkg in packages:
        if is_disallowed_copyleft_license(pkg.license):
            flagged.append(f"{pkg.name} {pkg.version} ({pkg.license})")
    return flagged


def _required_license_rules(
    bundled_libs: Sequence[str],
) -> dict[str, tuple[re.Pattern[str], tuple[re.Pattern[str], ...]]]:
    """Return ``category -> (filename_pattern, required_content_patterns)`` rules for *bundled_libs*.

    Every pattern in ``required_content_patterns`` must be satisfied by at least one
    license file whose filename matches ``filename_pattern`` (allowing multi-file
    licenses such as GPL-3.0 ``COPYING3`` + GCC Runtime Exception ``COPYING.RUNTIME``).
    """
    libs_lower = [lib.lower() for lib in bundled_libs]
    rules: dict[str, tuple[re.Pattern[str], tuple[re.Pattern[str], ...]]] = {
        "ipopt": (
            re.compile(r"(ipopt|epl)", re.IGNORECASE),
            (re.compile(r"(eclipse public license|epl-2\.0)", re.IGNORECASE),),
        ),
        "mumps": (
            re.compile(r"(mumps|cecill)", re.IGNORECASE),
            (re.compile(r"cecill-c", re.IGNORECASE),),
        ),
        "blas_lapack": (
            re.compile(r"(openblas|blas|lapack|netlib|bsd)", re.IGNORECASE),
            (re.compile(r"(redistribution and use|bsd|openblas|lapack)", re.IGNORECASE),),
        ),
    }

    if any("metis" in lib for lib in libs_lower):
        rules["metis"] = (
            re.compile(r"(metis|apache)", re.IGNORECASE),
            (re.compile(r"(apache license|metis)", re.IGNORECASE),),
        )
    if any("scotch" in lib or "esmumps" in lib for lib in libs_lower):
        rules["scotch"] = (
            re.compile(r"(scotch|cecill)", re.IGNORECASE),
            (re.compile(r"cecill-c", re.IGNORECASE),),
        )
    if any(k in lib for lib in libs_lower for k in _GCC_RUNTIME_LIB_MARKERS):
        rules["gcc_runtime"] = (
            re.compile(r"(gcc|gfortran|stdcxx|libgomp|gpl|runtime|copying)", re.IGNORECASE),
            (
                _GPL3_FULL_TEXT_RE,
                re.compile(r"gcc runtime library exception", re.IGNORECASE),
            ),
        )
    if any(
        ("flang" in lib or "libc++" in lib or ("libomp" in lib and "gomp" not in lib))
        for lib in libs_lower
    ):
        rules["llvm_runtime"] = (
            re.compile(r"(llvm|openmp|flang|apache)", re.IGNORECASE),
            (re.compile(r"(llvm exception|apache license)", re.IGNORECASE),),
        )
    if any("winpthread" in lib or "mingw" in lib for lib in libs_lower):
        rules["mingw_runtime"] = (
            re.compile(r"(mingw|winpthread|m2w64)", re.IGNORECASE),
            (re.compile(r"(mingw|zope public license|permission is hereby granted)", re.IGNORECASE),),
        )
    return rules


def validate_license_bundle(
    licenses_dir: pathlib.Path,
    bundled_libs: Sequence[str],
    *,
    package_license_map: Mapping[str, Sequence[str]] | None = None,
    contributing_packages: Sequence[CondaPackageInfo] | None = None,
    min_bytes: int = 80,
    strict: bool = False,
) -> LicenseValidationReport:
    """Validate that *licenses_dir* contains verbatim license texts for all bundled libraries."""
    if not licenses_dir.is_dir():
        report = LicenseValidationReport(
            ok=False,
            missing_categories=sorted(_required_license_rules(bundled_libs).keys()),
        )
        if strict:
            raise LicenseBundleError(f"License directory does not exist: {licenses_dir}")
        return report

    files = sorted(
        p
        for p in licenses_dir.iterdir()
        if p.is_file() and p.name not in _IGNORED_LICENSE_FILENAMES
    )
    empty_files: list[str] = []
    contents: dict[str, str] = {}
    for p in files:
        raw = p.read_text(encoding="utf-8", errors="replace").strip()
        if len(raw.encode("utf-8")) < min_bytes:
            empty_files.append(p.name)
            continue
        contents[p.name] = raw

    rules = _required_license_rules(bundled_libs)
    matched: dict[str, list[str]] = {}
    missing: list[str] = []

    for category, (name_re, text_res) in rules.items():
        candidate_files = {fname: body for fname, body in contents.items() if name_re.search(fname)}
        category_hits: list[str] = []
        all_patterns_met = True
        for text_re in text_res:
            hits = [fname for fname, body in candidate_files.items() if text_re.search(body)]
            if not hits:
                all_patterns_met = False
                break
            for h in hits:
                if h not in category_hits:
                    category_hits.append(h)
        if all_patterns_met and category_hits:
            matched[category] = category_hits
        else:
            missing.append(category)

    uncovered_packages: list[str] = []
    if package_license_map is not None:
        for pkg_name, lic_names in sorted(package_license_map.items()):
            valid_hits = [n for n in lic_names if n in contents]
            if not valid_hits:
                uncovered_packages.append(pkg_name)

    disallowed_copyleft: list[str] = []
    if contributing_packages is not None:
        disallowed_copyleft = check_disallowed_copyleft_packages(contributing_packages)

    ok = not missing and not uncovered_packages and not empty_files and not disallowed_copyleft
    report = LicenseValidationReport(
        ok=ok,
        missing_categories=missing,
        uncovered_packages=uncovered_packages,
        empty_files=empty_files,
        disallowed_copyleft=disallowed_copyleft,
        matched_categories=matched,
    )
    if strict and not ok:
        problems: list[str] = []
        if missing:
            problems.append(f"missing required license categories: {', '.join(missing)}")
        if uncovered_packages:
            problems.append(f"packages with no license text: {', '.join(uncovered_packages)}")
        if empty_files:
            problems.append(f"empty or truncated license files (<{min_bytes} bytes): {', '.join(empty_files)}")
        if disallowed_copyleft:
            problems.append(
                f"pure GPL/AGPL packages without runtime exception: {', '.join(disallowed_copyleft)}"
            )
        raise LicenseBundleError("License bundle validation failed: " + "; ".join(problems))
    return report


def _record_hash(data: bytes) -> str:
    digest = hashlib.sha256(data).digest()
    encoded = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return f"sha256={encoded}"


def _build_record_csv(entries: Sequence[tuple[str, bytes]], record_arcname: str) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    for arcname, payload in sorted(entries, key=lambda item: item[0]):
        writer.writerow([arcname, _record_hash(payload), str(len(payload))])
    writer.writerow([record_arcname, "", ""])
    return buf.getvalue().encode("utf-8")


def retag_wheel(
    wheel_path: pathlib.Path,
    platform_tag: str,
    *,
    output_dir: pathlib.Path | None = None,
) -> pathlib.Path:
    """Retag an existing wheel to ``py3-none-<platform_tag>`` with ``Root-Is-Purelib: false``."""
    tag = make_wheel_tag(platform_tag)
    parts = wheel_path.name.removesuffix(".whl").split("-")
    if len(parts) < 5:
        raise BundleError(f"Unexpected wheel filename format: {wheel_path.name}")
    dist, version = parts[0], parts[1]
    out_dir = (output_dir or wheel_path.parent).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    target_path = out_dir / f"{dist}-{version}-{tag}.whl"

    dist_info = f"{dist}-{version}.dist-info"
    wheel_meta_name = f"{dist_info}/WHEEL"
    record_name = f"{dist_info}/RECORD"

    entries: list[tuple[str, bytes, zipfile.ZipInfo]] = []
    found_wheel_meta = False

    with zipfile.ZipFile(wheel_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir() or info.filename == record_name:
                continue
            payload = zf.read(info.filename)
            if info.filename == wheel_meta_name:
                found_wheel_meta = True
                new_lines: list[str] = []
                saw_purelib = False
                saw_tag = False
                for line in payload.decode("utf-8").splitlines():
                    if line.startswith("Root-Is-Purelib:"):
                        new_lines.append("Root-Is-Purelib: false")
                        saw_purelib = True
                    elif line.startswith("Tag:"):
                        if not saw_tag:
                            new_lines.append(f"Tag: {tag}")
                            saw_tag = True
                    else:
                        new_lines.append(line)
                if not saw_purelib:
                    new_lines.append("Root-Is-Purelib: false")
                if not saw_tag:
                    new_lines.append(f"Tag: {tag}")
                payload = ("\n".join(new_lines) + "\n").encode("utf-8")
            entries.append((info.filename, payload, info))

    if not found_wheel_meta:
        raise BundleError(f"Wheel {wheel_path} is missing {wheel_meta_name}")

    record_bytes = _build_record_csv([(name, data) for name, data, _ in entries], record_name)
    tmp_out = target_path.with_suffix(".whl.tmp")
    with zipfile.ZipFile(tmp_out, "w", compression=zipfile.ZIP_DEFLATED) as out_zf:
        for arcname, payload, old_info in sorted(entries, key=lambda item: item[0]):
            zi = zipfile.ZipInfo(arcname, date_time=(2026, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = old_info.external_attr
            out_zf.writestr(zi, payload)
        rec_zi = zipfile.ZipInfo(record_name, date_time=(2026, 1, 1, 0, 0, 0))
        rec_zi.compress_type = zipfile.ZIP_DEFLATED
        rec_zi.external_attr = 0o644 << 16
        out_zf.writestr(rec_zi, record_bytes)

    os.replace(tmp_out, target_path)
    if wheel_path.resolve() != target_path.resolve() and wheel_path.exists():
        wheel_path.unlink()
    return target_path


def build_wheel_stdlib(
    stage_dir: pathlib.Path,
    output_dir: pathlib.Path,
    platform_tag: str,
) -> pathlib.Path:
    """Build a PEP 427 + PEP 639 compliant ``py3-none-<platform_tag>.whl`` using Python stdlib only."""
    version = read_package_version(stage_dir)
    tag = make_wheel_tag(platform_tag)
    output_dir.mkdir(parents=True, exist_ok=True)
    wheel_path = output_dir / make_wheel_filename(version, platform_tag)
    dist_info = f"{NORMALIZED_DIST_NAME}-{version}.dist-info"
    record_name = f"{dist_info}/RECORD"

    readme_text = (stage_dir / "README.md").read_text(encoding="utf-8")

    # Collect license files matching pyproject.toml: ["LICENSE", "THIRD_PARTY_LICENSES", "licenses/*"]
    license_relpaths: list[str] = []
    for top in ("LICENSE", "THIRD_PARTY_LICENSES"):
        if (stage_dir / top).is_file():
            license_relpaths.append(top)
    licenses_subdir = stage_dir / "licenses"
    if licenses_subdir.is_dir():
        for lic in sorted(licenses_subdir.iterdir()):
            if lic.is_file() and lic.name != ".gitkeep":
                license_relpaths.append(f"licenses/{lic.name}")

    metadata_lines = [
        "Metadata-Version: 2.4",
        f"Name: {DIST_NAME}",
        f"Version: {version}",
        "Summary: Prebuilt native IPOPT shared libraries (with sequential MUMPS and single-threaded BLAS/LAPACK) for OpenGAMS",
        "Project-URL: Homepage, https://github.com/star-boy-95/opengams",
        "Project-URL: Repository, https://github.com/star-boy-95/opengams",
        "Project-URL: Issues, https://github.com/star-boy-95/opengams/issues",
        "Project-URL: Changelog, https://github.com/star-boy-95/opengams/blob/main/CHANGELOG.md",
        "Keywords: optimization,ipopt,nlp,cns,mcp,cge,mumps,opengams",
        "Classifier: Development Status :: 4 - Beta",
        "Classifier: Intended Audience :: Developers",
        "Classifier: Intended Audience :: Science/Research",
        "Classifier: Programming Language :: Python :: 3",
        "Classifier: Programming Language :: Python :: 3 :: Only",
        "Classifier: Programming Language :: Python :: 3.10",
        "Classifier: Programming Language :: Python :: 3.11",
        "Classifier: Programming Language :: Python :: 3.12",
        "Classifier: Programming Language :: Python :: 3.13",
        "Classifier: Topic :: Scientific/Engineering",
        "Classifier: Topic :: Scientific/Engineering :: Mathematics",
        "Requires-Python: >=3.10",
        "Description-Content-Type: text/markdown",
        "License-Expression: MIT",
    ]
    for rel in license_relpaths:
        metadata_lines.append(f"License-File: {rel}")
    metadata_bytes = ("\n".join(metadata_lines) + "\n\n" + readme_text).encode("utf-8")

    wheel_meta_bytes = (
        "Wheel-Version: 1.0\n"
        "Generator: opengams-bundle-ipopt\n"
        "Root-Is-Purelib: false\n"
        f"Tag: {tag}\n"
    ).encode("utf-8")

    entries: list[tuple[str, bytes, int]] = []
    pkg_dir = stage_dir / NORMALIZED_DIST_NAME
    for item in sorted(pkg_dir.rglob("*")):
        if not item.is_file():
            continue
        if "__pycache__" in item.parts or item.name in {".gitkeep", ".DS_Store"}:
            continue
        rel = item.relative_to(stage_dir).as_posix()
        mode = item.stat().st_mode & 0o777
        entries.append((rel, item.read_bytes(), mode or 0o644))

    for rel in license_relpaths:
        src = stage_dir / rel
        entries.append((f"{dist_info}/licenses/{rel}", src.read_bytes(), 0o644))

    entries.append((f"{dist_info}/METADATA", metadata_bytes, 0o644))
    entries.append((f"{dist_info}/WHEEL", wheel_meta_bytes, 0o644))

    record_bytes = _build_record_csv([(arc, payload) for arc, payload, _ in entries], record_name)
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, payload, mode in sorted(entries, key=lambda item: item[0]):
            zi = zipfile.ZipInfo(arcname, date_time=(2026, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = (stat.S_IFREG | mode) << 16
            zf.writestr(zi, payload)
        rec_zi = zipfile.ZipInfo(record_name, date_time=(2026, 1, 1, 0, 0, 0))
        rec_zi.compress_type = zipfile.ZIP_DEFLATED
        rec_zi.external_attr = (stat.S_IFREG | 0o644) << 16
        zf.writestr(rec_zi, record_bytes)

    return wheel_path


def build_wheel_pep517(
    stage_dir: pathlib.Path,
    output_dir: pathlib.Path,
    platform_tag: str,
) -> pathlib.Path:
    """Build wheel via ``python -m build --wheel --no-isolation`` and retag it."""
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="opengams-ipopt-pep517-") as tmp_out:
        cmd = [
            sys.executable,
            "-m",
            "build",
            "--wheel",
            "--no-isolation",
            "--outdir",
            tmp_out,
            str(stage_dir),
        ]
        proc = _run_cmd(cmd, check=False)
        if proc.returncode != 0:
            raise BundleError(
                f"PEP 517 wheel build failed (exit {proc.returncode}):\n"
                f"{proc.stdout}\n{proc.stderr}"
            )
        wheels = sorted(pathlib.Path(tmp_out).glob("*.whl"))
        if len(wheels) != 1:
            raise BundleError(f"Expected 1 wheel from python -m build, found {wheels}")
        return retag_wheel(wheels[0], platform_tag, output_dir=output_dir)


def verify_wheel(
    wheel_path: pathlib.Path,
    expected_platform_tag: str,
    *,
    run_twine: bool = True,
) -> WheelVerificationReport:
    """Verify wheel tag, metadata, RECORD hashes, bundled libraries, licenses, and twine check."""
    expected_tag = make_wheel_tag(expected_platform_tag)
    if not wheel_path.is_file():
        raise WheelVerificationError(f"Wheel file does not exist: {wheel_path}")
    if not wheel_path.name.endswith(f"-{expected_tag}.whl"):
        raise WheelVerificationError(
            f"Wheel filename {wheel_path.name!r} does not match expected tag {expected_tag!r}."
        )

    with zipfile.ZipFile(wheel_path, "r") as zf:
        names = zf.namelist()
        dist_infos = sorted({n.split("/", 1)[0] for n in names if n.split("/", 1)[0].endswith(".dist-info")})
        if len(dist_infos) != 1:
            raise WheelVerificationError(f"Expected 1 .dist-info directory, found {dist_infos}")
        dist_info = dist_infos[0]

        wheel_meta_name = f"{dist_info}/WHEEL"
        metadata_name = f"{dist_info}/METADATA"
        record_name = f"{dist_info}/RECORD"
        for required in (wheel_meta_name, metadata_name, record_name):
            if required not in names:
                raise WheelVerificationError(f"Wheel missing required metadata file {required}")

        # 1. Verify WHEEL tags and Root-Is-Purelib: false
        wheel_meta = zf.read(wheel_meta_name).decode("utf-8")
        tags = [line.split(":", 1)[1].strip() for line in wheel_meta.splitlines() if line.startswith("Tag:")]
        purelib_vals = [
            line.split(":", 1)[1].strip().lower()
            for line in wheel_meta.splitlines()
            if line.startswith("Root-Is-Purelib:")
        ]
        if tags != [expected_tag]:
            raise WheelVerificationError(f"Expected Tag: {expected_tag!r}, got {tags!r}")
        if purelib_vals != ["false"]:
            raise WheelVerificationError(f"Expected Root-Is-Purelib: false, got {purelib_vals!r}")

        # 2. Verify METADATA (PEP 639, zero runtime deps)
        metadata_text = zf.read(metadata_name).decode("utf-8")
        header_block = metadata_text.split("\n\n", 1)[0]
        headers = [line for line in header_block.splitlines() if ":" in line]
        if not any(line.strip() == "License-Expression: MIT" for line in headers):
            raise WheelVerificationError("METADATA missing 'License-Expression: MIT'")
        if any(line.startswith("Requires-Dist:") for line in headers):
            raise WheelVerificationError("opengams-ipopt wheel must have zero runtime Requires-Dist entries")
        license_file_headers = [
            line.split(":", 1)[1].strip()
            for line in headers
            if line.startswith("License-File:")
        ]
        for top_lic in ("LICENSE", "THIRD_PARTY_LICENSES"):
            if top_lic not in license_file_headers:
                raise WheelVerificationError(f"METADATA missing 'License-File: {top_lic}'")

        # 3. Verify RECORD hashes and sizes for every file in the archive
        record_text = zf.read(record_name).decode("utf-8")
        recorded: dict[str, tuple[str, str]] = {}
        for row in csv.reader(io.StringIO(record_text)):
            if not row:
                continue
            recorded[row[0]] = (row[1] if len(row) > 1 else "", row[2] if len(row) > 2 else "")

        archive_files = {n for n in names if not n.endswith("/")}
        if set(recorded.keys()) != archive_files:
            missing_rec = sorted(archive_files - set(recorded.keys()))
            extra_rec = sorted(set(recorded.keys()) - archive_files)
            raise WheelVerificationError(
                f"RECORD mismatch: unrecorded={missing_rec}, missing_in_zip={extra_rec}"
            )
        for arcname in sorted(archive_files):
            if arcname == record_name:
                continue
            expected_hash, expected_size = recorded[arcname]
            payload = zf.read(arcname)
            actual_hash = _record_hash(payload)
            if expected_hash != actual_hash or expected_size != str(len(payload)):
                raise WheelVerificationError(
                    f"RECORD checksum/size mismatch for {arcname}: "
                    f"expected ({expected_hash}, {expected_size}), got ({actual_hash}, {len(payload)})"
                )

        # 4. Verify bundled libs & _manifest.json
        manifest_arc = f"{NORMALIZED_DIST_NAME}/_libs/_manifest.json"
        if manifest_arc not in archive_files:
            raise WheelVerificationError(f"Wheel missing {manifest_arc}")
        manifest = json.loads(zf.read(manifest_arc).decode("utf-8"))
        primary_lib = manifest.get("library_filename")
        if not primary_lib or f"{NORMALIZED_DIST_NAME}/_libs/{primary_lib}" not in archive_files:
            raise WheelVerificationError(
                f"Wheel missing primary library declared in _manifest.json: {primary_lib!r}"
            )
        if f"{NORMALIZED_DIST_NAME}/_libs/.gitkeep" in archive_files:
            raise WheelVerificationError("Wheel must not include _libs/.gitkeep")

        spec = infer_platform_spec(expected_platform_tag)
        bundled_libs = sorted(
            pathlib.PurePosixPath(n).name
            for n in archive_files
            if n.startswith(f"{NORMALIZED_DIST_NAME}/_libs/")
            and is_shared_library_name(pathlib.PurePosixPath(n).name, spec.os_family)
        )
        for lib in bundled_libs:
            if is_forbidden_mpi_library(lib):
                raise WheelVerificationError(f"Forbidden parallel MPI library found in wheel: {lib}")

        # 5. Verify LICENSE, THIRD_PARTY_LICENSES, and third-party licenses in dist-info/licenses/
        lic_prefix = f"{dist_info}/licenses/"
        wheel_license_files = sorted(n for n in archive_files if n.startswith(lic_prefix))
        if f"{lic_prefix}LICENSE" not in archive_files:
            raise WheelVerificationError(f"Wheel missing {lic_prefix}LICENSE")
        if f"{lic_prefix}THIRD_PARTY_LICENSES" not in archive_files:
            raise WheelVerificationError(f"Wheel missing {lic_prefix}THIRD_PARTY_LICENSES")

        with tempfile.TemporaryDirectory(prefix="opengams-ipopt-licverify-") as tmp_lic_dir:
            tmp_lic_path = pathlib.Path(tmp_lic_dir)
            third_party_prefix = f"{lic_prefix}licenses/"
            for arcname in wheel_license_files:
                if arcname.startswith(third_party_prefix):
                    fname = arcname[len(third_party_prefix) :]
                    if "/" not in fname:
                        (tmp_lic_path / fname).write_bytes(zf.read(arcname))
            validate_license_bundle(tmp_lic_path, bundled_libs, strict=True)

    twine_checked = False
    if run_twine:
        twine_cmd = [sys.executable, "-m", "twine", "check", "--strict", str(wheel_path)]
        proc = _run_cmd(twine_cmd, check=False)
        if proc.returncode != 0:
            raise WheelVerificationError(
                f"twine check --strict failed for {wheel_path}:\n{proc.stdout}\n{proc.stderr}"
            )
        twine_checked = True

    return WheelVerificationReport(
        wheel_path=wheel_path,
        wheel_tag=expected_tag,
        bundled_libs=bundled_libs,
        license_files=[n[len(lic_prefix) :] for n in wheel_license_files],
        twine_checked=twine_checked,
    )


def _copy_package_tree(src: pathlib.Path, dst: pathlib.Path) -> None:
    def _ignore(_directory: str, entries: list[str]) -> set[str]:
        ignored = {"build", "dist", "__pycache__", ".pytest_cache", ".gitkeep"}
        return {e for e in entries if e in ignored or e.endswith(".egg-info")}

    shutil.copytree(src, dst, ignore=_ignore)
    # Clean any previously staged binaries or placeholder licenses inside the temporary copy.
    libs_dir = dst / NORMALIZED_DIST_NAME / "_libs"
    libs_dir.mkdir(parents=True, exist_ok=True)
    for item in list(libs_dir.iterdir()):
        if item.is_file():
            item.unlink()
    lic_dir = dst / "licenses"
    lic_dir.mkdir(parents=True, exist_ok=True)
    for item in list(lic_dir.iterdir()):
        if item.is_file():
            item.unlink()


def bundle_ipopt_wheel(
    *,
    prefix: pathlib.Path,
    platform_tag: str,
    output_dir: pathlib.Path,
    package_root: pathlib.Path = PACKAGE_ROOT,
    pkgs_dir: pathlib.Path | None = None,
    extra_licenses_dir: pathlib.Path | None = None,
    ipopt_version: str | None = None,
    builder: str = "auto",
    skip_relocate: bool = False,
    run_twine: bool = True,
    dependency_inspector: Callable[[pathlib.Path, str], list[str]] | None = None,
) -> WheelVerificationReport:
    """End-to-end staging, relocation, license validation, wheel build, and verification."""
    spec = infer_platform_spec(platform_tag)
    prefix_path = prefix.resolve()
    out_dir = output_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="opengams-ipopt-stage-") as tmp_root:
        stage_dir = pathlib.Path(tmp_root) / "pkg"
        _copy_package_tree(package_root, stage_dir)

        dest_libs = stage_dir / NORMALIZED_DIST_NAME / "_libs"
        stage_res = stage_libraries(
            prefix_path,
            dest_libs,
            spec,
            dependency_inspector=dependency_inspector,
            ipopt_version=ipopt_version,
        )

        if not skip_relocate:
            relocate_libraries(dest_libs, spec, dependency_inspector=dependency_inspector)

        dest_licenses = stage_dir / "licenses"
        lic_res = collect_licenses(
            prefix_path,
            stage_res.source_map,
            dest_licenses,
            pkgs_dir=pkgs_dir.resolve() if pkgs_dir else None,
            extra_licenses_dir=extra_licenses_dir.resolve() if extra_licenses_dir else None,
        )
        validate_license_bundle(
            dest_licenses,
            stage_res.staged_files,
            package_license_map=lic_res.package_license_map if lic_res.package_license_map else None,
            contributing_packages=lic_res.contributing_packages if lic_res.contributing_packages else None,
            strict=True,
        )

        manifest_data: dict[str, Any] = {
            "package_version": read_package_version(stage_dir),
            "ipopt_version": stage_res.ipopt_version,
            "platform": spec.platform_tag,
            "library_filename": stage_res.primary_library,
            "bundled_libs": stage_res.staged_files,
            "preload_order": stage_res.preload_order,
            "license_files": [p.name for p in lic_res.collected_files],
        }
        (dest_libs / "_manifest.json").write_text(
            json.dumps(manifest_data, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

        chosen_builder = builder
        if chosen_builder == "auto":
            try:
                import build as _build_mod  # noqa: F401
                import setuptools as _setuptools_mod  # noqa: F401

                chosen_builder = "pep517"
            except ImportError:
                chosen_builder = "stdlib"

        if chosen_builder == "pep517":
            wheel_path = build_wheel_pep517(stage_dir, out_dir, spec.platform_tag)
        elif chosen_builder == "stdlib":
            wheel_path = build_wheel_stdlib(stage_dir, out_dir, spec.platform_tag)
        else:
            raise BundleError(f"Unknown builder mode: {builder!r}")

        return verify_wheel(wheel_path, spec.platform_tag, run_twine=run_twine)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Stage IPOPT shared libraries + licenses and build a py3-none-<platform>.whl.",
    )
    parser.add_argument(
        "--prefix",
        type=pathlib.Path,
        required=True,
        help="Path to the build prefix (e.g. conda-forge / micromamba environment) containing IPOPT.",
    )
    parser.add_argument(
        "--platform-tag",
        required=True,
        help=(
            "Target PEP 425 wheel platform tag "
            "(e.g. macosx_11_0_x86_64, macosx_14_0_arm64, manylinux_2_28_x86_64, manylinux_2_28_aarch64, win_amd64)."
        ),
    )
    parser.add_argument(
        "--output-dir",
        type=pathlib.Path,
        default=PACKAGE_ROOT / "dist",
        help="Output directory for the built wheel (default: packages/opengams-ipopt/dist).",
    )
    parser.add_argument(
        "--pkgs-dir",
        type=pathlib.Path,
        default=None,
        help="Optional conda/micromamba extracted package cache directory (<MAMBA_ROOT_PREFIX>/pkgs).",
    )
    parser.add_argument(
        "--extra-licenses-dir",
        type=pathlib.Path,
        default=None,
        help="Optional extra directory containing verbatim third-party license files.",
    )
    parser.add_argument(
        "--ipopt-version",
        default=None,
        help="Explicit IPOPT version string override (otherwise detected from conda-meta or soname).",
    )
    parser.add_argument(
        "--builder",
        choices=("auto", "pep517", "stdlib"),
        default="auto",
        help="Wheel build backend (default: auto, prefers PEP 517 build+setuptools).",
    )
    parser.add_argument(
        "--skip-relocate",
        action="store_true",
        help="Skip RPATH / install_name_tool relocation (for testing only).",
    )
    parser.add_argument(
        "--no-twine",
        action="store_true",
        help="Skip running 'twine check --strict' during verification.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    report = bundle_ipopt_wheel(
        prefix=args.prefix,
        platform_tag=args.platform_tag,
        output_dir=args.output_dir,
        pkgs_dir=args.pkgs_dir,
        extra_licenses_dir=args.extra_licenses_dir,
        ipopt_version=args.ipopt_version,
        builder=args.builder,
        skip_relocate=args.skip_relocate,
        run_twine=not args.no_twine,
    )
    print(f"Built and verified wheel: {report.wheel_path}")
    print(f"  Tag:           {report.wheel_tag}")
    print(f"  Bundled libs:  {len(report.bundled_libs)} ({', '.join(report.bundled_libs)})")
    print(f"  License files: {len(report.license_files)}")
    print(f"  Twine strict:  {'PASS' if report.twine_checked else 'skipped'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
