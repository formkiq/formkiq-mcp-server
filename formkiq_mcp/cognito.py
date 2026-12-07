"""Redacted Cognito JSON API calls and interactive, challenge-aware sign-in."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

import httpx

from .auth_errors import (
    AuthConfigurationError,
    AuthError,
    AuthThrottledError,
    AuthTransientError,
    ReauthenticationRequired,
    UnsupportedAuthFlow,
)
from .auth_storage import AuthProfile


def secret_hash(username, client_id, secret):
    return base64.b64encode(
        hmac.new(secret.encode(), (username + client_id).encode(), hashlib.sha256).digest()
    ).decode()


class CognitoClient:
    def __init__(self, profile: AuthProfile, transport=None):
        self.profile = profile
        self.transport = transport

    def call(self, operation, payload):
        try:
            with httpx.Client(timeout=10, follow_redirects=False, transport=self.transport) as client:
                with client.stream(
                    "POST",
                    self.profile.issuer.rsplit("/", 1)[0],
                    headers={
                        "Content-Type": "application/x-amz-json-1.1",
                        "X-Amz-Target": "AWSCognitoIdentityProviderService." + operation,
                    },
                    json=payload,
                ) as response:
                    content = bytearray()
                    for chunk in response.iter_bytes():
                        content.extend(chunk)
                        if len(content) > 131072:
                            raise AuthTransientError("Cognito returned an oversized response; retry later.")
                    try:
                        data = json.loads(content)
                    except (ValueError, UnicodeError):
                        raise AuthTransientError("Cognito returned an invalid response; retry later.") from None
                    if not isinstance(data, dict):
                        raise AuthTransientError("Cognito returned an invalid response; retry later.")
                    if response.status_code != 200:
                        self._error(operation, response.status_code, data)
                    return data
        except httpx.HTTPError:
            raise AuthTransientError(
                "Cognito could not be reached. Credentials were retained; check connectivity and retry."
            ) from None

    @staticmethod
    def _error(operation, status, data):
        code = str(data.get("__type", "")).rsplit("#", 1)[-1]
        # Inspect only to classify; never include an AWS message or request in an exception.
        message = str(data.get("message", data.get("Message", ""))).lower()
        if code == "TooManyRequestsException" or status == 429:
            raise AuthThrottledError("Cognito throttled authentication; wait and retry. Credentials were retained.")
        if status >= 500 or code in {
            "InternalErrorException",
            "UnexpectedLambdaException",
            "InvalidLambdaResponseException",
        }:
            raise AuthTransientError(
                "Cognito authentication is temporarily unavailable; retry later. Credentials were retained."
            )
        if any(
            term in message for term in ("secret hash", "secret_hash", "secrethash", "client secret", "clientsecret")
        ):
            raise AuthConfigurationError(
                "Cognito rejected the app client secret configuration; check the app client and sign in with its secret if required."
            )
        if operation in {"GetTokensFromRefreshToken", "RevokeToken"} and code in {
            "NotAuthorizedException",
            "RefreshTokenReuseException",
            "UserNotFoundException",
            "PasswordResetRequiredException",
        }:
            raise ReauthenticationRequired(
                "The Cognito refresh session expired, was revoked, or requires reauthentication. Run auth login for this profile."
            )
        if code in {
            "ResourceNotFoundException",
            "InvalidParameterException",
            "InvalidUserPoolConfigurationException",
            "OperationNotEnabledException",
        }:
            raise AuthConfigurationError(
                "Cognito rejected the authentication configuration. Check region, user pool, app client, client secret, device registration, and supported sign-in flow; do not change MFA or allowed flows to bypass this error."
            )
        if code in {
            "NotAuthorizedException",
            "CodeMismatchException",
            "ExpiredCodeException",
            "UserNotConfirmedException",
            "PasswordResetRequiredException",
            "InvalidPasswordException",
        }:
            raise AuthError(
                "Sign-in was rejected. Check credentials and challenge responses, or complete confirmation/password recovery in your deployment's existing sign-in application."
            )
        raise AuthConfigurationError(
            "Cognito rejected this authentication operation; check deployment configuration and required sign-in challenges."
        )


def interactive_sign_in(profile, username, password, client_secret, ui, client, *, flow="srp"):
    srp = None
    if flow == "srp":
        from pycognito.aws_srp import AWSSRP

        srp = AWSSRP(
            username, password, profile.user_pool_id, profile.client_id, client=object(), client_secret=client_secret
        )
        parameters = srp.get_auth_params()
        auth_flow = "USER_SRP_AUTH"
    else:
        parameters = {"USERNAME": username, "PASSWORD": password}
        if client_secret:
            parameters["SECRET_HASH"] = secret_hash(username, profile.client_id, client_secret)
        auth_flow = "USER_PASSWORD_AUTH"
    response = client.call(
        "InitiateAuth", {"AuthFlow": auth_flow, "ClientId": profile.client_id, "AuthParameters": parameters}
    )
    for _ in range(12):
        if isinstance(response.get("AuthenticationResult"), dict):
            result = response["AuthenticationResult"]
            device_key = confirm_new_device(client, result, ui)
            return result, device_key
        challenge = response.get("ChallengeName")
        params = response.get("ChallengeParameters", {})
        session = response.get("Session")
        # Initial SRP proof can be stateless. Later MFA/password-change steps
        # require the session Cognito returned for that particular challenge.
        session_optional = challenge == "PASSWORD_VERIFIER" and srp is not None
        if (
            not isinstance(params, dict)
            or (session is None and not session_optional)
            or (session is not None and (not isinstance(session, str) or not session))
        ):
            raise AuthTransientError("Cognito returned an incomplete sign-in challenge; retry login.")
        username = params.get("USER_ID_FOR_SRP", params.get("USERNAME", username))
        if not isinstance(username, str) or not username:
            raise AuthTransientError("Cognito returned an invalid sign-in challenge; retry login.")
        answers = {"USERNAME": username}
        if client_secret:
            answers["SECRET_HASH"] = secret_hash(username, profile.client_id, client_secret)
        if challenge == "PASSWORD_VERIFIER" and srp:
            try:
                answers = srp.process_challenge({**params, "USERNAME": username}, {**parameters, "USERNAME": username})
            except Exception:
                raise UnsupportedAuthFlow(
                    "Cognito returned an unsupported SRP challenge; use your deployment's existing sign-in application or contact its administrator."
                ) from None
        elif challenge in {"SMS_MFA", "SOFTWARE_TOKEN_MFA", "EMAIL_MFA", "EMAIL_OTP", "SMS_OTP"}:
            key = {
                "SMS_MFA": "SMS_MFA_CODE",
                "SOFTWARE_TOKEN_MFA": "SOFTWARE_TOKEN_MFA_CODE",
                "EMAIL_MFA": "EMAIL_MFA_CODE",
                "EMAIL_OTP": "EMAIL_OTP_CODE",
                "SMS_OTP": "SMS_OTP_CODE",
            }[challenge]
            answers[key] = ui.secret("Verification code: ")
        elif challenge == "SELECT_MFA_TYPE":
            try:
                available = json.loads(params.get("MFAS_CAN_CHOOSE", "[]"))
                choices = [x for x in available if x in {"SMS_MFA", "SOFTWARE_TOKEN_MFA", "EMAIL_MFA"}]
            except (ValueError, TypeError):
                choices = []
            selected = ui.text("MFA method (" + ", ".join(choices) + "): ")
            if selected not in choices:
                raise UnsupportedAuthFlow("Select an MFA method offered by this deployment.")
            answers["ANSWER"] = selected
        elif challenge == "NEW_PASSWORD_REQUIRED":
            new_password = ui.secret("New password: ")
            if new_password != ui.secret("Confirm new password: "):
                raise AuthError("New passwords did not match; retry login.")
            answers["NEW_PASSWORD"] = new_password
            try:
                attributes = json.loads(params.get("requiredAttributes", "[]"))
                if not isinstance(attributes, list) or any(
                    not isinstance(x, str) or not x.removeprefix("userAttributes.").replace("_", "").isalnum()
                    for x in attributes
                ):
                    raise ValueError
            except (ValueError, TypeError):
                raise UnsupportedAuthFlow(
                    "Complete the required account attributes in your existing sign-in application, then retry login."
                ) from None
            for attribute in attributes:
                key = attribute.removeprefix("userAttributes.")
                answers["userAttributes." + key] = ui.text("Required attribute " + key + ": ")
        else:
            known = (
                challenge
                if challenge
                in {
                    "MFA_SETUP",
                    "CUSTOM_CHALLENGE",
                    "WEB_AUTHN",
                    "SELECT_CHALLENGE",
                    "DEVICE_SRP_AUTH",
                    "DEVICE_PASSWORD_VERIFIER",
                }
                else "unsupported challenge"
            )
            raise UnsupportedAuthFlow(
                f"Cognito requires {known}. Complete this step in your deployment's existing sign-in application, then retry login; no MFA or app-client settings were changed."
            )
        payload = {"ClientId": profile.client_id, "ChallengeName": challenge, "ChallengeResponses": answers}
        if session is not None:
            payload["Session"] = session
        response = client.call("RespondToAuthChallenge", payload)
    raise UnsupportedAuthFlow(
        "Too many Cognito challenges; complete sign-in in your deployment's existing application."
    )


def confirm_new_device(client, result, ui):
    metadata = result.get("NewDeviceMetadata")
    if not metadata:
        return None
    if not isinstance(metadata, dict) or not all(
        isinstance(metadata.get(k), str) and metadata[k] for k in ("DeviceKey", "DeviceGroupKey")
    ):
        raise AuthTransientError("Cognito returned invalid device metadata; retry sign-in.")
    if (
        ui.text("This user pool requires a registered device for renewal. Register this CLI device? [y/N]: ").lower()
        != "y"
    ):
        raise UnsupportedAuthFlow(
            "Renewal requires a confirmed Cognito device key. No credentials were saved; retry login and register this device if permitted."
        )
    from pycognito.aws_srp import generate_hash_device

    _, verifier = generate_hash_device(metadata["DeviceGroupKey"], metadata["DeviceKey"])
    confirmed = client.call(
        "ConfirmDevice",
        {
            "AccessToken": result["AccessToken"],
            "DeviceKey": metadata["DeviceKey"],
            "DeviceName": "FormKiQ MCP CLI",
            "DeviceSecretVerifierConfig": verifier,
        },
    )
    if confirmed.get("UserConfirmationNecessary"):
        remember = (
            ui.text("Remember this device for future sign-ins under the existing pool policy? [y/N]: ").lower() == "y"
        )
        client.call(
            "UpdateDeviceStatus",
            {
                "AccessToken": result["AccessToken"],
                "DeviceKey": metadata["DeviceKey"],
                "DeviceRememberedStatus": "remembered" if remember else "not_remembered",
            },
        )
    return metadata["DeviceKey"]
