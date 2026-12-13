"""Model export utilities: Hugging Face Whisper -> GGML, whisper-quantize (Q5_1), and CT2."""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import numpy as np
import torch
from transformers import WhisperFeatureExtractor, WhisperForConditionalGeneration

_CONV_MAP = {
    "self_attn.k_proj": "attn.key",
    "self_attn.q_proj": "attn.query",
    "self_attn.v_proj": "attn.value",
    "self_attn.out_proj": "attn.out",
    "self_attn_layer_norm": "attn_ln",
    "encoder_attn.q_proj": "cross_attn.query",
    "encoder_attn.v_proj": "cross_attn.value",
    "encoder_attn.out_proj": "cross_attn.out",
    "encoder_attn_layer_norm": "cross_attn_ln",
    "fc1": "mlp.0",
    "fc2": "mlp.2",
    "final_layer_norm": "mlp_ln",
    "encoder.layer_norm.bias": "encoder.ln_post.bias",
    "encoder.layer_norm.weight": "encoder.ln_post.weight",
    "encoder.embed_positions.weight": "encoder.positional_embedding",
    "decoder.layer_norm.bias": "decoder.ln.bias",
    "decoder.layer_norm.weight": "decoder.ln.weight",
    "decoder.embed_positions.weight": "decoder.positional_embedding",
    "decoder.embed_tokens.weight": "decoder.token_embedding.weight",
    "proj_out.weight": "decoder.proj.weight",
}


def _bytes_to_unicode() -> dict[int, str]:
    bs = (
        list(range(ord("!"), ord("~") + 1))
        + list(range(ord("¡"), ord("¬") + 1))
        + list(range(ord("®"), ord("ÿ") + 1))
    )
    cs = bs[:]
    n = 0
    for b in range(2**8):
        if b not in bs:
            bs.append(b)
            cs.append(2**8 + n)
            n += 1
    return dict(zip(bs, [chr(c) for c in cs]))


def _map_hf_tensor_name(src_name: str) -> str:
    parts = src_name.split(".")[1:]
    if len(parts) > 2 and parts[1] == "layers":
        parts[1] = "blocks"
        mid = ".".join(parts[3:-1])
        if mid == "encoder_attn.k_proj":
            mapped = "attn.key" if parts[0] == "encoder" else "cross_attn.key"
        else:
            mapped = _CONV_MAP[mid]
        return ".".join(parts[:3] + [mapped] + parts[-1:])
    joined = ".".join(parts)
    return _CONV_MAP.get(joined, joined)


def export_hf_to_ggml(hf_dir: Path, out_bin: Path, use_f16: bool = True) -> Path:
    """Convert a merged Hugging Face Whisper model directory to whisper.cpp GGML format."""
    if not hf_dir.exists():
        raise FileNotFoundError(f"HF model directory not found: {hf_dir}")

    hparams = json.loads((hf_dir / "config.json").read_text(encoding="utf-8"))
    tokens = json.loads((hf_dir / "vocab.json").read_text(encoding="utf-8"))

    max_length = hparams.get("max_length")
    if max_length is None:
        max_length = hparams.get("max_target_positions", 448)
    max_length = int(max_length)

    feature_extractor = WhisperFeatureExtractor.from_pretrained(str(hf_dir))
    filters = np.asarray(feature_extractor.mel_filters, dtype=np.float32)
    n_mels = int(hparams["num_mel_bins"])
    # WhisperFeatureExtractor stores mel_filters as (num_freq_bins, n_mels); GGML expects (n_mels, num_freq_bins)
    if filters.shape[0] != n_mels and filters.shape[1] == n_mels:
        filters = filters.T
    filters = np.ascontiguousarray(filters, dtype=np.float32)

    model = WhisperForConditionalGeneration.from_pretrained(str(hf_dir), dtype=torch.float32)
    state_dict = model.state_dict()

    out_bin.parent.mkdir(parents=True, exist_ok=True)
    byte_decoder = {v: k for k, v in _bytes_to_unicode().items()}

    with open(out_bin, "wb") as fout:
        fout.write(struct.pack("i", 0x67676D6C))  # magic: "ggml"
        fout.write(struct.pack("i", int(hparams["vocab_size"])))
        fout.write(struct.pack("i", int(hparams["max_source_positions"])))
        fout.write(struct.pack("i", int(hparams["d_model"])))
        fout.write(struct.pack("i", int(hparams["encoder_attention_heads"])))
        fout.write(struct.pack("i", int(hparams["encoder_layers"])))
        fout.write(struct.pack("i", max_length))
        fout.write(struct.pack("i", int(hparams["d_model"])))
        fout.write(struct.pack("i", int(hparams["decoder_attention_heads"])))
        fout.write(struct.pack("i", int(hparams["decoder_layers"])))
        fout.write(struct.pack("i", n_mels))
        fout.write(struct.pack("i", int(use_f16)))

        fout.write(struct.pack("i", filters.shape[0]))
        fout.write(struct.pack("i", filters.shape[1]))
        filters.tofile(fout)

        fout.write(struct.pack("i", len(tokens)))
        for token_str, _ in sorted(tokens.items(), key=lambda x: x[1]):
            token_bytes = bytearray(byte_decoder[c] for c in token_str)
            fout.write(struct.pack("i", len(token_bytes)))
            fout.write(token_bytes)

        for src_name, tensor in state_dict.items():
            if src_name == "proj_out.weight":
                continue
            ggml_name = _map_hf_tensor_name(src_name)
            data = tensor.detach().cpu().squeeze().numpy()

            if ggml_name in ("encoder.conv1.bias", "encoder.conv2.bias"):
                data = data.reshape(data.shape[0], 1)

            n_dims = len(data.shape)
            is_small = (
                n_dims < 2
                or ggml_name
                in {
                    "encoder.conv1.bias",
                    "encoder.conv2.bias",
                    "encoder.positional_embedding",
                    "decoder.positional_embedding",
                }
            )
            if use_f16 and not is_small:
                data = data.astype(np.float16)
                ftype = 1
            else:
                data = data.astype(np.float32)
                ftype = 0

            name_bytes = ggml_name.encode("utf-8")
            fout.write(struct.pack("iii", n_dims, len(name_bytes), ftype))
            for i in range(n_dims):
                fout.write(struct.pack("i", data.shape[n_dims - 1 - i]))
            fout.write(name_bytes)
            data.tofile(fout)

    return out_bin


def quantize_ggml(input_bin: Path, out_bin: Path, qtype: str = "q5_1") -> Path:
    """Quantize a GGML Whisper model using whisper-quantize."""
    quant_bin = shutil.which("whisper-quantize")
    if not quant_bin:
        raise FileNotFoundError(
            "whisper-quantize not found in PATH. Install whisper.cpp (e.g., via Homebrew) to quantize GGML models."
        )
    out_bin.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run([quant_bin, str(input_bin), str(out_bin), qtype], capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not out_bin.exists():
        raise RuntimeError(f"whisper-quantize failed ({proc.returncode}): {proc.stderr.strip()}")
    return out_bin


def export_hf_to_ct2(hf_dir: Path, out_dir: Path, quantization: str = "int8") -> Path:
    """Convert a merged Hugging Face Whisper model directory to CTranslate2 format."""
    sibling = Path(sys.executable).parent / "ct2-transformers-converter"
    converter = str(sibling) if sibling.exists() else shutil.which("ct2-transformers-converter")
    if not converter:
        raise FileNotFoundError("ct2-transformers-converter not found in active environment.")
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        converter,
        "--model",
        str(hf_dir),
        "--output_dir",
        str(out_dir),
        "--quantization",
        quantization,
        "--copy_files",
        "tokenizer.json",
        "preprocessor_config.json",
        "--force",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not (out_dir / "model.bin").exists():
        raise RuntimeError(f"ct2-transformers-converter failed ({proc.returncode}): {proc.stderr.strip()}")
    return out_dir


# ---------------------------------------------------------------------------
# Cohere Transcribe 2 -> CrispASR GGUF
# ---------------------------------------------------------------------------


def _load_safetensors_dir(model_dir: Path) -> dict[str, torch.Tensor]:
    """Load a (possibly sharded) safetensors checkpoint directory into one dict."""
    from safetensors.torch import load_file

    index = model_dir / "model.safetensors.index.json"
    if index.exists():
        shard_names = sorted(set(json.loads(index.read_text(encoding="utf-8"))["weight_map"].values()))
        state: dict[str, torch.Tensor] = {}
        for name in shard_names:
            state.update(load_file(str(model_dir / name)))
        return state
    single = model_dir / "model.safetensors"
    if not single.exists():
        raise FileNotFoundError(f"No model.safetensors (or shard index) in {model_dir}")
    return load_file(str(single))


def _safetensors_metadata(model_dir: Path) -> dict[str, str]:
    """Collect custom safetensors metadata (e.g. residual_stream_scale) across shards."""
    from safetensors import safe_open

    index = model_dir / "model.safetensors.index.json"
    if index.exists():
        shard_names = sorted(set(json.loads(index.read_text(encoding="utf-8"))["weight_map"].values()))
    else:
        shard_names = ["model.safetensors"]
    meta: dict[str, str] = {}
    for name in shard_names:
        with safe_open(str(model_dir / name), framework="pt") as f:
            meta.update(f.metadata() or {})
    return meta


def export_merged_cohere_to_gguf(
    merged_dir: Path,
    out_dir: Path,
    base_model: str,
    quantize: str = "q8_0",
    crispasr_dir: Path | str = Path("models/crispasr"),
    converter_script: Path | str = Path(__file__).resolve().parent / "scripts" / "convert-cohere-asr-v2-to-gguf.py",
) -> dict[str, str]:
    """Convert a merged Cohere Transcribe 2 HF directory to CrispASR GGUF.

    Recipe verified against ``CohereLabs/cohere-transcribe-2.0-nano`` (see
    ``scripts/smoke_cohere_lora.py``). Three compatibility shims are needed
    because ``save_pretrained`` output differs from the base repo layout the
    upstream CrispASR converter expects:

    1. The converter reads alignment-head metadata keys (``word_timestamp_``,
       ``word_boundary_``) that the HF checkpoint nests inside
       ``alignment_head_config`` under generic names; alias them. Note the CTC
       vocab is ``alignment_head_config.vocab_size`` -- NOT the text ``vocab_size``.
    2. ``save_pretrained`` writes ``model.``-prefixed state-dict keys and drops
       the non-trainable featurizer buffers; normalize back to the base repo's
       key layout, carrying those buffers over from the base checkpoint.
    3. The saved ``processor_config.json`` omits ``prompt_slots``/
       ``prompt_template``; take processor/tokenizer/generation configs from the
       base repo snapshot instead.

    Returns a dict with ``gguf_f16`` and (unless ``quantize`` is "none")
    ``gguf_quant`` paths.
    """
    from huggingface_hub import snapshot_download
    from safetensors.torch import save_file

    merged_dir = Path(merged_dir)
    out_dir = Path(out_dir)
    converter_script = Path(converter_script)
    crispasr_dir = Path(crispasr_dir)
    if not converter_script.exists():
        raise FileNotFoundError(
            f"Cohere GGUF converter not found: {converter_script} "
            "(expected the CrispASR repo's models/convert-cohere-asr-v2-to-gguf.py)"
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    shim_dir = out_dir / "gguf_shim"
    shim_dir.mkdir(parents=True, exist_ok=True)

    print(f"Resolving base checkpoint snapshot for {base_model}...")
    base_dir = Path(snapshot_download(base_model))

    # 1. Patched config: alias the nested alignment-head keys.
    cfg = json.loads((base_dir / "config.json").read_text(encoding="utf-8"))
    ahc = cfg.get("alignment_head_config") or {}
    cfg.setdefault("word_timestamp_vocab_size", ahc.get("vocab_size"))
    cfg.setdefault("word_boundary_hidden_size", ahc.get("hidden_size"))
    cfg.setdefault("word_boundary_kernel_size", ahc.get("kernel_size"))
    (shim_dir / "config.json").write_text(json.dumps(cfg, indent=1), encoding="utf-8")

    # 2. Normalized weights: strip "model." prefix, carry over base-only buffers.
    merged_state = _load_safetensors_dir(merged_dir)
    base_state = _load_safetensors_dir(base_dir)
    stripped = {
        (k[len("model."):] if k.startswith("model.") else k): v for k, v in merged_state.items()
    }
    normalized: dict[str, torch.Tensor] = {}
    carried: list[str] = []
    for k, v in base_state.items():
        if k in stripped:
            normalized[k] = stripped[k]
        else:
            normalized[k] = v  # non-trainable DSP buffers (featurizer fb/window)
            carried.append(k)
    leftover = sorted(set(stripped) - set(normalized))
    if leftover:
        raise RuntimeError(
            f"Merged checkpoint has {len(leftover)} tensors absent from the base key layout "
            f"(converter would reject): {leftover[:5]}"
        )
    if carried:
        print(f"Carried {len(carried)} non-trainable buffer(s) from base: {carried}")
    # Preserve the base checkpoint's custom safetensors metadata (e.g.
    # residual_stream_scale): the converter reads it and SILENTLY defaults to
    # wrong values when the key is missing.
    base_meta = _safetensors_metadata(base_dir)
    if base_meta:
        print(f"Carrying base safetensors metadata: {base_meta}")
    save_file(normalized, str(shim_dir / "model.safetensors"), metadata={**base_meta, "format": "pt"})

    # 3. Processor/tokenizer/generation configs from the base snapshot.
    for name in ("processor_config.json", "tokenizer.json", "generation_config.json"):
        src = base_dir / name
        if src.exists():
            shutil.copy2(src, shim_dir / name)

    # Convert to F16 GGUF (converter streams per-tensor progress; let it through).
    f16_path = out_dir / "model-f16.gguf"
    print(f"Converting to GGUF f16: {f16_path}")
    proc = subprocess.run(
        [
            sys.executable,
            str(converter_script),
            "--model-dir",
            str(shim_dir),
            "--output",
            str(f16_path),
        ],
        check=False,
    )
    if proc.returncode != 0 or not f16_path.exists():
        raise RuntimeError(f"Cohere GGUF converter failed with exit code {proc.returncode}")

    artifacts = {"gguf_f16": str(f16_path)}

    qtype = quantize.strip().lower()
    if qtype and qtype != "none":
        quant_bin = crispasr_dir / "crispasr-quantize"
        if not quant_bin.exists():
            raise FileNotFoundError(
                f"crispasr-quantize not found at {quant_bin}; point --crispasr-dir at the "
                "vendored CrispASR distribution directory."
            )
        quant_path = out_dir / f"model-{qtype}.gguf"
        print(f"Quantizing GGUF to {qtype}: {quant_path}")
        proc = subprocess.run([str(quant_bin), str(f16_path), str(quant_path), qtype], check=False)
        if proc.returncode != 0 or not quant_path.exists():
            raise RuntimeError(f"crispasr-quantize failed with exit code {proc.returncode}")
        artifacts["gguf_quant"] = str(quant_path)

    return artifacts
