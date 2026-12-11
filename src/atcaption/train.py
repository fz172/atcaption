"""LoRA fine-tuning pipeline for Whisper and Cohere Transcribe 2 base models.

The family is auto-detected from the base model's ``config.json`` ``model_type``:

* ``whisper*``      -> ``WhisperForConditionalGeneration`` + ``WhisperProcessor``,
  exports whisper.cpp GGML (+ quantization) and optionally CTranslate2.
* ``cohere_asr_v2`` -> ``AutoModelForSpeechSeq2Seq`` + ``AutoProcessor`` (Cohere
  Transcribe 2 Nano / 2B), exports CrispASR GGUF via the CrispASR converter.

Both paths train FP32 LoRA adapters on Apple Silicon MPS (or CPU) through the
same sample loaders, ``Seq2SeqTrainer`` setup, adapter save, and merge step.

Cohere teacher forcing (verified numerically against transformers 5.x
``ForCausalLMLoss``): the Cohere forward passes ``shift_labels=labels``, so
``logits[i]`` is trained against ``labels[i]`` with NO internal shift, and
``decoder_input_ids`` is only auto-derived (``shift_tokens_right``) when not
given -- which would fill masked (-100) prompt slots with pad. The collator
therefore emits an explicit inference prefix:

    decoder_input_ids = [decoder_start, mode-prompt..., text[:-1]]
    labels            = [prompt-without-start, text...]  (prompt at -100)

so only text tokens are supervised and the decoder sees exactly the prefix it
will see at inference. Audio longer than the model's max clip (~35 s) is split
by the processor into multiple chunk rows that cannot carry a single label
sequence; such samples are filtered out by duration before training.
"""

from __future__ import annotations

import csv
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import soundfile as sf
import torch
from peft import LoraConfig, get_peft_model
from torch.utils.data import Dataset
from transformers import (
    Seq2SeqTrainer,
    Seq2SeqTrainingArguments,
)

from atcaption.audit import resolve_staging_dir
from atcaption.normalize import normalize_transcript

# peft matches target_modules by suffix; these are the attention projections of
# each family (Whisper: encoder self-attn + decoder cross-attn use out_proj;
# Cohere: encoder self-attn + decoder self/cross attn use o_proj).
_WHISPER_LORA_TARGETS = ["q_proj", "v_proj", "k_proj", "out_proj"]
_COHERE_LORA_TARGETS = ["q_proj", "k_proj", "v_proj", "o_proj"]


@dataclass(frozen=True)
class TrainingSample:
    """Single audio-transcript training or evaluation pair."""

    clip_id: str
    wav_path: Path
    transcription: str
    duration_sec: float


@dataclass(frozen=True)
class TrainConfig:
    """Hyperparameters and export options for LoRA fine-tuning."""

    base_model: str = "openai/whisper-small.en"
    out_dir: Path = Path("models/runs/small_en_atc_v1")
    epochs: float = 3.0
    max_steps: int = -1
    batch_size: int = 8
    grad_accum: int = 2
    learning_rate: float = 1e-4
    warmup_ratio: float = 0.1
    lora_r: int = 64
    lora_alpha: int = 128
    lora_dropout: float = 0.05
    lora_targets: list[str] | None = None  # None -> family default attention projections
    seed: int = 42
    # Cohere prompt construction (ignored for Whisper)
    language: str = "en"
    transcript_mode: str = "clean"
    max_clip_sec: float | None = 35.0  # drop longer clips (Cohere chunking); None/0 = no filter
    # Exports
    export_ggml: bool = True  # Whisper -> whisper.cpp GGML
    quantize: str = "q5_1"  # GGML quantization type
    export_ct2: bool = False  # Whisper -> CTranslate2 int8
    export_gguf: bool = False  # Cohere -> CrispASR GGUF
    gguf_quantize: str = "q8_0"  # GGUF quantization type ("none" skips)
    crispasr_dir: Path = Path("models/crispasr")


def _detect_model_family(base_model: str) -> str:
    """Classify the base checkpoint as 'whisper' or 'cohere' from its config."""
    from transformers import AutoConfig

    model_type = getattr(AutoConfig.from_pretrained(base_model), "model_type", "") or ""
    if model_type.startswith("whisper"):
        return "whisper"
    if model_type == "cohere_asr_v2":
        return "cohere"
    raise ValueError(
        f"Unsupported base model {base_model!r} (model_type={model_type!r}); "
        "expected a Whisper or Cohere Transcribe 2 checkpoint."
    )


def _load_audiofolder_samples(dataset_dir: Path) -> tuple[list[TrainingSample], list[TrainingSample]]:
    metadata_csv = dataset_dir / "metadata.csv"
    if not metadata_csv.exists():
        raise FileNotFoundError(f"AudioFolder metadata.csv not found: {metadata_csv}")

    train_samples: list[TrainingSample] = []
    eval_samples: list[TrainingSample] = []
    with open(metadata_csv, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            rel = row["file_name"]
            text = normalize_transcript(row["transcription"])
            if len(text) < 2:
                continue
            wav_path = dataset_dir / rel
            if not wav_path.exists():
                raise FileNotFoundError(f"Dataset audio missing: {wav_path}")
            dur = float(sf.info(wav_path).duration)
            sample = TrainingSample(
                clip_id=Path(rel).stem,
                wav_path=wav_path,
                transcription=text,
                duration_sec=dur,
            )
            if rel.startswith("test/"):
                eval_samples.append(sample)
            else:
                train_samples.append(sample)
    return train_samples, eval_samples


def _load_audited_csv_samples(
    csv_paths: list[Path],
    staging_dir: Path | None = None,
) -> list[TrainingSample]:
    samples: list[TrainingSample] = []
    seen_ids: set[str] = set()

    for csv_path in csv_paths:
        if not csv_path.exists():
            raise FileNotFoundError(f"Audited CSV not found: {csv_path}")
        with open(csv_path, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        if not rows:
            continue

        resolved_staging = resolve_staging_dir(
            input_csv=csv_path,
            explicit_dir=staging_dir,
            sample_wav_path=rows[0].get("wav_path"),
        )
        for row in rows:
            status = (row.get("audit_status") or "").strip().lower()
            if status not in {"approved", "edited"}:
                continue
            text = normalize_transcript(row.get("final_transcription") or "")
            if len(text) < 2:
                continue
            cid = row["clip_id"]
            if cid in seen_ids:
                continue
            seen_ids.add(cid)

            wav_rel = Path(row["wav_path"])
            wav_path = wav_rel if wav_rel.is_absolute() else (resolved_staging / wav_rel)
            if not wav_path.exists():
                raise FileNotFoundError(f"Audio clip missing for {cid}: {wav_path}")
            try:
                dur = float(row.get("duration_sec") or 0.0)
            except ValueError:
                dur = float(sf.info(wav_path).duration)
            samples.append(
                TrainingSample(
                    clip_id=cid,
                    wav_path=wav_path,
                    transcription=text,
                    duration_sec=dur,
                )
            )
    return samples


def _filter_by_duration(
    samples: list[TrainingSample], max_duration_sec: float, split: str
) -> list[TrainingSample]:
    kept = [s for s in samples if s.duration_sec <= max_duration_sec]
    dropped = len(samples) - len(kept)
    if dropped:
        print(
            f"Filtered out {dropped} {split} clips longer than {max_duration_sec:.1f}s "
            f"(kept {len(kept)}/{len(samples)})."
        )
    return kept


def load_training_samples(
    dataset_dir: Path | None = None,
    train_csv: list[Path] | None = None,
    eval_csv: list[Path] | None = None,
    staging_dir: Path | None = None,
    max_duration_sec: float | None = None,
) -> tuple[list[TrainingSample], list[TrainingSample]]:
    """Load train and optional eval samples from an AudioFolder or audited CSVs."""
    if dataset_dir is not None and train_csv:
        raise ValueError("Specify either --dataset-dir or --train-csv, not both.")
    if dataset_dir is not None:
        train_samples, eval_samples = _load_audiofolder_samples(dataset_dir)
    elif train_csv:
        train_samples = _load_audited_csv_samples(train_csv, staging_dir=staging_dir)
        eval_samples = _load_audited_csv_samples(eval_csv, staging_dir=staging_dir) if eval_csv else []
    else:
        raise ValueError("Either --dataset-dir or --train-csv must be provided.")

    if not train_samples:
        raise ValueError("No valid training samples found (check audit_status and final_transcription).")
    if max_duration_sec and max_duration_sec > 0:
        train_samples = _filter_by_duration(train_samples, max_duration_sec, "train")
        if eval_samples:
            eval_samples = _filter_by_duration(eval_samples, max_duration_sec, "eval")
        if not train_samples:
            raise ValueError(f"No training samples remain under max_duration_sec={max_duration_sec}.")
    return train_samples, eval_samples


# ---------------------------------------------------------------------------
# Whisper dataset / collator
# ---------------------------------------------------------------------------


class WhisperAudioDataset(Dataset):
    """On-the-fly Whisper log-mel feature + label dataset backed by soundfile."""

    def __init__(self, samples: list[TrainingSample], processor: Any) -> None:
        self.samples = samples
        self.processor = processor

    def __len__(self) -> int:
        return len(self.samples)

    def __getitem__(self, idx: int) -> dict[str, Any]:
        sample = self.samples[idx]
        audio, sr = sf.read(sample.wav_path, dtype="float32")
        if audio.ndim > 1:
            audio = audio.mean(axis=1)
        if sr != 16000:
            raise ValueError(f"Expected 16 kHz audio for {sample.wav_path}, got {sr} Hz")

        features = self.processor.feature_extractor(audio, sampling_rate=16000).input_features[0]
        labels = self.processor.tokenizer(sample.transcription).input_ids
        return {"input_features": features, "labels": labels}


class WhisperSeq2SeqCollator:
    """Pad Whisper input_features and mask padding tokens to -100 in labels."""

    def __init__(self, processor: Any, decoder_start_token_id: int) -> None:
        self.processor = processor
        self.decoder_start_token_id = decoder_start_token_id

    def __call__(self, features: list[dict[str, Any]]) -> dict[str, torch.Tensor]:
        input_features = [{"input_features": f["input_features"]} for f in features]
        batch = self.processor.feature_extractor.pad(input_features, return_tensors="pt")

        label_features = [{"input_ids": f["labels"]} for f in features]
        labels_batch = self.processor.tokenizer.pad(label_features, return_tensors="pt")
        labels = labels_batch["input_ids"].masked_fill(labels_batch.attention_mask.ne(1), -100)

        if (labels[:, 0] == self.decoder_start_token_id).all().cpu().item():
            labels = labels[:, 1:]

        batch["labels"] = labels
        return batch


# ---------------------------------------------------------------------------
# Cohere dataset / collator
# ---------------------------------------------------------------------------


class CohereAudioDataset(Dataset):
    """On-the-fly Cohere log-mel feature + prompt/label dataset backed by soundfile.

    Emits the verified teacher-forcing recipe (see module docstring):
    ``decoder_input_ids`` = [decoder_start, mode-prompt..., text[:-1]] and
    ``labels`` = [prompt-without-start, text...] with the prompt masked to -100.
    """

    def __init__(
        self,
        samples: list[TrainingSample],
        processor: Any,
        language: str = "en",
        transcript_mode: str = "clean",
    ) -> None:
        self.samples = samples
        self.processor = processor
        self.tokenizer = getattr(processor, "tokenizer", None) or processor.tokenizer_fast
        self.language = language
        self.transcript_mode = transcript_mode

    def __len__(self) -> int:
        return len(self.samples)

    def __getitem__(self, idx: int) -> dict[str, Any]:
        sample = self.samples[idx]
        audio, sr = sf.read(sample.wav_path, dtype="float32")
        if audio.ndim > 1:
            audio = audio.mean(axis=1)
        if sr != 16000:
            raise ValueError(f"Expected 16 kHz audio for {sample.wav_path}, got {sr} Hz")

        out = self.processor.apply_transcription_request(
            audio, language=self.language, transcript_mode=self.transcript_mode
        )
        if len(out["audio_chunk_index"]) > 1:
            raise RuntimeError(
                f"Clip {sample.clip_id} ({sample.duration_sec:.1f}s) was split into "
                f"{len(out['audio_chunk_index'])} chunks by the processor; a single label "
                "sequence cannot span chunk rows. Lower --max-clip-sec or trim the clip."
            )

        prompt = out["decoder_input_ids"][0]  # [decoder_start, <|startofcontext|>, ...]
        text_ids = torch.tensor(self.tokenizer(sample.transcription).input_ids, dtype=torch.long)
        if text_ids.numel() == 0:
            raise ValueError(f"Empty tokenization for clip {sample.clip_id}")

        dec_in = torch.cat([prompt, text_ids[:-1]])
        labels = torch.cat([prompt[1:], text_ids])
        labels[: prompt.shape[0] - 1] = -100  # supervise text tokens only
        return {
            "input_features": out["input_features"][0],
            "attention_mask": out["attention_mask"][0],
            "decoder_input_ids": dec_in,
            "labels": labels,
        }


class CohereSeq2SeqCollator:
    """Pad Cohere input_features / masks / teacher-forced sequences across a batch.

    ``input_features`` are padded on the frame axis with the feature extractor's
    ``padding_value`` (0.0); ``attention_mask`` with 0; ``decoder_input_ids`` with
    ``pad_token_id`` and ``labels`` with -100. Padded decoder positions are never
    supervised, and the causal decoder mask keeps them from influencing real ones.
    """

    def __init__(self, pad_token_id: int, padding_value: float = 0.0) -> None:
        self.pad_token_id = pad_token_id
        self.padding_value = padding_value

    def __call__(self, features: list[dict[str, Any]]) -> dict[str, torch.Tensor]:
        n = len(features)
        feat_dim = features[0]["input_features"].shape[-1]
        max_frames = max(int(f["input_features"].shape[0]) for f in features)
        max_dec = max(int(f["decoder_input_ids"].shape[0]) for f in features)

        input_features = torch.full((n, max_frames, feat_dim), self.padding_value)
        attention_mask = torch.zeros(n, max_frames, dtype=torch.long)
        decoder_input_ids = torch.full((n, max_dec), self.pad_token_id, dtype=torch.long)
        labels = torch.full((n, max_dec), -100, dtype=torch.long)

        for i, f in enumerate(features):
            fi = f["input_features"]
            am = f["attention_mask"]
            di = f["decoder_input_ids"]
            lb = f["labels"]
            input_features[i, : fi.shape[0]] = fi
            attention_mask[i, : am.shape[0]] = am
            decoder_input_ids[i, : di.shape[0]] = di
            labels[i, : lb.shape[0]] = lb

        return {
            "input_features": input_features,
            "attention_mask": attention_mask,
            "decoder_input_ids": decoder_input_ids,
            "labels": labels,
        }


# ---------------------------------------------------------------------------
# Family builders
# ---------------------------------------------------------------------------


def _build_whisper(
    config: TrainConfig,
    train_samples: list[TrainingSample],
    eval_samples: list[TrainingSample],
) -> tuple[Any, Any, Dataset, Dataset | None, Any, list[str]]:
    from transformers import WhisperForConditionalGeneration, WhisperProcessor

    base_model = WhisperForConditionalGeneration.from_pretrained(config.base_model, dtype=torch.float32)
    is_multilingual = bool(getattr(base_model.generation_config, "is_multilingual", False))
    if is_multilingual:
        processor = WhisperProcessor.from_pretrained(config.base_model, language="en", task="transcribe")
    else:
        processor = WhisperProcessor.from_pretrained(config.base_model)
    base_model.config.use_cache = False

    targets = config.lora_targets or _WHISPER_LORA_TARGETS
    train_dataset = WhisperAudioDataset(train_samples, processor)
    eval_dataset = WhisperAudioDataset(eval_samples, processor) if eval_samples else None
    collator = WhisperSeq2SeqCollator(
        processor=processor,
        decoder_start_token_id=int(base_model.config.decoder_start_token_id),
    )
    return base_model, processor, train_dataset, eval_dataset, collator, targets


def _build_cohere(
    config: TrainConfig,
    train_samples: list[TrainingSample],
    eval_samples: list[TrainingSample],
) -> tuple[Any, Any, Dataset, Dataset | None, Any, list[str]]:
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

    base_model = AutoModelForSpeechSeq2Seq.from_pretrained(config.base_model, dtype=torch.float32)
    processor = AutoProcessor.from_pretrained(config.base_model)
    base_model.config.use_cache = False

    targets = config.lora_targets or _COHERE_LORA_TARGETS
    train_dataset = CohereAudioDataset(
        train_samples, processor, language=config.language, transcript_mode=config.transcript_mode
    )
    eval_dataset = (
        CohereAudioDataset(
            eval_samples, processor, language=config.language, transcript_mode=config.transcript_mode
        )
        if eval_samples
        else None
    )
    collator = CohereSeq2SeqCollator(
        pad_token_id=int(base_model.config.pad_token_id),
        padding_value=float(getattr(processor.feature_extractor, "padding_value", 0.0)),
    )
    return base_model, processor, train_dataset, eval_dataset, collator, targets


# ---------------------------------------------------------------------------
# Training entry point
# ---------------------------------------------------------------------------


def train_lora(
    config: TrainConfig,
    dataset_dir: Path | None = None,
    train_csv: list[Path] | None = None,
    eval_csv: list[Path] | None = None,
    staging_dir: Path | None = None,
) -> dict[str, Any]:
    """Fine-tune a Whisper or Cohere model with FP32 LoRA on MPS/CPU, merge, and export."""
    family = _detect_model_family(config.base_model)
    print(f"Model family: {family} (base={config.base_model})")

    max_dur = config.max_clip_sec if family == "cohere" else None
    train_samples, eval_samples = load_training_samples(
        dataset_dir=dataset_dir,
        train_csv=train_csv,
        eval_csv=eval_csv,
        staging_dir=staging_dir,
        max_duration_sec=max_dur,
    )

    train_mins = sum(s.duration_sec for s in train_samples) / 60.0
    eval_mins = sum(s.duration_sec for s in eval_samples) / 60.0
    print(f"Loaded {len(train_samples)} train clips ({train_mins:.2f} min) and {len(eval_samples)} eval clips ({eval_mins:.2f} min).")

    base_model, processor, train_dataset, eval_dataset, collator, targets = (
        _build_whisper(config, train_samples, eval_samples)
        if family == "whisper"
        else _build_cohere(config, train_samples, eval_samples)
    )

    lora_config = LoraConfig(
        r=config.lora_r,
        lora_alpha=config.lora_alpha,
        lora_dropout=config.lora_dropout,
        bias="none",
        target_modules=targets,
    )
    peft_model = get_peft_model(base_model, lora_config)
    peft_model.print_trainable_parameters()

    # Freeze BatchNorm running statistics at their pretrained values. BN buffers
    # update on every training-mode forward even when the weights are frozen
    # (Cohere's encoder conv blocks have 24 BatchNorms; Whisper uses LayerNorm
    # and is unaffected). The drifted stats are incompatible with the LoRA
    # adapter at eval/merge time -- adapters carry weights only, so
    # base+adapter evaluates with the ORIGINAL stats while merged exports bake
    # in the drifted ones (observed: 0.66 vs 1.12 eval loss). momentum=0 keeps
    # training-mode normalization (batch stats) unchanged; only the running
    # stats -- used by eval and export -- stay frozen.
    bn_frozen = 0
    for module in peft_model.modules():
        if isinstance(module, (torch.nn.BatchNorm1d, torch.nn.BatchNorm2d, torch.nn.BatchNorm3d)):
            if module.track_running_stats:
                module.momentum = 0.0
                bn_frozen += 1
    if bn_frozen:
        print(f"Froze running stats on {bn_frozen} BatchNorm module(s) (pretrained buffers preserved).")

    use_eval = eval_dataset is not None and config.max_steps <= 0
    config.out_dir.mkdir(parents=True, exist_ok=True)
    checkpoints_dir = config.out_dir / "checkpoints"

    device_label = "mps" if torch.backends.mps.is_available() else "cpu"
    print(f"Starting FP32 LoRA training on device={device_label} (base={config.base_model})...")

    # transformers 5.x dropped TrainingArguments.warmup_ratio in favor of absolute
    # warmup_steps; convert the ratio when the field is unavailable.
    import dataclasses
    import math

    ta_fields = {f.name for f in dataclasses.fields(Seq2SeqTrainingArguments)}
    training_kwargs: dict[str, Any] = dict(
        output_dir=str(checkpoints_dir),
        per_device_train_batch_size=config.batch_size,
        per_device_eval_batch_size=config.batch_size,
        gradient_accumulation_steps=config.grad_accum,
        learning_rate=config.learning_rate,
        num_train_epochs=config.epochs,
        max_steps=config.max_steps,
        fp16=False,
        bf16=False,
        dataloader_num_workers=0,
        dataloader_pin_memory=False,
        remove_unused_columns=False,
        eval_strategy="epoch" if use_eval else "no",
        save_strategy="epoch" if use_eval else "no",
        load_best_model_at_end=use_eval,
        metric_for_best_model="eval_loss" if use_eval else None,
        greater_is_better=False if use_eval else None,
        predict_with_generate=False,
        logging_steps=10,
        report_to="none",
        seed=config.seed,
    )
    if "warmup_ratio" in ta_fields:
        training_kwargs["warmup_ratio"] = config.warmup_ratio
    else:
        steps_per_epoch = max(
            1, math.ceil(len(train_dataset) / (config.batch_size * config.grad_accum))
        )
        total_steps = (
            config.max_steps
            if config.max_steps > 0
            else max(1, int(steps_per_epoch * config.epochs))
        )
        training_kwargs["warmup_steps"] = int(round(config.warmup_ratio * total_steps))
        print(
            f"transformers 5.x: converted warmup_ratio={config.warmup_ratio} -> "
            f"warmup_steps={training_kwargs['warmup_steps']} (est. {total_steps} total steps)"
        )

    trainer = Seq2SeqTrainer(
        model=peft_model,
        args=Seq2SeqTrainingArguments(**training_kwargs),
        train_dataset=train_dataset,
        eval_dataset=eval_dataset if use_eval else None,
        data_collator=collator,
        processing_class=processor.feature_extractor,
    )
    train_output = trainer.train()

    adapter_dir = config.out_dir / "adapter"
    peft_model.save_pretrained(str(adapter_dir))
    processor.save_pretrained(str(adapter_dir))

    # Evaluate the trained adapter BEFORE merging: merge_and_unload() shares
    # weights with the trainer's model, and the Cohere merge is cast to bf16
    # for GGUF export -- evaluating afterwards would feed fp32 features to a
    # bf16 model (dtype mismatch). Saving the adapter first also means a
    # crash during eval/export can never lose the trained weights.
    eval_loss = None
    if use_eval:
        eval_metrics = trainer.evaluate()
        eval_loss = eval_metrics.get("eval_loss")
        print(f"Eval loss: {eval_loss}")

    print("Merging LoRA weights into base model...")
    merged_model = peft_model.merge_and_unload()
    merged_model.config.use_cache = True
    merged_dir = config.out_dir / "merged_hf"
    if family == "cohere":
        # Match the base checkpoint dtype (bf16): halves the artifact size and is
        # what the CrispASR GGUF converter expects to read.
        merged_model.to(dtype=torch.bfloat16)
    merged_model.save_pretrained(str(merged_dir))
    processor.save_pretrained(str(merged_dir))

    artifacts: dict[str, str] = {
        "adapter_dir": str(adapter_dir),
        "merged_hf_dir": str(merged_dir),
    }

    if family == "whisper":
        if config.export_ggml:
            from atcaption.export import export_hf_to_ggml, quantize_ggml

            ggml_f16 = config.out_dir / "ggml-model-f16.bin"
            print(f"Exporting merged model to GGML f16: {ggml_f16}")
            export_hf_to_ggml(merged_dir, ggml_f16, use_f16=True)
            artifacts["ggml_f16_bin"] = str(ggml_f16)

            qtype = config.quantize.strip().lower()
            if qtype and qtype != "none":
                ggml_quant = config.out_dir / f"ggml-model-{qtype}.bin"
                print(f"Quantizing GGML model to {qtype}: {ggml_quant}")
                quantize_ggml(ggml_f16, ggml_quant, qtype=qtype)
                artifacts["ggml_quant_bin"] = str(ggml_quant)

        if config.export_ct2:
            from atcaption.export import export_hf_to_ct2

            ct2_dir = config.out_dir / "ct2_int8"
            print(f"Exporting merged model to CTranslate2 int8: {ct2_dir}")
            export_hf_to_ct2(merged_dir, ct2_dir, quantization="int8")
            artifacts["ct2_int8_dir"] = str(ct2_dir)
    else:
        if config.export_ggml or config.export_ct2:
            print("NOTE: --no-export-ggml/--export-ct2 apply to Whisper bases; skipping for Cohere.")
        if config.export_gguf:
            from atcaption.export import export_merged_cohere_to_gguf

            print(f"Exporting merged model to CrispASR GGUF (quantize={config.gguf_quantize})...")
            gguf_arts = export_merged_cohere_to_gguf(
                merged_dir=merged_dir,
                out_dir=config.out_dir,
                base_model=config.base_model,
                quantize=config.gguf_quantize,
                crispasr_dir=config.crispasr_dir,
            )
            artifacts.update(gguf_arts)

    summary = {
        "family": family,
        "base_model": config.base_model,
        "device": device_label,
        "train_clips": len(train_samples),
        "train_minutes": round(train_mins, 2),
        "eval_clips": len(eval_samples),
        "eval_minutes": round(eval_mins, 2),
        "train_loss": train_output.training_loss,
        "lora_targets": targets,
        "config": {k: str(v) if isinstance(v, Path) else v for k, v in asdict(config).items()},
        "artifacts": artifacts,
    }
    if family == "cohere":
        summary["language"] = config.language
        summary["transcript_mode"] = config.transcript_mode
    if eval_loss is not None:
        summary["eval_loss"] = eval_loss

    summary_path = config.out_dir / "train_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"Training complete. Summary written to: {summary_path}")
    return summary