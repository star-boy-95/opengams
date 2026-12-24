"""Files and commands outside the model: name lookup without case, and running programs."""

from __future__ import annotations

import logging
import os
import re
import shlex
import subprocess
from typing import Callable, Mapping, Optional

from opengams.errors import OpenGAMSError
from opengams.gdx.excel import is_gdxxrw, run_gdxxrw

logger = logging.getLogger(__name__)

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


def run_command(
    command: str,
    work_dir: str,
    env: Mapping[str, Optional[str]],
    find_file: Callable[[str], Optional[str]],
) -> tuple[int, str]:
    """Run a $call or execute command; return its code and output. gdxxrw runs in-process.

    ``env`` overrides the process environment, None removes a variable. The caller checks that
    external code is allowed.
    """
    if is_gdxxrw(command):
        return 0, run_gdxxrw(command, work_dir, find_file)
    full_env = {**os.environ, **{k: v for k, v in env.items() if v is not None}}
    for name in (k for k, v in env.items() if v is None):
        full_env.pop(name, None)
    command = fix_case(command, work_dir)
    direct = command.startswith("=")  # "=cmd" bypasses the shell
    try:
        done = subprocess.run(
            shlex.split(command[1:]) if direct else command,
            shell=not direct,
            cwd=work_dir,
            env=full_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    except (OSError, ValueError) as exc:
        raise OpenGAMSError(f"could not run {command!r}: {exc}") from exc
    output = done.stdout.decode(errors="replace").strip()
    if done.returncode:
        logger.warning("Command returned %d: %s\n%s", done.returncode, command, output)
    return done.returncode, output
