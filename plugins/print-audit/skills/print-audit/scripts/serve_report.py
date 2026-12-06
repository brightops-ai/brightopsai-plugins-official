#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Localhost-only HTTP server for interactive 3D print-audit reports.

Serves the offline Three.js viewer (`../viewer/`), report JSON (`/api/report`),
binary STL meshes (`/api/mesh/<id>`), and persists user-selected fix plans via
`POST /api/export-plan` -> `<report-dir>/selected_fixes.json`.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

MESH_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")
MAX_POST_BYTES = 262_144
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _viewer_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "viewer"


def make_handler(report_dir: Path, viewer_root: Path) -> type[BaseHTTPRequestHandler]:
    resolved_report_dir = report_dir.resolve()
    resolved_viewer_dir = viewer_root.resolve()

    class PrintAuditHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep server output quiet during automated tests and interactive sessions
            return

        def _send_bytes(self, status: int, content_type: str, payload: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(payload)

        def _send_json(self, status: int, obj: Any) -> None:
            raw = json.dumps(obj, indent=2).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", raw)

        def _bound_port(self) -> int:
            return int(self.server.server_address[1])

        def _allowed_hosts(self) -> set[str]:
            port = self._bound_port()
            hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
            if port == 80:
                hosts.update({"127.0.0.1", "localhost", "[::1]"})
            return hosts

        def _allowed_origins(self) -> set[str]:
            port = self._bound_port()
            origins = {
                f"http://127.0.0.1:{port}",
                f"http://localhost:{port}",
                f"http://[::1]:{port}",
            }
            if port == 80:
                origins.update({"http://127.0.0.1", "http://localhost", "http://[::1]"})
            return origins

        def _validate_request_security(self) -> bool:
            raw_host = (self.headers.get("Host") or "").strip().lower()
            if raw_host not in self._allowed_hosts():
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"error": "Forbidden Host header (loopback Host and bound port required)"},
                )
                return False

            raw_origin = self.headers.get("Origin")
            if raw_origin is not None and raw_origin.strip().lower() not in self._allowed_origins():
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"error": "Forbidden Origin header (same-origin loopback required)"},
                )
                return False

            sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_site and sec_site not in ("same-origin", "none"):
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"error": "Cross-site requests are not permitted"},
                )
                return False

            return True

        def do_GET(self) -> None:  # noqa: N802
            if not self._validate_request_security():
                return
            parsed = urlparse(self.path)
            route = parsed.path

            if route == "/favicon.ico":
                self.send_response(HTTPStatus.NO_CONTENT)
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "max-age=86400")
                self.end_headers()
                return

            if route in ("/", "/index.html"):
                target = resolved_viewer_dir / "index.html"
                if not target.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Viewer index.html missing"})
                    return
                html = target.read_text(encoding="utf-8").replace("<!-- PRINT_AUDIT_HEAD_INJECT -->", "")
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html.encode("utf-8"))
                return

            if route == "/styles.css":
                target = resolved_viewer_dir / "styles.css"
                if not target.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "styles.css missing"})
                    return
                self._send_bytes(HTTPStatus.OK, "text/css; charset=utf-8", target.read_bytes())
                return

            if route == "/app.js":
                target = resolved_viewer_dir / "app.js"
                if not target.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "app.js missing"})
                    return
                self._send_bytes(HTTPStatus.OK, "application/javascript; charset=utf-8", target.read_bytes())
                return

            if route == "/vendor/three-bundle.min.js":
                target = resolved_viewer_dir / "vendor" / "three-bundle.min.js"
                if not target.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "three-bundle.min.js missing"})
                    return
                self._send_bytes(HTTPStatus.OK, "application/javascript; charset=utf-8", target.read_bytes())
                return

            if route == "/api/report":
                audit_file = resolved_report_dir / "audit.json"
                if not audit_file.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "audit.json not found in report directory"})
                    return
                self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", audit_file.read_bytes())
                return

            if route.startswith("/api/mesh/"):
                mesh_id = route[len("/api/mesh/") :]
                if mesh_id.endswith(".stl"):
                    mesh_id = mesh_id[:-4]
                if not MESH_ID_RE.fullmatch(mesh_id):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid mesh id"})
                    return
                mesh_path = (resolved_report_dir / "meshes" / f"{mesh_id}.stl").resolve()
                if mesh_path.parent != (resolved_report_dir / "meshes") or not mesh_path.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Mesh '{mesh_id}' not found"})
                    return
                self._send_bytes(HTTPStatus.OK, "application/octet-stream", mesh_path.read_bytes())
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {route}"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._validate_request_security():
                return
            parsed = urlparse(self.path)
            if parsed.path != "/api/export-plan":
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown POST route: {parsed.path}"})
                return

            raw_ctype = self.headers.get("Content-Type") or ""
            media_type = raw_ctype.split(";", 1)[0].strip().lower()
            if media_type != "application/json":
                self._send_json(
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                    {"error": "Content-Type must be application/json"},
                )
                return

            try:
                content_len = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length"})
                return

            if content_len <= 0 or content_len > MAX_POST_BYTES:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Payload size out of bounds"})
                return

            raw_body = self.rfile.read(content_len)
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON body"})
                return

            if not isinstance(payload, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Expected JSON object"})
                return

            selected = payload.get("selected_ids", [])
            if not isinstance(selected, list) or not all(isinstance(x, str) for x in selected):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "selected_ids must be a list of strings"})
                return

            out_plan = {
                "schema_version": "0.1.0",
                "selected_ids": selected,
                "selected_recommendations": payload.get("selected_recommendations", []),
                "combined_deltas": payload.get("combined_deltas", {}),
                "action_prompt": str(payload.get("action_prompt", "")),
            }
            dest = resolved_report_dir / "selected_fixes.json"
            dest.write_text(json.dumps(out_plan, indent=2) + "\n", encoding="utf-8")
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "saved_file": "selected_fixes.json",
                    "selected_count": len(selected),
                },
            )

    return PrintAuditHandler


def create_report_server(
    report_dir: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> tuple[ThreadingHTTPServer, int]:
    """Create a bound ThreadingHTTPServer on loopback only and return `(server, bound_port)`."""
    if host not in LOOPBACK_HOSTS:
        raise ValueError(
            f"WARNING: host '{host}' is not loopback; refusing to expose local 3D viewer on the network."
        )
    handler_cls = make_handler(report_dir=report_dir, viewer_root=_viewer_dir())
    server = ThreadingHTTPServer((host, port), handler_cls)
    bound_port = int(server.server_address[1])
    return server, bound_port


def serve_directory(report_dir: Path, host: str = "127.0.0.1", port: int = 8765) -> None:
    """Start blocking HTTP viewer server until Ctrl+C."""
    server, bound_port = create_report_server(report_dir=report_dir, host=host, port=port)
    sys.stderr.write(f"Print Audit 3D Viewer running at http://127.0.0.1:{bound_port}/\n")
    sys.stderr.write("Press Ctrl+C to stop.\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Serve a print-audit report directory on http://127.0.0.1:<port>."
    )
    parser.add_argument("report_dir", help="Directory containing audit.json and meshes/*.stl")
    parser.add_argument("--port", type=int, default=8765, help="Loopback TCP port (default: 8765)")
    args = parser.parse_args(argv)
    rdir = Path(args.report_dir)
    if not (rdir / "audit.json").is_file():
        sys.stderr.write(f"Error: '{rdir}/audit.json' not found.\n")
        return 1
    serve_directory(rdir, host="127.0.0.1", port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
