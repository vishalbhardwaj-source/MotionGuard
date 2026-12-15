"""
Optional Operator Authentication Gate for MotionGuard.

Disabled by default for hackathon/demo convenience (`auth.enabled: false` in
`config.yaml` and `MOTIONGUARD_AUTH_ENABLED=false`). Enable it when exposing
the workstation beyond localhost.
"""

import hashlib
import hmac
import os
import secrets
from typing import Optional

from src.config import load_config


def is_auth_enabled(config: Optional[dict] = None) -> bool:
    """Return True only if authentication is explicitly enabled via env or config."""
    env_flag = os.environ.get("MOTIONGUARD_AUTH_ENABLED", "").strip().lower()
    if env_flag in ("1", "true", "yes", "on"):
        return True
    if env_flag in ("0", "false", "no", "off"):
        return False

    cfg = config if config is not None else load_config()
    return bool(cfg.get("auth", {}).get("enabled", False))


def hash_password(password: str, salt: Optional[str] = None) -> str:
    """Hash a password with PBKDF2-HMAC-SHA256 and a random salt."""
    if not isinstance(password, str) or not password:
        raise ValueError("Password must be a non-empty string.")
    salt_hex = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt_hex.encode("utf-8"),
        120_000,
    ).hex()
    return f"pbkdf2_sha256${salt_hex}${digest}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored PBKDF2 hash."""
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "pbkdf2_sha256":
        return False
    _, salt_hex, expected_hex = parts
    candidate = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt_hex.encode("utf-8"),
        120_000,
    ).hex()
    return hmac.compare_digest(candidate, expected_hex)


def authenticate_operator(username: str, password: str) -> bool:
    """Validate operator credentials against configured environment variables."""
    expected_user = os.environ.get("MOTIONGUARD_OPERATOR_USER", "operator").strip()
    if not hmac.compare_digest((username or "").strip(), expected_user):
        return False

    stored_hash = os.environ.get("MOTIONGUARD_OPERATOR_PASSWORD_HASH", "").strip()
    if stored_hash:
        return verify_password(password, stored_hash)

    plain_pw = os.environ.get("MOTIONGUARD_OPERATOR_PASSWORD", "")
    if plain_pw:
        return hmac.compare_digest(password, plain_pw)

    return False


def render_login_gate() -> bool:
    """
    Enforce operator login when auth is enabled.
    Returns True if access is granted (or auth is disabled), False otherwise.
    """
    if not is_auth_enabled():
        return True

    import streamlit as st

    if st.session_state.get("authenticated_user"):
        return True

    st.markdown("## 🔒 MotionGuard Operator Sign-In")
    st.caption("Authentication is enabled. Enter your operator credentials to access the workstation.")

    with st.form("motionguard_login_form", clear_on_submit=False):
        username = st.text_input("Operator Username", value="operator")
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Sign In", use_container_width=True)

    if submitted:
        if authenticate_operator(username, password):
            st.session_state["authenticated_user"] = username.strip()
            st.rerun()
        else:
            st.error("Invalid credentials or missing MOTIONGUARD_OPERATOR_PASSWORD[_HASH] configuration.")

    return False


def render_logout_sidebar_control() -> None:
    """Render a Sign Out button in the sidebar when auth is enabled and active."""
    if not is_auth_enabled():
        return

    import streamlit as st

    user = st.session_state.get("authenticated_user")
    if user:
        st.caption(f"Signed in as `{user}`")
        if st.button("Sign Out", use_container_width=True, key="btn_auth_logout"):
            st.session_state.pop("authenticated_user", None)
            st.rerun()
