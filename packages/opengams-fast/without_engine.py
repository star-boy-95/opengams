"""Write the wheel for computers without a built engine: python without_engine.py FOLDER

pip chooses it only if no wheel with the engine fits, for example on a Mac with
an Intel processor, on Alpine Linux or in the browser. OpenGAMS depends on
opengams-fast, so without this wheel it could not be installed there. The
package has no code: importing it says that there is no engine, and OpenGAMS
uses its Python engine.
"""

import base64
import hashlib
import re
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
INIT = '''"""This computer has no built engine. OpenGAMS uses its Python engine."""

__version__ = "{version}"
raise ModuleNotFoundError(
    "There is no Rust engine for this computer, or pip is too old to find it (pip install --upgrade pip). "
    "The Python engine runs every program. "
    "See https://github.com/star-boy-95/opengams/blob/main/docs/RUST_ENGINE.md#1-install",
    name="opengams_fast",
)
'''


def build(folder):
    project = (HERE / "pyproject.toml").read_text(encoding="utf-8")
    version = re.search(r'dependencies = \["opengams==([^"]+)"\]', project)[1]
    info = f"opengams_fast-{version}.dist-info"
    readme = (HERE / "README.md").read_text(encoding="utf-8")
    files = {
        "opengams_fast/__init__.py": INIT.format(version=version),
        f"{info}/METADATA": f"""Metadata-Version: 2.4
Name: opengams-fast
Version: {version}
Summary: The engine of OpenGAMS, for computers without a built engine
License-Expression: MIT
License-File: LICENSE
Requires-Python: >=3.10
Requires-Dist: opengams=={version}
Project-URL: Repository, https://github.com/star-boy-95/opengams
Description-Content-Type: text/markdown

{readme}""",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: opengams\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{info}/licenses/LICENSE": (HERE.parents[1] / "LICENSE").read_text(encoding="utf-8"),
    }
    record = [f"{name},sha256={digest(text)},{len(text.encode())}\n" for name, text in files.items()]
    files[f"{info}/RECORD"] = "".join([*record, f"{info}/RECORD,,\n"])
    Path(folder).mkdir(parents=True, exist_ok=True)
    wheel = Path(folder, f"opengams_fast-{version}-py3-none-any.whl")
    with zipfile.ZipFile(wheel, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in files.items():
            # A fixed time makes the same source give the same wheel.
            entry = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))
            entry.external_attr = 0o644 << 16
            entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, text.encode())
    return wheel


def digest(text):
    return base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest()).rstrip(b"=").decode()


if __name__ == "__main__":
    print(build(sys.argv[1]))
