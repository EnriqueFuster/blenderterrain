"""Process-local DGT account, shared by acquisition adapters and the account UI."""

from __future__ import annotations

import json

from ...io import credential_store
from .auth import CddSession

_session: CddSession | None = None
_SERVICE = "BlenderTerrain/DGT-CDD"


def current_session() -> CddSession | None:
    return _session


def use_session(session: CddSession | None) -> None:
    """Replace and close the previous account; no preferences or files are written."""
    global _session
    previous, _session = _session, session
    if previous is not None and previous is not session:
        previous.close()


def initialize_worker(value: object) -> None:
    """Accept only the bounded account fields from the worker's private stdin."""
    if not isinstance(value, dict) or set(value) != {"email", "password"}:
        raise ValueError("Invalid DGT session input")
    email, password = value["email"], value["password"]
    if not isinstance(email, str) or not isinstance(password, str) or not email or not password:
        raise ValueError("Invalid DGT session input")
    use_session(CddSession(email, password))


def remember_account(session: CddSession) -> None:
    encoded = json.dumps(session.worker_credentials(), ensure_ascii=False)
    credential_store.set_secret(_SERVICE, encoded)


def restore_account() -> CddSession | None:
    """Restore credentials locally; actual login remains deferred to acquisition."""
    encoded = credential_store.get_secret(_SERVICE)
    if encoded is None:
        return None
    try:
        value = json.loads(encoded)
        if not isinstance(value, dict) or set(value) != {"email", "password"}:
            raise ValueError
        email, password = value['email'], value['password']
        if not isinstance(email, str) or not isinstance(password, str) or not email or not password:
            raise ValueError
        return CddSession(email, password)
    except (ValueError, TypeError):
        raise credential_store.CredentialStoreError(
            "Saved DGT account is invalid; forget it and connect again"
        ) from None


def forget_account() -> None:
    credential_store.delete_secret(_SERVICE)
