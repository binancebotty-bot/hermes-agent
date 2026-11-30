"""HTTP delivery against a disposable real authority and synthetic model peer."""
import asyncio
import os
from pathlib import Path
import subprocess
import sys


def _run(tmp_path, mode):
    home, state = tmp_path / "home", tmp_path / "state"
    home.mkdir()
    state.mkdir()
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "LANG", "TZ")
           if k in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), HERMES_HOME=str(state),
               TMPDIR=str(tmp_path), TEMP=str(tmp_path), TMP=str(tmp_path),
               PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    p = subprocess.run([sys.executable, str(Path(__file__).resolve()), mode],
                       cwd=tmp_path, env=env, capture_output=True, text=True, timeout=100)
    assert p.returncode == 0, p.stdout + "\n" + p.stderr


def test_authenticated_existing_session_persists(tmp_path):
    _run(tmp_path, "accepted")


def test_missing_and_wrong_bearer_refused(tmp_path):
    _run(tmp_path, "rejected")


def test_site_key_refuses_foreign_api_session(tmp_path):
    _run(tmp_path, "foreign-api")


def test_site_key_refuses_api_model_override(tmp_path):
    _run(tmp_path, "api-override")


def test_ordinary_key_preserves_bot_chat_handoff(tmp_path):
    _run(tmp_path, "ordinary-handoff")


def test_ordinary_api_session_still_runs(tmp_path):
    _run(tmp_path, "ordinary-api")


def test_streaming_owner_credentials_and_canonical_handoff(tmp_path):
    _run(tmp_path, "streaming")


def test_site_key_without_live_owner_refused(tmp_path):
    _run(tmp_path, "absent-owner")


async def _probe(mode):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from gateway.config import Platform, PlatformConfig
    from gateway.owner_identity import host_owner_subject
    from gateway.platforms.api_server import APIServerAdapter
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionActor
    from gateway.session_local import create_local_session

    key, ordinary = "synthetic-site-owner-key-01", "synthetic-api-key-01"
    owner = host_owner_subject()
    Path(os.environ["HERMES_HOME"], ".env").write_text(
        f"API_SERVER_SITE_OWNER_KEY={key}\n"
        f"API_SERVER_SITE_OWNER_SUBJECT={owner}\n"
        f"API_SERVER_KEY={ordinary}\n", encoding="utf-8")
    os.environ.update(API_SERVER_SITE_OWNER_KEY=key,
                      API_SERVER_SITE_OWNER_SUBJECT=owner, API_SERVER_KEY=ordinary)
    runner = GatewayRunner()
    authority = await initialize_session_authority(
        runner, profile_id="default", instance_id="site-test")
    actor = SessionActor(owner, authority.profile_id,
                         frozenset({"session:create", "session:read"}), "fixture")
    ref = create_local_session(authority, actor, {
        "request_id": "existing-site-session", "cwd": os.environ["HERMES_HOME"],
        "source": "gui"}, client_local=True)
    sid, store = ref.session_id, authority.persistence
    assert store.sessions.get(sid) is not None
    adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={"key": ordinary}))
    adapter.gateway_runner = runner
    runner.adapters[Platform.API_SERVER] = adapter
    app = web.Application(middlewares=[adapter._make_profile_prefix_middleware()])
    app.router.add_post("/api/sessions", adapter._handle_create_session)
    app.router.add_post("/api/sessions/{session_id}/chat", adapter._handle_session_chat)
    app.router.add_post("/api/sessions/{session_id}/chat/stream",
                        adapter._handle_session_chat_stream)
    path, marker = f"/api/sessions/{sid}/chat", "WS_SHARED_SITE_HTTP_PERSIST"
    async with TestClient(TestServer(app)) as client:
        if mode == "absent-owner":
            # Preserve the existing durable row, but expose it through the real
            # standalone adapter storage path with no runtime owner attached.
            adapter.gateway_runner = None
            adapter._session_db = store
            assert adapter.gateway_runner is None
            session_before = store.sessions.get(sid)
            assert session_before is not None
            session_before_fields = session_before.as_session_row()
            before = await store.aio.messages.read_conversation(sid)
            assert not before
            r = await client.post(path, json={"message": marker},
                                  headers={"Authorization": "Bearer " + key})
            body = await r.text()
            assert not store.admissions.list(session_id=sid, pending_only=False)
            assert not await store.aio.messages.read_conversation(sid)
            assert not peer.requests
            assert r.status == 409, (r.status, body)
            assert (await r.json())["error"]["code"] == "profile_mismatch", body
            assert store.sessions.get(sid).as_session_row() == session_before_fields
            assert adapter.gateway_runner is None
            return
        if mode == "streaming":
            import json
            from gateway.platforms.api_server_bot_chat import bot_chat_tip
            site_headers = {"Authorization": "Bearer " + key}
            ordinary_headers = {"Authorization": "Bearer " + ordinary}
            path += "/stream"
            for headers, status in (({}, 401), ({"Authorization": "Bearer wrong-token"}, 401),
                                    (ordinary_headers, 403)):
                r = await client.post(path, json={"message": marker}, headers=headers)
                assert r.status == status, await r.text()
            api_sid = "api-stream-foreign"
            r = await client.post("/api/sessions", json={"id": api_sid},
                                  headers=ordinary_headers)
            assert r.status == 201, await r.text()
            before = store.sessions.get(api_sid)
            assert before.source == "api_server"
            r = await client.post(f"/api/sessions/{api_sid}/chat/stream",
                                  json={"message": marker, "model": "unapproved-model",
                                        "require_model_lock": True}, headers=site_headers)
            assert r.status == 403, await r.text()
            assert store.sessions.get(api_sid).model_config == before.model_config
            assert not store.admissions.list(session_id=api_sid, pending_only=False)
            assert not await store.aio.messages.read_conversation(api_sid)
            assert not store.admissions.list(session_id=sid, pending_only=False)
            assert not await store.aio.messages.read_conversation(sid)
            r = await client.post("/api/sessions", json={"title": "Bot Chat",
                                  "source": "api_server"}, headers=ordinary_headers)
            assert r.status == 201, await r.text()
            bot_sid = (await r.json())["session"]["id"]
            assert bot_sid != sid
            assert store.sessions.get(bot_sid).source != "api_server"
            assert bot_chat_tip(authority, bot_sid)["id"] == bot_sid
            r = await client.post(f"/api/sessions/{bot_sid}/chat/stream",
                                  json={"message": marker}, headers=ordinary_headers)
            assert r.status == 200, await r.text()
            assert r.content_type == "text/event-stream"
            wire = await r.text()
            completed = [json.loads(line[6:]) for frame in wire.split("\n\n")
                         if "event: assistant.completed" in frame
                         for line in frame.splitlines() if line.startswith("data: ")]
            assert len(completed) == 1, wire
            assert completed[0]["delivery_id"]
            assert "LOCAL_ACK_WS_SHARED" in completed[0]["content"]
            assert "event: run.completed" in wire and "event: done" in wire
            rows = [m.as_openai_message() for m in
                    await store.aio.messages.read_conversation(bot_sid)]
            assert sum(m["role"] == "user" and marker in str(m.get("content"))
                       for m in rows) == 1
            assert sum(m["role"] == "assistant" and "LOCAL_ACK_WS_SHARED" in
                       str(m.get("content")) for m in rows) == 1
            assert len(store.admissions.list(session_id=bot_sid, pending_only=False)) == 1
            assert not store.admissions.list(session_id=sid, pending_only=False)
            # Continue into the existing Site-owner persistence assertions,
            # now using the streaming URL and a different target session.
        if mode == "ordinary-handoff":
            from gateway.platforms.api_server_bot_chat import bot_chat_tip
            headers = {"Authorization": "Bearer " + ordinary}
            r = await client.post("/api/sessions", json={"title": "Bot Chat",
                                  "source": "api_server"}, headers=headers)
            assert r.status == 201, await r.text()
            bot_sid = (await r.json())["session"]["id"]
            assert bot_sid != sid
            assert store.sessions.get(bot_sid).source != "api_server"
            assert bot_chat_tip(authority, bot_sid)["id"] == bot_sid
            r = await client.post(f"/api/sessions/{bot_sid}/chat",
                                  json={"message": marker}, headers=headers)
            assert r.status == 200, await r.text()
            result = await r.json()
            assert result["object"] == "hermes.session.chat.completion"
            assert result["session_id"] == bot_sid
            assert result["delivery_id"]
            assert "LOCAL_ACK_WS_SHARED" in result["message"]["content"]
            rows = [m.as_openai_message() for m in
                    await store.aio.messages.read_conversation(bot_sid)]
            assert sum(m["role"] == "user" and marker in str(m.get("content"))
                       for m in rows) == 1
            assert sum(m["role"] == "assistant" and "LOCAL_ACK_WS_SHARED" in
                       str(m.get("content")) for m in rows) == 1
            assert len(store.admissions.list(session_id=bot_sid, pending_only=False)) == 1
            assert not store.admissions.list(session_id=sid, pending_only=False)
            return
        if mode in ("foreign-api", "api-override", "ordinary-api"):
            api_sid = "api-foreign-site-fixture"
            r = await client.post("/api/sessions", json={"id": api_sid},
                                  headers={"Authorization": "Bearer " + ordinary})
            assert r.status == 201, await r.text()
            before = store.sessions.get(api_sid)
            assert before is not None and before.source == "api_server"
            body = {"message": marker}
            if mode == "api-override":
                body.update(model="unapproved-model", require_model_lock=True)
            r = await client.post(f"/api/sessions/{api_sid}/chat", json=body,
                                  headers={"Authorization": "Bearer " + (
                                      ordinary if mode == "ordinary-api" else key)})
            if mode == "ordinary-api":
                assert r.status == 200, await r.text()
                assert (await r.json())["object"] == "hermes.session.chat.completion"
            else:
                assert r.status == 403, await r.text()
                assert store.sessions.get(api_sid).model_config == before.model_config
                assert not store.admissions.list(session_id=api_sid, pending_only=False)
                assert not await store.aio.messages.read_conversation(api_sid)
            return
        if mode == "rejected":
            for headers in ({}, {"Authorization": "Bearer wrong-token"}):
                r = await client.post(path, json={"message": marker}, headers=headers)
                assert r.status == 401, await r.text()
            assert not store.admissions.list(session_id=sid, pending_only=False)
            return
        r = await client.post(path, json={"message": marker},
                              headers={"Authorization": "Bearer " + key,
                                       "Idempotency-Key": "site-test-send"})
        assert r.status in (200, 202), await r.text()
        async with asyncio.timeout(45):
            while True:
                rows = [m.as_openai_message() for m in
                        await store.aio.messages.read_conversation(sid)]
                if (any(m["role"] == "user" and marker in str(m.get("content")) for m in rows)
                        and any(m["role"] == "assistant" and "LOCAL_ACK_WS_SHARED" in
                                str(m.get("content")) for m in rows)):
                    break
                await asyncio.sleep(0.1)
        assert len(store.admissions.list(session_id=sid, pending_only=False)) == 1


if __name__ == "__main__":
    from http.server import ThreadingHTTPServer
    import threading
    import traceback
    sys.path.insert(0, str(Path(__file__).parent / "fixtures"))
    from shared_authority_peer import ModelPeer
    peer = ThreadingHTTPServer(("127.0.0.1", 0), ModelPeer)
    peer.requests, peer.metadata_requests = [], []
    peer.blocked, peer.release = threading.Event(), threading.Event()
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{peer.server_port}/v1"
    os.environ.update(OPENAI_API_KEY="explicit-loopback-fixture", OPENAI_BASE_URL=url)
    Path(os.environ["HERMES_HOME"], "config.yaml").write_text(
        f"model:\n  default: local-wire-stub\n  provider: custom\n  base_url: {url}\n"
        "auxiliary:\n  title_generation:\n    enabled: false\n"
        f"terminal:\n  cwd: {os.environ['HERMES_HOME']}\n", encoding="utf-8")
    status = 0
    try:
        asyncio.run(_probe(sys.argv[1]))
    except BaseException:
        traceback.print_exc()
        status = 1
    finally:
        peer.shutdown()
        peer.server_close()
        sys.stdout.flush()
        sys.stderr.flush()
    os._exit(status)
