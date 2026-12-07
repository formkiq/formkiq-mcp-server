"""Bound profiles in desktop credential stores or explicitly protected POSIX files."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

import portalocker

from .auth_errors import AuthConfigurationError, CredentialStorageError

PROFILE_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"


def profile_name(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(PROFILE_PATTERN, value):
        raise AuthConfigurationError("Profile names must use 1–64 letters, digits, dots, underscores, or hyphens.")
    return value


@dataclass(frozen=True)
class AuthProfile:
    endpoint: str
    region: str
    user_pool_id: str
    client_id: str

    def __post_init__(self):
        from .security import endpoint_url

        if not all(
            isinstance(value, str) and value
            for value in (self.endpoint, self.region, self.user_pool_id, self.client_id)
        ):
            raise AuthConfigurationError(
                "Authentication profiles require an endpoint, region, user pool, and app client."
            )
        try:
            normalized = endpoint_url(self.endpoint)
        except ValueError:
            raise AuthConfigurationError("Configure a valid HTTPS FormKiQ endpoint for the profile.") from None
        if not normalized.startswith("https://"):
            raise AuthConfigurationError("Renewable authentication profiles require an HTTPS FormKiQ endpoint.")
        object.__setattr__(self, "endpoint", normalized)
        if not re.fullmatch(r"[a-z]{2}(?:-[a-z0-9]+)+-\d", self.region):
            raise AuthConfigurationError("Configure a valid Cognito AWS region.")
        if not re.fullmatch(re.escape(self.region) + r"_[A-Za-z0-9]+", self.user_pool_id):
            raise AuthConfigurationError("The Cognito user pool must belong to the configured region.")
        if not re.fullmatch(r"[A-Za-z0-9_+]{1,128}", self.client_id):
            raise AuthConfigurationError("Configure a valid Cognito app client ID.")

    @property
    def issuer(self):
        suffix = "amazonaws.com.cn" if self.region.startswith("cn-") else "amazonaws.com"
        return f"https://cognito-idp.{self.region}.{suffix}/{self.user_pool_id}"


@dataclass(repr=False)
class AuthSession:
    profile: AuthProfile
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: float
    session_started_at: float
    client_secret: str | None = field(default=None, repr=False)
    device_key: str | None = field(default=None, repr=False)
    reauthentication_required: bool = False

    def encode(self):
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def decode(cls, value):
        try:
            data = json.loads(value)
            data["profile"] = AuthProfile(**data["profile"])
            session = cls(**data)
            if not all(isinstance(x, str) and x for x in (session.access_token, session.refresh_token)):
                raise ValueError
            if not all(
                isinstance(x, (int, float)) and not isinstance(x, bool) and 0 < x < 1e12
                for x in (session.expires_at, session.session_started_at)
            ):
                raise ValueError
            if any(x is not None and not isinstance(x, str) for x in (session.client_secret, session.device_key)):
                raise ValueError
            if type(session.reauthentication_required) is not bool:
                raise ValueError
            return session
        except (KeyError, TypeError, ValueError, AuthConfigurationError):
            raise CredentialStorageError(
                "Stored authentication data is invalid; restore the credential store or sign in again."
            ) from None


def private_directory(directory: Path):
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.stat()
        if os.name != "nt" and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077):
            raise CredentialStorageError("Credential and lock directories must be user-owned with mode 0700.")
    except OSError:
        raise CredentialStorageError("Cannot access the private credential directory.") from None


def check_file(info):
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or (os.name != "nt" and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077))
    ):
        raise CredentialStorageError("Credential and lock files must be regular, user-owned files with mode 0600.")


def auth_directory() -> Path:
    configured = os.getenv("FORMKIQ_AUTH_DIR")
    if configured:
        directory = Path(configured).expanduser()
        if not directory.is_absolute():
            raise AuthConfigurationError("FORMKIQ_AUTH_DIR must be an absolute path outside repositories.")
    elif os.name == "nt":
        directory = Path(os.getenv("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "FormKiQMCP" / "auth"
    else:
        directory = Path.home() / ".local" / "state" / "formkiq-mcp-server" / "auth"
    return outside_repository(directory)


def outside_repository(path: Path) -> Path:
    resolved = path.resolve()
    if any((parent / ".git").exists() for parent in (resolved, *resolved.parents)):
        raise AuthConfigurationError("Authentication storage must be outside Git repositories.")
    return resolved


class CredentialStore:
    def lock_path(self, name: str) -> Path:
        return auth_directory() / (hashlib.sha256(name.encode()).hexdigest() + ".lock")

    @contextmanager
    def transaction(self, name: str):
        profile_name(name)
        path = self.lock_path(name)
        private_directory(path.parent)
        handle = None
        try:
            fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            handle = os.fdopen(fd, "r+b")
            check_file(os.fstat(handle.fileno()))
            deadline = time.monotonic() + 30
            while True:
                try:
                    portalocker.lock(handle, portalocker.LOCK_EX | portalocker.LOCK_NB)
                    break
                except portalocker.LockException:
                    if time.monotonic() >= deadline:
                        raise CredentialStorageError(
                            "Credential store is busy; retry after the other authentication operation finishes."
                        ) from None
                    time.sleep(0.05)
            yield self
        except OSError:
            raise CredentialStorageError("Cannot lock or access the credential store.") from None
        finally:
            if handle is not None:
                handle.close()

    def load(self, name: str) -> AuthSession | None:
        raise NotImplementedError

    def save(self, name: str, session: AuthSession):
        raise NotImplementedError

    def delete(self, name: str):
        raise NotImplementedError


class FileCredentialStore(CredentialStore):
    def __init__(self, filename: str):
        if os.name == "nt":
            raise AuthConfigurationError(
                "Protected credential files require POSIX permissions; use the Windows credential store."
            )
        raw = Path(filename).expanduser()
        if not raw.is_absolute() or raw.is_symlink():
            raise AuthConfigurationError(
                "The credential file must be an absolute, non-symlink path outside repositories."
            )
        self.path = outside_repository(raw)

    def lock_path(self, name):
        # One lock for the whole multi-profile file prevents lost updates between profiles.
        return self.path.with_name(self.path.name + ".lock")

    def _read(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            return {}
        except OSError:
            raise CredentialStorageError("Cannot read the protected credential file.") from None
        try:
            with os.fdopen(fd, "r", encoding="utf-8") as file:
                check_file(os.fstat(file.fileno()))
                data = json.load(file)
            if not isinstance(data, dict) or any(
                not isinstance(k, str) or not isinstance(v, str) for k, v in data.items()
            ):
                raise ValueError
            return data
        except (OSError, ValueError):
            raise CredentialStorageError(
                "Cannot read the protected credential file; check its permissions and format."
            ) from None

    def _write(self, data):
        private_directory(self.path.parent)
        if self.path.exists():
            check_file(self.path.lstat())
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(prefix=".credentials-", dir=self.path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                os.fchmod(file.fileno(), 0o600)
                json.dump(data, file)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path)
            directory_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            raise CredentialStorageError(
                "Could not persist renewed credentials. Restore storage access and retry this process before restarting it."
            ) from None
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)

    def load(self, name):
        value = self._read().get(name)
        return AuthSession.decode(value) if value is not None else None

    def save(self, name, session):
        data = self._read()
        data[name] = session.encode()
        self._write(data)

    def delete(self, name):
        data = self._read()
        data.pop(name, None)
        self._write(data)


class KeyringCredentialStore(CredentialStore):
    service = "formkiq-mcp-server.auth.v1"

    def __init__(self, backend=None):
        if backend is None:
            import keyring

            try:
                selected = keyring.get_keyring()
                candidates = getattr(selected, "backends", [selected])
                backend = next(
                    (
                        b
                        for b in candidates
                        if type(b).__module__
                        in {
                            "keyring.backends.macOS",
                            "keyring.backends.Windows",
                            "keyring.backends.SecretService",
                            "keyring.backends.kwallet",
                        }
                    ),
                    None,
                )
            except Exception:
                raise CredentialStorageError(
                    "The desktop credential store could not be initialized; unlock/configure it or explicitly select protected file storage."
                ) from None
            if backend is None:
                raise CredentialStorageError(
                    "No supported desktop credential store is available. Unlock/configure the OS keyring or explicitly select protected file storage for headless use."
                )
        self.backend = backend
        self.chunked = type(backend).__module__ == "keyring.backends.Windows"

    def _service(self, name):
        # WinVault's implementation uses a shared service slot internally. Separate
        # services prevent different profile transactions from moving each other's entries.
        return self.service + "." + hashlib.sha256(name.encode()).hexdigest()

    def _parts(self, service, name, value):
        manifest = json.loads(value)
        if (
            not isinstance(manifest.get("count"), int)
            or not 0 < manifest["count"] <= 128
            or not re.fullmatch(r"[a-f0-9]{32}", manifest.get("generation", ""))
        ):
            raise ValueError
        parts = [
            self.backend.get_password(service, f"{name}:{manifest['generation']}:{index}")
            for index in range(manifest["count"])
        ]
        if any(not isinstance(part, str) for part in parts):
            raise ValueError
        result = "".join(parts)
        if hashlib.sha256(result.encode()).hexdigest() != manifest["digest"]:
            raise ValueError
        return result

    def _remove_parts(self, service, name, manifest):
        for index in range(manifest["count"]):
            key = f"{name}:{manifest['generation']}:{index}"
            if self.backend.get_password(service, key) is not None:
                self.backend.delete_password(service, key)

    def load(self, name):
        try:
            service = self._service(name)
            value = self.backend.get_password(service, name)
            if value is not None and self.chunked:
                value = self._parts(service, name, value)
        except Exception:
            raise CredentialStorageError("Cannot read the desktop credential store; unlock it and retry.") from None
        return AuthSession.decode(value) if value is not None else None

    def save(self, name, session):
        value = session.encode()
        try:
            service = self._service(name)
            if self.chunked:
                previous = self.backend.get_password(service, name)
                previous = json.loads(previous) if previous else None
                pending = self.backend.get_password(service, name + ":pending")
                if pending:
                    pending = json.loads(pending)
                    if not previous or pending["generation"] != previous["generation"]:
                        self._remove_parts(service, name, pending)
                    self.backend.delete_password(service, name + ":pending")
                for retired in (previous or {}).get("retired", []):
                    self._remove_parts(service, name, retired)
                generation = uuid.uuid4().hex
                chunks = [value[index : index + 512] for index in range(0, len(value), 512)]
                if len(chunks) > 128:
                    raise ValueError
                # Journal only generation metadata, so failed partial writes remain
                # discoverable for a later retry or logout without exposing secrets.
                journal = json.dumps({"generation": generation, "count": len(chunks)})
                self.backend.set_password(service, name + ":pending", journal)
                if self.backend.get_password(service, name + ":pending") != journal:
                    raise ValueError
                for index, chunk in enumerate(chunks):
                    key = f"{name}:{generation}:{index}"
                    self.backend.set_password(service, key, chunk)
                    if self.backend.get_password(service, key) != chunk:
                        raise ValueError
                retired = [{"generation": previous["generation"], "count": previous["count"]}] if previous else []
                value = json.dumps(
                    {
                        "generation": generation,
                        "count": len(chunks),
                        "digest": hashlib.sha256(value.encode()).hexdigest(),
                        "retired": retired,
                    }
                )
            self.backend.set_password(service, name, value)
            if self.backend.get_password(service, name) != value:
                raise ValueError
            if self.chunked:
                # The manifest is committed and verified. Retain references to any
                # retired generation if best-effort deletion must be retried later.
                for old in retired:
                    try:
                        self._remove_parts(service, name, old)
                    except Exception:
                        pass
                try:
                    self.backend.delete_password(service, name + ":pending")
                except Exception:
                    pass
        except Exception:
            raise CredentialStorageError(
                "Could not persist renewed credentials in the OS store. Restore access and retry this process before restarting it."
            ) from None

    def delete(self, name):
        try:
            service = self._service(name)
            value = self.backend.get_password(service, name)
            if self.chunked:
                pending = self.backend.get_password(service, name + ":pending")
                if pending:
                    self._remove_parts(service, name, json.loads(pending))
                    self.backend.delete_password(service, name + ":pending")
            if value is not None:
                if self.chunked:
                    manifest = json.loads(value)
                    for old in [manifest, *manifest.get("retired", [])]:
                        self._remove_parts(service, name, old)
                self.backend.delete_password(service, name)
        except Exception:
            raise CredentialStorageError(
                "Cannot remove credentials from the desktop store; unlock it and retry."
            ) from None


def credential_store(backend: str | None = None, filename: str | None = None):
    backend = backend or os.getenv("FORMKIQ_CREDENTIAL_STORE", "keyring")
    filename = filename or os.getenv("FORMKIQ_CREDENTIAL_FILE")
    if backend == "file" and filename:
        return FileCredentialStore(filename)
    if backend == "keyring" and not filename:
        return KeyringCredentialStore()
    raise AuthConfigurationError(
        "Select keyring storage, or file storage with an absolute FORMKIQ_CREDENTIAL_FILE path."
    )
