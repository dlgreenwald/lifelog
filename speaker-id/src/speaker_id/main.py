import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from speaker_id.embeddings import encoder
from speaker_id.routes import router
from speaker_id.store import store

# Route/store INFO logs (resolve_complete with payload metrics) otherwise
# vanish — stdlib logging defaults to WARNING without configuration.
logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application lifespan events."""
    # Startup: voiceprint store pool + encoder singleton
    await store.init()
    yield
    # Shutdown: close pool, stop watchdog, release GPU memory
    await store.close()
    encoder.shutdown()


app = FastAPI(title="Speaker ID Service", lifespan=lifespan)
app.include_router(router)

# Run with HTTPS:
# uvicorn speaker_id.main:app --host 0.0.0.0 --port 8443 \
#   --ssl-keyfile=certs/server.key --ssl-certfile=certs/server.crt
