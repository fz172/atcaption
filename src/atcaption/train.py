"""Apple Silicon (PyTorch MPS) LoRA fine-tuning pipeline for Whisper ATC adaptation."""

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
    WhisperForConditionalGeneration,
    WhisperProcessor,
)

from atcaption.audit import resolve_staging_dir
from atcaption.export import export_hf_to_ct2, export_hf_to_ggml, quantize_ggml
from atcaption.normalize import normalize_transcript


@dataclass(frozen=True)
class TrainingSample:
    """Single audio-transcript training or evaluation pair."""

    clip_id: str
    wav_path: Path
    transcription: str
    duration_sec: float


@dataclass(frozen=True)
class TrainConfig:
    """Hyperparameters and export options for Whisper LoRA fine-tuning."""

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
    seed: int = 42
    export_ggml: bool = True
    quantize: str = "q5_1"
    export_ct2: bool = False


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


def load_training_samples(
    dataset_dir: Path | None = None,
    train_csv: list[Path] | None = None,
    eval_csv: list[Path] | None = None,
    staging_dir: Path | None = None,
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
    return train_samples, eval_samples


class WhisperAudioDataset(Dataset):
    """On-the-fly Whisper log-mel feature + label dataset backed by soundfile."""

    def __init__(self, samples: list[TrainingSample], processor: WhisperProcessor) -> None:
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

    def __init__(self, processor: WhisperProcessor, decoder_start_token_id: int) -> None:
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


def train_lora(
    config: TrainConfig,
    dataset_dir: Path | None = None,
    train_csv: list[Path] | None = None,
    eval_csv: list[Path] | None = None,
    staging_dir: Path | None = None,
) -> dict[str, Any]:
    """Fine-tune a Whisper model with FP32 LoRA on MPS/CPU, merge, and export GGML Q5_1."""
    train_samples, eval_samples = load_training_samples(
        dataset_dir=dataset_dir,
        train_csv=train_csv,
        eval_csv=eval_csv,
        staging_dir=staging_dir,
    )

    train_mins = sum(s.duration_sec for s in train_samples) / 60.0
    eval_mins = sum(s.duration_sec for s in eval_samples) / 60.0
    print(f"Loaded {len(train_samples)} train clips ({train_mins:.2f} min) and {len(eval_samples)} eval clips ({eval_mins:.2f} min).")

    base_model = WhisperForConditionalGeneration.from_pretrained(config.base_model, dtype=torch.float32)
    is_multilingual = bool(getattr(base_model.generation_config, "is_multilingual", False))
    if is_multilingual:
        processor = WhisperProcessor.from_pretrained(config.base_model, language="en", task="transcribe")
    else:
        processor = WhisperProcessor.from_pretrained(config.base_model)

    base_model.config.use_cache = False
    lora_config = LoraConfig(
        r=config.lora_r,
        lora_alpha=config.lora_alpha,
        lora_dropout=config.lora_dropout,
        bias="none",
        target_modules=["q_proj", "v_proj", "k_proj", "out_proj"],
    )
    peft_model = get_peft_model(base_model, lora_config)
    peft_model.print_trainable_parameters()

    train_dataset = WhisperAudioDataset(train_samples, processor)
    eval_dataset = WhisperAudioDataset(eval_samples, processor) if eval_samples else None
    collator = WhisperSeq2SeqCollator(
        processor=processor,
        decoder_start_token_id=int(base_model.config.decoder_start_token_id),
    )

    use_eval = eval_dataset is not None and config.max_steps <= 0
    config.out_dir.mkdir(parents=True, exist_ok=True)
    checkpoints_dir = config.out_dir / "checkpoints"

    training_args = Seq2SeqTrainingArguments(
        output_dir=str(checkpoints_dir),
        per_device_train_batch_size=config.batch_size,
        per_device_eval_batch_size=config.batch_size,
        gradient_accumulation_steps=config.grad_accum,
        learning_rate=config.learning_rate,
        warmup_ratio=config.warmup_ratio,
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

    device_label = "mps" if torch.backends.mps.is_available() else "cpu"
    print(f"Starting FP32 LoRA training on device={device_label} (base={config.base_model})...")

    trainer = Seq2SeqTrainer(
        model=peft_model,
        args=training_args,
        train_dataset=train_dataset,
        eval_dataset=eval_dataset if use_eval else None,
        data_collator=collator,
        processing_class=processor.feature_extractor,
    )
    train_output = trainer.train()

    adapter_dir = config.out_dir / "adapter"
    peft_model.save_pretrained(str(adapter_dir))
    processor.save_pretrained(str(adapter_dir))

    print("Merging LoRA weights into base model...")
    merged_model = peft_model.merge_and_unload()
    merged_model.config.use_cache = True
    merged_dir = config.out_dir / "merged_hf"
    merged_model.save_pretrained(str(merged_dir))
    processor.save_pretrained(str(merged_dir))

    artifacts: dict[str, str] = {
        "adapter_dir": str(adapter_dir),
        "merged_hf_dir": str(merged_dir),
    }

    if config.export_ggml:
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
        ct2_dir = config.out_dir / "ct2_int8"
        print(f"Exporting merged model to CTranslate2 int8: {ct2_dir}")
        export_hf_to_ct2(merged_dir, ct2_dir, quantization="int8")
        artifacts["ct2_int8_dir"] = str(ct2_dir)

    summary = {
        "base_model": config.base_model,
        "device": device_label,
        "train_clips": len(train_samples),
        "train_minutes": round(train_mins, 2),
        "eval_clips": len(eval_samples),
        "eval_minutes": round(eval_mins, 2),
        "train_loss": train_output.training_loss,
        "config": {k: str(v) if isinstance(v, Path) else v for k, v in asdict(config).items()},
        "artifacts": artifacts,
    }
    if use_eval:
        eval_metrics = trainer.evaluate()
        summary["eval_loss"] = eval_metrics.get("eval_loss")

    summary_path = config.out_dir / "train_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"Training complete. Summary written to: {summary_path}")
    return summary
