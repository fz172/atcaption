"""P4.7 + P4.9 tests: production CLI flags, ServerSpec threads, and deploy/version.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from atcaption_daemon.__main__ import build_parser, report_plan, resolve_config
from atcaption_daemon.stt.supervisor import CrispAsrServerSupervisor, ServerSpec

REPO_ROOT = Path(__file__).resolve().parents[3]
VERSION_PY = REPO_ROOT / "deploy" / "version.py"


def _load_version_module():
    spec = importlib.util.spec_from_file_location("atcaption_deploy_version", VERSION_PY)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_daemon_cli_config_dir_atcaption_src_and_threads(tmp_path, capsys):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    wav = tmp_path / "clip.wav"
    wav.write_bytes(b"RIFF")

    args = build_parser().parse_args(
        [
            "--source",
            f"file:{wav}",
            "--config-dir",
            str(cfg_dir),
            "--atcaption-src",
            str(src_dir),
            "--crispasr-threads",
            "3",
        ]
    )
    cfg = resolve_config(args)
    assert cfg.config_dir == cfg_dir
    assert cfg.atcaption_src == src_dir
    assert cfg.crispasr_threads == 3

    report_plan(cfg)
    out = capsys.readouterr().out
    assert str(cfg_dir) in out
    assert str(src_dir) in out
    assert "3 (CLI override)" in out


@pytest.mark.parametrize(
    "bad_args",
    [
        ["--config-dir", "/nonexistent/cfg"],
        ["--atcaption-src", "/nonexistent/src"],
        ["--crispasr-threads", "0"],
        ["--crispasr-threads", "-2"],
    ],
)
def test_daemon_cli_rejects_invalid_prod_flags(bad_args):
    args = build_parser().parse_args(bad_args)
    with pytest.raises(SystemExit):
        resolve_config(args)


def test_server_spec_threads_forwarded_and_validated(tmp_path):
    binary = tmp_path / "crispasr"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    model = tmp_path / "model.gguf"
    model.write_bytes(b"GGUF")

    spec = ServerSpec(binary=binary, model=model, threads=3)
    sup = CrispAsrServerSupervisor(spec)
    cmd = sup._default_command(spec, 8080)
    idx = cmd.index("--threads")
    assert cmd[idx + 1] == "3"

    for bad in (0, -1, True):
        with pytest.raises(ValueError, match="threads"):
            ServerSpec(binary=binary, model=model, threads=bad)


@pytest.mark.parametrize(
    ("out_dir", "expected"),
    [
        ("models/runs/atc_v8_all_cohere", "v8_all"),
        ("models/runs/atc_v7_cohere", "v7"),
        ("models/runs/atc_v9_ctaf_cohere", "v9_ctaf"),
    ],
)
def test_deploy_version_model_version_regex(tmp_path, out_dir, expected):
    mod = _load_version_module()
    summary = tmp_path / "train_summary.json"
    summary.write_text(json.dumps({"config": {"out_dir": out_dir}}))
    assert mod.model_version(summary) == expected


def test_deploy_version_missing_returns_unknown(tmp_path):
    mod = _load_version_module()
    assert mod.model_version(tmp_path / "missing.json") == "unknown"
