"""Authentication errors contain fixed, public messages, never service payloads."""


class AuthError(Exception):
    code = "authentication_error"


class AuthConfigurationError(AuthError):
    code = "authentication_configuration_error"


class CredentialStorageError(AuthError):
    code = "credential_storage_error"


class AuthTransientError(AuthError):
    code = "authentication_unavailable"


class AuthThrottledError(AuthTransientError):
    code = "authentication_throttled"


class ReauthenticationRequired(AuthError):
    code = "reauthentication_required"


class UnsupportedAuthFlow(AuthConfigurationError):
    code = "unsupported_authentication_flow"
