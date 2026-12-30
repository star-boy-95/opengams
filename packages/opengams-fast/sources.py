"""Download the sources of the bundled MPFR and GMP, to attach them to a release:
python packages/opengams-fast/sources.py FOLDER"""

import hashlib
import sys
import urllib.request
from pathlib import Path

# gmpy2 holds the build script of both libraries and its patches for GMP.
SOURCES = {
    "https://www.mpfr.org/mpfr-4.2.2/mpfr-4.2.2.tar.xz": "b67ba0383ef7e8a8563734e2e889ef5ec3c3b898a01d00fa0a6869ad81c6ce01",
    "https://ftp.gnu.org/gnu/gmp/gmp-6.3.0.tar.xz": "a3c2b80201b89e68616f4ad30bc66aee4927c3ce50e33929ca819d5c43538898",
    "https://files.pythonhosted.org/packages/0b/3d/1c648af871024438207d5a017fb3f0ebc6da6b59bb9ff6f5047464a3192d/gmpy2-2.3.2.tar.gz": "f20b7e2f8fd16f8d6846bb5b73359c3cc5aa41ec5cf266321d362f547c8fd097",
}

folder = Path(sys.argv[1])
folder.mkdir(parents=True, exist_ok=True)
for url, digest in SOURCES.items():
    with urllib.request.urlopen(url, timeout=60) as reply:
        data = reply.read()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"Unexpected contents of {url}")
    path = folder / url.rsplit("/", 1)[1]
    path.write_bytes(data)
    print(path)
