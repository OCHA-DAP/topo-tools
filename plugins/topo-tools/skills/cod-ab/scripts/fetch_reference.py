# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "duckdb",
#     "numpy",
#     "pyogrio",
#     "tenacity",
#     "truststore",
# ]
# ///
"""Fetch the previous COD-AB release from HDX into 00a_old/.

Standalone (PEP 723) script, run with uv:

    uv run <skill-dir>/scripts/fetch_reference.py <iso3>

Reads the `.gdb` resource of the `cod-ab-{iso3}` dataset on HDX, writes each of
its `{iso3}_admin{n}` layers (admin0 included) and its `{iso3}_adminlines` layer to
02_working/_split/{iso3}/00a_old/, and prints the old/new version numbers.
With no dataset there, prints ref_version=none version=v01 and exits cleanly.
"""

import argparse
import json
import logging
import math
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from http import HTTPStatus
from pathlib import Path

import pyogrio.raw
import truststore
from convert import get_layers, to_parquet
from tenacity import (
    retry,
    retry_if_not_exception_type,
    stop_after_attempt,
    wait_exponential,
)

truststore.inject_into_ssl()
logging.basicConfig(format="%(message)s", level=logging.INFO)
log = logging.getLogger(__name__)

_PACKAGE_SHOW = "https://data.humdata.org/api/3/action/package_show?id=cod-ab-{iso3}"
_HEADERS = {"User-Agent": "topo-tools-cod-ab"}


class _NotFoundError(Exception):
    pass


_retry = retry(
    retry=retry_if_not_exception_type(_NotFoundError),
    stop=stop_after_attempt(4),
    wait=wait_exponential(multiplier=1, max=20),
    reraise=True,
)


@_retry
def _get_json(url: str) -> dict:
    request = urllib.request.Request(url, headers=_HEADERS)  # noqa: S310 (hardcoded https API)
    try:
        with urllib.request.urlopen(request) as resp:  # noqa: S310 (hardcoded https API)
            return json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code == HTTPStatus.NOT_FOUND:
            raise _NotFoundError(url) from e
        raise


@_retry
def _download(url: str, dst: Path) -> None:
    request = urllib.request.Request(url, headers=_HEADERS)  # noqa: S310 (HDX resource URL)
    with urllib.request.urlopen(request) as resp, dst.open("wb") as f:  # noqa: S310 (HDX resource URL)
        shutil.copyfileobj(resp, f)


def gdb_url(iso3: str) -> str | None:
    """Return the dataset's one Geodatabase resource URL, None without a dataset."""
    try:
        package = _get_json(_PACKAGE_SHOW.format(iso3=iso3))["result"]
    except _NotFoundError:
        return None
    urls = [r["url"] for r in package["resources"] if r["format"] == "Geodatabase"]
    if len(urls) != 1:
        sys.exit(f"cod-ab-{iso3} has {len(urls)} Geodatabase resources, expected 1")
    return urls[0]


def extract_gdb(zip_path: Path, dst: Path) -> Path:
    """Extract the zip into dst and return its one .gdb folder."""
    with zipfile.ZipFile(zip_path) as z:
        z.extractall(dst)
    gdbs = list(dst.rglob("*.gdb"))
    if len(gdbs) != 1:
        sys.exit(f"{zip_path.name} holds {len(gdbs)} .gdb folders, expected 1")
    return gdbs[0]


def release_version(gdb: Path, layers: list[str], iso3: str) -> str | None:
    """Return the iso3 rows' shared version as vNN, None when missing or mixed."""
    versions = set()
    for layer in layers:
        meta, _, _, fields = pyogrio.raw.read(
            str(gdb),
            layer=layer,
            read_geometry=False,
            columns=["adm0_pcode", "version"],
        )
        found = dict(zip(meta["fields"], fields, strict=True))
        if "version" not in found or "adm0_pcode" not in found:
            return None
        own = [
            v
            for code, v in zip(found["adm0_pcode"], found["version"], strict=True)
            if code is not None and code.upper() == iso3.upper()
        ]
        # pyogrio returns a NULL in an integer field as NaN.
        if not own or any(v is None or math.isnan(v) for v in own):
            return None
        versions.update(int(v) for v in own)
    return f"v{versions.pop():02d}" if len(versions) == 1 else None


def increment_version(version: str) -> str:
    """Increment the version number: 'v02' -> 'v03'."""
    return f"v{int(version[1:]) + 1:02d}"


def main() -> None:
    """Fetch the previous release for one ISO3 into 00a_old/."""
    parser = argparse.ArgumentParser(
        description="Fetch the previous COD-AB release from HDX.",
    )
    parser.add_argument("iso3", help="Country ISO3 code (e.g. syr)")
    parser.add_argument(
        "--working-dir", type=Path, default=Path("02_working"), help="Working tier root"
    )
    args = parser.parse_args()
    iso3 = args.iso3.lower()

    url = gdb_url(iso3)
    if url is None:
        log.info("No cod-ab-%s dataset on HDX.", iso3)
        log.info("ref_version=none version=v01")
        return

    with tempfile.TemporaryDirectory(prefix="cod-ab-ref-") as tmp:
        zip_path = Path(tmp) / "release.gdb.zip"
        log.info("Downloading %s", url)
        _download(url, zip_path)
        gdb = extract_gdb(zip_path, Path(tmp) / "x")
        admin = re.compile(rf"^{re.escape(iso3)}_admin\d+$", re.IGNORECASE)
        layers = [layer for layer in get_layers(gdb) if admin.match(layer)]
        if not layers:
            sys.exit(f"{gdb.name} has no {iso3}_admin{{n}} layers")

        ref_version = release_version(gdb, layers, iso3)
        if ref_version is None:
            log.info("%s has a missing or mixed version column.", gdb.name)
            log.info("ref_version=unknown")
            sys.exit(1)
        new_version = increment_version(ref_version)
        log.info("Old: %s  New: %s\n", ref_version, new_version)

        old_dir = args.working_dir / "_split" / iso3 / "00a_old"
        log.info("Old -> %s/", old_dir)
        lines = [
            layer for layer in get_layers(gdb) if layer.lower() == f"{iso3}_adminlines"
        ]
        for layer in layers + lines:
            (old_dir / f"{layer}.parquet").unlink(missing_ok=True)
        to_parquet(gdb, old_dir, layers=layers + lines)

    log.info("ref_version=%s version=%s", ref_version, new_version)


if __name__ == "__main__":
    main()
