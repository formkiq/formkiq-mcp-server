from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from formkiq_mcp.auth_errors import AuthConfigurationError
from formkiq_mcp.auth_storage import FileCredentialStore
from formkiq_mcp.cognito import CognitoClient
from formkiq_mcp.credentials import ProfileCredentialProvider
from formkiq_mcp.security import CallerPolicy, Settings, caller_context, load_policies
from formkiq_mcp.server import create_server
from tests.test_credentials import NOW, PROFILE, MemoryStore, session, token
from tests.test_server import CATALOG, call


class AuthProxyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = NOW
        self.store = MemoryStore(session(NOW + 120))
        self.refreshes = []
        self.requests = []
        self.statuses = iter([200] * 20)

    def provider(self, name="test", **options):
        def cognito(request):
            self.refreshes.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "AuthenticationResult": {
                        "AccessToken": token(self.now + 3600, "renewed"),
                        "ExpiresIn": 3600,
                        "RefreshToken": "rotated-refresh",
                    }
                },
            )

        return ProfileCredentialProvider(
            name,
            store=self.store,
            clock=lambda: self.now,
            client_factory=lambda p: CognitoClient(p, httpx.MockTransport(cognito)),
            **options,
        )

    async def server(self, *, provider=None, settings=None, handler=None, **options):
        async def upstream(request):
            self.requests.append(request)
            if handler:
                return handler(request)
            return httpx.Response(next(self.statuses), json={"modules": ["ai"], "documents": []})

        server = create_server(
            settings or Settings(auth_profile="test", auto_discover=False, **options),
            CATALOG,
            lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(upstream), **kwargs),
            credential_provider=provider or self.provider(),
            profile_provider_factory=lambda name, **kwargs: self.provider(name, **kwargs),
        )
        lifespan = server.runtime.lifespan()
        await lifespan.__aenter__()
        self.addAsyncCleanup(lifespan.__aexit__, None, None, None)
        return server

    async def test_acceptance_reads_before_after_expiry_and_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            self.store = FileCredentialStore(str(Path(directory, "credentials.json")))
            with self.store.transaction("test"):
                self.store.save("test", session(NOW + 120))
            server = await self.server()
            self.assertFalse((await call(server, "get_documents")).isError)
            self.assertEqual(len(self.refreshes), 0)
            first = self.requests[-1].headers["authorization"]
            self.now += 121
            self.assertFalse((await call(server, "get_documents")).isError)
            self.assertEqual(len(self.refreshes), 1)
            second = self.requests[-1].headers["authorization"]
            self.assertNotEqual(first, second)
            restarted = await self.server(provider=self.provider())
            self.assertFalse((await call(restarted, "get_documents")).isError)
            self.assertEqual(self.requests[-1].headers["authorization"], second)
            self.assertEqual(len(self.refreshes), 1)
            self.assertEqual(self.store.load("test").refresh_token, "rotated-refresh")

    async def test_startup_discovery_uses_profile_with_no_static_jwt_or_endpoint(self):
        self.now += 121
        server = await self.server(settings=Settings(auth_profile="test", api_groups=frozenset({"ai"})))
        self.assertEqual(self.requests[0].url.path, "/version")
        self.assertEqual(len(self.refreshes), 1)
        self.assertIn("get_document_ai_prompt_results", {t.name for t in await server.list_tools()})
        self.assertEqual(server.runtime.api_endpoint, PROFILE.endpoint)

    async def test_revoked_session_reports_redacted_reauthentication_without_interactive_login(self):
        self.store = MemoryStore(session(NOW - 1))
        provider = ProfileCredentialProvider(
            "test",
            store=self.store,
            clock=lambda: self.now,
            client_factory=lambda p: CognitoClient(
                p,
                httpx.MockTransport(
                    lambda _: httpx.Response(
                        400, json={"__type": "NotAuthorizedException", "message": "test-refresh-session"}
                    )
                ),
            ),
        )
        with patch("formkiq_mcp.auth_cli.run") as interactive:
            server = await self.server(provider=provider, settings=Settings(auth_profile="test"))
            self.assertIn("sign-in again", server.runtime.discovery_message)
            result = await call(server, "get_documents")
            self.assertTrue(result.isError)
            self.assertIn("reauthentication_required", result.content[0].text)
            self.assertNotIn("test-refresh-session", result.content[0].text)
            self.assertEqual(self.requests, [])
            interactive.assert_not_called()

    async def test_unexpected_401_has_one_bounded_read_retry(self):
        self.statuses = iter([401, 200])
        server = await self.server()
        self.assertFalse((await call(server, "get_documents")).isError)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(len(self.refreshes), 1)
        self.assertNotEqual(self.requests[0].headers["authorization"], self.requests[1].headers["authorization"])

    async def test_repeated_401_and_403_are_bounded_and_secrets_are_redacted(self):
        for status, calls, refreshes in ((401, 2, 1), (403, 1, 0)):
            with self.subTest(status=status):
                self.requests.clear()
                self.refreshes.clear()
                self.store = MemoryStore(session(NOW + 120))

                def echo(request):
                    access = request.headers["authorization"].removeprefix("Bearer ")
                    return httpx.Response(
                        status,
                        json={
                            "message": access + " test-refresh-session" + (" rotated-refresh" if status == 401 else "")
                        },
                        headers={"Retry-After": access},
                    )

                server = await self.server(handler=echo)
                with self.assertLogs("formkiq.audit", level="INFO") as logs:
                    result = await call(server, "get_documents")
                self.assertTrue(result.isError)
                self.assertEqual(len(self.requests), calls)
                self.assertEqual(len(self.refreshes), refreshes)
                text = json.dumps(result.model_dump()) + "\n".join(logs.output)
                for secret in ("test-refresh-session", "rotated-refresh", token(NOW + 120)):
                    self.assertNotIn(secret, text)

    async def test_writes_never_replay_on_401_timeouts_or_ambiguous_failure(self):
        for failure in (401, "timeout", "network"):
            with self.subTest(failure=failure):
                self.requests.clear()
                self.refreshes.clear()

                def reject(request):
                    if failure == "timeout":
                        raise httpx.ReadTimeout("private-request-content")
                    if failure == "network":
                        raise httpx.ReadError("private-request-content")
                    return httpx.Response(401, json={})

                server = await self.server(enable_writes=True, handler=reject)
                result = await call(
                    server,
                    "add_document",
                    {"body": {"path": "example.txt", "content": "sample", "contentType": "text/plain"}},
                )
                self.assertTrue(result.isError)
                self.assertEqual(len(self.requests), 1)
                self.assertEqual(len(self.refreshes), 0)
                self.assertNotIn("private-request-content", result.content[0].text)

    async def test_static_jwt_remains_static_and_never_retries(self):
        self.statuses = iter([401])
        server = create_server(
            Settings(api_endpoint=PROFILE.endpoint, jwt="legacy-static-jwt", auto_discover=False),
            CATALOG,
            lambda **kwargs: httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda request: (
                        self.requests.append(request) or httpx.Response(401, json={"message": "legacy-static-jwt"})
                    )
                ),
                **kwargs,
            ),
        )
        async with server.runtime.lifespan():
            result = await call(server, "get_documents")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].headers["authorization"], "Bearer legacy-static-jwt")
        self.assertNotIn("legacy-static-jwt", json.dumps(result.model_dump()))

    async def test_hosted_caller_profiles_are_explicit_and_site_controls_run_first(self):
        self.store.data["alice"] = session(NOW + 3600).encode()
        self.store.data["bob"] = session(NOW + 3600, client_secret="bob-secret").encode()
        # Separate profile sessions have distinct access tokens for caller isolation.
        bob = self.store.load("bob")
        bob.access_token = token(NOW + 3600, "bob")
        self.store.save("bob", bob)
        policies = tuple(
            CallerPolicy(
                name,
                hashlib.sha256(name.encode()).hexdigest(),
                "",
                frozenset({"GetDocuments"}),
                frozenset({name}),
                name,
            )
            for name in ("alice", "bob")
        )
        server = await self.server(
            settings=Settings(
                api_endpoint=PROFILE.endpoint, jwt="must-not-fall-back", callers=policies, auto_discover=False
            )
        )
        app = server.streamable_http_app()
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://localhost:8000") as client,
        ):
            for name in ("alice", "bob"):
                headers = {
                    "Authorization": "Bearer " + name,
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2025-11-25",
                }

                def request(site):
                    return {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "get_documents", "arguments": {"siteId": site}},
                    }

                denied = await client.post("/mcp", headers=headers, json=request("other-workspace"))
                self.assertTrue(denied.json()["result"]["isError"])
                accepted = await client.post("/mcp", headers=headers, json=request(name))
                self.assertFalse(accepted.json()["result"]["isError"], accepted.text)
                self.assertEqual(
                    self.requests[-1].headers["authorization"], "Bearer " + self.store.load(name).access_token
                )
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.refreshes, [])
        self.assertIsNone(caller_context.get())
        with self.assertRaises(AuthConfigurationError):
            await server.runtime.credentials()

    def test_ambiguous_global_credentials_and_missing_profile_bindings_are_rejected(self):
        with self.assertRaises(AuthConfigurationError):
            Settings(auth_profile="test", jwt="static")
        policy = CallerPolicy("alice", "0" * 64, "", frozenset({"GetDocuments"}), frozenset({"alice"}), "alice")
        with self.assertRaises(AuthConfigurationError):
            Settings(auth_profile="test", callers=(policy,))
        with self.assertRaises(AuthConfigurationError):
            Settings(callers=(policy,))

    def test_policy_files_accept_exactly_one_downstream_identity(self):
        import tempfile
        from pathlib import Path

        policy = {
            "id": "alice",
            "token_sha256": "0" * 64,
            "auth_profile": "alice",
            "allowed_operations": ["GetDocuments"],
            "allowed_sites": ["alice"],
        }
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory, "callers.json")
            filename.write_text(json.dumps({"clients": [policy]}))
            self.assertEqual(load_policies(str(filename))[0].auth_profile, "alice")
            filename.write_text(json.dumps({"clients": [{**policy, "jwt_env": "STATIC_JWT"}]}))
            with self.assertRaises(ValueError):
                load_policies(str(filename))
