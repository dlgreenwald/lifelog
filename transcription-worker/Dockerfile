# Dockerfile.full — LifeLog transcription FULL service (port 9001).
#
# Loads Parakeet-TDT-0.6B-v3 (~1.3 GB fp16) + Nemotron-3-Diarization
# (~200 MB, ~1.7 GB total on GPU) and polls the server for full batch
# jobs; normalization runs against the separate s1-mini llama.cpp
# container over HTTP (not bundled here). ffmpeg is required for Opus
# decoding/encoding.
#
# MODEL LICENSE NOTICE (all models used by the transcription stack):
#
#   nvidia/parakeet-tdt-0.6b-v3 — CC-BY-4.0. Copyright (c) NVIDIA
#     CORPORATION & AFFILIATES.
#     https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3
#   nvidia/Nemotron-3-Diarization — OpenMDW-1.1 ("Open Model Weights"
#     license, permits commercial use with attribution).
#     https://huggingface.co/nvidia/Nemotron-3-Diarization
#   superwhisper/s1-mini-GGUF — Apache-2.0 PLUS a naming clause: the
#     model must continue to be referred to as "S1-mini" by
#     "Superwhisper" (do not rebrand). Served by llama.cpp (MIT) in the
#     separate s1-mini container; this image only calls its HTTP API.
#     https://huggingface.co/superwhisper/s1-mini-GGUF
FROM nvidia/cuda:12.8.1-cudnn-runtime-ubuntu24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    # ubuntu24.04's apt Python is PEP 668 externally-managed; inside the
    # container that protection is noise.
    PIP_BREAK_SYSTEM_PACKAGES=1

# gcc + libc/python dev headers: torch/triton JIT-compiles CUDA kernels at
# runtime (first transcribe) and needs a C toolchain incl. system headers.
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip python3-dev git ffmpeg gcc libc6-dev && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./

# (No pip self-upgrade: Debian's pip has no RECORD, so `pip install --upgrade
# pip` fails, and pip 24.0 handles everything below.)

# Install nvidia cuda_runtime stubs before torch so the CUDA 12.8 stubs
# are available when torch links — prevents pip from pulling a mismatched
# CUDA version from PyPI.
RUN python3 -m pip install --no-cache-dir nvidia-cuda-runtime-cu12

# torch 2.10+ requires CUDA 13.1 libs absent from the 12.8 base image.
# Use 2.8.0+cu128 (CUDA 12.8) which matches the base image and is
# confirmed working in production.
RUN python3 -m pip install --no-cache-dir torch==2.8.0+cu128 \
        --index-url https://download.pytorch.org/whl/cu128

# Everything else (including the pinned NeMo build and its [asr] extra)
# resolves from pyproject.toml — the NeMo pin lives in ONE place.
RUN python3 -m pip install --no-cache-dir .

COPY audio.py config.py lifecycle.py models.py asr.py diarize.py normalize.py live.py full.py service.py ./

EXPOSE 9000
CMD ["python3", "-m", "uvicorn", "service:app", "--host", "0.0.0.0", "--port", "9000"]
