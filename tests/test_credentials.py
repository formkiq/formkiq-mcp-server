from __future__ import annotations

import asyncio
import io
import json
import multiprocessing
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import httpx
import jwt

from formkiq_mcp.auth_cli import run
from formkiq_mcp.auth_errors import (
    AuthConfigurationError,
    AuthThrottledError,
    AuthTransientError,
    CredentialStorageError,
    ReauthenticationRequired,
    UnsupportedAuthFlow,
)
from formkiq_mcp.auth_storage import (
    AuthProfile,
    AuthSession,
    CredentialStore,
    FileCredentialStore,
    KeyringCredentialStore,
)
from formkiq_mcp.cognito import CognitoClient, interactive_sign_in, secret_hash
from formkiq_mcp.credentials import ProfileCredentialProvider, session_from_result

NOW = 2_000_000_000
PROFILE = AuthProfile("https://formkiq.example.test", "us-east-1", "us-east-1_example", "exampleclient")


def token(expiry, serial="initial", profile=PROFILE):
    return jwt.encode(
        {"iss": profile.issuer, "client_id": profile.client_id, "token_use": "access", "exp": expiry, "jti": serial},
        "test-signing-key-not-a-live-credential",
        algorithm="HS256",
    )


def session(expiry=NOW + 3600, **kwargs):
    return AuthSession(PROFILE, token(expiry), "test-refresh-session", expiry, NOW - 1000, **kwargs)


class MemoryStore(CredentialStore):
    def __init__(self, initial=None):
        self.data = {} if initial is None else {"test": initial.encode()}
        self.mutex = threading.RLock()
        self.fail_save = False

    @contextmanager
    def transaction(self, name):
        with self.mutex:
            yield self

    def load(self, name):
        return AuthSession.decode(self.data[name]) if name in self.data else None

    def save(self, name, value):
        if self.fail_save:
            raise CredentialStorageError("Credential persistence unavailable; retry this process.")
        self.data[name] = value.encode()

    def delete(self, name):
        self.data.pop(name, None)


def process_refresh(filename, calls, results):
    def upstream(request):
        with open(calls, "a") as log:
            log.write("refresh\n")
        time.sleep(0.05)
        return httpx.Response(
            200,
            json={
                "AuthenticationResult": {
                    "AccessToken": token(NOW + 3600, "renewed"),
                    "RefreshToken": "rotated-session",
                    "ExpiresIn": 3600,
                }
            },
        )

    provider = ProfileCredentialProvider(
        "test",
        store=FileCredentialStore(filename),
        clock=lambda: NOW,
        client_factory=lambda profile: CognitoClient(profile, httpx.MockTransport(upstream)),
    )
    results.put(provider._get_token(None) == token(NOW + 3600, "renewed"))


class CredentialTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.requests = []
        self.answer = {"AuthenticationResult": {"AccessToken": token(NOW + 3600, "renewed"), "ExpiresIn": 3600}}
        self.status = 200

    def provider(self, initial=None, **options):
        store = options.pop("store", MemoryStore(initial or session()))

        def upstream(request):
            self.requests.append(json.loads(request.content))
            return httpx.Response(self.status, json=self.answer)

        return ProfileCredentialProvider(
            "test",
            store=store,
            clock=lambda: NOW,
            client_factory=lambda profile: CognitoClient(profile, httpx.MockTransport(upstream)),
            **options,
        )

    async def test_valid_near_expiry_and_expired_tokens(self):
        for expiry, expected_calls in ((NOW + 1000, 0), (NOW + 30, 1), (NOW - 10, 1)):
            with self.subTest(expiry=expiry):
                self.requests.clear()
                provider = self.provider(session(expiry))
                result = await provider.get_token()
                self.assertEqual(len(self.requests), expected_calls)
                self.assertEqual(result, token(expiry) if expected_calls == 0 else token(NOW + 3600, "renewed"))

    async def test_rotation_modes_preserve_session_start_and_restart(self):
        for rotated in (None, "replacement-refresh-session"):
            with self.subTest(rotation=rotated is not None):
                self.requests.clear()
                self.answer["AuthenticationResult"].pop("RefreshToken", None)
                if rotated:
                    self.answer["AuthenticationResult"]["RefreshToken"] = rotated
                store = MemoryStore(session(NOW - 1))
                provider = self.provider(store=store)
                renewed = await provider.get_token()
                saved = store.load("test")
                self.assertEqual(saved.refresh_token, rotated or "test-refresh-session")
                self.assertEqual(saved.session_started_at, NOW - 1000)
                restarted = self.provider(store=store)
                self.assertEqual(await restarted.get_token(), renewed)
                self.assertEqual(len(self.requests), 1)

    async def test_concurrent_requests_and_instances_share_refresh(self):
        store = MemoryStore(session(NOW - 1))
        self.answer["AuthenticationResult"]["RefreshToken"] = "rotated-refresh"
        providers = [self.provider(store=store) for _ in range(3)]
        results = await asyncio.gather(*(providers[i % 3].get_token() for i in range(18)))
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(len(self.requests), 1)
        # A rejected token from an older request must reuse a peer's new token.
        self.assertEqual(await providers[0].get_token(rejected_token=token(NOW - 1)), results[0])
        self.assertEqual(len(self.requests), 1)

    async def test_persistence_failure_does_not_report_success_or_repeat_rotation(self):
        store = MemoryStore(session(NOW - 1))
        provider = self.provider(store=store)
        self.answer["AuthenticationResult"]["RefreshToken"] = "replacement-refresh"
        store.fail_save = True
        with self.assertRaises(CredentialStorageError):
            await provider.get_token()
        self.assertEqual(store.load("test").refresh_token, "test-refresh-session")
        store.fail_save = False
        self.assertEqual(await provider.get_token(), token(NOW + 3600, "renewed"))
        self.assertEqual(store.load("test").refresh_token, "replacement-refresh")
        self.assertEqual(len(self.requests), 1)

    async def test_persistence_acknowledgement_failure_reloads_successful_rotation(self):
        class LostAcknowledgement(MemoryStore):
            def save(self, name, value):
                super().save(name, value)
                raise CredentialStorageError("Storage acknowledgement unavailable.")

        store = LostAcknowledgement(session(NOW - 1))
        provider = self.provider(store=store)
        self.answer["AuthenticationResult"]["RefreshToken"] = "replacement-refresh"
        with self.assertRaises(CredentialStorageError):
            await provider.get_token()
        self.assertEqual(await provider.get_token(), token(NOW + 3600, "renewed"))
        self.assertEqual(len(self.requests), 1)

    async def test_revoked_and_expired_sessions_are_redacted_and_persist_reauth_state(self):
        for code in ("NotAuthorizedException", "RefreshTokenReuseException", "PasswordResetRequiredException"):
            store = MemoryStore(session(NOW - 1))
            self.status = 400
            self.answer = {"__type": code, "message": "test-refresh-session"}
            provider = self.provider(store=store)
            with self.assertRaises(ReauthenticationRequired) as caught:
                await provider.get_token()
            self.assertNotIn("test-refresh-session", str(caught.exception))
            self.assertTrue(store.load("test").reauthentication_required)
            before = len(self.requests)
            with self.assertRaises(ReauthenticationRequired):
                await self.provider(store=store).get_token()
            self.assertEqual(len(self.requests), before)

    async def test_throttling_and_network_failures_preserve_credentials(self):
        store = MemoryStore(session(NOW - 1))
        before = dict(store.data)
        self.status = 400
        self.answer = {"__type": "TooManyRequestsException", "message": "test-refresh-session"}
        with self.assertRaises(AuthThrottledError):
            await self.provider(store=store).get_token()
        self.assertEqual(store.data, before)

        def offline(_):
            raise httpx.ConnectError("test-refresh-session")

        provider = ProfileCredentialProvider(
            "test",
            store=store,
            clock=lambda: NOW,
            client_factory=lambda p: CognitoClient(p, httpx.MockTransport(offline)),
        )
        with self.assertRaises(AuthTransientError) as caught:
            await provider.get_token()
        self.assertNotIn("test-refresh-session", str(caught.exception))
        self.assertEqual(store.data, before)

    async def test_concurrent_throttled_requests_share_failure_then_recover(self):
        self.status = 400
        self.answer = {"__type": "TooManyRequestsException"}
        now = [NOW]
        provider = self.provider(session(NOW - 1))
        provider.clock = lambda: now[0]
        results = await asyncio.gather(*(provider.get_token() for _ in range(8)), return_exceptions=True)
        self.assertTrue(all(isinstance(result, AuthThrottledError) for result in results))
        self.assertEqual(len(self.requests), 1)
        now[0] += 6
        self.status = 200
        self.answer = {"AuthenticationResult": {"AccessToken": token(NOW + 3600), "ExpiresIn": 3600}}
        self.assertEqual(await provider.get_token(), token(NOW + 3600))
        self.assertEqual(len(self.requests), 2)

    async def test_secret_device_key_and_configuration_error_classification(self):
        provider = self.provider(session(NOW - 1, client_secret="test-client-secret", device_key="test-device-key"))
        await provider.get_token()
        self.assertEqual(self.requests[0]["ClientSecret"], "test-client-secret")
        self.assertEqual(self.requests[0]["DeviceKey"], "test-device-key")
        self.assertNotIn("SECRET_HASH", self.requests[0])
        self.assertEqual(
            provider.redact(["test-client-secret", "test-device-key", "test-refresh-session"]), ["[redacted]"] * 3
        )
        self.status = 400
        self.answer = {"__type": "NotAuthorizedException", "message": "Client secret is invalid test-client-secret"}
        with self.assertRaises(AuthConfigurationError) as caught:
            await self.provider(session(NOW - 1)).get_token()
        self.assertNotIn("test-client-secret", str(caught.exception))

    def test_wrong_endpoint_and_token_binding_are_rejected(self):
        with self.assertRaises(AuthConfigurationError):
            self.provider(endpoint="https://other.example.test")
        wrong = AuthProfile(PROFILE.endpoint, PROFILE.region, "us-east-1_other", PROFILE.client_id)
        with self.assertRaises(AuthConfigurationError):
            session_from_result(
                PROFILE,
                {"AccessToken": token(NOW + 10, profile=wrong), "RefreshToken": "new", "ExpiresIn": 10},
                now=NOW,
            )


class StorageTests(unittest.TestCase):
    def test_windows_keyring_size_limits_and_failed_manifest_publication(self):
        class WindowsBackend:
            def __init__(self):
                self.values = {}
                self.fail_manifest = False

            def get_password(self, service, name):
                return self.values.get((service, name))

            def set_password(self, service, name, value):
                self.assert_size(value)
                if name == "test" and self.fail_manifest:
                    raise RuntimeError("private-backend-error")
                self.values[service, name] = value

            def assert_size(self, value):
                if len(value.encode("utf-16-le")) > 2560:
                    raise ValueError("Credential blob limit")

            def delete_password(self, service, name):
                self.values.pop((service, name), None)

        WindowsBackend.__module__ = "keyring.backends.Windows"
        backend = WindowsBackend()
        store = KeyringCredentialStore(backend)
        initial = session()
        initial.refresh_token = "opaque-test-value-" * 400
        store.save("test", initial)
        self.assertEqual(store.load("test").refresh_token, initial.refresh_token)
        backend.fail_manifest = True
        with self.assertRaises(CredentialStorageError):
            store.save("test", session(NOW + 4000))
        self.assertEqual(store.load("test").refresh_token, initial.refresh_token)
        backend.fail_manifest = False
        store.save("test", session(NOW + 4000))
        self.assertEqual(store.load("test").expires_at, NOW + 4000)
        store.delete("test")
        self.assertEqual(backend.values, {})

    def test_processes_reload_rotated_credentials_and_atomic_file_is_private(self):
        with tempfile.TemporaryDirectory() as directory:
            file = str(Path(directory, "credentials.json"))
            store = FileCredentialStore(file)
            with store.transaction("test"):
                store.save("test", session(NOW - 1))
            context = multiprocessing.get_context("spawn")
            results = context.Queue()
            calls = str(Path(directory, "calls"))
            processes = [context.Process(target=process_refresh, args=(file, calls, results)) for _ in range(3)]
            for process in processes:
                process.start()
            for process in processes:
                process.join(15)
                if process.is_alive():
                    process.terminate()
                    process.join()
                self.assertEqual(process.exitcode, 0)
            self.assertTrue(all(results.get(timeout=2) for _ in processes))
            self.assertEqual(Path(calls).read_text().splitlines(), ["refresh"])
            self.assertEqual(Path(file).stat().st_mode & 0o777, 0o600)
            with store.transaction("test"):
                self.assertEqual(store.load("test").refresh_token, "rotated-session")

    def test_insecure_files_symlinks_and_repository_paths_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            file = root / "credentials.json"
            file.write_text("{}")
            file.chmod(0o644)
            store = FileCredentialStore(str(file))
            with store.transaction("test"), self.assertRaises(CredentialStorageError):
                store.load("test")
            link = root / "linked.json"
            link.symlink_to(file)
            with self.assertRaises(AuthConfigurationError):
                FileCredentialStore(str(link))
            (root / ".git").mkdir()
            with self.assertRaises(AuthConfigurationError):
                FileCredentialStore(str(file))

    def test_keyring_failures_are_redacted_and_have_no_plaintext_fallback(self):
        class BrokenBackend:
            def get_password(self, *args):
                raise RuntimeError("test-refresh-session")

        with self.assertRaises(CredentialStorageError) as caught:
            KeyringCredentialStore(BrokenBackend()).load("test")
        self.assertNotIn("test-refresh-session", str(caught.exception))
        with patch("keyring.get_keyring", return_value=BrokenBackend()), self.assertRaises(CredentialStorageError):
            KeyringCredentialStore()


class FakeUI:
    def __init__(self, text=(), secrets=()):
        self.texts, self.secrets = iter(text), iter(secrets)

    def text(self, prompt):
        return next(self.texts)

    def secret(self, prompt):
        return next(self.secrets)


class LoginTests(unittest.TestCase):
    def test_srp_without_initial_session_continues_with_mfa_session(self):
        import base64

        mfa_session = "opaque-test-mfa-session"
        client = self.client(
            [
                {
                    "ChallengeName": "PASSWORD_VERIFIER",
                    "ChallengeParameters": {
                        "USER_ID_FOR_SRP": "canonical-user",
                        "SALT": "1234",
                        "SRP_B": "f" * 512,
                        "SECRET_BLOCK": base64.b64encode(b"test-challenge-block").decode(),
                    },
                },
                {"ChallengeName": "SOFTWARE_TOKEN_MFA", "Session": mfa_session},
                {"AuthenticationResult": self.result()},
            ]
        )
        result, _ = interactive_sign_in(
            PROFILE, "alias@example.test", "user-password", None, FakeUI(secrets=["123456"]), client
        )
        self.assertEqual(result, self.result())
        self.assertNotIn("Session", self.requests[1][1])
        self.assertEqual(self.requests[1][1]["ChallengeResponses"]["USERNAME"], "canonical-user")
        self.assertEqual(self.requests[2][1]["Session"], mfa_session)
        self.assertEqual(self.requests[2][1]["ChallengeResponses"]["SOFTWARE_TOKEN_MFA_CODE"], "123456")

    def test_missing_or_invalid_mfa_session_is_rejected_without_prompting(self):
        for value in (None, "", 123):
            with self.subTest(session=value):
                client = self.client([{"ChallengeName": "SOFTWARE_TOKEN_MFA", "Session": value}])
                with self.assertRaises(AuthTransientError):
                    interactive_sign_in(PROFILE, "user", "password", None, FakeUI(), client, flow="password")
                self.assertEqual(len(self.requests), 1)

    def test_real_srp_helper_uses_canonical_username_with_client_secret(self):
        import base64

        client = self.client(
            [
                {
                    "ChallengeName": "PASSWORD_VERIFIER",
                    "Session": "challenge-session",
                    "ChallengeParameters": {
                        "USER_ID_FOR_SRP": "canonical-user",
                        "SALT": "1234",
                        "SRP_B": "f" * 512,
                        "SECRET_BLOCK": base64.b64encode(b"test-challenge-block").decode(),
                    },
                },
                {"AuthenticationResult": self.result()},
            ]
        )
        interactive_sign_in(PROFILE, "alias@example.test", "user-password", "test-client-secret", FakeUI(), client)
        answers = self.requests[1][1]["ChallengeResponses"]
        self.assertEqual(answers["USERNAME"], "canonical-user")
        self.assertEqual(self.requests[1][1]["Session"], "challenge-session")
        self.assertEqual(answers["SECRET_HASH"], secret_hash("canonical-user", PROFILE.client_id, "test-client-secret"))
        self.assertNotIn("PASSWORD", answers)

    def client(self, responses):
        self.requests = []
        responses = iter(responses)

        def upstream(request):
            self.requests.append((request.headers["x-amz-target"].split(".")[-1], json.loads(request.content)))
            return httpx.Response(200, json=next(responses))

        return CognitoClient(PROFILE, httpx.MockTransport(upstream))

    def result(self):
        return {"AccessToken": token(NOW + 3600), "ExpiresIn": 3600, "RefreshToken": "test-refresh-session"}

    def test_password_login_handles_mfa_and_never_stores_password(self):
        store = MemoryStore()
        client = self.client(
            [
                {"ChallengeName": "SOFTWARE_TOKEN_MFA", "Session": "challenge-session"},
                {"AuthenticationResult": self.result()},
            ]
        )
        args = [
            "auth",
            "login",
            "--profile",
            "test",
            "--api-endpoint",
            PROFILE.endpoint,
            "--region",
            PROFILE.region,
            "--user-pool-id",
            PROFILE.user_pool_id,
            "--client-id",
            PROFILE.client_id,
            "--flow",
            "password",
            "--client-secret",
        ]
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                run(
                    args,
                    store=store,
                    client_factory=lambda _: client,
                    clock=lambda: NOW,
                    ui=FakeUI(["test-user"], ["test-client-secret", "test-user-password", "123456"]),
                ),
                0,
            )
            run(["auth", "status", "--profile", "test"], store=store, clock=lambda: NOW)
        saved = store.data["test"]
        self.assertNotIn("test-user-password", saved)
        self.assertNotIn("123456", saved)
        for secret in ("test-client-secret", "test-user-password", "test-refresh-session", token(NOW + 3600)):
            self.assertNotIn(secret, output.getvalue())
        self.assertEqual(self.requests[1][1]["ChallengeResponses"]["SOFTWARE_TOKEN_MFA_CODE"], "123456")
        self.assertEqual(
            self.requests[0][1]["AuthParameters"]["SECRET_HASH"],
            secret_hash("test-user", PROFILE.client_id, "test-client-secret"),
        )

    def test_srp_and_required_password_challenge(self):
        client = self.client(
            [
                {
                    "ChallengeName": "PASSWORD_VERIFIER",
                    "Session": "s1",
                    "ChallengeParameters": {"USER_ID_FOR_SRP": "canonical"},
                },
                {
                    "ChallengeName": "NEW_PASSWORD_REQUIRED",
                    "Session": "s2",
                    "ChallengeParameters": {"requiredAttributes": '["email"]'},
                },
                {"AuthenticationResult": self.result()},
            ]
        )
        with patch("pycognito.aws_srp.AWSSRP") as srp:
            srp.return_value.get_auth_params.return_value = {"USERNAME": "alias", "SRP_A": "proof"}
            srp.return_value.process_challenge.return_value = {
                "USERNAME": "canonical",
                "PASSWORD_CLAIM_SIGNATURE": "proof",
            }
            interactive_sign_in(
                PROFILE,
                "alias",
                "old-password",
                None,
                FakeUI(["test@example.test"], ["new-password", "new-password"]),
                client,
            )
        self.assertEqual(self.requests[0][1]["AuthFlow"], "USER_SRP_AUTH")
        self.assertEqual(self.requests[2][1]["ChallengeResponses"]["NEW_PASSWORD"], "new-password")

    def test_unsupported_challenges_are_actionable_and_do_not_weaken_mfa(self):
        client = self.client([{"ChallengeName": "MFA_SETUP", "Session": "challenge-session"}])
        with self.assertRaises(UnsupportedAuthFlow) as caught:
            interactive_sign_in(PROFILE, "user", "password", None, FakeUI(), client, flow="password")
        self.assertIn("existing sign-in application", str(caught.exception))
        self.assertEqual(len(self.requests), 1)

    def test_device_key_registration_and_refresh_material(self):
        result = self.result()
        result["NewDeviceMetadata"] = {"DeviceKey": "device-key", "DeviceGroupKey": "device-group"}
        client = self.client([{"AuthenticationResult": result}, {"UserConfirmationNecessary": True}, {}])
        _, key = interactive_sign_in(PROFILE, "user", "password", None, FakeUI(["y", "n"]), client, flow="password")
        self.assertEqual(key, "device-key")
        self.assertEqual(self.requests[1][0], "ConfirmDevice")
        self.assertEqual(self.requests[2][1]["DeviceRememberedStatus"], "not_remembered")

    def test_logout_revoke_failure_retains_session_and_local_only_is_explicit(self):
        store = MemoryStore(session())
        client = self.client([{}])
        with redirect_stdout(io.StringIO()):
            run(["auth", "logout", "--profile", "test"], store=store, client_factory=lambda _: client)
        self.assertIsNone(store.load("test"))
        self.assertEqual(self.requests[0][0], "RevokeToken")
        self.assertEqual(self.requests[0][1]["Token"], "test-refresh-session")
        store = MemoryStore(session())

        class Offline:
            def call(self, *args):
                raise AuthTransientError("Offline; credentials retained.")

        with self.assertRaises(AuthTransientError):
            run(["auth", "logout", "--profile", "test"], store=store, client_factory=lambda _: Offline())
        self.assertIsNotNone(store.load("test"))
        with redirect_stdout(io.StringIO()):
            run(["auth", "logout", "--profile", "test", "--local-only"], store=store)
        self.assertIsNone(store.load("test"))

    def test_cli_unknown_secret_arguments_are_not_echoed(self):
        with self.assertRaises(AuthConfigurationError) as caught:
            run(["auth", "login", "--profile", "test", "--password", "do-not-echo-this"])
        self.assertNotIn("do-not-echo-this", str(caught.exception))
