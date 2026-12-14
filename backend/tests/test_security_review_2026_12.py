"""Regression tests for the December 2026 security review fixes.

Covers:
- flag answers are not exposed by the public scenario endpoint
- username / password registration policy
- CSV formula-injection guard in the instructor grade export
- weak / placeholder JWT secret detection
- revoked JWTs cannot open a terminal WebSocket
- shared scenario targets are not torn down while other students use them

These are unit-level, but the suite-wide autouse fixture in conftest.py still
needs the usual Postgres/Redis.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.auth.routes import UserCreate, create_token
from src.config import jwt_secret_is_placeholder, jwt_secret_is_weak
from src.instructor.routes import csv_safe
from src.sandbox import manager
from src.scenarios.loader import load_scenario
from src.scenarios.routes import get_scenario, public_scenario_view
from src.ws import routes as ws_routes


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario_id", ["SC-01", "SC-02", "SC-03"])
async def test_public_scenario_hides_flag_answers(scenario_id):
    public = await get_scenario(scenario_id)
    for flag in public.get("flags", []):
        assert "value" not in flag
        assert "value_pattern" not in flag
        assert "id" in flag


def test_public_scenario_view_does_not_mutate_cached_spec():
    spec = load_scenario("SC-01")
    public_scenario_view(spec)
    # The cached spec must keep its answers: validate_flag() depends on them.
    assert any("value" in flag for flag in load_scenario("SC-01").get("flags", []))


@pytest.mark.parametrize(
    "username",
    ["=HYPERLINK(1)", "<script>x</script>", "ab", "has space", "-leading-dash", "x" * 65],
)
def test_bad_usernames_are_rejected(username):
    with pytest.raises(ValidationError):
        UserCreate(username=username, password="StrongPass123")


@pytest.mark.parametrize("username", ["student01", "ws_test_user_abc123", "jane.doe@uni"])
def test_normal_usernames_are_accepted(username):
    assert UserCreate(username=username, password="StrongPass123").username == username


def test_overlong_password_is_rejected():
    with pytest.raises(ValidationError):
        UserCreate(username="student01", password="Aa1" + "x" * 200)


@pytest.mark.parametrize("cell", ["=1+1", "+1", "-1", "@SUM(A1)", "\tx", "\rx"])
def test_csv_safe_neutralises_formulas(cell):
    assert csv_safe(cell) == "'" + cell


@pytest.mark.parametrize("cell", ["alice", "No notes submitted.", 87, 12.5, None])
def test_csv_safe_leaves_plain_values(cell):
    assert csv_safe(cell) == cell


def test_jwt_secret_checks():
    assert jwt_secret_is_placeholder("")
    assert jwt_secret_is_placeholder("change-me-in-production")
    assert jwt_secret_is_placeholder("<generate: openssl rand -hex 32>")
    assert jwt_secret_is_weak("short-secret")
    assert not jwt_secret_is_weak("a" * 64)


@pytest.mark.asyncio
async def test_ws_authenticate_rejects_revoked_token(monkeypatch):
    token = create_token("user-123", "student01")

    async def _not_revoked(_jti):
        return False

    async def _revoked(_jti):
        return True

    monkeypatch.setattr(ws_routes, "is_token_revoked", _not_revoked)
    assert await ws_routes._authenticate(token) == "user-123"

    monkeypatch.setattr(ws_routes, "is_token_revoked", _revoked)
    assert await ws_routes._authenticate(token) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["", "not-a-jwt", None, 42])
async def test_ws_authenticate_rejects_garbage(bad):
    assert await ws_routes._authenticate(bad) is None


def test_teardown_keeps_targets_while_other_students_remain(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(manager, "_other_students_on_scenario", lambda _sid: True)
    monkeypatch.setattr(manager.subprocess, "run", lambda cmd, **_kw: calls.append(cmd))
    monkeypatch.setattr(manager, "_COMPOSE_FILE", manager.Path(__file__))  # any existing file
    manager._teardown_scenario_targets("SC-01")
    assert calls == []


def test_other_students_check_fails_safe(monkeypatch):
    def _boom():
        raise RuntimeError("docker unavailable")

    monkeypatch.setattr(manager, "_get_client", _boom)
    assert manager._other_students_on_scenario("SC-01") is True
