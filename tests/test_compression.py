"""gzip on whole bodies, never on streams; the built frontend cached by hash.

The frontend was 1 MB of JS and CSS sent uncompressed with no-store on every
load, the phone's over Tailscale included. Compression must not hold back a
stream: the session SSE and the rebuild and update logs are read as they come.
"""
import asyncio
import gzip
import json

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from backend import api

GZ = {"Accept-Encoding": "gzip"}


def _mini_app(release: asyncio.Event | None = None):
    """The production middleware behind a BaseHTTPMiddleware, as auth and audit are."""
    async def big(request):
        return JSONResponse({"rows": ["x" * 40] * 100})

    async def small(request):
        return JSONResponse({"ok": True})

    async def log(request):
        async def lines():
            yield "step one\n"
            if release is not None:
                await release.wait()
            yield "step two\n"
        return StreamingResponse(lines(), media_type="text/plain")

    async def sse(request):
        async def events():
            yield "data: {}\n\n"
        return StreamingResponse(events(), media_type="text/event-stream")

    async def passthrough(request, call_next):
        return await call_next(request)

    app = Starlette(routes=[Route("/big", big), Route("/small", small),
                            Route("/log", log), Route("/sse", sse)])
    app.add_middleware(BaseHTTPMiddleware, dispatch=passthrough)
    app.add_middleware(api._WholeBodyGZip, minimum_size=1000, compresslevel=6)
    return app


class TestWholeBodyGZip:
    def test_large_json_is_gzipped(self):
        r = TestClient(_mini_app()).get("/big", headers=GZ)
        assert r.headers["content-encoding"] == "gzip"
        assert len(r.json()["rows"]) == 100

    def test_small_json_is_not(self):
        # BaseHTTPMiddleware re-sends bodies as streams, which skipped
        # Starlette's own minimum_size: a 400-byte answer came back gzipped.
        r = TestClient(_mini_app()).get("/small", headers=GZ)
        assert "content-encoding" not in r.headers
        assert r.json() == {"ok": True}

    def test_client_without_gzip_gets_plain(self):
        r = TestClient(_mini_app()).get("/big", headers={"Accept-Encoding": "identity"})
        assert "content-encoding" not in r.headers

    @pytest.mark.parametrize("path", ["/log", "/sse"])
    def test_streams_are_not_compressed(self, path):
        r = TestClient(_mini_app()).get(path, headers=GZ)
        assert "content-encoding" not in r.headers

    def test_a_stream_is_not_held_back(self):
        """The first log line reaches the client before the stream ends."""
        async def run():
            release = asyncio.Event()
            app = _mini_app(release)
            sent = []
            first_line = asyncio.Event()

            async def send(message):
                sent.append(message)
                if message["type"] == "http.response.body" and b"step one" in message.get("body", b""):
                    first_line.set()

            async def receive():
                await asyncio.sleep(3600)
                return {"type": "http.disconnect"}

            scope = {"type": "http", "method": "GET", "path": "/log", "raw_path": b"/log",
                     "query_string": b"", "headers": [(b"accept-encoding", b"gzip")],
                     "scheme": "http", "server": ("127.0.0.1", 80), "client": ("127.0.0.1", 1),
                     "http_version": "1.1", "root_path": ""}
            task = asyncio.create_task(app(scope, receive, send))
            await asyncio.wait_for(first_line.wait(), 2)   # while the stream is still open
            release.set()
            await asyncio.wait_for(task, 2)
            body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
            assert body == b"step one\nstep two\n"

        asyncio.run(run())


class TestSessionStreamRoute:
    def test_sse_route_goes_out_uncompressed(self, monkeypatch):
        chunk = {"index": 0, "text": "hello " * 400, "done": True}
        monkeypatch.setattr(api.acp_observer, "get_stream_chunks",
                            lambda sid, after=-1: ([chunk], True))
        client = TestClient(api.app, client=("127.0.0.1", 45678))
        r = client.get("/api/sessions/abc/stream", headers=GZ)
        assert r.headers["content-type"].startswith("text/event-stream")
        assert "content-encoding" not in r.headers
        assert json.loads(r.text.split("data: ", 1)[1]) == chunk


class TestServeFrontend:
    @pytest.fixture
    def dist(self, tmp_path, monkeypatch):
        (tmp_path / "assets").mkdir()
        (tmp_path / "index.html").write_text(
            '<script src="/app/assets/index-abc123.js"></script>' + " " * 50)
        (tmp_path / "assets" / "index-abc123.js").write_text("console.log('quarterdeck');\n" * 400)
        (tmp_path / "icon-32.png").write_bytes(b"\x89PNG" + b"\0" * 64)
        (tmp_path.parent / "secret.txt").write_text("outside dist")
        monkeypatch.setattr(api, "frontend_dist", tmp_path)
        return tmp_path

    @pytest.fixture
    def client(self):
        return TestClient(api.app, client=("127.0.0.1", 45678))

    def test_hashed_assets_are_cached_for_good_and_gzipped(self, dist, client):
        r = client.get("/app/assets/index-abc123.js", headers=GZ)
        assert r.status_code == 200
        assert r.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert r.headers["content-encoding"] == "gzip"
        # Starlette 1.10's CORS middleware also adds "Origin" to every response.
        vary = [v.strip() for v in r.headers["vary"].split(",")]
        assert "Accept-Encoding" in vary
        assert r.text == (dist / "assets" / "index-abc123.js").read_text()

    def test_compressed_once_per_build(self, dist, client, monkeypatch):
        calls = []
        real = gzip.compress
        monkeypatch.setattr(api.gzip, "compress", lambda b, lvl=9: calls.append(1) or real(b, lvl))
        monkeypatch.setattr(api, "_frontend_gzip", api.LruCache(maxsize=32))
        for _ in range(3):
            client.get("/app/assets/index-abc123.js", headers=GZ)
        assert len(calls) == 1

    def test_index_is_never_cached(self, dist, client):
        for path in ("/app/", "/app/some/client/route"):
            r = client.get(path, headers=GZ)
            assert r.headers["cache-control"].startswith("no-store")
            assert "index-abc123.js" in r.text

    def test_unhashed_files_stay_no_store(self, dist, client):
        r = client.get("/app/icon-32.png", headers=GZ)
        assert r.headers["cache-control"].startswith("no-store")
        assert "content-encoding" not in r.headers

    def test_plain_client_gets_plain_bytes(self, dist, client):
        r = client.get("/app/assets/index-abc123.js", headers={"Accept-Encoding": "identity"})
        assert "content-encoding" not in r.headers
        assert r.headers["cache-control"].endswith("immutable")

    @pytest.mark.parametrize("path", ["/app/..%2Fsecret.txt", "/app/assets/..%2F..%2Fsecret.txt",
                                      "/app/%2E%2E/secret.txt"])
    def test_nothing_outside_dist_is_served(self, dist, client, path):
        r = client.get(path)
        assert "outside dist" not in r.text
        assert "index-abc123.js" in r.text
