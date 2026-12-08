from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Speaker ID Service
    speaker_id_url: str = "http://localhost:8443"

    # LLM — OpenAI-compatible endpoint (Ollama, llama.cpp, vLLM, etc.)
    openai_base_url: str = "http://localhost:11434/v1"
    openai_api_key: str = "ollama"  # Ollama ignores this; llama.cpp may need "none"
    openai_model: str = "llama3"

    # OIDC Configuration
    oidc_issuer_url: str = ""
    oidc_client_id: str = ""
    oidc_simulator_client_id: str = ""
    # Comma-separated list of additional trusted OIDC issuer URLs.  Tokens
    # whose `iss` is not in (oidc_issuer_url + this list) are rejected with
    # 401 before any discovery/JWKS network fetch.  Empty = only
    # oidc_issuer_url is trusted.
    oidc_trusted_issuers: str = ""

    # PostgreSQL Database
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_db: str = "lifelog"
    postgres_user: str = "lifelog"
    postgres_password: str = ""
    postgres_ssl: str = "prefer"

    # Logging
    log_level: str = "INFO"

    # CORS
    cors_origins: str = "http://localhost:3000"

    # Rate limiting
    rate_limit_default: str = "100/minute"
    rate_limit_upload: str = "10/minute"

    # Audio storage
    audio_storage_path: str = "/data/audio"

    # Photo storage
    photos_storage_path: str = "/data/photos"
    audio_storage_limit_gb: float = 0  # 0 = no limit
    audio_retention_days: int = (
        7  # 0 = no limit; per #174 (was intended 24h, widened to 7d)
    )

    # Meilisearch
    meili_host: str = "http://meilisearch:7700"
    meili_master_key: str = ""

    # Session grouping
    session_gap_minutes: int = 5
    meaningful_speech_min_seconds: float = 30.0
    garbled_segment_ratio: float = 0.4
    session_recovery_interval_minutes: int = 1

    # Async transcription worker compatibility and polling
    encryption_secret: str = ""
    verify_audio_writes: bool = False
    # Transcription job windowing: sessions are split into windows of this many
    # minutes, one full-transcription job each. Parakeet handles long audio via
    # its internal ChunkingConfig (30 s chunks, bounded memory), so job-level
    # windowing no longer protects anything — it only fragments diarization
    # (speaker channels are per-window, forcing the ECAPA re-join at finalize)
    # and adds merge/offset machinery. 480 min ≈ "one job per session": sessions
    # are already bounded by the inactivity gap, and the largest observed
    # session (~99 min) is comfortably within memory limits. Set lower only to
    # restore per-window retry isolation.
    reprocess_chunk_minutes: int = 480
    transcription_worker_poll_interval: int = 5

    # Instant (per-utterance) transcription via WebSocket to transcription-live
    transcription_live_url: str = "http://transcription-live:9000"
    # Per-utterance wait for the live service's result, retried once before
    # the session degrades to transcript-at-finalize. 90s covers a mid-session
    # idle-unload/reload of Parakeet (~10-25s); with the live service's boot
    # warmup, steady-state results return in ~1-2s.
    instant_transcribe_timeout_seconds: float = 90.0

    # Late-arrival containment: after attaching a late utterance to an ended
    # session, wait this many minutes before re-finalizing that session, so a
    # burst of late utterances is folded into a single re-processing pass.
    late_arrival_debounce_minutes: float = 10.0

    class Config:
        env_file = ".env"


settings = Settings()
