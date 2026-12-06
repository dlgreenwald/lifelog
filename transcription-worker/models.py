"""NeMo model loading/unloading shared by the live and full services.

NeMo (and torch) are imported only inside these functions so tests and the
CPU-only venv can run without the toolkit installed — fake models are
injected by monkeypatching ``load_parakeet`` / ``load_diarization``.
"""

from __future__ import annotations

from typing import Any


def load_parakeet(model_name: str, cache_dir: str) -> Any:
    """Load the Parakeet TDT ASR model (the only model the live service needs)."""
    import nemo.collections.asr as nemo_asr

    model = nemo_asr.models.ASRModel.from_pretrained(model_name)
    return model


def load_diarization(model_name: str, cache_dir: str) -> Any:
    """Load the Nemotron-3 Sortformer diarization model (full service only)."""
    from nemo.collections.asr.models import SortformerEncLabelModel

    return SortformerEncLabelModel.from_pretrained(model_name)


def unload_models(models: dict) -> None:
    """Drop every model reference and return freed GPU blocks to the driver.

    Sequence:
    1. ``models.clear()`` — empty the dict so ``ModelManager.load()``'s
       ``if not self._models`` guard correctly detects "needs reload"
       after an unload.
    2. ``gc.collect()`` so reference chains inside the NeMo pipelines run
       their ``__del__``.
    3. ``torch.cuda.synchronize()`` so in-flight kernels finish and the
       cached allocator bookkeeping is consistent.
    4. ``torch.cuda.empty_cache()`` so the cached allocator returns unused
       blocks to the driver. ``torch.cuda.ipc_collect()`` is intentionally
       omitted: unnecessary in a single-process context and it can corrupt
       the CUDA context so subsequent loads fail silently (confirmed
       2026-09-01, job 1880+, while unloading WhisperX models).
    """
    import gc

    import torch

    models.clear()
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.synchronize()
        torch.cuda.empty_cache()


def release_gpu_cache() -> None:
    """Return cached-allocator blocks to the driver without unloading models.

    Model weights stay allocated for the next job; only the workspace
    tensors freed at the end of a call (ASR batched inference, diarization
    forwards) are handed back so the driver no longer sees the historical
    peak reserved — which starves the other GPU tenants (speaker-id,
    ollama) until the process exits.
    """
    import torch

    if torch.cuda.is_available():
        torch.cuda.synchronize()
        torch.cuda.empty_cache()
