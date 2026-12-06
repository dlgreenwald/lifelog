import os

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Similarity threshold for a successful match
    similarity_threshold: float = 0.75

    # Centroid absorb threshold: matches above this update the stored centroid
    # (#162). Below it the label resolves but the centroid is untouched, so a
    # marginal match cannot pollute it. Configurable via ABSORB_THRESHOLD.
    absorb_threshold: float = 0.85

    # Postgres DSN for the voiceprint store (voiceprints + speakers).
    # Required — the service owns speaker data reads/writes (#162).
    database_url: str = ""

    # HuggingFace token for gated model downloads (env var takes precedence)
    hf_token: str = os.environ.get("HF_TOKEN", "")

    # Device — must be "cuda:N" format for SpeechBrain
    device: str = "cuda:0"

    class Config:
        env_file = ".env"


settings = Settings()
