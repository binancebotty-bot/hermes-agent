"""Owner-scoped Site actor: RED contract tests for the authority boundary."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform
from gateway.session_authority import SessionAuthority, AuthorityRefusal
from gateway.session_contract import SessionActor, SessionRef, Submission


@pytest.fixture
def authority(monkeypatch):
    from gateway import owner_identity, session_authorities
    from gateway import session_history_mount, session_retirement
    monkeypatch.setattr(session_authorities, "require_serving", lambda _: None)
    monkeypatch.setattr(session_history_mount, "is_history_mount", lambda _: False)
    monkeypatch.setattr(session_retirement, "touch_restored", lambda *_: None)
    monkeypatch.setattr(owner_identity, "host_owner_subject", lambda: "owner")
    monkeypatch.setattr(owner_identity, "same_owner", lambda a, b: a == b)
    authority = SessionAuthority.__new__(SessionAuthority)
    authority.profile_id = "default"
    authority.sessions = {
        "owned": SimpleNamespace(source=SimpleNamespace(
            platform=Platform.LOCAL, user_id="owner")),
        "foreign": SimpleNamespace(source=SimpleNamespace(
            platform=Platform.LOCAL, user_id="other")),
    }
    return authority


def site_actor(subject="owner"):
    return SessionActor(subject, "default", frozenset({"session:submit"}),
                        "site", owner_bound_site=True)


def test_site_owner_allowed(authority):
    authority.authorize(site_actor(), SessionRef("default", "owned"),
                        "session:submit")


def test_site_nonowner_refused(authority):
    with pytest.raises(AuthorityRefusal):
        authority.authorize(site_actor("other"), SessionRef("default", "foreign"),
                            "session:submit")


def test_site_foreign_session_refused(authority):
    with pytest.raises(AuthorityRefusal):
        authority.authorize(site_actor(), SessionRef("default", "foreign"),
                            "session:submit")


def test_site_submit_once(authority, monkeypatch):
    async def run():
        authority.sessions["owned"].mutation_lock = asyncio.Lock()
        submit = AsyncMock(return_value="receipt")
        monkeypatch.setattr(authority, "_submit", submit)
        result = await authority.submit(site_actor(), Submission(
            "request-1", SessionRef("default", "owned"), {"text": "hello"}, "queue"))
        assert result == "receipt"
        submit.assert_awaited_once()
    asyncio.run(run())
