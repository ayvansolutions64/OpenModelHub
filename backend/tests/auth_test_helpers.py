"""
Shared isolated authentication test fixtures for OpenModelHub backend integration tests.
Creates temporary isolated AuthService instances and never mutates backend/data/.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import tempfile
from typing import Any

from isolation_bootstrap import bootstrap_isolated_test_env

bootstrap_isolated_test_env()

import main
from services.auth_service import AuthService


@dataclass
class IsolatedTestAuth:
    temp_dir: tempfile.TemporaryDirectory[str]
    auth_service: AuthService
    token: str
    headers: dict[str, str]
    original_auth_service: Any


async def setup_isolated_test_auth(app=main.app) -> IsolatedTestAuth:
    temp_dir = tempfile.TemporaryDirectory()
    root = Path(temp_dir.name)
    auth_service = AuthService(
        auth_path=root / "auth.json",
        owner_token_path=root / ".owner_token",
    )
    await auth_service.initialize()
    token = await auth_service.read_owner_token_for_recovery()
    original_auth_service = getattr(app.state, "auth_service", None)
    app.state.auth_service = auth_service
    return IsolatedTestAuth(
        temp_dir=temp_dir,
        auth_service=auth_service,
        token=token,
        headers={"Authorization": f"Bearer {token}"},
        original_auth_service=original_auth_service,
    )


def teardown_isolated_test_auth(ctx: IsolatedTestAuth, app=main.app) -> None:
    if ctx.original_auth_service is not None:
        app.state.auth_service = ctx.original_auth_service
    elif hasattr(app.state, "auth_service"):
        delattr(app.state, "auth_service")
    ctx.temp_dir.cleanup()
