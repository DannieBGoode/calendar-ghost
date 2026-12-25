"""The identity API paths that share the no-store and no-echo rules, listed once."""

from __future__ import annotations


def reset_api(path: str) -> bool:
    return path == "/api/v1/password-resets" or path.startswith("/api/v1/password-resets/")


def email_change_api(path: str) -> bool:
    return path in {"/api/v1/account/email", "/api/v1/account/email-change"} or path.startswith(
        "/api/v1/account/email-change/"
    )


def joining_api(path: str) -> bool:
    return path == "/api/v1/registrations" or path.startswith(
        ("/api/v1/registrations/", "/api/v1/invitations/")
    )


def provider_api(path: str) -> bool:
    return (
        path.startswith(
            (
                "/api/v1/sign-in/",
                "/api/v1/account/sign-in-methods",
                "/api/v1/settings/sign-in-providers",
            )
        )
        or path == "/api/v1/account/password"
    )


def identity_api(path: str) -> bool:
    """Whether `path` belongs to an identity route, whose rejected input is never echoed.

    `DELETE /api/v1/account` also takes a password and is not covered.
    """
    return (
        path in {"/api/v1/session", "/api/v1/setup/admin"}
        or provider_api(path)
        or reset_api(path)
        or email_change_api(path)
        or joining_api(path)
    )
