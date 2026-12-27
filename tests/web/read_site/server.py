"""Threaded HTTP server for the fixture corpus, with a request log.

Run directly it prints its base URL and serves until stdin closes, which is how the
benchmark and the network-namespace check use it from another process.
"""

from __future__ import annotations

import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from .pages import BY_PATH, EXTRA
except ImportError:  # run as a script
    from pages import BY_PATH, EXTRA  # type: ignore[no-redef]


class ReadSite:
    """``with ReadSite() as site: site.url("/s/article")``; ``site.hits(path)`` counts GETs."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0, extra: dict | None = None) -> None:
        self.log: list[str] = []
        self.headers: list[dict[str, str]] = []
        self.extra = {**EXTRA, **(extra or {})}
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                path = urllib.parse.urlsplit(self.path).path
                site.log.append(self.path)
                site.headers.append(dict(self.headers.items()))
                page = BY_PATH.get(path) or site.extra.get(path)
                time.sleep(page.delay if page else 0)
                status = page.status if page else 404
                body = (page.body if page else "missing").encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", page.ctype if page else "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    for key, value in (page.headers if page else {}).items():
                        self.send_header(key, value)
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass  # the reader hung up: that is its right

            def log_message(self, *_args: object) -> None:
                pass

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address) -> None:  # noqa: ANN001
                pass

        self._server = Server((host, port), Handler)
        self.host = host
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "ReadSite":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def url(self, path: str) -> str:
        return f"http://{self.host}:{self.port}{path}"

    def hits(self, path: str) -> int:
        return sum(1 for entry in self.log if urllib.parse.urlsplit(entry).path == path)


if __name__ == "__main__":
    bind = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"
    with ReadSite(bind, int(sys.argv[2]) if len(sys.argv) > 2 else 0) as served:
        print(served.url(""), flush=True)
        sys.stdin.read()
