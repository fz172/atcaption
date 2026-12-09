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
