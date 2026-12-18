#!/usr/bin/env python3
"""VERSION manifest generator (REQUIREMENTS §12.1/§12.3, task P0.4).

Emits a JSON manifest identifying a build/artifact: git identity, model
version + checksum, crispasr binary checksum, and extra file checksums.
Consumed by:

* ``atcaption doctor`` (§11.4) — verifies artifacts match the manifest
* the UI diagnostics corner (§12.3) — field devices stay identifiable
* ``install.sh`` (§12.2) — fail-fast checksum verification

Stdlib-only by design (runs anywhere, including on the Pi).

Examples::

    python3 deploy/version.py                      # writes dist/VERSION
    python3 deploy/version.py --stdout             # print to stdout
    python3 deploy/version.py --model releases/model/model-q8_0.gguf \
        --crispasr models/crispasr/crispasr --checksum config/atc_hotwords.txt
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODEL = REPO_ROOT / "releases" / "model" / "model-q8_0.gguf"
TRAIN_SUMMARY = REPO_ROOT / "releases" / "model" / "train_summary.json"


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(chunk):
            h.update(block)
    return h.hexdigest()


def git_info() -> dict[str, str | bool]:
    def git(*args: str) -> str:
        try:
            return subprocess.run(
                ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, check=True
            ).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            return ""

    sha = git("rev-parse", "HEAD")
    dirty = bool(git("status", "--porcelain"))
    return {
        "sha": sha,
        "short_sha": sha[:7] if sha else "",
        "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": dirty,
    }


def model_version(summary_path: Path = TRAIN_SUMMARY) -> str:
    """Derive the model version tag (e.g. 'v8_all', 'v7') from train_summary.json."""
    import re

    try:
        summary = json.loads(summary_path.read_text())
        out_dir = summary.get("config", {}).get("out_dir", "")
        m = (
            re.search(r"atc_(v\d+(?:_[a-z0-9]+)*?)_(?:cohere|whisper|parakeet|qwen)", out_dir, re.IGNORECASE)
            or re.search(r"atc_(v\d+(?:_[a-z0-9]+)*)", out_dir, re.IGNORECASE)
            or re.search(r"(v\d+)", out_dir)
        )
        if m:
            return m.group(1)
    except (OSError, json.JSONDecodeError):
        pass
    return "unknown"


def build_manifest(args: argparse.Namespace) -> dict[str, object]:
    manifest: dict[str, object] = {
        "schema": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "git": git_info(),
    }

    model = Path(args.model) if args.model else DEFAULT_MODEL
    try:
        model_rel = str(model.relative_to(REPO_ROOT)) if model.is_file() else str(model)
    except ValueError:  # outside the repo (e.g. a staging bundle built elsewhere)
        model_rel = str(model)
    model_info: dict[str, object] = {"path": model_rel}
    if model.is_file():
        model_info["name"] = model.name
        model_info["bytes"] = model.stat().st_size
        if not args.no_checksums:
            model_info["sha256"] = sha256_file(model)
        model_info["version"] = args.model_version or model_version()
    else:
        model_info["present"] = False
    manifest["model"] = model_info

    if args.crispasr:
        cr = Path(args.crispasr)
        cr_info: dict[str, object] = {"path": str(cr)}
        if cr.is_file():
            cr_info["bytes"] = cr.stat().st_size
            if not args.no_checksums:
                cr_info["sha256"] = sha256_file(cr)
        else:
            cr_info["present"] = False
        manifest["crispasr"] = cr_info

    if args.checksum:
        files: dict[str, object] = {}
        for rel in args.checksum:
            p = Path(rel)
            if not p.is_file():
                p = REPO_ROOT / rel
            if p.is_file():
                files[str(p.relative_to(REPO_ROOT)) if p.is_relative_to(REPO_ROOT) else str(p)] = {
                    "bytes": p.stat().st_size,
                    "sha256": sha256_file(p),
                }
            else:
                files[rel] = {"present": False}
        manifest["files"] = files

    g = manifest["git"]
    assert isinstance(g, dict)
    version_string = str(g.get("short_sha") or "nogit")
    if g.get("dirty"):
        version_string += "-dirty"
    manifest["version_string"] = f"{version_string}+{model_info.get('version', 'unknown')}"
    return manifest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=REPO_ROOT / "dist" / "VERSION", help="output path (default: dist/VERSION)")
    ap.add_argument("--stdout", action="store_true", help="print the manifest instead of writing --out")
    ap.add_argument("--model", default=None, help=f"model GGUF path (default: {DEFAULT_MODEL.relative_to(REPO_ROOT)})")
    ap.add_argument("--model-version", default=None, help="override the derived model version (e.g. v7)")
    ap.add_argument("--crispasr", default=None, help="crispasr binary to include (checksummed)")
    ap.add_argument("--checksum", action="append", default=[], metavar="PATH", help="extra file to checksum (repeatable)")
    ap.add_argument("--no-checksums", action="store_true", help="skip sha256 computation (fast, for dev)")
    args = ap.parse_args(argv)

    manifest = build_manifest(args)
    text = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
    if args.stdout:
        sys.stdout.write(text)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
        print(f"wrote {args.out}")
        print(f"version: {manifest['version_string']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
