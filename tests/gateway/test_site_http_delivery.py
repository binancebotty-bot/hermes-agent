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


async def _probe(mode):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from gateway.config import PlatformConfig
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
    app = web.Application(middlewares=[adapter._make_profile_prefix_middleware()])
    app.router.add_post("/api/sessions/{session_id}/chat", adapter._handle_session_chat)
    path, marker = f"/api/sessions/{sid}/chat", "WS_SHARED_SITE_HTTP_PERSIST"
    async with TestClient(TestServer(app)) as client:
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
