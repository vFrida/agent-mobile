#!/usr/bin/env python3
"""Comagic Mobile web bridge.

Runs a long-lived `comagic web` server and exposes the same HTTP/SSE API as
`agents/comagic.py`, but keeps the server alive so interactive permission
requests (allow / deny) work end to end.

Only Python 3 standard library is required.
"""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from comagic import (
    COMAGIC_BIN,
    DEFAULT_PASSWORD,
    DEFAULT_USERNAME,
    VERSION,
    lan_ip,
    list_models,
    log,
    pick_default_agent,
    pick_default_model,
)

TYPE = "comagic"


class EventHub:
    """Fan out translated SSE events to every connected client."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.subscribers: set[queue.Queue[str]] = set()
        self.counter = 0

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=500)
        with self.lock:
            self.subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self.lock:
            self.subscribers.discard(q)

    def publish(self, event_type: str, properties: dict) -> None:
        with self.lock:
            self.counter += 1
            event = {
                "id": f"evt_{self.counter}",
                "type": event_type,
                "properties": properties,
            }
            subscribers = list(self.subscribers)
        payload = json.dumps(event, ensure_ascii=False)
        for q in subscribers:
            try:
                q.put_nowait(payload)
            except queue.Full:
                pass


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def basic_auth(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    return f"Basic {token}"


class WebServer:
    def __init__(self, host: str, port: int, directory: str, username: str, password: str):
        self.directory = directory
        self.username = username
        self.password = password
        self.hub = EventHub()
        self.sessions: dict[str, str] = {}
        self.sessions_lock = threading.Lock()
        self.internal_port = free_port()
        self.proc: subprocess.Popen | None = None
        self.pumps: set[str] = set()
        self.pumps_lock = threading.Lock()

        handler = type(
            "BoundHandler",
            (Handler,),
            {
                "web": self,
                "username": username,
                "password": password,
                "protocol_version": "HTTP/1.1",
            },
        )
        self.httpd = ThreadingHTTPServer((host, port), handler)
        self.httpd.daemon_threads = True

    # ---------- child ----------

    def start_child(self) -> None:
        env = {
            **os.environ,
            "OPENCODE_SERVER_USERNAME": self.username,
            "OPENCODE_SERVER_PASSWORD": self.password,
            "PYTHONUNBUFFERED": "1",
        }
        cmd = [
            COMAGIC_BIN,
            "web",
            "--hostname",
            "127.0.0.1",
            "--port",
            str(self.internal_port),
        ]
        log(f"starting: {' '.join(cmd)}")
        self.proc = subprocess.Popen(
            cmd,
            cwd=self.directory,
            env=env,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )

    def wait_ready(self, timeout: float = 90) -> None:
        deadline = time.time() + timeout
        url = f"http://127.0.0.1:{self.internal_port}/global/health"
        req_headers = {"Authorization": basic_auth(self.username, self.password)}
        while time.time() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                raise RuntimeError(f"comagic web exited with {self.proc.returncode}")
            try:
                req = urllib.request.Request(url, headers=req_headers)
                with urllib.request.urlopen(req, timeout=2) as response:
                    if response.status == 200:
                        return
            except Exception:
                pass
            time.sleep(0.5)
        raise RuntimeError("comagic web did not become ready in time")

    def stop_child(self) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
        except Exception:
            self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except Exception:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except Exception:
                pass

    # ---------- upstream ----------

    def upstream(self, method: str, path: str, body: bytes | None = None, timeout: float = 600):
        url = f"http://127.0.0.1:{self.internal_port}{path}"
        req = urllib.request.Request(
            url,
            data=body,
            method=method,
            headers={
                "Authorization": basic_auth(self.username, self.password),
                "Content-Type": "application/json",
            },
        )
        return urllib.request.urlopen(req, timeout=timeout)

    def remember_session(self, session_id: str, directory: str) -> None:
        if not session_id or not directory:
            return
        with self.sessions_lock:
            self.sessions[session_id] = directory
        self.ensure_pump(directory)

    def session_directory(self, session_id: str) -> str:
        with self.sessions_lock:
            return self.sessions.get(session_id) or self.directory

    def reply_permission(self, session_id: str, request_id: str, reply: str) -> int:
        directory = self.session_directory(session_id)
        path = (
            f"/permission/{urllib.parse.quote(request_id)}/reply"
            f"?directory={urllib.parse.quote(directory)}"
        )
        body = json.dumps({"reply": reply}).encode()
        with self.upstream("POST", path, body, timeout=30) as response:
            response.read()
            return response.status

    # ---------- event translation ----------

    def run_event_pump(self, directory: str) -> None:
        # Session events are scoped by project directory, so one stream per
        # directory is needed; the app filters events by sessionID.
        query = urllib.parse.quote(directory)
        url = f"http://127.0.0.1:{self.internal_port}/event?directory={query}"
        req = urllib.request.Request(
            url, headers={"Authorization": basic_auth(self.username, self.password)}
        )
        last_text: dict[str, str] = {}
        user_messages: set[str] = set()
        tool_status: dict[str, str] = {}
        while True:
            try:
                with urllib.request.urlopen(req, timeout=600) as response:
                    for raw in response:
                        line = raw.decode("utf-8", "replace").strip()
                        if not line.startswith("data:"):
                            continue
                        try:
                            event = json.loads(line[5:].strip())
                        except Exception:
                            continue
                        self.translate(event, last_text, user_messages, tool_status)
            except Exception as error:
                log(f"event stream {directory}: {error}")
                time.sleep(1)

    def ensure_pump(self, directory: str) -> None:
        if not directory:
            return
        with self.pumps_lock:
            if directory in self.pumps:
                return
            self.pumps.add(directory)
        threading.Thread(target=self.run_event_pump, args=(directory,), daemon=True).start()
        log(f"event pump: {directory}")

    def translate(self, event: dict, last_text: dict, user_messages: set, tool_status: dict) -> None:
        kind = event.get("type")
        props = event.get("properties") or {}
        session_id = props.get("sessionID")

        if kind == "message.updated":
            info = props.get("info") or {}
            if info.get("role") == "user" and info.get("id"):
                user_messages.add(str(info["id"]))
            return

        if kind in ("message.part.delta", "message.text.delta"):
            delta = props.get("delta") or (props.get("part") or {}).get("text") or ""
            part_id = str(props.get("partID") or (props.get("part") or {}).get("id") or "")
            if delta and session_id:
                if part_id:
                    last_text[part_id] = last_text.get(part_id, "") + delta
                self.hub.publish("session.text.delta", {"sessionID": session_id, "delta": delta})
            return

        if kind == "message.part.updated":
            part = props.get("part") or {}
            part_type = part.get("type")
            if part_type == "text" and session_id:
                message_id = str(part.get("messageID") or "")
                if message_id in user_messages:
                    return
                part_id = str(part.get("id") or "")
                text = str(part.get("text") or "")
                previous = last_text.get(part_id, "")
                if text == previous:
                    return
                delta = text[len(previous):] if text.startswith(previous) else text
                last_text[part_id] = text
                if delta:
                    self.hub.publish("session.text.delta", {"sessionID": session_id, "delta": delta})
                return
            if part_type == "tool" and session_id:
                state = part.get("state") or {}
                status = str(state.get("status") or "")
                call_id = str(part.get("callID") or state.get("id") or "")
                key = call_id or str(part.get("id") or "")
                if key and tool_status.get(key) == status:
                    return
                if key:
                    tool_status[key] = status
                payload = {
                    "sessionID": session_id,
                    "toolName": part.get("tool") or "tool",
                    "toolID": call_id,
                    "title": str(state.get("title") or ""),
                    "output": "" if state.get("output") is None else str(state.get("output"))[:4000],
                }
                if status == "error":
                    payload["message"] = str(state.get("error") or "工具执行失败")
                    self.hub.publish("session.tool.failed", payload)
                else:
                    self.hub.publish("session.tool.called", payload)
                return

        if kind == "session.status":
            status = props.get("status") or {}
            if status.get("type") == "idle" and session_id:
                self.hub.publish("session.idle", {"sessionID": session_id})
            return

        if kind == "session.error" and session_id:
            error = props.get("error") or {}
            message = error.get("message") if isinstance(error, dict) else str(error)
            self.hub.publish("session.error", {"sessionID": session_id, "message": message or "agent 出错"})
            return

        if kind == "permission.asked":
            # The app understands this event shape as-is.
            self.hub.publish("permission.asked", props)
            return


class Handler(BaseHTTPRequestHandler):
    web: WebServer
    username = DEFAULT_USERNAME
    password = DEFAULT_PASSWORD

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        log("%s - %s" % (self.address_string(), format % args))

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(header[6:]).decode("utf-8", "replace")
            user, _, password = raw.partition(":")
        except Exception:
            return False
        return hmac.compare_digest(user, self.username) and hmac.compare_digest(password, self.password)

    def _send_json(self, status: int, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, status: int = 204) -> None:
        self.send_response(status)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_body(self) -> bytes | None:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length > 0 else None

    def _path(self) -> tuple[str, list[str], str]:
        parsed = urllib.parse.urlsplit(self.path)
        parts = [urllib.parse.unquote(p) for p in parsed.path.split("/") if p]
        return parsed.path, parts, parsed.query

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        if not self._authorized():
            self._send_json(401, {"error": "unauthorized"})
            return
        path, _, query = self._path()
        if path.rstrip("/") == "/event":
            self._stream_events()
            return
        self._proxy("GET", query)

    def do_POST(self) -> None:
        if not self._authorized():
            self._send_json(401, {"error": "unauthorized"})
            return
        path, parts, _ = self._path()

        if path.rstrip("/") == "/api/session":
            body = self._read_body()
            self._create_session(body)
            return

        if len(parts) >= 6 and parts[0] == "api" and parts[1] == "session" and parts[3] == "permission" and parts[-1] == "reply":
            body = self._read_body()
            try:
                payload = json.loads(body or b"{}")
            except Exception:
                payload = {}
            try:
                self.web.reply_permission(parts[2], parts[4], str(payload.get("reply") or "reject"))
            except Exception as error:
                self._send_json(502, {"error": str(error)})
                return
            self._send_empty()
            return

        self._proxy("POST", "")

    def do_DELETE(self) -> None:
        if not self._authorized():
            self._send_json(401, {"error": "unauthorized"})
            return
        self._proxy("DELETE", "")

    # ---------- helpers ----------

    def _create_session(self, body: bytes | None) -> None:
        try:
            payload = json.loads(body or b"{}")
        except Exception:
            payload = {}
        directory = ((payload.get("location") or {}).get("directory")) or self.web.directory
        try:
            with self.web.upstream("POST", "/api/session", body, timeout=60) as response:
                raw = response.read()
                status = response.status
        except Exception as error:
            self._send_json(502, {"error": f"upstream failed: {error}"})
            return
        try:
            data = json.loads(raw)
            session_id = (data.get("data") or {}).get("id")
            self.web.remember_session(str(session_id or ""), directory)
        except Exception:
            pass
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(raw)

    def _proxy(self, method: str, query: str) -> None:
        body = self._read_body() if method in ("POST", "PUT", "PATCH") else None
        path = self.path
        headers: dict[str, str] = {}
        try:
            with self.web.upstream(method, path, body, timeout=600) as response:
                raw = response.read()
                status = response.status
                content_type = response.headers.get("Content-Type") or "application/json; charset=utf-8"
                headers = dict(response.headers)
        except urllib.error.HTTPError as error:
            raw = error.read()
            status = error.code
            content_type = error.headers.get("Content-Type") or "application/json; charset=utf-8"
            headers = dict(error.headers)
        except Exception as error:
            self._send_json(502, {"error": f"upstream failed: {error}"})
            return

        # Track session -> directory for permission replies.
        if method == "GET" and path.split("?")[0].rstrip("/") == "/api/session":
            try:
                for item in (json.loads(raw).get("data") or []):
                    self.web.remember_session(str(item.get("id") or ""), str(item.get("directory") or ""))
            except Exception:
                pass

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        for name in ("X-History-Has-More",):
            value = headers.get(name)
            if value:
                self.send_header(name, value)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if raw:
            self.wfile.write(raw)

    def _stream_events(self) -> None:
        q = self.web.hub.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.close_connection = True
            self.wfile.flush()
            while True:
                try:
                    payload = q.get(timeout=20)
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.web.hub.unsubscribe(q)


def start_registry_reporter(
    registry_url: str,
    registry_username: str,
    registry_password: str,
    server_url: str,
    username: str,
    password: str,
    directory: str,
    name: str,
) -> None:
    base = registry_url.rstrip("/")
    token = base64.b64encode(f"{registry_username}:{registry_password}".encode()).decode()
    state: dict[str, str | None] = {"id": None}

    def defaults() -> dict:
        try:
            models = list_models()
        except Exception as error:
            log(f"registry: 获取模型列表失败: {error}")
            models = []
        return {"defaultAgent": pick_default_agent(), "defaultModel": pick_default_model(models)}

    def call(method: str, path: str, payload: dict | None = None) -> tuple[int, bytes]:
        request = urllib.request.Request(
            base + path,
            method=method,
            data=json.dumps(payload).encode("utf-8") if payload is not None else None,
            headers={"Authorization": f"Basic {token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read()

    def register() -> None:
        _, raw = call(
            "POST",
            "/api/register",
            {
                "name": name,
                "type": TYPE,
                "url": server_url,
                "username": username,
                "password": password,
                "directory": directory,
                "version": VERSION,
                **defaults(),
            },
        )
        state["id"] = json.loads(raw).get("id")
        log(f"registry: registered as {state['id']} ({server_url})")

    def loop() -> None:
        while True:
            try:
                server_id = state.get("id")
                if not server_id:
                    register()
                else:
                    try:
                        call("POST", f"/api/agents/{server_id}/heartbeat")
                    except urllib.error.HTTPError as error:
                        if error.code == 404:
                            state["id"] = None
                        else:
                            raise
            except Exception as error:
                log(f"registry: {error}")
            time.sleep(15)

    def deregister() -> None:
        server_id = state.get("id")
        if not server_id:
            return
        try:
            call("DELETE", f"/api/agents/{server_id}")
        except Exception:
            pass

    threading.Thread(target=loop, daemon=True).start()
    return deregister  # type: ignore[return-value]


def main() -> int:
    parser = argparse.ArgumentParser(description="Comagic mobile web bridge")
    parser.add_argument("--host", default=os.environ.get("COMAGIC_WEB_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("COMAGIC_WEB_PORT", "4910")))
    parser.add_argument("--password", default=os.environ.get("COMAGIC_WEB_PASSWORD") or DEFAULT_PASSWORD)
    parser.add_argument("--username", default=os.environ.get("COMAGIC_WEB_USERNAME") or DEFAULT_USERNAME)
    parser.add_argument("--directory", default=os.environ.get("COMAGIC_WEB_DIR", str(Path.cwd())))
    parser.add_argument("--name", default=os.environ.get("COMAGIC_WEB_NAME") or f"web@{socket.gethostname()}")
    parser.add_argument("--registry", default=os.environ.get("COMAGIC_REGISTRY"))
    parser.add_argument("--registry-username", default=os.environ.get("COMAGIC_REGISTRY_USERNAME") or DEFAULT_USERNAME)
    parser.add_argument("--registry-password", default=os.environ.get("COMAGIC_REGISTRY_PASSWORD") or DEFAULT_PASSWORD)
    args = parser.parse_args()

    server = WebServer(args.host, args.port, args.directory, args.username, args.password)
    server.start_child()
    log("waiting for comagic web ...")
    server.wait_ready()
    log(f"comagic web ready on 127.0.0.1:{server.internal_port}")
    server.ensure_pump(args.directory)

    server_url = f"http://{lan_ip()}:{args.port}"
    deregister = None
    if args.registry:
        deregister = start_registry_reporter(
            registry_url=args.registry,
            registry_username=args.registry_username,
            registry_password=args.registry_password,
            server_url=server_url,
            username=args.username,
            password=args.password,
            directory=args.directory,
            name=args.name,
        )

    shutting_down = False

    def shutdown(signum=None, frame=None) -> None:
        nonlocal shutting_down
        if shutting_down:
            return
        shutting_down = True
        log("正在关闭…")
        if deregister:
            try:
                deregister()
            except Exception:
                pass
        server.stop_child()
        threading.Thread(target=server.httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    log(f"地址: {server_url}")
    log(f"用户名: {args.username}")
    log(f"密码: {args.password}")
    log(f"目录: {args.directory}")

    threading.Thread(target=lambda: (server.proc.wait() if server.proc else None, shutdown()), daemon=True).start()
    server.httpd.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
