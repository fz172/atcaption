"""Tests for the Pi packaging/deployment tooling (REQUIREMENTS §12, tasks P5.4–P5.7).

Provable on the dev machine without Pi hardware:

* ``deploy/package.sh`` produces the §12.1 bundle layout (run with fake
  crispasr/model/UI inputs — no network, no 500 MB copies);
* the VERSION manifest + SHA256SUMS are well-formed and verify;
* the B10 shared subset staged by the packager actually loads every module the
  daemon is allowed to reuse (``atcaption_daemon.shared._SHARED_MODULES``) via
  the file-based fallback — with ``python -S`` so the dev venv's editable
  ``atcaption`` install cannot mask the fallback path;
* all deploy scripts parse (``bash -n``) and the systemd units carry the
  §12.4 CPU-plan essentials.

Hardware-gated behavior (install.sh on a real Pi, flutter-pi render, crispasr
arm64 runtime) is out of scope here — see deploy/README.md checklists.
"""

from __future__ import annotations

import configparser
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DEPLOY = REPO / "deploy"
PACKAGE_SH = DEPLOY / "package.sh"
FAKE_MODEL_NAME = "fake-model.gguf"  # the fixture stages a tiny fake model under this name


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(1 << 20):
            h.update(block)
    return h.hexdigest()


@pytest.fixture(scope="module")
def bundle(tmp_path_factory) -> Path:
    """Build a full bundle once with fake heavy inputs (fast, offline)."""
    tmp = tmp_path_factory.mktemp("pkg")
    out = tmp / "out"

    fake_model = tmp / "fake-model.gguf"
    fake_model.write_bytes(os.urandom(4096))

    fake_crispasr = tmp / "fake-crispasr"
    fake_crispasr.write_bytes(b"\x7fELF fake aarch64 binary\n")

    ui = tmp / "ui"
    (ui / "fonts").mkdir(parents=True)
    for name in ("flutter-pi", "app.so", "libflutter_engine.so"):
        (ui / name).write_bytes(b"\x7fELF fake\n")
    (ui / "AssetManifest.bin").write_bytes(b"manifest")

    result = subprocess.run(
        [
            "bash", str(PACKAGE_SH),
            "--out", str(out),
            "--model", str(fake_model),
            "--crispasr-bin", str(fake_crispasr),
            "--ui-dir", str(ui),
            "--skip-arch-check",
            "--no-tar",
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, f"package.sh failed:\n{result.stdout}\n{result.stderr}"
    return out


def test_bundle_layout(bundle: Path):
    """§12.1 table: every artifact class is present."""
    expected = [
        "VERSION",
        "SHA256SUMS",
        "install.sh",
        f"model/{FAKE_MODEL_NAME}",
        "bin/crispasr",
        "bin/THIRD_PARTY_NOTICES.txt",
        "daemon/pyproject.toml",
        "daemon/src/atcaption_daemon/__main__.py",
        "shared/atcaption/normalize.py",
        "shared/atcaption/wer.py",
        "shared/atcaption/airports.py",
        "shared/atcaption/transcribers/degeneration.py",
        "shared/atcaption/postprocess/__init__.py",
        "shared/atcaption/postprocess/plugins/adsb_callsign.py",
        "config/atc_hotwords.txt",
        "config/aircraft_airlines_hotwords.txt",
        "config/airport_coords.csv",
        "config/airport_runways.csv",
        "config/airport_frequencies.csv",
        "ui/flutter-pi",
        "ui/app.so",
        "ui/libflutter_engine.so",
        "fixtures/atc_smoke.wav",
        "fixtures/manifest.json",
        "systemd/atcaption-daemon.service",
        "systemd/atcaption-ui.service",
        "systemd/stratux-core3.conf",
        "stratux/README.md",
    ]
    missing = [rel for rel in expected if not (bundle / rel).is_file()]
    assert not missing, f"bundle missing: {missing}"
    assert (bundle / "install.sh").stat().st_mode & 0o111, "install.sh must be executable"


def test_version_manifest(bundle: Path):
    manifest = json.loads((bundle / "VERSION").read_text())
    assert manifest["schema"] == 1
    assert manifest["version_string"]
    assert manifest["model"]["sha256"] == _sha256(bundle / "model" / FAKE_MODEL_NAME)
    assert manifest["crispasr"]["sha256"] == _sha256(bundle / "bin/crispasr")
    assert any(k.endswith("ui/app.so") for k in manifest["files"]), manifest["files"].keys()


def test_checksums_verify(bundle: Path):
    lines = (bundle / "SHA256SUMS").read_text().strip().splitlines()
    assert lines, "SHA256SUMS is empty"
    checked = 0
    for line in lines:
        digest, rel = line.split(None, 1)
        rel = rel.lstrip("*")
        assert _sha256(bundle / rel) == digest, f"checksum mismatch: {rel}"
        checked += 1
    # The critical §12.2 fail-fast set must be covered.
    covered = {rel for _, rel in (ln.split(None, 1) for ln in lines)}
    for must in (f"model/{FAKE_MODEL_NAME}", "bin/crispasr", "ui/app.so", "fixtures/atc_smoke.wav"):
        assert must in covered


def test_shared_subset_loads_via_fallback(bundle: Path, tmp_path: Path):
    """The staged B10 subset must satisfy every _SHARED_MODULES entry through
    the file-based fallback (python -S blocks the dev venv's editable atcaption,
    so strategy 2 is the only way these can load)."""
    code = """
import sys
sys.path.insert(0, %(daemon_src)r)
from atcaption_daemon.shared import (
    post_normalize,
    guard_transcript,
    airports_module,
    postprocess_module,
    score_wer,
    load,
)
mods = {name: load(name) for name in
        ("normalize", "postprocess", "degeneration", "airports", "wer")}
for name, mod in mods.items():
    assert mod.__file__.startswith(%(shared)r), (name, mod.__file__)
assert isinstance(post_normalize("climb 1 5 0 0"), str)
assert guard_transcript("test transcript")[1] is False
assert score_wer("a b", "a c") == 0.5
assert airports_module() is not None
assert postprocess_module() is not None
print("OK")
""" % {"daemon_src": str(REPO / "frontend/daemon/src"), "shared": str(bundle / "shared")}

    result = subprocess.run(
        [sys.executable, "-S", "-c", code],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),  # outside the repo: no stray atcaption on sys.path
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "ATCAPTION_SRC": str(bundle / "shared"),
            "HOME": str(tmp_path),
        },
        timeout=60,
    )
    assert result.returncode == 0, f"subset failed to load:\n{result.stdout}\n{result.stderr}"
    assert "OK" in result.stdout


@pytest.mark.parametrize("script", ["package.sh", "install.sh", "push.sh"])
def test_scripts_parse(script: str):
    result = subprocess.run(["bash", "-n", str(DEPLOY / script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_systemd_units_carry_cpu_plan():
    """§12.4 CPU plan + §12.2 unit requirements (P5.6)."""
    daemon_unit = configparser.RawConfigParser()
    daemon_unit.read(DEPLOY / "units" / "atcaption-daemon.service")
    exec_start = daemon_unit.get("Service", "ExecStart")
    assert "--source alsa" in exec_start
    assert "--atcaption-src /opt/atcaption/shared" in exec_start
    assert daemon_unit.get("Service", "CPUAffinity") == "0-2"
    assert daemon_unit.get("Service", "Nice") == "-5"
    assert daemon_unit.get("Service", "Restart") == "on-failure"
    assert daemon_unit.get("Service", "RuntimeDirectory") == "atcaption"

    ui_unit = configparser.RawConfigParser()
    ui_unit.read(DEPLOY / "units" / "atcaption-ui.service")
    assert "flutter-pi --release /opt/atcaption/ui" in ui_unit.get("Service", "ExecStart")
    assert ui_unit.get("Unit", "After") == "atcaption-daemon.service"

    dropin = configparser.RawConfigParser()
    dropin.read(DEPLOY / "units" / "stratux-core3.conf")
    assert dropin.get("Service", "CPUAffinity") == "3"
    assert dropin.get("Service", "Nice") == "10"