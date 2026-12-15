import os
from unittest.mock import patch

from src.auth import (
    authenticate_operator,
    hash_password,
    is_auth_enabled,
    render_login_gate,
    verify_password,
)


def test_auth_disabled_by_default():
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("MOTIONGUARD_AUTH_ENABLED", None)
        assert is_auth_enabled({"auth": {"enabled": False}}) is False
        assert render_login_gate() is True


def test_auth_env_override_enables():
    with patch.dict(os.environ, {"MOTIONGUARD_AUTH_ENABLED": "true"}):
        assert is_auth_enabled({"auth": {"enabled": False}}) is True


def test_password_hashing_and_verification():
    stored = hash_password("hackathon-secret")
    assert stored.startswith("pbkdf2_sha256$")
    assert verify_password("hackathon-secret", stored) is True
    assert verify_password("wrong-password", stored) is False


def test_authenticate_operator_with_hash():
    stored = hash_password("motionguard-2026")
    with patch.dict(
        os.environ,
        {
            "MOTIONGUARD_OPERATOR_USER": "admin",
            "MOTIONGUARD_OPERATOR_PASSWORD_HASH": stored,
            "MOTIONGUARD_OPERATOR_PASSWORD": "",
        },
    ):
        assert authenticate_operator("admin", "motionguard-2026") is True
        assert authenticate_operator("admin", "bad-pass") is False
        assert authenticate_operator("operator", "motionguard-2026") is False
