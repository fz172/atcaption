"""Smoke test: LoRA fine-tuning mechanics for Cohere Transcribe 2 (cohere_asr_v2).

Validates the v6 critical path WITHOUT touching the frozen benchmarks:
  1. Load processor + model on MPS (fp32)
  2. Non-benchmark audio slice (processed/*.opus) -> base-model pseudo-label
  3. peft LoRA injection (exact target module names from introspection)
  4. forward(labels) -> loss -> backward; verify LoRA grads flow, base frozen
  5. Optimizer steps -> loss trend
  6. Adapter save -> reload from disk -> merge_and_unload -> generate parity

Run: .venv-cohere/bin/python scripts/smoke_cohere_lora.py
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import time
from pathlib import Path

import torch

MODEL_ID = "CohereLabs/cohere-transcribe-2.0-nano"
ADAPTER_DIR = Path("models/lora_cohere_smoke")
AUDIO_CANDIDATES = sorted(Path("training/processed").glob("*.opus"))[:3]
SLICE_OFFSETS = [30, 90, 180, 300, 600]
SLICE_SEC = 8


def section(title: str) -> None:
    print(f"\n=== {title} ===", flush=True)


def decode_slice(src: Path, offset: int, dur: int, out_wav: Path) -> bool:
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-ss", str(offset), "-t", str(dur), "-i", str(src),
        "-ar", "16000", "-ac", "1", "-f", "wav", str(out_wav),
    ]
    ok = subprocess.run(cmd, capture_output=True).returncode == 0
    return ok and out_wav.exists() and out_wav.stat().st_size > 44_000


def main() -> int:
    section("1. Load model + processor")
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

    t0 = time.time()
    proc = AutoProcessor.from_pretrained(MODEL_ID)
    model = AutoModelForSpeechSeq2Seq.from_pretrained(MODEL_ID, dtype=torch.float32)
    model.to("mps").eval()
    n_params = sum(p.numel() for p in model.parameters())
    print(f"model class: {type(model).__name__}")
    print(f"loaded in {time.time() - t0:.1f}s; params: {n_params / 1e6:.1f}M; device: mps fp32")

    section("2. Audio slice + pseudo-label (benchmark untouched)")
    tmpdir = Path(tempfile.mkdtemp(prefix="smoke_cohere_"))
    wav = tmpdir / "smoke.wav"
    pseudo_text = None
    inputs = None
    for opus in AUDIO_CANDIDATES:
        for off in SLICE_OFFSETS:
            if not decode_slice(opus, off, SLICE_SEC, wav):
                print(f"  decode failed: {opus.name} @{off}s")
                continue
            inp = proc.apply_transcription_request(
                str(wav), language="en", transcript_mode="clean"
            ).to("mps")
            with torch.no_grad():
                gen = model.generate(**inp, num_beams=1)
            txt = proc.decode(
                gen, skip_special_tokens=True, audio_chunk_index=inp["audio_chunk_index"]
            )[0].strip()
            print(f"  {opus.name} @{off}s -> {txt!r}")
            if len(txt.split()) >= 4:
                pseudo_text, inputs = txt, inp
                break
        if pseudo_text:
            break
    if not pseudo_text:
        print("ERROR: no usable pseudo-label generated from processed/ audio")
        return 1

    section("3. LoRA injection (peft)")
    from peft import LoraConfig, get_peft_model

    linear_names = [n for n, m in model.named_modules() if type(m).__name__ == "Linear"]
    print(f"total nn.Linear modules: {len(linear_names)}")
    pat = re.compile(
        r"(q_proj|k_proj|v_proj|o_proj|out_proj|qkv|in_proj|fc1|fc2|linear_1|linear_2|proj)",
        re.I,
    )
    targets = [n for n in linear_names if pat.search(n)]
    print(f"regex-matched LoRA targets: {len(targets)}")
    for n in targets[:8]:
        print(f"    {n}")
    if len(targets) < 8:
        print("WARN: few targets matched; first 40 Linear names:")
        for n in linear_names[:40]:
            print(f"    {n}")
        return 1

    cfg = LoraConfig(r=8, lora_alpha=16, lora_dropout=0.05, target_modules=targets, bias="none")
    lmodel = get_peft_model(model, cfg)
    lmodel.print_trainable_parameters()
    trainable = sum(p.numel() for p in lmodel.parameters() if p.requires_grad)
    total = sum(p.numel() for p in lmodel.parameters())
    print(f"trainable: {trainable / 1e6:.2f}M / {total / 1e6:.1f}M ({100 * trainable / total:.2f}%)")

    section("4. Training steps (forward / backward / loss)")
    # Teacher forcing must match inference. Verified numerically against
    # transformers 5.27 ForCausalLMLoss: the cohere forward passes
    # shift_labels=labels, so logits[i] predicts labels[i] (NO internal shift),
    # and decoder_input_ids is only auto-derived (shift_tokens_right) when not
    # given -- which would replace masked (-100) prompt slots with pad. So:
    #   decoder_input_ids = [start, mode-prompt..., text[:-1]]  (inference prefix)
    #   labels            = [prompt-without-start, text...] with prompt at -100
    # -> loss trains only "after the full prompt, predict next text token".
    tok_fn = getattr(proc, "tokenizer", None) or proc.tokenizer_fast
    prompt = inputs["decoder_input_ids"][0]  # [decoder_start, <|startofcontext|>, ...]
    prompt_no_start = prompt[1:]
    text_ids = tok_fn(pseudo_text, return_tensors="pt")["input_ids"][0].to(prompt.device)
    dec_in = torch.cat([prompt.unsqueeze(0), text_ids[:-1].unsqueeze(0)], dim=1).to("mps")
    labels = torch.cat([prompt_no_start.unsqueeze(0), text_ids.unsqueeze(0)], dim=1).to("mps")
    labels[:, : prompt_no_start.shape[0]] = -100
    print(f"inference prefix: {dec_in.shape[1]} tokens; labels: {labels.shape[1]} "
          f"({prompt_no_start.shape[0]} prompt masked, {text_ids.shape[0]} text supervised)")

    # Training forward: audio features + masks + explicit decoder_input_ids.
    # The processor's decoder_input_ids alone must NOT be reused as fwd kwargs,
    # or it would override teacher forcing (logits/labels length mismatch).
    fwd_kwargs = {
        "input_features": inputs["input_features"],
        "attention_mask": inputs["attention_mask"],
        "decoder_input_ids": dec_in,
    }
    opt = torch.optim.AdamW([p for p in lmodel.parameters() if p.requires_grad], lr=1e-4)
    losses: list[float] = []
    lmodel.train()
    for step in range(3):
        opt.zero_grad()
        out = lmodel(**fwd_kwargs, labels=labels)
        loss = out.loss
        if loss is None:
            # no-shift convention (verified): CE(logits[i], labels[i]), -100 ignored
            logits = out.logits if hasattr(out, "logits") else out[0]
            loss = torch.nn.functional.cross_entropy(
                logits.reshape(-1, logits.shape[-1]),
                labels.reshape(-1),
                ignore_index=-100,
            )
            print("  (model returned no loss; computed CE manually)")
        loss.backward()
        losses.append(loss.item())
        opt.step()
        print(f"  step {step}: loss={loss.item():.4f}", flush=True)
    lmodel.eval()
    trend = "DECREASED" if losses[-1] < losses[0] else "no decrease"
    print(f"loss trend: {losses[0]:.4f} -> {losses[-1]:.4f} ({trend})")

    # Gradient audit
    lora_params = [(n, p) for n, p in lmodel.named_parameters() if p.requires_grad]
    n_grad = sum(1 for _, p in lora_params if p.grad is not None and float(p.grad.abs().sum()) > 0)
    base_params = [(n, p) for n, p in lmodel.named_parameters() if not p.requires_grad]
    base_leak = sum(1 for _, p in base_params if p.grad is not None)
    print(f"LoRA params with nonzero grad: {n_grad}/{len(lora_params)}")
    print(f"base params with grad (must be 0): {base_leak}")
    if n_grad == 0 or base_leak > 0:
        print("ERROR: gradient audit failed")
        return 1

    section("5. Adapter save / reload / merge parity")
    ADAPTER_DIR.mkdir(parents=True, exist_ok=True)
    lmodel.save_pretrained(ADAPTER_DIR)
    print("saved files:", sorted(p.name for p in ADAPTER_DIR.iterdir()))

    with torch.no_grad():
        gen_adapter = lmodel.generate(**inputs, num_beams=1)
    text_adapter = proc.decode(
        gen_adapter, skip_special_tokens=True, audio_chunk_index=inputs["audio_chunk_index"]
    )[0].strip()

    merged = lmodel.merge_and_unload()
    with torch.no_grad():
        gen_merged = merged.generate(**inputs, num_beams=1)
    text_merged = proc.decode(
        gen_merged, skip_special_tokens=True, audio_chunk_index=inputs["audio_chunk_index"]
    )[0].strip()
    # Persist merged weights (bf16, original checkpoint dtype) so the GGUF
    # converter probe can export fine-tuned weights, not just the base model.
    merged_dir = Path("models/lora_cohere_smoke_merged")
    merged_dir.mkdir(parents=True, exist_ok=True)
    merged.to(dtype=torch.bfloat16).save_pretrained(merged_dir)
    proc.save_pretrained(merged_dir)  # processor/tokenizer files for the GGUF converter
    print(f"merged weights saved to {merged_dir}: "
          f"{sorted(p.name for p in merged_dir.iterdir())}")
    del merged
    torch.mps.empty_cache()

    from peft import PeftModel

    base2 = AutoModelForSpeechSeq2Seq.from_pretrained(MODEL_ID, dtype=torch.float32)
    reloaded = PeftModel.from_pretrained(base2, ADAPTER_DIR)
    reloaded.to("mps").eval()
    with torch.no_grad():
        gen_reloaded = reloaded.generate(**inputs, num_beams=1)
    text_reloaded = proc.decode(
        gen_reloaded, skip_special_tokens=True, audio_chunk_index=inputs["audio_chunk_index"]
    )[0].strip()

    print(f"adapter  : {text_adapter!r}")
    print(f"merged   : {text_merged!r}")
    print(f"reloaded : {text_reloaded!r}")
    merge_ok = text_merged == text_adapter
    reload_ok = text_reloaded == text_adapter
    print(f"merge parity: {'OK' if merge_ok else 'DIVERGED (check fp ties)'}")
    print(f"reload parity: {'OK' if reload_ok else 'DIVERGED'}")
    if not reload_ok:
        return 1

    section("RESULT")
    print(f"SMOKE {'PASSED' if merge_ok else 'PASSED WITH MERGE WARNING'}")
    print(f"  - cohere_asr_v2 trains on MPS: loss {losses[0]:.4f} -> {losses[-1]:.4f}")
    print(f"  - LoRA trainable: {trainable / 1e6:.2f}M ({100 * trainable / total:.2f}%), base frozen")
    print(f"  - adapter save/reload: OK; merge_and_unload: {'OK' if merge_ok else 'warning'}")
    print(f"  - adapter dir: {ADAPTER_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())