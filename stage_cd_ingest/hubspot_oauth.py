#!/usr/bin/env python3
"""Secure HubSpot OAuth token refresh for the Stage C deal worker.

Uses the existing AES-GCM token-at-rest format and the current date-versioned
HubSpot OAuth endpoint. Tokens are never logged.
"""
from __future__ import annotations

import hashlib
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


OAUTH_TOKEN_URL = "https://api.hubapi.com/oauth/2026-03/token"
TOKEN_REFRESH_LEASE_SECONDS = 120
TOKEN_EXPIRY_SKEW_SECONDS = 120


class TokenRefreshError(RuntimeError):
    def __init__(self, message: str, *, permanent: bool = False):
        super().__init__(message)
        self.permanent = permanent


def _key_bytes(encryption_key: str) -> bytes:
    if not encryption_key:
        raise ValueError("ENCRYPTION_KEY is required")
    return hashlib.sha256(encryption_key.encode("utf-8")).digest()


def decrypt_token_blob(value: Any, encryption_key: str) -> str:
    if isinstance(value, dict):
        encoded = value.get("encrypted")
    else:
        encoded = value
    if not isinstance(encoded, str) or not encoded:
        raise ValueError("Encrypted HubSpot token is missing or malformed")
    parts = encoded.split(":")
    if len(parts) != 3:
        raise ValueError("Encrypted HubSpot token has an unsupported format")
    try:
        iv, tag, ciphertext = (bytes.fromhex(part) for part in parts)
        plaintext = AESGCM(_key_bytes(encryption_key)).decrypt(
            iv, ciphertext + tag, None
        )
        return plaintext.decode("utf-8")
    except Exception as exc:
        raise ValueError("Unable to decrypt HubSpot token; check encryption key/version") from exc


def encrypt_token_blob(token: str, encryption_key: str) -> dict[str, str]:
    if not token:
        raise ValueError("Refusing to encrypt an empty HubSpot token")
    iv = secrets.token_bytes(12)
    encrypted = AESGCM(_key_bytes(encryption_key)).encrypt(
        iv, token.encode("utf-8"), None
    )
    ciphertext, tag = encrypted[:-16], encrypted[-16:]
    return {"encrypted": f"{iv.hex()}:{tag.hex()}:{ciphertext.hex()}"}


def _parse_expiry(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


class HubSpotTokenProvider:
    """Fetch and cache per-portal access tokens; coordinate refreshes in Supabase."""

    def __init__(
        self,
        supabase: Any,
        *,
        client_id: str,
        client_secret: str,
        encryption_key: str,
        http_client: Any | None = None,
        sleep=time.sleep,
        clock=lambda: datetime.now(timezone.utc),
    ):
        self.supabase = supabase
        self.client_id = client_id
        self.client_secret = client_secret
        self.encryption_key = encryption_key
        self.http = http_client or httpx.Client(timeout=30.0)
        self._owns_http = http_client is None
        self.sleep = sleep
        self.clock = clock
        self._cache: dict[str, tuple[str, datetime]] = {}

    def close(self) -> None:
        if self._owns_http:
            self.http.close()

    def get_access_token(self, portal_id: str) -> str:
        portal_id = str(portal_id)
        cached = self._cache.get(portal_id)
        now = self.clock()
        if cached and cached[1] > now + timedelta(seconds=TOKEN_EXPIRY_SKEW_SECONDS):
            return cached[0]

        row = self._load_account(portal_id)
        key_version = row.get("encryption_key_version")
        if key_version is not None and int(key_version) != 1:
            raise TokenRefreshError(
                f"Unsupported HubSpot token encryption key version for portal {portal_id}",
                permanent=True,
            )
        expiry = _parse_expiry(row.get("expires_at"))
        if expiry and expiry > now + timedelta(seconds=TOKEN_EXPIRY_SKEW_SECONDS):
            try:
                access = decrypt_token_blob(row.get("access_token"), self.encryption_key)
            except ValueError as exc:
                raise TokenRefreshError(
                    f"Stored HubSpot access token cannot be decrypted for portal {portal_id}",
                    permanent=True,
                ) from exc
            self._cache[portal_id] = (access, expiry)
            return access

        return self._refresh_with_lease(portal_id)

    def invalidate(self, portal_id: str) -> None:
        self._cache.pop(str(portal_id), None)

    def _load_account(self, portal_id: str) -> dict[str, Any]:
        response = (
            self.supabase.table("hubspot_accounts")
            .select(
                "access_token,refresh_token,expires_at,token_version,"
                "encryption_key_version,is_refreshing,refresh_started_at"
            )
            .eq("portal_id", portal_id)
            .maybe_single()
            .execute()
        )
        if not response.data:
            raise TokenRefreshError(f"No HubSpot OAuth account is stored for portal {portal_id}", permanent=True)
        return response.data

    def _refresh_with_lease(self, portal_id: str) -> str:
        # A database lease prevents two workers from consuming the same
        # refresh token concurrently. The lease is reclaimed after a crash.
        response = self.supabase.rpc(
            "claim_hubspot_token_refresh",
            {"p_portal_id": portal_id, "p_lease_seconds": TOKEN_REFRESH_LEASE_SECONDS},
        ).execute()
        rows = response.data or []
        if not rows:
            # Another worker owns the refresh lease. Wait briefly for its
            # persisted token, but never start a competing refresh.
            for _ in range(8):
                self.sleep(1.0)
                row = self._load_account(portal_id)
                expiry = _parse_expiry(row.get("expires_at"))
                if expiry and expiry > self.clock() + timedelta(seconds=TOKEN_EXPIRY_SKEW_SECONDS):
                    access = decrypt_token_blob(row.get("access_token"), self.encryption_key)
                    self._cache[portal_id] = (access, expiry)
                    return access
            raise TokenRefreshError(f"HubSpot token refresh is already in progress for portal {portal_id}")

        account = rows[0]
        version = int(account.get("current_token_version") or 0)
        lease_started_at = account.get("refresh_lease_started_at")
        if not lease_started_at:
            raise TokenRefreshError("Supabase did not return the HubSpot token refresh lease timestamp")
        try:
            key_version = account.get("encryption_key_version")
            if key_version is not None and int(key_version) != 1:
                raise TokenRefreshError(
                    f"Unsupported HubSpot token encryption key version for portal {portal_id}",
                    permanent=True,
                )
            try:
                refresh = decrypt_token_blob(account.get("refresh_token"), self.encryption_key)
            except ValueError as exc:
                raise TokenRefreshError(
                    f"Stored HubSpot refresh token cannot be decrypted for portal {portal_id}",
                    permanent=True,
                ) from exc
            response = self.http.post(
                OAUTH_TOKEN_URL,
                data={
                    "grant_type": "refresh_token",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "refresh_token": refresh,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=30.0,
            )
            if response.status_code in (400, 401, 403):
                raise TokenRefreshError(
                    f"HubSpot refresh token was rejected for portal {portal_id} (HTTP {response.status_code}); reauthorization may be required",
                    permanent=True,
                )
            if response.status_code >= 500 or response.status_code == 429:
                raise TokenRefreshError(
                    f"HubSpot token refresh temporarily failed for portal {portal_id} (HTTP {response.status_code})"
                )
            if response.status_code >= 400:
                raise TokenRefreshError(
                    f"HubSpot token refresh failed for portal {portal_id} (HTTP {response.status_code})",
                    permanent=True,
                )

            payload = response.json()
            access = payload.get("access_token")
            expires_in = payload.get("expires_in")
            if not isinstance(access, str) or not access or not isinstance(expires_in, (int, float)) or expires_in <= 0:
                raise TokenRefreshError(f"HubSpot returned an invalid token response for portal {portal_id}", permanent=True)

            encrypted_access = encrypt_token_blob(access, self.encryption_key)
            rotated_refresh = payload.get("refresh_token")
            encrypted_refresh = (
                encrypt_token_blob(rotated_refresh, self.encryption_key)
                if isinstance(rotated_refresh, str) and rotated_refresh
                else None
            )
            expires_at = self.clock() + timedelta(seconds=int(expires_in))
            saved = self.supabase.rpc(
                "save_hubspot_refreshed_tokens",
                {
                    "p_portal_id": portal_id,
                    "p_expected_token_version": version,
                    "p_expected_refresh_started_at": lease_started_at,
                    "p_lease_seconds": TOKEN_REFRESH_LEASE_SECONDS,
                    "p_access_token": encrypted_access,
                    "p_refresh_token": encrypted_refresh,
                    "p_expires_at": expires_at.isoformat(),
                },
            ).execute()
            if saved.data is not True and saved.data != [True]:
                raise TokenRefreshError(f"Could not persist refreshed HubSpot tokens for portal {portal_id}")
            self._cache[portal_id] = (access, expires_at)
            return access
        except Exception:
            # Do not leave the account locked after a failed refresh.
            try:
                self.supabase.rpc(
                    "release_hubspot_token_refresh",
                    {
                        "p_portal_id": portal_id,
                        "p_expected_token_version": version,
                        "p_expected_refresh_started_at": lease_started_at,
                        "p_lease_seconds": TOKEN_REFRESH_LEASE_SECONDS,
                    },
                ).execute()
            except Exception:
                pass
            raise
