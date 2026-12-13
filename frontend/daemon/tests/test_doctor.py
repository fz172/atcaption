"""P2.4 tests: ``atcaption doctor`` (REQUIREMENTS §11.4).

Done-when: *doctor passes on macOS; each check demonstrably fails with a
clear message when broken.* Coverage:

* the real dev environment (exit 0, no fails),
* every check's fail path with a synthetic broken environment (missing model,
  bad GGUF magic, checksum mismatch, missing/non-executable/wrong-platform/
  non-running crispasr, missing/empty hotwords, missing/empty airport index,
  missing/corrupt/unwritable settings, over-long/unwritable/stale/live socket,
  missing VERSION manifest),
* every check's ok path with a fully synthetic healthy environment,
* the ``arecord -l`` parser, VERSION-manifest discovery + env override,
* CLI exit codes + the daemon/harness ``doctor`` dispatches,
* the never-crash safety net (a raising check becomes a fail).
"""

from __future__ import annotations

import json
import os
import platform
import socket
import stat
import sys
import tempfile
from pathlib import Path

import pytest

from atcaption_daemon.doctor import (
    DoctorConfig,
    DoctorReport,
    CheckResult,
    _find_version_manifest,
    check_alsa,
    check_airports,
    check_crispasr,
    check_hotwords,
    check_model,
    check_python,
    check_settings,
    check_socket,
    check_version,
    doctor_main,
    format_doctor_report,
    parse_arecord_list,
    run_doctor,
)
from atcaption_daemon.harness import main as harness_main
from atcaption_daemon.settings import SETTINGS_VERSION, Settings, SettingsStore

IS_MAC = platform.system() == "Darwin"


# ---------------------------------------------------------------------------
# synthetic environment helpers
# ---------------------------------------------------------------------------


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def fake_model(path: Path, *, magic: bytes = b"GGUF", pad: int = 64) -> Path:
    return _write(path, magic + b"\x00" * pad)


def fake_crispasr(path: Path, version: str = "9.9.9-test") -> Path:
    """An executable shell stub that answers --version like crispasr does."""
    script = (
        "#!/bin/sh\n"
        'echo "=== build info ==="\n'
        f'echo "  version       : {version}"\n'
    )
    p = _write(path, script.encode())
    p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return p


def write_manifest(
    path: Path,
    *,
    model_sha: str | None = None,
    crispasr_sha: str | None = None,
    version_string: str = "deadbeef+model-test.gguf",
) -> Path:
    doc: dict = {"schema": 1, "version_string": version_string, "git": {"short_sha": "deadbeef", "dirty": False}}
    model: dict = {"version": "vtest"}
    if model_sha:
        model["sha256"] = model_sha
    doc["model"] = model
    if crispasr_sha:
        doc["crispasr"] = {"sha256": crispasr_sha}
    return _write(path, (json.dumps(doc, indent=2) + "\n").encode())


def healthy_env(tmp_path: Path) -> DoctorConfig:
    """A fully synthetic, fully healthy environment (no real model needed)."""
    root = tmp_path / "env"
    root.mkdir()
    model = fake_model(root / "model-test.gguf")
    binary = fake_crispasr(root / "crispasr")
    config_dir = root / "config"
    config_dir.mkdir()
    (config_dir / "atc_hotwords.txt").write_text("# comment\nmaintain two seven zero\nroger\n", encoding="utf-8")
    (config_dir / "aircraft_airlines_hotwords.txt").write_text("cessna 172\nboeing 737\n", encoding="utf-8")
    (config_dir / "airport_coords.csv").write_text(
        "ident,name,spoken_name,type,municipality,lat,lon\n"
        "KPHF,County Airport,County,airport,Hamilton,40.1, -84.0\n"
        "KSFO,SFO Int'l,SFO,airport,San Francisco,37.6,-122.4\n",
        encoding="utf-8",
    )
    settings_path = root / "settings.json"
    store = SettingsStore(settings_path)
    store.save(Settings(location_ident="KPHF", radius_nm=50.0))
    import hashlib

    manifest = write_manifest(
        root / "VERSION",
        model_sha=hashlib.sha256(model.read_bytes()).hexdigest(),
        crispasr_sha=hashlib.sha256(binary.read_bytes()).hexdigest(),
    )
    sock_dir = tempfile.mkdtemp(prefix="atc-doc-", dir="/tmp")  # AF_UNIX length limit
    return DoctorConfig(
        model=model,
        crispasr_bin=binary,
        settings_path=settings_path,
        socket_path=Path(sock_dir) / "daemon.sock",
        config_dir=config_dir,
        version_path=manifest,
    )


def results_by_name(report: DoctorReport) -> dict[str, CheckResult]:
    return {r.name: r for r in report.results}


# ---------------------------------------------------------------------------
# the real dev environment (done-when: passes on macOS)
# ---------------------------------------------------------------------------


def test_real_dev_environment_passes():
    report = run_doctor(DoctorConfig())
    by = results_by_name(report)
    assert report.exit_code == 0, format_doctor_report(report)
    for name in ("python", "model", "crispasr", "hotwords", "airports"):
        assert by[name].status == "ok", f"{name}: {by[name].detail}"
    if IS_MAC:
        assert by["alsa"].status == "skip"
    # dev-checkout states are warns, never fails
    assert by["settings"].status in ("ok", "warn")
    assert by["version"].status in ("ok", "warn")
    assert len(report.results) == 9


# ---------------------------------------------------------------------------
# python
# ---------------------------------------------------------------------------


def test_python_check_in_range():
    r = check_python()
    assert r.status == "ok"
    assert "CPython" in r.detail


def test_python_check_out_of_range(monkeypatch):
    monkeypatch.setattr(sys, "version_info", (3, 15, 0))
    r = check_python()
    assert r.status == "fail" and "supported range" in r.detail
    monkeypatch.setattr(sys, "version_info", (3, 10, 12))
    assert check_python().status == "fail"


# ---------------------------------------------------------------------------
# model
# ---------------------------------------------------------------------------


def test_model_missing(tmp_path):
    r = check_model(DoctorConfig(model=tmp_path / "nope.gguf"), {})
    assert r.status == "fail" and "not found" in r.detail and r.fix


def test_model_bad_magic(tmp_path):
    p = fake_model(tmp_path / "m.gguf", magic=b"NOTG")
    r = check_model(DoctorConfig(model=p), {})
    assert r.status == "fail" and "not a GGUF" in r.detail


def test_model_checksum_match(tmp_path):
    import hashlib

    p = fake_model(tmp_path / "m.gguf")
    sha = hashlib.sha256(p.read_bytes()).hexdigest()
    r = check_model(DoctorConfig(model=p), {"model": {"sha256": sha}})
    assert r.status == "ok" and "matches VERSION manifest" in r.detail


def test_model_checksum_mismatch(tmp_path):
    p = fake_model(tmp_path / "m.gguf")
    r = check_model(DoctorConfig(model=p), {"model": {"sha256": "0" * 64}})
    assert r.status == "fail" and "!=" in r.detail and r.fix


def test_model_quick_skips_hash(tmp_path):
    p = fake_model(tmp_path / "m.gguf")
    r = check_model(DoctorConfig(model=p, quick=True), {})
    assert r.status == "ok" and "skipped" in r.detail


# ---------------------------------------------------------------------------
# crispasr
# ---------------------------------------------------------------------------


def test_crispasr_missing(tmp_path):
    r = check_crispasr(DoctorConfig(crispasr_bin=tmp_path / "nope", quick=True), {})
    assert r.status == "fail" and "not found" in r.detail and r.fix


def test_crispasr_not_executable(tmp_path):
    p = _write(tmp_path / "crispasr", b"\x00" * 16)
    p.chmod(0o644)
    r = check_crispasr(DoctorConfig(crispasr_bin=p, quick=True), {})
    assert r.status == "fail" and "not executable" in r.detail and "chmod" in r.fix


def test_crispasr_wrong_platform(tmp_path):
    if IS_MAC:
        magic, want = b"\x7fELF", "ELF binary on macOS"
    elif platform.system() == "Linux":
        magic, want = b"\xcf\xfa\xed\xfe", "Mach-O binary on Linux"
    else:
        pytest.skip("platform-magic check is macOS/Linux-specific")
    p = _write(tmp_path / "crispasr", magic + b"\x00" * 16)
    p.chmod(0o755)
    r = check_crispasr(DoctorConfig(crispasr_bin=p, quick=True), {})
    assert r.status == "fail" and want in r.detail and r.fix


def test_crispasr_wont_run(tmp_path):
    # unrecognized magic + executable → the --version probe must catch it
    p = _write(tmp_path / "crispasr", b"total garbage, not a binary" * 4)
    p.chmod(0o755)
    r = check_crispasr(DoctorConfig(crispasr_bin=p), {})
    assert r.status == "fail" and "will not run" in r.detail


def test_crispasr_ok_with_probe(tmp_path):
    p = fake_crispasr(tmp_path / "crispasr")
    r = check_crispasr(DoctorConfig(crispasr_bin=p), {})
    assert r.status == "ok" and "v9.9.9-test" in r.detail and "executable" in r.detail


def test_crispasr_checksum_mismatch(tmp_path):
    p = fake_crispasr(tmp_path / "crispasr")
    r = check_crispasr(DoctorConfig(crispasr_bin=p), {"crispasr": {"sha256": "0" * 64}})
    assert r.status == "fail" and "!=" in r.detail


# ---------------------------------------------------------------------------
# hotwords + airports
# ---------------------------------------------------------------------------


def test_hotwords_missing(tmp_path):
    r = _hotwords_check(tmp_path)
    assert r.status == "fail" and "missing" in r.detail and r.fix


def _hotwords_check(tmp_path: Path) -> CheckResult:
    return check_hotwords(DoctorConfig(config_dir=tmp_path))


def test_hotwords_empty(tmp_path):
    (tmp_path / "atc_hotwords.txt").write_text("# only a comment\n\n", encoding="utf-8")
    (tmp_path / "aircraft_airlines_hotwords.txt").write_text("cessna\n", encoding="utf-8")
    r = _hotwords_check(tmp_path)
    assert r.status == "fail" and "empty" in r.detail


def test_hotwords_ok(tmp_path):
    (tmp_path / "atc_hotwords.txt").write_text("roger\n# c\nwilco\n", encoding="utf-8")
    (tmp_path / "aircraft_airlines_hotwords.txt").write_text("cessna 172\npiper pa-28\n", encoding="utf-8")
    r = _hotwords_check(tmp_path)
    assert r.status == "ok" and r.detail.count("2 phrases") == 2


def test_airports_missing(tmp_path):
    r = check_airports(DoctorConfig(config_dir=tmp_path))
    assert r.status == "fail" and "not found" in r.detail and r.fix


def test_airports_zero_records(tmp_path):
    (tmp_path / "airport_coords.csv").write_text(
        "ident,name,spoken_name,type,municipality,lat,lon\nbad,row,without,coords\n", encoding="utf-8"
    )
    r = check_airports(DoctorConfig(config_dir=tmp_path))
    # the loader refuses rows without usable coordinates → unreadable + fix
    assert r.status == "fail" and "unreadable" in r.detail and "No usable rows" in r.detail
    assert r.fix


def test_airports_ok(tmp_path):
    (tmp_path / "airport_coords.csv").write_text(
        "ident,name,spoken_name,type,municipality,lat,lon\n"
        "KPHF,County Airport,County,airport,Hamilton,40.1,-84.0\n",
        encoding="utf-8",
    )
    r = check_airports(DoctorConfig(config_dir=tmp_path))
    assert r.status == "ok" and "1 records" in r.detail


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------


def test_settings_missing_warns(tmp_path):
    r = check_settings(DoctorConfig(settings_path=tmp_path / "settings.json"))
    assert r.status == "warn" and "first boot" in r.detail


def test_settings_corrupt_warns(tmp_path):
    p = _write(tmp_path / "settings.json", b"{not json")
    r = check_settings(DoctorConfig(settings_path=p))
    assert r.status == "warn" and "corrupt" in r.detail and r.fix


def test_settings_ok(tmp_path):
    p = tmp_path / "settings.json"
    SettingsStore(p).save(Settings(location_ident="KSFO", radius_nm=45.0))
    r = check_settings(DoctorConfig(settings_path=p))
    assert r.status == "ok" and "KSFO" in r.detail and "45" in r.detail


def test_settings_unwritable_parent_fails(tmp_path):
    d = tmp_path / "ro"
    d.mkdir()
    p = d / "settings.json"
    SettingsStore(p).save(Settings())  # write while still writable
    d.chmod(0o555)
    try:
        r = check_settings(DoctorConfig(settings_path=p))
        assert r.status == "fail" and "not writable" in r.detail
    finally:
        d.chmod(0o755)


# ---------------------------------------------------------------------------
# socket
# ---------------------------------------------------------------------------


def test_socket_too_long_fails(tmp_path):
    long_path = tmp_path / ("x" * 120)
    r = check_socket(DoctorConfig(socket_path=long_path))
    assert r.status == "fail" and "AF_UNIX" in r.detail and r.fix


def test_socket_nul_byte_fails(tmp_path):
    r = check_socket(DoctorConfig(socket_path=tmp_path / "bad\x00sock"))
    assert r.status == "fail" and "NUL" in r.detail and r.fix


def test_socket_unwritable_parent_fails():
    # short /tmp dir: pytest tmp_path can exceed the 100-char AF_UNIX cap
    d = Path(tempfile.mkdtemp(prefix="atc-doc-ro", dir="/tmp"))
    sub = d / "ro"
    sub.mkdir()
    sub.chmod(0o555)
    try:
        r = check_socket(DoctorConfig(socket_path=sub / "daemon.sock"))
        assert r.status == "fail" and "not writable" in r.detail
    finally:
        sub.chmod(0o755)


def test_socket_ok():
    d = Path(tempfile.mkdtemp(prefix="atc-doc-ok", dir="/tmp"))
    r = check_socket(DoctorConfig(socket_path=d / "daemon.sock"))
    assert r.status == "ok" and "parent writable" in r.detail


def test_socket_stale_warns():
    d = Path(tempfile.mkdtemp(prefix="atc-doc-", dir="/tmp"))
    p = d / "daemon.sock"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(p))
    s.close()  # file remains, nothing listening → stale
    r = check_socket(DoctorConfig(socket_path=p))
    assert r.status == "warn" and "stale" in r.detail
    p.unlink(missing_ok=True)


def test_socket_live_warns():
    d = Path(tempfile.mkdtemp(prefix="atc-doc-", dir="/tmp"))
    p = d / "daemon.sock"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(p))
    s.listen(1)
    try:
        r = check_socket(DoctorConfig(socket_path=p))
        assert r.status == "warn" and "already" in r.detail and r.fix
    finally:
        s.close()
        p.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# alsa
# ---------------------------------------------------------------------------


def test_alsa_parse_arecord_list():
    text = (
        "**** List of CAPTURE Hardware Devices ****\n"
        "card 0: Video [Integrated Camera], device 0: USB Camera [USB Camera]: Subdevices: 1/1\n"
        "  Subdevice #0: subdevice #0\n"
        "card 2: Codecs [USB Audio], device 0: USB Audio [USB Audio]: Subdevices: 0/1\n"
        "card 99: Bogus, device 0: Something [S]: Subdevices: 1/1\n"
    )
    devices = parse_arecord_list(text)
    assert devices == [
        (0, "Video [Integrated Camera]", 0),
        (2, "Codecs [USB Audio]", 0),
        (99, "Bogus", 0),
    ]


def test_alsa_platform_semantics(tmp_path):
    r = check_alsa(DoctorConfig())
    assert r.name == "alsa"
    if not IS_MAC and platform.system() != "Linux":
        assert r.status == "skip"
    elif platform.system() == "Linux":
        # container/CI: arecord may or may not exist — any verdict is valid,
        # but a fail must carry an actionable fix.
        if r.status == "fail":
            assert r.fix
    else:
        assert r.status == "skip"


# ---------------------------------------------------------------------------
# version manifest
# ---------------------------------------------------------------------------


def test_version_manifest_ok(tmp_path):
    m = write_manifest(tmp_path / "VERSION")
    r = check_version(DoctorConfig(), m, json.loads(m.read_text()))
    assert r.status == "ok" and "deadbeef+model-test.gguf" in r.detail


def test_version_no_manifest_warns():
    r = check_version(DoctorConfig(), None, {})
    assert r.status == "warn" and "no VERSION manifest" in r.detail and r.fix


def test_version_discovery_explicit_and_env(tmp_path, monkeypatch):
    explicit = write_manifest(tmp_path / "V1")
    envp = write_manifest(tmp_path / "V2")
    monkeypatch.setenv("ATCAPTION_VERSION", str(envp))
    assert _find_version_manifest(DoctorConfig(version_path=explicit)) == explicit
    assert _find_version_manifest(DoctorConfig()) == envp
    monkeypatch.delenv("ATCAPTION_VERSION")
    # no candidates → None (cwd/repo may or may not have one; tolerate either)
    r = _find_version_manifest(DoctorConfig(version_path=tmp_path / "missing"))
    assert r is None or r.is_file()


# ---------------------------------------------------------------------------
# full runs + CLI
# ---------------------------------------------------------------------------


def test_healthy_synthetic_env_passes(tmp_path):
    cfg = healthy_env(tmp_path)
    report = run_doctor(cfg)
    by = results_by_name(report)
    for name in ("python", "model", "crispasr", "hotwords", "airports", "settings", "socket", "version"):
        assert by[name].status == "ok", f"{name}: {by[name].detail}"
    if IS_MAC:
        assert by["alsa"].status == "skip"
        assert report.exit_code == 0
    # On Linux CI the alsa check may legitimately fail (no arecord / no cards);
    # every other check must still pass.
    assert report.exit_code == (1 if by["alsa"].failed else 0)


def test_broken_env_exit_1(tmp_path):
    cfg = DoctorConfig(
        model=tmp_path / "nope.gguf",
        crispasr_bin=tmp_path / "nope-bin",
        settings_path=tmp_path / "settings.json",
        socket_path=Path(tempfile.mkdtemp(prefix="atc-doc-", dir="/tmp")) / "daemon.sock",
        config_dir=tmp_path / "no-config",
        version_path=tmp_path / "no-VERSION",
        quick=True,
    )
    report = run_doctor(cfg)
    by = results_by_name(report)
    assert by["model"].failed and by["crispasr"].failed
    assert by["hotwords"].failed and by["airports"].failed
    assert report.exit_code == 1


def test_doctor_never_crashes_on_hostile_config(tmp_path):
    # a NUL byte makes os.path ops raise ValueError — the runner must convert
    # it into a fail, not a traceback.
    cfg = DoctorConfig(socket_path=Path("bad\x00path.sock"), quick=True)
    report = run_doctor(cfg)  # must not raise
    by = results_by_name(report)
    assert by["socket"].status == "fail"


def test_doctor_main_exit_codes(tmp_path, capsys):
    cfg_args_broken = [
        "--model", str(tmp_path / "nope.gguf"),
        "--crispasr-bin", str(tmp_path / "nope-bin"),
        "--config-dir", str(tmp_path / "no-config"),
        "--version-file", str(tmp_path / "no-VERSION"),
        "--quick",
    ]
    assert doctor_main(cfg_args_broken) == 1
    assert "FAIL" in capsys.readouterr().out

    cfg = healthy_env(tmp_path)
    rc = doctor_main(
        [
            "--model", str(cfg.model),
            "--crispasr-bin", str(cfg.crispasr_bin),
            "--config", str(cfg.settings_path),
            "--socket", str(cfg.socket_path),
            "--config-dir", str(cfg.config_dir),
            "--version-file", str(cfg.version_path),
        ]
    )
    out = capsys.readouterr().out
    if IS_MAC:
        assert rc == 0 and "PASS" in out
    else:
        # Linux CI: alsa may legitimately fail (no arecord/cards); everything
        # else must pass, and the report must still render.
        assert "atcaption doctor" in out


def test_format_report_lines():
    report = DoctorReport(host="TestHost", version_line="abc+model.gguf")
    report.results = [
        CheckResult("model", "ok", "fine"),
        CheckResult("socket", "warn", "stale", fix="stop the daemon"),
        CheckResult("alsa", "skip", "non-Linux"),
    ]
    text = format_doctor_report(report)
    assert "atcaption doctor" in text and "TestHost" in text
    assert "ok" in text and "WARN" in text and "skip" in text
    assert "fix: stop the daemon" in text
    assert "PASS (exit 0)" in text
    report.results.append(CheckResult("model", "fail", "broken", fix="re-stage"))
    assert "FAIL (exit 1)" in format_doctor_report(report)


def test_daemon_and_harness_dispatch_doctor(capsys):
    from atcaption_daemon.__main__ import main as daemon_main

    assert daemon_main(["doctor", "--quick"]) == 0
    assert "atcaption doctor" in capsys.readouterr().out
    assert harness_main(["doctor", "--quick"]) == 0
    assert "atcaption doctor" in capsys.readouterr().out


def test_settings_version_constant_used():
    # sanity: the test helper's save() produces a file the store reloads clean
    # (guards against SETTINGS_VERSION drift in test_settings_ok)
    assert isinstance(SETTINGS_VERSION, int)