"""OIDC JWT validation — supports tokens from multiple issuers/clients."""

from __future__ import annotations

import logging

import httpx
import jwt as pyjwt
from fastapi import Depends, Header, HTTPException
from fastapi.security import HTTPBearer

from lifelog.config import settings
from lifelog.database import get_user_timezone

logger = logging.getLogger("lifelog.auth")

security = HTTPBearer()

# JWKS clients keyed by issuer URL — one per OIDC provider
_jwk_clients: dict[str, pyjwt.PyJWKClient] = {}


def _get_jwk_client(issuer: str) -> pyjwt.PyJWKClient:
    """Return a JWKS client for the given issuer, cached per-issuer."""
    issuer = issuer.rstrip("/")
    if issuer in _jwk_clients:
        return _jwk_clients[issuer]

    if not issuer.startswith("https://"):
        raise ValueError("OIDC issuer URL must use HTTPS")

    discovery_url = f"{issuer}/.well-known/openid-configuration"
    with httpx.Client(timeout=10, follow_redirects=False) as client:
        resp = client.get(discovery_url)
        resp.raise_for_status()
        discovery = resp.json()

    jwks_url = discovery["jwks_uri"]
    if not jwks_url.startswith("https://"):
        raise ValueError("JWKS URI must use HTTPS")

    _jwk_clients[issuer] = pyjwt.PyJWKClient(jwks_url)
    return _jwk_clients[issuer]


def _valid_audiences() -> list[str]:
    """All client IDs whose tokens are accepted as valid audiences."""
    result = [settings.oidc_client_id]
    if settings.oidc_simulator_client_id:
        result.append(settings.oidc_simulator_client_id)
    return result


def _trusted_issuers() -> list[str]:
    """Issuer URLs whose tokens are accepted, normalized and deduped.

    Defaults to the configured ``oidc_issuer_url``; extended by the
    comma-separated ``oidc_trusted_issuers`` setting (which may also be a
    list for programmatic use).
    """
    raw = settings.oidc_trusted_issuers
    if isinstance(raw, str):
        extra = [s.strip() for s in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        extra = [str(s).strip() for s in raw]
    else:
        extra = []
    base = [settings.oidc_issuer_url] if settings.oidc_issuer_url else []
    seen: set[str] = set()
    out: list[str] = []
    for issuer in base + extra:
        normalized = issuer.rstrip("/")
        if normalized and normalized not in seen:
            seen.add(normalized)
            out.append(normalized)
    return out


def _token_payload(token: str) -> dict:
    """Decode JWT payload without signature verification (for logging/errors)."""
    try:
        return pyjwt.decode(token, options={"verify_signature": False})
    except pyjwt.InvalidTokenError:
        return {}


async def _attach_tz(user: dict) -> dict:
    """Attach the user's configured timezone to the user dict (mutates and returns it)."""
    user = dict(user)  # shallow copy so callers aren't affected
    user["tz"] = await get_user_timezone(user["id"])
    return user


async def validate_api_key(x_api_key: str = Header(...)) -> dict:
    """Validate API key and return user info with timezone attached."""
    from lifelog.database import get_user_by_api_key

    user = await get_user_by_api_key(x_api_key)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid API key")
    return await _attach_tz(user)


async def validate_bearer_token(token: str) -> dict:
    """Validate a raw Bearer token string (not a FastAPI dependency).

    Used by endpoints that accept both API key and Bearer token auth.
    """
    from lifelog.database import get_user_by_oidc_sub

    # Simulator token: "simulator:<client_id>"
    if token.startswith("simulator:"):
        client_id = token.split(":", 1)[1].strip()
        if client_id == settings.oidc_simulator_client_id:
            # Look up user by simulator sub
            user = await get_user_by_oidc_sub(f"simulator:{client_id}")
            if not user:
                from lifelog.database import create_user

                user = await create_user(
                    oidc_sub=f"simulator:{client_id}",
                    name=f"Simulator ({client_id})",
                )
            return await _attach_tz(user)
        raise HTTPException(status_code=401, detail="Invalid simulator client")

    payload = _token_payload(token)
    issuer: str = payload.get("iss", "") or ""

    if issuer.rstrip("/") not in _trusted_issuers():
        logger.warning("Untrusted OIDC issuer: %s", issuer)
        raise HTTPException(status_code=401, detail="Invalid issuer")

    try:
        signing_key = _get_jwk_client(issuer).get_signing_key_from_jwt(token)
        payload = pyjwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256", "ES256"],
            audience=_valid_audiences(),
            issuer=issuer,
        )
        user = await get_user_by_oidc_sub(payload["sub"])
        if not user:
            from lifelog.database import create_user

            user = await create_user(
                oidc_sub=payload["sub"],
                name=payload.get("preferred_username", payload.get("sub", "User")),
            )
        return await _attach_tz(user)
    except pyjwt.ExpiredSignatureError:
        logger.warning(
            "Token expired: sub=%s exp=%s",
            payload.get("sub", "?"),
            payload.get("exp", "?"),
        )
        raise HTTPException(status_code=401, detail="Token expired")
    except pyjwt.InvalidAudienceError:
        logger.warning(
            "Invalid audience: token_aud=%s expected=%s",
            payload.get("aud", "?"),
            settings.oidc_client_id,
        )
        raise HTTPException(status_code=401, detail="Invalid audience")
    except pyjwt.InvalidIssuerError:
        logger.warning(
            "Invalid issuer: token_iss=%s expected=%s",
            payload.get("iss", "?"),
            settings.oidc_issuer_url,
        )
        raise HTTPException(status_code=401, detail="Invalid issuer")
    except pyjwt.InvalidTokenError as e:
        logger.warning("Invalid token: %s", e)
        raise HTTPException(status_code=401, detail="Invalid token")
    except pyjwt.PyJWKClientError as e:
        # Unknown kid / unreachable JWKS — never leak as a 500
        logger.warning("JWKS lookup failed: %s", e)
        raise HTTPException(status_code=401, detail="Invalid token")
    except ValueError as e:
        # e.g. non-HTTPS issuer extracted from an unverified token
        logger.warning("Token rejected: %s", e)
        raise HTTPException(status_code=401, detail="Invalid token")


async def validate_oidc_token(
    token: str = Depends(security),
) -> dict:
    """Validate OIDC JWT token using JWKS public key."""
    from lifelog.database import get_user_by_oidc_sub

    # Simulator token: "simulator:<client_id>"
    if token.credentials.startswith("simulator:"):
        client_id = token.credentials.split(":", 1)[1].strip()
        if client_id == settings.oidc_simulator_client_id:
            user = await get_user_by_oidc_sub(f"simulator:{client_id}")
            if not user:
                from lifelog.database import create_user

                user = await create_user(
                    oidc_sub=f"simulator:{client_id}",
                    name=f"Simulator ({client_id})",
                )
            return await _attach_tz(user)
        raise HTTPException(status_code=401, detail="Invalid simulator client")

    payload = _token_payload(token.credentials)
    issuer: str = payload.get("iss", "") or ""

    if issuer.rstrip("/") not in _trusted_issuers():
        logger.warning("Untrusted OIDC issuer: %s", issuer)
        raise HTTPException(status_code=401, detail="Invalid issuer")

    try:
        signing_key = _get_jwk_client(issuer).get_signing_key_from_jwt(
            token.credentials
        )
        payload = pyjwt.decode(
            token.credentials,
            signing_key.key,
            algorithms=["RS256", "ES256"],
            audience=_valid_audiences(),
            issuer=issuer,
        )
        user = await get_user_by_oidc_sub(payload["sub"])
        if not user:
            # First OIDC login — auto-create user
            from lifelog.database import create_user

            user = await create_user(
                oidc_sub=payload["sub"],
                name=payload.get("preferred_username", payload.get("sub", "User")),
            )
        return await _attach_tz(user)
    except pyjwt.ExpiredSignatureError:
        logger.warning(
            "Token expired: sub=%s exp=%s",
            payload.get("sub", "?"),
            payload.get("exp", "?"),
        )
        raise HTTPException(status_code=401, detail="Token expired")
    except pyjwt.InvalidAudienceError:
        logger.warning(
            "Invalid audience: token_aud=%s expected=%s",
            payload.get("aud", "?"),
            settings.oidc_client_id,
        )
        raise HTTPException(status_code=401, detail="Invalid audience")
    except pyjwt.InvalidIssuerError:
        logger.warning(
            "Invalid issuer: token_iss=%s expected=%s",
            payload.get("iss", "?"),
            settings.oidc_issuer_url,
        )
        raise HTTPException(status_code=401, detail="Invalid issuer")
    except pyjwt.InvalidTokenError as e:
        logger.warning("Invalid token: %s", e)
        raise HTTPException(status_code=401, detail="Invalid token")
    except pyjwt.PyJWKClientError as e:
        # Unknown kid / unreachable JWKS — never leak as a 500
        logger.warning("JWKS lookup failed: %s", e)
        raise HTTPException(status_code=401, detail="Invalid token")
    except ValueError as e:
        # e.g. non-HTTPS issuer extracted from an unverified token
        logger.warning("Token rejected: %s", e)
        raise HTTPException(status_code=401, detail="Invalid token")
