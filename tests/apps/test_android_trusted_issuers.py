"""On Android every connection trusts the app's certifi, and none the older list that Chaquopy brings along."""

import ast
import re
import subprocess
import sys
from pathlib import Path

import certifi

ROOT = Path(__file__).resolve().parents[2]
PYTHON = ROOT / "apps" / "android" / "src" / "main" / "python"

AS_ON_ANDROID = """
import ssl, sys
one = ssl.PEM_cert_to_DER_cert(open(sys.argv[1], encoding="utf-8").read().split("-----END CERTIFICATE-----")[0].split("-----BEGIN")[1].join(["-----BEGIN", "-----END CERTIFICATE-----"]))
def chaquopys(self):  # as chaquopy's initialize_ssl does it, with a list of a single issuer
    self.load_verify_locations(cadata=one)
ssl.SSLContext.set_default_verify_paths = chaquopys
assert len(ssl.create_default_context().get_ca_certs()) == 1
sys.path.insert(0, sys.argv[2])
import trusted_issuers
print(trusted_issuers.use_certifis())
import aiohttp.connector, urllib.request, http.client, httpx
print(len(aiohttp.connector._SSL_CONTEXT_VERIFIED.get_ca_certs()))
print(len(http.client.HTTPSConnection("example.org")._context.get_ca_certs()))
print(len(httpx.create_ssl_context().get_ca_certs()))
context = ssl.create_default_context()
print(context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname)
"""


def test_every_client_trusts_the_apps_certifi() -> None:
    ran = subprocess.run(
        [sys.executable, "-c", AS_ON_ANDROID, certifi.where(), str(PYTHON)], capture_output=True, text=True, timeout=120
    )
    assert ran.returncode == 0, ran.stderr[-2000:]
    said, *counts, verified = ran.stdout.split("\n")[:-1]
    issuers = Path(certifi.where()).read_text(encoding="utf-8").count("-----BEGIN CERTIFICATE-----")
    assert said == f"{issuers} certificate issuers from certifi {certifi.__version__}"
    assert counts == [str(issuers)] * 3
    assert verified == "True"


def test_it_comes_before_anything_that_opens_a_connection() -> None:
    """aiohttp makes its context when it is imported."""
    module = ast.parse((PYTHON / "mobile_main.py").read_text(encoding="utf-8"))
    before = []
    for statement in module.body:
        if "use_certifis" in ast.unparse(statement):
            break
        before += [n for n in ast.walk(statement) if isinstance(n, (ast.Import, ast.ImportFrom))]
    else:
        raise AssertionError("mobile_main.py does not call use_certifis at the start")
    names = {a.name.split(".")[0] for n in before if isinstance(n, ast.Import) for a in n.names}
    names |= {(n.module or "").split(".")[0] for n in before if isinstance(n, ast.ImportFrom)}
    assert names <= {"asyncio", "importlib", "logging", "os", "re", "sys", "pathlib", "typing"}


def test_both_phones_have_the_same_list() -> None:
    android = re.search(r'install "certifi==([0-9.]+)"', (ROOT / "apps/android/build.gradle").read_text("utf-8"))
    iphone = re.search(r"^certifi==([0-9.]+) ", (ROOT / "apps/ios/pure_packages.txt").read_text("utf-8"), re.M)
    assert android and iphone and android[1] == iphone[1]
