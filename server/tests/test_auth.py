"""Unit tests for auth module (API key + OIDC JWKS validation)."""

from unittest.mock import AsyncMock, MagicMock, patch

import jwt as pyjwt
import pytest
from fastapi import HTTPException


@pytest.mark.asyncio
async def test_validate_api_key_valid():
    """Valid API key returns user dict."""
    from lifelog.auth import validate_api_key

    fake_user = {"id": 1, "api_key": "valid-key", "name": "Test"}

    with (
        patch(
            "lifelog.database.get_user_by_api_key", new_callable=AsyncMock
        ) as mock_get,
        patch("lifelog.auth.get_user_timezone", new_callable=AsyncMock) as mock_tz,
    ):
        mock_get.return_value = fake_user
        mock_tz.return_value = "America/New_York"
        result = await validate_api_key(x_api_key="valid-key")
        assert result["tz"] == "America/New_York"
        mock_get.assert_awaited_once_with("valid-key")


@pytest.mark.asyncio
async def test_validate_api_key_invalid():
    """Invalid API key raises 401."""
    from lifelog.auth import validate_api_key

    with patch(
        "lifelog.database.get_user_by_api_key", new_callable=AsyncMock
    ) as mock_get:
        mock_get.return_value = None
        with pytest.raises(HTTPException) as exc_info:
            await validate_api_key(x_api_key="bad-key")
        assert exc_info.value.status_code == 401


def _make_jwk_mock(private_key):
    """Create a mock PyJWKClient that returns a signing key from the given RSA key."""

    # Build a JWKS-like dict from the public key
    public_pem = private_key.public_key().public_bytes(
        encoding=__import__(
            "cryptography.hazmat.primitives.serialization", fromlist=["Encoding"]
        ).Encoding.PEM,
        format=__import__(
            "cryptography.hazmat.primitives.serialization", fromlist=["PublicFormat"]
        ).PublicFormat.SubjectPublicKeyInfo,
    )
    # PyJWK can construct from a jwk dict — use the PEM for the mock
    signing_key = MagicMock()
    signing_key.key = public_pem.decode()

    mock_jwk_client = MagicMock()
    mock_jwk_client.get_signing_key_from_jwt.return_value = signing_key
    return mock_jwk_client


@pytest.mark.asyncio
async def test_validate_oidc_token_valid():
    """Valid OIDC token verified via JWKS returns user dict."""
    import jwt as pyjwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from lifelog.auth import validate_oidc_token

    # Generate RSA key pair
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )

    token_payload = {
        "sub": "user-123",
        "aud": "test-client",
        "iss": "https://auth.test.com",
    }
    token = pyjwt.encode(token_payload, private_pem, algorithm="RS256")

    fake_user = {"id": 1, "oidc_sub": "user-123", "name": "Test"}
    mock_token = MagicMock()
    mock_token.credentials = token

    mock_jwk_client = _make_jwk_mock(private_key)

    with (
        patch("lifelog.auth._get_jwk_client", return_value=mock_jwk_client),
        patch("lifelog.auth.settings") as mock_settings,
        patch("lifelog.auth.get_user_timezone", new_callable=AsyncMock) as mock_tz,
        patch(
            "lifelog.database.get_user_by_oidc_sub", new_callable=AsyncMock
        ) as mock_get,
    ):
        mock_settings.oidc_client_id = "test-client"
        mock_settings.oidc_issuer_url = "https://auth.test.com"
        mock_get.return_value = fake_user
        mock_tz.return_value = "America/New_York"
        result = await validate_oidc_token(token=mock_token)
        assert result["tz"] == "America/New_York"


@pytest.mark.asyncio
async def test_validate_oidc_token_invalid():
    """Invalid token raises 401."""
    from lifelog.auth import validate_oidc_token

    mock_token = MagicMock()
    mock_token.credentials = "not-a-valid-jwt"

    mock_jwk_client = MagicMock()
    mock_jwk_client.get_signing_key_from_jwt.side_effect = pyjwt.InvalidTokenError()

    with patch("lifelog.auth._get_jwk_client", return_value=mock_jwk_client):
        with patch("lifelog.auth.settings") as mock_settings:
            mock_settings.oidc_client_id = "client"
            mock_settings.oidc_issuer_url = "https://auth.test.com"

            with pytest.raises(HTTPException) as exc_info:
                await validate_oidc_token(token=mock_token)
        assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_validate_oidc_token_user_not_found():
    """Valid token but user not in DB — auto-creates new user."""
    import jwt as pyjwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from lifelog.auth import validate_oidc_token

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )

    token_payload = {
        "sub": "unknown-user",
        "aud": "test-client",
        "iss": "https://auth.test.com",
    }
    token = pyjwt.encode(token_payload, private_pem, algorithm="RS256")

    mock_token = MagicMock()
    mock_token.credentials = token

    mock_jwk_client = _make_jwk_mock(private_key)
    new_user = {"id": 99, "oidc_sub": "unknown-user", "name": "User"}

    with (
        patch("lifelog.auth._get_jwk_client", return_value=mock_jwk_client),
        patch("lifelog.auth.settings") as mock_settings,
        patch("lifelog.auth.get_user_timezone", new_callable=AsyncMock) as mock_tz,
        patch(
            "lifelog.database.get_user_by_oidc_sub", new_callable=AsyncMock
        ) as mock_get,
        patch("lifelog.database.create_user", new_callable=AsyncMock) as mock_create,
    ):
        mock_settings.oidc_client_id = "test-client"
        mock_settings.oidc_issuer_url = "https://auth.test.com"
        mock_get.return_value = None
        mock_create.return_value = new_user
        mock_tz.return_value = "America/New_York"
        result = await validate_oidc_token(token=mock_token)
        assert result["tz"] == "America/New_York"
        mock_create.assert_awaited_once()


@pytest.mark.asyncio
async def test_rejects_http_oidc_issuer():
    """OIDC discovery rejects non-HTTPS issuer URLs."""
    from lifelog.auth import _get_jwk_client

    with pytest.raises(ValueError, match="HTTPS"):
        _get_jwk_client("http://evil.example.com/issuer")


@pytest.mark.asyncio
async def test_rejects_http_jwks_uri():
    """OIDC discovery rejects non-HTTPS JWKS URIs in discovery response."""
    from lifelog.auth import _get_jwk_client

    fake_discovery = {"jwks_uri": "http://evil.example.com/jwks"}

    with patch("lifelog.auth.httpx.Client") as MockClient:
        mock_resp = MagicMock()
        mock_resp.json.return_value = fake_discovery
        mock_resp.raise_for_status = MagicMock()
        MockClient.return_value.__enter__ = MagicMock(
            return_value=MockClient.return_value
        )
        MockClient.return_value.__exit__ = MagicMock(return_value=False)
        MockClient.return_value.get.return_value = mock_resp
        with pytest.raises(ValueError, match="HTTPS"):
            _get_jwk_client("https://auth.test.com")


def _auth_settings_mock(trusted=""):
    mock = MagicMock()
    mock.oidc_client_id = "test-client"
    mock.oidc_issuer_url = "https://auth.test.com"
    mock.oidc_trusted_issuers = trusted
    return mock


@pytest.mark.asyncio
async def test_bearer_token_garbage_returns_401():
    """Non-JWT bearer token returns 401 without any JWKS fetch."""
    from lifelog.auth import validate_bearer_token

    with (
        patch("lifelog.auth._get_jwk_client") as mock_jwks,
        patch("lifelog.auth.settings", _auth_settings_mock()),
        pytest.raises(HTTPException) as exc_info,
    ):
        await validate_bearer_token("garbage")

    assert exc_info.value.status_code == 401
    mock_jwks.assert_not_called()


@pytest.mark.asyncio
async def test_bearer_token_untrusted_issuer_rejected_before_fetch():
    """Token with an issuer outside the whitelist is rejected with no network call."""
    import jwt as pyjwt

    from lifelog.auth import validate_bearer_token

    token = pyjwt.encode(
        {"iss": "https://evil.example.com", "sub": "attacker"},
        "0123456789abcdef0123456789abcdef",
        algorithm="HS256",
    )

    with (
        patch("lifelog.auth._get_jwk_client") as mock_jwks,
        patch("lifelog.auth.settings", _auth_settings_mock()),
        pytest.raises(HTTPException) as exc_info,
    ):
        await validate_bearer_token(token)

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Invalid issuer"
    mock_jwks.assert_not_called()


@pytest.mark.asyncio
async def test_bearer_token_unknown_kid_returns_401():
    """JWKS lookup failure (e.g. unknown kid) returns 401, not 500."""
    import jwt as pyjwt

    from lifelog.auth import validate_bearer_token

    token = pyjwt.encode(
        {"iss": "https://auth.test.com", "sub": "u"},
        "0123456789abcdef0123456789abcdef",
        algorithm="HS256",
    )

    with (
        patch(
            "lifelog.auth._get_jwk_client",
            side_effect=pyjwt.PyJWKClientError("no matching key"),
        ),
        patch("lifelog.auth.settings", _auth_settings_mock()),
        pytest.raises(HTTPException) as exc_info,
    ):
        await validate_bearer_token(token)

    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_validate_oidc_token_garbage_returns_401():
    """Non-JWT dashboard token returns 401 without any JWKS fetch."""
    from lifelog.auth import validate_oidc_token

    mock_token = MagicMock()
    mock_token.credentials = "garbage"

    with (
        patch("lifelog.auth._get_jwk_client") as mock_jwks,
        patch("lifelog.auth.settings", _auth_settings_mock()),
        pytest.raises(HTTPException) as exc_info,
    ):
        await validate_oidc_token(token=mock_token)

    assert exc_info.value.status_code == 401
    mock_jwks.assert_not_called()


def test_trusted_issuers_parsing():
    """Whitelist = configured issuer + comma-separated extras, deduped/normalized."""
    from lifelog.auth import _trusted_issuers

    with patch(
        "lifelog.auth.settings",
        _auth_settings_mock(
            "https://a.example.com, https://auth.test.com ,,https://b.example.com/"
        ),
    ) as mock_settings:
        mock_settings.oidc_issuer_url = "https://auth.test.com/"
        assert _trusted_issuers() == [
            "https://auth.test.com",
            "https://a.example.com",
            "https://b.example.com",
        ]


def test_trusted_issuers_list_setting():
    """A list-typed trusted issuers setting is accepted as-is."""
    from lifelog.auth import _trusted_issuers

    with patch(
        "lifelog.auth.settings", _auth_settings_mock(["https://other.example.com"])
    ):
        assert _trusted_issuers() == [
            "https://auth.test.com",
            "https://other.example.com",
        ]


def test_trusted_issuers_empty_rejects_everything():
    """No configured issuer and no whitelist = no JWT issuer is trusted."""
    from lifelog.auth import _trusted_issuers

    mock = MagicMock()
    mock.oidc_issuer_url = ""
    mock.oidc_trusted_issuers = ""
    with patch("lifelog.auth.settings", mock):
        assert _trusted_issuers() == []
