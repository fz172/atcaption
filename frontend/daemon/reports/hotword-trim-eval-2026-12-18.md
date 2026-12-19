# Static hotword-list trim — frozen-suite eval (2026-12-18)

**Question:** does the static-keyword trim in `config/aircraft_airlines_hotwords.txt`
(model-specific lines removed: `Cessna 152/172/182/206/210`, `Cessna Caravan`,
`Citation Bravo`, …) change frozen-suite quality?

**Method:** `atcaption-harness regress` — the production path end to end
(gate → hotword stack → `crispasr --server` cohere_v2 → post-process), scored
with the frozen shared scorer (`atcaption.wer`) against ground truth; goldens =
the committed `tests/assets/atc/manifest.json`. Live user config (KE16 overlay +
`N532SL` callsign layers) and the **default v9 deploy model**
(`releases/model/model-q8_0.gguf`, sha256 `212ed98c…`) — no `--model` override.

| Run | Static list | crispasr binary | Verdict | Corpus WER | Exact |
| --- | --- | --- | --- | --- | --- |
| D | HEAD (old) | local `229953ca` | PASS 10/10 | 3.45% (4/116) | 10/10 |
| E | **trimmed (current)** | release `v0.8.61` | PASS 10/10 | 3.45% (4/116) | 10/10 |

Per-asset WER (identical in D and E, and equal to the stored baseline):
05a 0.0 · 05b 5.26% · 07 18.18% (within the documented `max_wer` 0.20
exception) · 09a/09b/10a/11/12/17 0.0 · 16 3.33%. No error frames, no drops.

**Findings**

1. The trim is **decode-neutral on the frozen suite**: D→E changes both the
   list and the binary and moves nothing; an earlier cold-mode A/B (same
   binary, old vs trimmed list) also produced byte-identical finals. The
   removed model names were not biasing these ten clips.
2. The release-binary swap (`229953ca` → `v0.8.61`, incl. #689) is likewise
   decode-neutral here — the v0.8.61 train behaves identically on the frozen
   suite (relevant to the P4.9/P5.1 switchback).
3. Caveat: the frozen suite does not exercise the failure mode the trim may
   target (spurious model-name tokens in transcripts). If the intent was
   hallucination suppression, evaluate on clips that exhibited it — the
   frozen suite cannot show that effect.

**Invocation note (methodology):** do **not** pass `--model` pointing at the
base `models/crispasr/cohere-transcribe-2-nano-q8_0.gguf` (sha256 `190d17c4…`):
it is the unfine-tuned base, and runs on it mismatch 6/10 goldens identically
across every binary/list/config combination (an early exploratory batch hit
exactly this and looked like a regression storm). The product model is the
default `releases/model/model-q8_0.gguf`; omit `--model` unless deliberately
benchmarking an alternative GGUF.