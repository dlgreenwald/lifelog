"""Environment-driven configuration shared by the live and full services."""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All env-tunable knobs in one place (pydantic-settings maps the
    uppercase environment names to these fields case-insensitively)."""

    # --- server wiring (full service poller) ---
    server_url: str = "http://server:8443"
    poll_interval: float = 5.0

    # --- OOM circuit breaker (full service, shared GPU) ---
    # CUDA OOM means no VRAM headroom right now (Ollama/speaker-id/live).
    # First OOM backs off briefly; further consecutive OOMs back off long.
    oom_backoff_first_s: float = 60.0
    oom_backoff_max_s: float = 300.0

    # --- models ---
    parakeet_model: str = "nvidia/parakeet-tdt-0.6b-v3"
    diarization_model: str = "nvidia/Nemotron-3-Diarization"
    model_cache_dir: str = "/root/.cache/huggingface"

    # --- S1-mini normalization (full service) ---
    s1mini_url: str = ""  # empty disables normalization; turns stay raw
    normalize_styling: str = "semi-formal"
    normalize_structure: str = "prose"
    normalize_context: str = "general"
    normalize_timeout_s: float = 10.0

    # --- turn assembly (full service) ---
    max_turn_gap_s: float = 0.6
    max_turn_s: float = 45.0

    # --- protected-token guard (full service) ---
    guard_ratio_min: float = 0.45
    guard_ratio_max: float = 1.2

    # --- idle lifecycle ---
    # Merged service (#226): in-process unload only — no process restart,
    # which would drop live WebSocket clients. 600s so a slow job stream
    # doesn't saw-tooth Parakeet in and out of VRAM.
    idle_unload_seconds: int = 600
    warm_keepalive_seconds: int = 60
    idle_process_restart_seconds: int = 900
    # Live service: unload only, NO process restart.
    live_idle_grace_seconds: int = 120

    model_config = SettingsConfigDict(env_file=".env")


settings = Settings()
