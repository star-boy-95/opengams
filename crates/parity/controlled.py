"""Supply the same external file-system inputs to both private runs.

A workbook write with implicit ZIP member times reads the wall clock.
Keep that clock independent of the model's timer, so both files can be
compared in full, including the ZIP headers and compressed XML bytes.
"""

from __future__ import annotations

import contextlib
import shutil
import time as clock
import zipfile
from unittest.mock import patch

SCRATCH = ".ogrun-scratch"


class ArchiveClock:
    # Midnight on 2000-01-01. Explicit member times pass through unchanged.
    @staticmethod
    def time():
        return 946684800

    localtime = staticmethod(clock.gmtime)

    def __getattr__(self, key):
        return getattr(clock, key)


@contextlib.contextmanager
def host_io(root):
    from opengams.lang.preprocessor import use_scratch_dir

    with (
        patch.object(zipfile, "time", ArchiveClock()),
        use_scratch_dir(str(root / SCRATCH)),
    ):
        yield


@contextlib.contextmanager
def scratch(root):
    # The fixture must not own this directory. Create it only after
    # taking the input hashes and delete it before comparing outputs.
    path = root / SCRATCH
    path.mkdir(mode=0o700)
    try:
        yield
    finally:
        if path.is_symlink():
            path.unlink()
        elif path.exists():
            shutil.rmtree(path)
