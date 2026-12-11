"""Teacher / evaluation transcriber backends (training-time only).

These are the non-production ASR backends used for draft auto-labeling and
frozen-benchmark baselines: faster-whisper, whisper.cpp, Moonshine, Gemini,
and Cohere Transcribe 2 (HF Transformers). The production backend
(CrispASR GGUF) lives in the shared ``atcaption.transcribers`` package.

The shared factory ``atcaption.transcribers.create_transcriber`` reaches these
lazily via the repo-root ``sys.path`` bootstrap (``atcaption._training_paths``)
so a production install without this package is unaffected.

All backends subclass ``atcaption.transcribers.base.Transcriber``.
"""
