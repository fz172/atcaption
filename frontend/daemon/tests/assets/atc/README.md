# ATC harness test assets

Ten curated 16 kHz mono WAV clips used as input for `atcaption-harness`
(REQUIREMENTS §11.2): end-to-end pipeline runs, the deterministic regression
suite (P2.3), and the dev-machine latency/quality baseline (§6.4).

## Provenance & license

All clips come from `releases/atc_lora_dataset_v7/test/` (the v7 release is
LDC-free and redistribution-clean per its README; ground-truth transcriptions
are its `metadata.csv`). Filenames are preserved verbatim for traceability.

## What was done to the audio

Each clip carries synthetic **noise pads** — 0.6 s lead + 1.02 s tail of
uniform white noise at peak amplitude 200 int16 (normalized RMS ≈ 0.0035,
5.7× below the default 0.02 squelch), seeded (`seed: 20261211` in
`manifest.json`) so the recipe is reproducible:

- the tail exceeds the gate's 400 ms hangover, so every clip produces exactly
  one utterance that **closes naturally in-file** (no end-of-stream flush);
- the lead keeps the gate closed before speech onset;
- the speech bytes themselves are untouched — the gate only sees pad edges as
  pre-roll/hangover.

Amplitude was kept low deliberately: A/B testing showed that even quiet pads
perturb knife-edge clips (one candidate clip flipped a callsign token under
*any* pad, including pure silence, and was swapped out for a stable one). All
ten assets here verify token-identical transcripts with vs without pads.

## Validation (2026-12-11)

Real stack: crispasr 0.8.58 + `model-q8_0.gguf`, `beam_size=1`, EnergyGate
defaults. Result: **10/10** — one utterance per clip, natural hangover close,
no drops at fast pace. `expected_text` baselines were regenerated through the
full harness path (hotword base layer + §6.5 normalization): WER ≤ 0.07 vs
ground truth (8/10 exactly 0.00).

## Running the regression suite (P2.3)

```
cd frontend/daemon
uv run atcaption-harness regress              # this manifest is the default
uv run atcaption-harness regress --update     # re-baseline goldens after a clean run
```

The suite replays every asset through the real pipeline, diffs each final
against its stored `expected_text` (token-exact, order-free), and gates WER
vs ground truth at `--max-wer` (default 0.07) using the frozen shared scorer
(`src/atcaption/wer.py` — the training/benchmarks methodology). Exit 0 on a
clean tree, 1 on any regression, 2 on bad config. `--update` rewrites
`expected_text`/`wer_vs_truth` from the current run — only after a
structurally clean run (no errors/drops, one final per asset) and never for
a decode over the WER bound.

`wer_vs_truth` was rescored 2026-12-13 through `regress --update` after the
normalize-teens fix (`d7b183a`): 16_Cessna 0.067 → 0.033, 05b 0.053 → 0.0526.
The `expected_text` goldens themselves are unchanged (10/10 reproduced).

## Fields in `manifest.json`

- `transcription` — ground truth (dataset `metadata.csv`).
- `expected_text` — the deterministic pipeline baseline **on the padded asset**,
  produced by `atcaption-harness --pacing fast` with the real stack (default
  hotword base layer + §6.5 normalization); this is the P2.3 regression golden
  (diff against it to catch changes).
- `wer_vs_truth` — WER of `expected_text` vs `transcription` under the frozen
  shared scorer (rescored 2026-12-13; see above).
- `duration_total_s` / `duration_gated_s` — file length vs gated utterance.
- `note` — which ATC dimension the clip exercises (clearance, taxi, hold
  short, squawk, NATO alphabet, in-cockpit conversation, …).

## Selection (for the record)

From a 250-clip scan pool (2.0–9.0 s, ≤ 300 KB): 202 clips gated to exactly
one utterance across 9 recording sources. The ten here are the best-scoring
per source plus a hold-short extra — durations 2.1–6.5 s, covering full
clearances, tower handoffs, taxi and hold-short instructions, runway
configurations, heading/altitude assignments, squawk codes, and one
non-radio in-cockpit conversation.