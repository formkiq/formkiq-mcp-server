"""Interactive authentication commands; server requests never invoke this module."""

from __future__ import annotations

import argparse
import getpass
import sys
import time
import warnings

from .auth_errors import AuthConfigurationError, AuthError, ReauthenticationRequired
from .auth_storage import AuthProfile, credential_store, profile_name
from .cognito import CognitoClient, interactive_sign_in
from .credentials import session_from_result


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        raise AuthConfigurationError(
            "Invalid command-line options; run formkiq-mcp-server auth --help. Passwords and tokens are never command-line arguments."
        )


class ConsoleUI:
    def text(self, prompt):
        try:
            return input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            raise AuthError("Interactive sign-in cancelled; existing credentials were retained.") from None

    def secret(self, prompt):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                return getpass.getpass(prompt)
        except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
            raise AuthError(
                "A secure interactive terminal is required; sign-in cancelled without saving credentials."
            ) from None


def parser():
    root = SafeParser(
        prog="formkiq-mcp-server",
        description="Run the MCP server, or manage renewable Cognito authentication profiles.",
    )
    commands = root.add_subparsers(dest="command")
    auth = commands.add_parser("auth", help="Manage Cognito sign-in without placing tokens in MCP configuration.")
    actions = auth.add_subparsers(dest="action", required=True)
    for action in ("login", "status", "logout"):
        sub = actions.add_parser(action)
        sub.add_argument("--profile", required=True)
        sub.add_argument("--store", choices=("keyring", "file"))
        sub.add_argument("--credential-file", help="Absolute protected credential-file path, outside repositories.")
        if action == "login":
            sub.add_argument("--api-endpoint")
            sub.add_argument("--region")
            sub.add_argument("--user-pool-id")
            sub.add_argument("--client-id")
            sub.add_argument("--client-secret", action="store_true", help="Prompt securely for the app client secret.")
            sub.add_argument("--flow", choices=("srp", "password"), default="srp")
        if action == "logout":
            sub.add_argument(
                "--local-only",
                action="store_true",
                help="Forget local credentials without remote revocation (offline use).",
            )
    return root


def run(argv, *, ui=None, store=None, client_factory=CognitoClient, clock=time.time):
    args = parser().parse_args(argv)
    if args.command != "auth":
        parser().print_help()
        return 0
    name = profile_name(args.profile)
    store = store if store is not None else credential_store(args.store, args.credential_file)
    ui = ui or ConsoleUI()
    with store.transaction(name):
        previous = store.load(name)
    if args.action == "status":
        if previous is None:
            print("Not signed in.")
            return 0
        state = (
            "reauthentication required"
            if previous.reauthentication_required
            else "refresh due"
            if previous.expires_at <= clock() + 60
            else "ready"
        )
        print(
            f"Profile: {name}\nEndpoint: {previous.profile.endpoint}\nRegion: {previous.profile.region}\nUser pool: {previous.profile.user_pool_id}\nApp client: {previous.profile.client_id}\nStatus: {state}"
        )
        return 0
    if args.action == "logout":
        with store.transaction(name):
            session = store.load(name)
            if session is not None:
                if not args.local_only:
                    payload = {"ClientId": session.profile.client_id, "Token": session.refresh_token}
                    if session.client_secret:
                        payload["ClientSecret"] = session.client_secret
                    try:
                        client_factory(session.profile).call("RevokeToken", payload)
                    except ReauthenticationRequired:
                        pass
            store.delete(name)
        print("Local credentials removed." if args.local_only else "Signed out and local credentials removed.")
        return 0
    values = {}
    for key, label in (
        ("endpoint", "FormKiQ HTTPS API endpoint: "),
        ("region", "Cognito region: "),
        ("user_pool_id", "Cognito user pool ID: "),
        ("client_id", "Cognito app client ID: "),
    ):
        configured = getattr(args, "api_endpoint" if key == "endpoint" else key)
        values[key] = configured or (getattr(previous.profile, key) if previous else ui.text(label))
    profile = AuthProfile(**values)
    if previous and previous.profile != profile:
        raise AuthConfigurationError(
            "This profile is already bound to another deployment; use a new profile name or log out first."
        )
    client_secret = (
        ui.secret("App client secret: ") if args.client_secret else (previous.client_secret if previous else None)
    )
    username = ui.text("Cognito username: ")
    password = ui.secret("Password: ")
    result, device_key = interactive_sign_in(
        profile, username, password, client_secret, ui, client_factory(profile), flow=args.flow
    )
    session = session_from_result(profile, result, now=clock(), client_secret=client_secret, device_key=device_key)
    with store.transaction(name):
        latest = store.load(name)
        if latest and latest.profile != profile:
            raise AuthConfigurationError("The profile binding changed during login; retry with the intended profile.")
        store.save(name, session)
    print(f"Signed in. Configure FORMKIQ_AUTH_PROFILE={name} in the MCP server environment.")
    return 0


def main(argv=None):
    try:
        return run(sys.argv[1:] if argv is None else argv)
    except AuthError as exc:
        print(f"{exc.code}: {exc}", file=sys.stderr)
        return 1
