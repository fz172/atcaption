"""P2.6: the post-install smoke-test fixture (REQUIREMENTS §12.1/§12.2).

`frontend/fixtures/atc_smoke.wav` is the one small, deterministic clip that
`install.sh` (P5) replays through the daemon path after staging — a
transcript event must arrive before the install is declared successful.

Done-when: *"Fixture transcribes to expected text via the daemon path."*

* integrity test (no stack): the staged file exists and is byte-identical to
  the manifest's sha256 (catches copy corruption / accidental edits),
* real-stack test (skipped in CI without model/binary): the harness daemon
  path emits exactly one final whose text equals the manifest's
  `expected_text` golden, `--strict` exit 0.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from atcaption_daemon.harness import main
from atcaption_daemon.ipc.contract import decode_line

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES = REPO_ROOT / "frontend" / "fixtures"
MANIFEST = FIXTURES / "manifest.json"
MODEL = REPO_ROOT / "releases" / "model" / "model-q8_0.gguf"
CRISPASR_BIN = REPO_ROOT / "models" / "crispasr" / "crispasr"

requires_real_stack = pytest.mark.skipif(
    not (MODEL.is_file() and CRISPASR_BIN.is_file()),
    reason="crispasr binary or model not present (CI)",
)


@pytest.fixture(scope="module")
def manifest() -> dict:
    return json.loads(MANIFEST.read_text())


def test_fixture_integrity(manifest):
    """The staged fixture is present and byte-identical to its recorded sha256."""
    path = FIXTURES / manifest["file"]
    assert path.is_file(), f"fixture missing: {path}"
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert digest == manifest["sha256"], f"fixture changed: {digest} != {manifest['sha256']}"
    assert manifest["expected_text"].strip()
    # the fixture must stay in step with its regression-suite source asset & golden
    source = REPO_ROOT / manifest["source"]["repo_path"]
    assert source.is_file(), f"source asset missing: {source}"
    assert hashlib.sha256(source.read_bytes()).hexdigest() == manifest["sha256"]
    atc_manifest = json.loads((REPO_ROOT / "frontend" / "daemon" / "tests" / "assets" / "atc" / "manifest.json").read_text())
    by_file = {a["file"]: a for a in atc_manifest["assets"]}
    assert by_file[source.name]["expected_text"] == manifest["expected_text"]


def test_fixture_loads_as_regress_manifest():
    from atcaption_daemon.regress import load_manifest

    base, assets = load_manifest(MANIFEST)
    assert base == FIXTURES
    assert len(assets) == 1
    assert assets[0]["file"] == "atc_smoke.wav"


@requires_real_stack
def test_fixture_transcribes_to_expected_text(manifest, tmp_path: Path):
    """Daemon path (§11.2): one final, exact golden match, --strict exit 0."""
    wav = FIXTURES / manifest["file"]
    transcripts = tmp_path / "transcripts.jsonl"
    rc = main([
        str(wav),
        "--pacing", "fast",
        "--config", str(tmp_path / "settings.json"),
        "--transcript-out", str(transcripts),
        "--log-level", "warning",
        "--strict",
    ])
    assert rc == 0

    finals = [decode_line(l) for l in transcripts.read_text().splitlines()]
    finals = [f for f in finals if f.TYPE == "transcript.final"]
    assert len(finals) == 1, f"expected exactly one final, got {len(finals)}"
    # deterministic greedy decode → the wire text must equal the golden
    # byte-for-byte (manifest records the exact expected wire text)
    assert finals[0].text == manifest["expected_text"]
    assert finals[0].latency_ms is not None and finals[0].latency_ms >= 0