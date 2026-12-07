"""Static and renewable downstream identities, independent of MCP authorization."""

from __future__ import annotations

import asyncio
import dataclasses
import math
import re
import time
from typing import Protocol

import jwt

from .auth_errors import AuthConfigurationError, AuthTransientError, ReauthenticationRequired
from .auth_storage import AuthProfile, AuthSession, credential_store, profile_name
from .cognito import CognitoClient


class CredentialProvider(Protocol):
    renewable: bool
    endpoint: str

    async def get_token(self, rejected_token: str | None = None) -> str: ...

    def redact(self, value): ...


def redact(value, secrets):
    if isinstance(value, str):
        for secret in sorted((x for x in secrets if x), key=len, reverse=True):
            value = value.replace(secret, "[redacted]")
        return re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b", "[redacted]", value)
    if isinstance(value, list):
        return [redact(item, secrets) for item in value]
    if isinstance(value, dict):
        return {redact(key, secrets): redact(item, secrets) for key, item in value.items()}
    return value


class StaticCredentialProvider:
    renewable = False

    def __init__(self, token, endpoint):
        self._token = token
        self._seen = set()
        self.endpoint = endpoint

    async def get_token(self, rejected_token=None):
        token = self._token() if callable(self._token) else self._token
        if not token:
            raise AuthConfigurationError("A downstream FormKiQ JWT or authentication profile is required.")
        self._seen.add(token)
        return token

    def redact(self, value):
        return redact(value, self._seen)


def session_from_result(profile: AuthProfile, result, *, now, previous=None, client_secret=None, device_key=None):
    try:
        token = result["AccessToken"]
        # These claims schedule renewal and check binding, not grant API permissions.
        # Cognito responses arrive over TLS; FormKiQ still verifies token signatures.
        claims = jwt.decode(token, options={"verify_signature": False})
        if (
            type(result["ExpiresIn"]) not in (int, float)
            or not math.isfinite(result["ExpiresIn"])
            or result["ExpiresIn"] <= 0
        ):
            raise ValueError
        expiry = min(float(claims["exp"]), now + float(result["ExpiresIn"]))
        if (
            claims.get("iss") != profile.issuer
            or claims.get("client_id") != profile.client_id
            or claims.get("token_use") != "access"
            or not math.isfinite(expiry)
            or expiry <= now
        ):
            raise ValueError
        refresh = result.get("RefreshToken") or (previous.refresh_token if previous else None)
        if not isinstance(token, str) or not isinstance(refresh, str) or not refresh:
            raise ValueError
        return AuthSession(
            profile,
            token,
            refresh,
            expiry,
            previous.session_started_at if previous else now,
            previous.client_secret if previous else client_secret,
            previous.device_key if previous else device_key,
        )
    except (KeyError, TypeError, ValueError, jwt.PyJWTError):
        raise AuthConfigurationError(
            "Cognito returned invalid credentials or credentials for a different user pool/app client; check the profile binding."
        ) from None


class ProfileCredentialProvider:
    renewable = True

    def __init__(self, name, *, endpoint="", store=None, client_factory=CognitoClient, clock=time.time, skew=60):
        self.name = profile_name(name)
        self.store = store if store is not None else credential_store()
        self.client_factory = client_factory
        self.clock = clock
        self.skew = skew
        self.lock = asyncio.Lock()
        self._secrets = frozenset()
        self._pending = None
        self._failure = None
        with self.store.transaction(self.name):
            session = self.store.load(self.name)
        if session is None:
            raise ReauthenticationRequired(
                "No saved session for the selected profile. Run formkiq-mcp-server auth login --profile with that profile name."
            )
        self.profile = session.profile
        self.endpoint = self.profile.endpoint
        if endpoint and endpoint.rstrip("/") != self.endpoint:
            raise AuthConfigurationError(
                "The selected authentication profile is bound to a different FormKiQ endpoint; select the intended profile or remove the conflicting endpoint setting."
            )
        self._remember(session)
        self._check_binding(session)

    def _check_binding(self, session):
        try:
            claims = jwt.decode(session.access_token, options={"verify_signature": False})
            if (
                claims.get("iss") != self.profile.issuer
                or claims.get("client_id") != self.profile.client_id
                or claims.get("token_use") != "access"
                or not math.isfinite(float(claims["exp"]))
            ):
                raise ValueError
            session.expires_at = min(session.expires_at, float(claims["exp"]))
        except (KeyError, TypeError, ValueError, jwt.PyJWTError):
            raise AuthConfigurationError(
                "Stored access credentials do not match this profile's Cognito pool and app client."
            ) from None

    def _remember(self, session):
        self._secrets = self._secrets.union(
            x for x in (session.access_token, session.refresh_token, session.client_secret, session.device_key) if x
        )

    async def get_token(self, rejected_token=None):
        async with self.lock:
            # A synchronous transaction must finish persisting rotation even if the
            # awaiting request is cancelled. The process lock also serializes peers.
            return await asyncio.to_thread(self._get_token, rejected_token)

    def _get_token(self, rejected_token):
        with self.store.transaction(self.name):
            session = self.store.load(self.name)
            if session is None:
                raise ReauthenticationRequired("The profile is signed out. Run auth login for this profile.")
            if session.profile != self.profile:
                raise AuthConfigurationError(
                    "The profile binding changed; restart with the intended authentication profile."
                )
            self._remember(session)
            self._check_binding(session)
            if self._pending is not None:
                old_access, old_refresh, replacement = self._pending
                if session.refresh_token == old_refresh and session.access_token == old_access:
                    self.store.save(self.name, replacement)
                    session = replacement
                self._pending = None
            if session.reauthentication_required:
                raise ReauthenticationRequired(
                    "This Cognito session requires sign-in again. Run auth login for this profile."
                )
            if session.expires_at > self.clock() + self.skew and (
                rejected_token is None or session.access_token != rejected_token
            ):
                return session.access_token
            if self._failure is not None and self.clock() < self._failure[0]:
                _, error_type, message = self._failure
                raise error_type(message)
            payload = {"ClientId": self.profile.client_id, "RefreshToken": session.refresh_token}
            if session.client_secret:
                payload["ClientSecret"] = session.client_secret
            if session.device_key:
                payload["DeviceKey"] = session.device_key
            try:
                result = self.client_factory(self.profile).call("GetTokensFromRefreshToken", payload)
            except ReauthenticationRequired:
                replacement = dataclasses.replace(session, reauthentication_required=True)
                self._pending = (session.access_token, session.refresh_token, replacement)
                self.store.save(self.name, replacement)
                self._pending = None
                raise ReauthenticationRequired(
                    f"The session for profile '{self.name}' expired, was revoked, or requires reauthentication. Run formkiq-mcp-server auth login --profile {self.name}."
                ) from None
            except AuthTransientError as exc:
                # Waiting requests share the failure rather than immediately
                # hammering Cognito with the same refresh token.
                self._failure = (self.clock() + 5, type(exc), str(exc))
                raise
            self._failure = None
            replacement = session_from_result(
                self.profile, result.get("AuthenticationResult", {}), now=self.clock(), previous=session
            )
            self._remember(replacement)
            self._pending = (session.access_token, session.refresh_token, replacement)
            self.store.save(self.name, replacement)
            self._pending = None
            return replacement.access_token

    def redact(self, value):
        return redact(value, self._secrets)
