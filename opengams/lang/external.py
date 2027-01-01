"""Files and commands outside the model: name lookup without case, and running programs."""

from __future__ import annotations

import atexit
import functools
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Collection, Iterable, Iterator, Mapping, Optional, Union

from opengams.errors import NotSupportedError, OpenGAMSError
from opengams.gdx import excel
from opengams.gdx.excel import is_gdxxrw, run_gdxxrw
from opengams.lang.lhs import run_lhs

logger = logging.getLogger(__name__)
KEPT_OPEN: tuple[int, ...] = ()  # file descriptors that programs inherit (not on Windows)

FindFile = Callable[[str], Optional[str]]

_WORD = re.compile(r"""[^\s'"=]*/[^\s'"]*|(?<=")[^"]*/[^"]*(?=")|(?<=')[^']*/[^']*(?=')""")


def ignore_case(path: str) -> Optional[str]:
    """The existing file or folder that ``path`` names when case is ignored.

    GAMS models written on Windows rely on this. An exact match wins; None without a match or
    when several names differ only in case.
    """
    if os.path.exists(path):
        return path
    parent, name = os.path.split(path)
    if not name or parent == path:
        return None
    folder = ignore_case(parent or os.curdir)
    if folder is None or not os.path.isdir(folder):
        return None
    if name in (os.curdir, os.pardir):
        return os.path.join(folder, name)
    try:
        names = [n for n in os.listdir(folder) if n.lower() == name.lower()]
    except OSError:
        return None
    if len(names) > 1:
        logger.warning("%s matches several names that differ in case: %s", path, ", ".join(sorted(names)))
    if len(names) != 1:
        return None
    return os.path.join(folder, names[0]) if parent else names[0]


def read_source(path: str) -> str:
    """The text of a GAMS file: UTF-8, or the Windows code page that older models are written in."""
    with open(path, "rb") as handle:
        data = handle.read()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def fix_case(command: str, work_dir: str) -> str:
    """Correct the case of existing paths in a shell command, also of the folder part of ``dir/*.inc``."""

    def fix(match: re.Match[str]) -> str:
        word = match[0]
        fixed: Optional[str] = None
        for part in (word, word.rpartition("/")[0]):
            full = os.path.join(work_dir, part)
            found = ignore_case(full) if part and not os.path.exists(full) else None
            if found is not None and len(found) == len(full):
                fixed = found[len(full) - len(part):] + word[len(part):]
                break
        # Only letters may change, so that a file name cannot alter the command
        return fixed if fixed is not None and fixed.lower() == word.lower() else word

    return command if os.name == "nt" else _WORD.sub(fix, command)


def _is_program(command: str, *names: str) -> bool:
    """Whether a command without shell syntax starts one of these programs, in whatever folder."""
    text = command.strip().removeprefix("=").lstrip()
    if excel._is_shell(text):
        return False
    try:
        words = excel._words(text)
    except OpenGAMSError:
        return False
    return bool(words) and re.split(r"[\\/]", words[0])[-1].lower() in names


# GAMS options about the log, the listing and process folders, which have no meaning here
_NO_EFFECT = frozenset("lo logoption lf logfile al appendlog ide errmsg errorlog pw pagewidth ps pagesize pc pagecontr "
                       "execerr maxprocdir lsttitleleftaligned license limrow limcol optfile".split())
_SHORT = {"o": "output", "cdir": "curdir", "wdir": "curdir", "workdir": "curdir", "sd": "scrdir", "ldir": "libincdir",
          **{f"u{n}": f"user{n}" for n in range(1, 6)}}
_PASSED = frozenset(["curdir", "scrdir", "optdir", "libincdir", *(f"user{n}" for n in range(1, 6))])


# Options of the command line that the option statement knows too, and those that are read or mean nothing here
_STATEMENTS = frozenset((
    "asyncsollst bratio checkerrorlevel cns decimals dispwidth dnlp domlim ecimplicitload emp fddelta fdopt holdfixed holdfixedasync "
    "integer1 integer2 integer3 integer4 integer5 intvarup iterlim limcol limrow lp maxgenericfiles mcp "
    "mcprholdfx minlp mip miqcp mpec nlp nodlim optca optcr profile profiletol qcp requestmarginals "
    "reslim rminlp rmip rmiqcp rmpec savepoint seed solprint solvelink solver strictsingleton sysout "
    "threads threadsasync workfactor workspace").split())
_KNOWN = _NO_EFFECT - {"limrow", "limcol", "optfile"} | _PASSED | frozenset(_SHORT) - {"o"} | {"digit", "forlim", "jt"}


# Every "Synonym" in https://www.gams.com/latest/docs/UG_GamsCall.html, before the name used here (the Rust engine has the
# same table in source/call.rs)
_ONE_NAME = dict(pair.split(":") for pair in (
    "a:action ae:appendexpand ao:appendout appendlog:al cdir:curdir cp:compilerpreview df:dformat dp:dumpparms "
    "dplp:dumpparmslogprefix ef:expand er:errorlog etl:etlim ey:eolonly fw:forcework gdir:griddir "
    "gscript:gridscript hl:heaplimit i:input idir:inputdir jobtrace:jt ldir:libincdir ll:logline logfile:lf "
    "logoption:lo maxexecerror:execerr mp:multipass nosolveskip:sys12 o:output pagecontr:pc pagesize:ps "
    "pagewidth:pw pdir:putdir pf:parmfile pfile:profilefile ptol:profiletol r:restart rf:reference "
    "rfln:referencelineno rn:restartnamed s:save scntr:solvercntr sd:scrdir sdict:solverdict sdir:sysincdir "
    "se:scrext sf:scriptfrst sinst:solverinst sl:solvelink smatr:solvermatr sn:scrnam so:saveobfuscate "
    "sp:savepoint ssolu:solversolu sstat:solverstat tf:tformat tl:tracelevel u1:user1 u2:user2 u3:user3 u4:user4 "
    "u5:user5 workdir:wdir xs:xsave xso:xsaveobfuscate").split())


def option_name(name: str) -> str:
    """The name of a call option as used here: ``-pageWidth``, ``/PW`` and ``pw`` are the same one; ``--name`` keeps its dashes."""
    name = name.strip().lower()
    if name.startswith("--"):
        return name
    name = name[1:].strip() if name[:1] in ("-", "/") else name
    return _ONE_NAME.get(name, name)


def call_options(gams_args: Union[Mapping[str, Any], Iterable[tuple[str, Any]], None]) -> dict[str, Any]:
    """The options of the call for both engines: each under one name, with its last value."""
    out: dict[str, Any] = {}
    for given, value in gams_args.items() if isinstance(gams_args, Mapping) else gams_args or ():
        name = option_name(given)
        out.pop(name, None)  # an option counts where it was given last
        out[name] = value
    return out


def call_option_notice(name: str, value: str, applied: Optional[Collection[str]] = None) -> Optional[str]:
    """What to tell about an option of the GAMS command line that does nothing in this engine.

    ``applied`` names those that the ``opengams`` command has set by itself. It has also checked the others."""
    key = option_name(name)
    if key in ("save", "fsave", "restart"):
        raise NotSupportedError(
            f"Save and restart ({key}={value}) is not supported. "
            "Write the data to a GDX file with execute_unload and read it with $load")
    if key in _KNOWN or applied is not None and (key in applied or key in _NO_EFFECT or key not in _STATEMENTS):
        return None
    if key in _STATEMENTS:
        switch = {"checkerrorlevel": "CheckErrorLevel", "ecimplicitload": "ECImplicitLoad", "strictsingleton": "StrictSingleton"}.get(key)
        first = f" and ${'off' if value.lower() in ('0', 'off') else 'on'}{switch} in its first line" if switch else ""
        return f"The GAMS option {key}={value} has no effect with the Python engine; write option {key} = {value}; in the program{first}"
    instead = {
        "gdx": f"; use --ogdx {value}", "output": f"; use --lst {value}",
        "optfile": f"; write m.optFile = {value}; for the model m"}.get(key, "")
    return f"The GAMS option {key}={value} has no effect in OpenGAMS{instead}"


def _gams_command(command: str, work_dir: str, find_file: FindFile) -> list[str]:
    """The command line that runs OpenGAMS on ``gams model.gms --x=1 o=model.lst``."""
    # unlike gdxxrw, "--x= --y=1" leaves x empty
    words = [excel._unquote(word) for word in excel._WORD.findall(command.strip().removeprefix("=").lstrip())][1:]
    if not words or "=" in words[0] or words[0].startswith("-"):
        raise OpenGAMSError(f"gams: the first argument must be the model file: {command!r}")
    model = find_file(words[0]) or find_file(words[0] + ".gms")
    if model is None:
        raise OpenGAMSError(f"gams: file not found: {words[0]}")
    options = {"curdir": work_dir}
    for word in words[1:]:
        name, sep, value = word.partition("=")
        if not sep or not name.strip("-"):
            raise OpenGAMSError(f"gams: {word!r} is not an option of the form name=value")
        if name.startswith("--"):
            options[name] = value
            continue
        name = name.lstrip("-").lower()
        name = _SHORT.get(name, name)
        if name in _PASSED or name == "output":
            options[name] = value.replace("\\", "/") if os.sep == "/" else value
        elif name in _NO_EFFECT:
            logger.warning("gams: option %s has no effect in OpenGAMS", name)
        else:
            raise NotSupportedError(f"gams: option {name} is not supported when a model runs another one")
    options["curdir"] = folder = os.path.join(work_dir, options["curdir"])
    listing = options.pop("output", os.path.splitext(os.path.basename(model))[0] + ".lst")
    return [sys.executable, "-m", "opengams", "run", os.path.join(work_dir, model), "--allow-exec",
            f"--lst={os.path.join(folder, listing)}", *(f"--gams-arg={name}={value}" for name, value in options.items())]


def _copy_by_type(command: str, work_dir: str, find_file: FindFile) -> bool:
    """Carry out the Windows command ``type file > copy``, which means something else to a POSIX shell."""
    match = None if os.name == "nt" else re.fullmatch(
        r"""=?\s*type\s+("[^"]+"|[^\s"<>|&;]+)\s*(>>?)\s*("[^"]+"|[^\s"<>|&;]+)\s*""", command, re.IGNORECASE)
    if match is None:
        return False
    name, target = (match[n].strip('"').replace("\\", "/") for n in (1, 3))
    source = find_file(name)
    if source is None:
        raise OpenGAMSError(f"type: file not found: {name}")
    with open(os.path.join(work_dir, source), "rb") as handle:
        content = handle.read()
    with open(os.path.join(work_dir, target), "ab" if match[2] == ">>" else "wb") as handle:
        handle.write(content)
    return True


def _redirect(command: str, work_dir: str) -> tuple[str, Optional[str]]:
    """Split a final ``> file`` off a command: what is left, and the path of the file."""
    match = re.search(r"""\s*>\s*("[^"]+"|[^\s"<>|&;]+)\s*\Z""", command)
    if match is None:
        return command, None
    name = match[1].strip('"')
    if name.lower() == "nul":
        name = os.devnull
    return command[:match.start()], os.path.join(work_dir, name.replace("\\", "/") if os.sep == "/" else name)


def _run_builtin(command: str, work_dir: str, find_file: FindFile) -> Optional[str]:
    """The log of a program that OpenGAMS replaces and runs in-process, or None."""
    if is_gdxxrw(command):
        return run_gdxxrw(command, work_dir, find_file)
    plain, target = _redirect(command, work_dir)
    if not _is_program(plain, "lhs.exe"):
        return "" if _copy_by_type(command, work_dir, find_file) else None
    words = excel._words(plain.strip().removeprefix("=").lstrip())
    if len(words) != 2:
        raise OpenGAMSError(f"lhs: expected one input file: {command!r}")
    source = find_file(words[1])
    if source is None:
        raise OpenGAMSError(f"lhs: file not found: {words[1]}")
    log = run_lhs(os.path.join(work_dir, source), work_dir)
    if target:
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(log + "\n")
    return log


def _process(command: str, work_dir: str, env: Mapping[str, Optional[str]], find_file: FindFile) -> tuple[Any, dict[str, Any]]:
    """Arguments for subprocess: a nested GAMS run, a program called directly, or the shell."""
    full_env = {**os.environ, **{k: v for k, v in env.items() if v is not None}}
    for name in (k for k, v in env.items() if v is None):
        full_env.pop(name, None)
    options: dict[str, Any] = {"cwd": work_dir, "env": full_env, "stdin": subprocess.DEVNULL, "pass_fds": KEPT_OPEN}
    if _is_program(command, "gams", "gams.exe"):
        # started where the package lies, so that "-m" finds it and nothing in the model's folder
        options["cwd"] = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        return _gams_command(command, work_dir, find_file), options
    if os.name != "nt" and re.match(r"\s*cp\s", command):  # the cp that comes with GAMS expands quoted patterns
        command = re.sub(r'"([^"\s$`\\]*\*[^"\s$`\\]*)"', r"\1", command)
    command = fix_case(command, work_dir)
    if command.startswith("="):  # "=cmd" bypasses the shell
        return shlex.split(command[1:]), options
    return command, {**options, "shell": True}


def run_command(
    command: str,
    work_dir: str,
    env: Mapping[str, Optional[str]],
    find_file: FindFile,
) -> tuple[int, str]:
    """Run a $call or execute command; return its code and output.

    gdxxrw and lhs.exe run in-process, and gams runs OpenGAMS. ``env`` overrides the process
    environment, None removes a variable. The caller checks that external code is allowed.
    """
    try:
        log = _run_builtin(command, work_dir, find_file)
        if log is not None:
            return 0, log
        # the listing a nested run prints is in its .lst file
        plain, target = _redirect(command, work_dir)
        nested = _is_program(plain, "gams", "gams.exe")
        arguments, options = _process(plain if nested else command, work_dir, env, find_file)
        done = subprocess.run(
            arguments,
            stdout=subprocess.DEVNULL if nested else subprocess.PIPE,
            stderr=subprocess.PIPE if nested else subprocess.STDOUT,
            **options,
        )
    except (OSError, ValueError) as exc:
        raise OpenGAMSError(f"could not run {command!r}: {exc}") from exc
    output = ((done.stderr if nested else done.stdout) or b"").decode(errors="replace").strip()
    if nested and target:
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(output + "\n")
    if done.returncode:
        logger.warning("Command returned %d: %s\n%s", done.returncode, command, output)
    return done.returncode, output


def start_command(
    command: str, work_dir: str, env: Mapping[str, Optional[str]], find_file: FindFile
) -> subprocess.Popen[bytes]:
    """Start a command as ``run_command`` does, without waiting for it; its output is dropped."""
    if is_gdxxrw(command) or _is_program(command, "lhs.exe"):
        raise NotSupportedError(f"{command!r} cannot run in the background")
    if os.name != "nt" and re.match(r"=?\s*type\s", command, re.IGNORECASE):
        raise NotSupportedError(f"{command!r} cannot run in the background")
    try:
        plain, target = _redirect(command, work_dir)
        nested = _is_program(plain, "gams", "gams.exe")
        arguments, options = _process(plain if nested else command, work_dir, env, find_file)
        with open(target if nested and target else os.devnull, "wb") as log:
            return subprocess.Popen(arguments, stdout=subprocess.DEVNULL, stderr=log, **options)
    except (OSError, ValueError) as exc:
        raise OpenGAMSError(f"could not run {command!r}: {exc}") from exc


_scratch_owner = 0
_scratch_override: ContextVar[Optional[str]] = ContextVar("_scratch_override", default=None)


@contextmanager
def use_scratch_dir(path: str) -> Iterator[None]:
    token = _scratch_override.set(path)
    try:
        yield
    finally:
        _scratch_override.reset(token)


def scratch_dir() -> str:
    """Use the process scratch directory unless the current run supplies one."""
    return _scratch_override.get() or _process_scratch_dir()


@functools.lru_cache(maxsize=None)
def _process_scratch_dir() -> str:
    global _scratch_owner
    path = tempfile.mkdtemp(prefix="opengams-")
    atexit.register(shutil.rmtree, path, ignore_errors=True)
    _scratch_owner = os.getpid()
    return path


def own_scratch_dir() -> Optional[str]:
    """The scratch directory, if only this process can remove it. A fork shares that of its parent."""
    path = scratch_dir()
    return path if _scratch_override.get() is None and _scratch_owner == os.getpid() else None
