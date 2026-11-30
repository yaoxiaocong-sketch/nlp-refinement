"""Small stdio JSON-RPC transport for a foreground Codex app-server process.

This module intentionally owns neither target files nor the SQLite ledger.  It
starts one ephemeral read-only thread for each logical workflow child and
returns only the host thread handle plus its final assistant message.
"""

from __future__ import annotations

import json
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import time
from typing import Any

from nlp_refinement.controller import HostResult, HostTransportError


class CodexAppServerTransport:
    """A serial, foreground transport; it never manages the app-server daemon."""

    def __init__(self, *, codex_executable: str = "codex", timeout_seconds: float = 600.0) -> None:
        self.codex_executable = codex_executable
        self.timeout_seconds = timeout_seconds
        self._process: subprocess.Popen[str] | None = None
        self._responses: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._events: queue.Queue[dict[str, Any]] = queue.Queue()
        self._next_request_id = 1
        self._lock = threading.RLock()
        self._reader: threading.Thread | None = None

    def connect(self) -> dict[str, Any]:
        with self._lock:
            if self._process is not None:
                return {"connected": True}
            try:
                self._process = subprocess.Popen(
                    [self.codex_executable, "app-server", "--stdio"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    # Host stderr is neither a protocol channel nor an allowed
                    # receipt. Leaving it unread in a PIPE can eventually block
                    # a long-running child once the OS buffer fills.
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    bufsize=1,
                )
            except OSError as error:
                raise HostTransportError("host-unavailable") from error
            self._reader = threading.Thread(target=self._read_stdout, daemon=True)
            self._reader.start()
            result = self._request(
                "initialize",
                {"clientInfo": {"name": "nlp-refinement-controller", "version": "0.1"}},
            )
            return {"connected": True, "platform_os": result.get("platformOs"), "user_agent": result.get("userAgent")}

    def close(self) -> None:
        with self._lock:
            process = self._process
            self._process = None
            if process is None:
                return
            if process.stdin is not None:
                process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
            if process.stdout is not None:
                process.stdout.close()

    def complete(self, *, role: str, prompt: str, target_root: Path) -> HostResult:
        """Run exactly one child in an empty private cwd, not in target_root."""
        del target_root
        with self._lock:
            self.connect()
            with tempfile.TemporaryDirectory(prefix="nlp-refinement-controller-child-") as directory:
                scratch = Path(directory).resolve()
                started = self._request(
                    "thread/start",
                    {
                        "cwd": str(scratch),
                        "ephemeral": True,
                        "sandbox": "read-only",
                        "approvalPolicy": "untrusted",
                        "approvalsReviewer": "user",
                        "developerInstructions": (
                            "You are a bounded workflow child. Do not use tools, inspect files, "
                            "or request permissions. Return only the requested JSON object."
                        ),
                    },
                )
                thread = started.get("thread")
                if not isinstance(thread, dict) or not isinstance(thread.get("id"), str):
                    raise HostTransportError("host-unavailable")
                thread_id = thread["id"]
                turn = self._request(
                    "turn/start",
                    {
                        "threadId": thread_id,
                        "input": [{"type": "text", "text": prompt}],
                    },
                )
                started_turn = turn.get("turn")
                if not isinstance(started_turn, dict) or not isinstance(started_turn.get("id"), str):
                    raise HostTransportError("host-unavailable")
                final_text = self._wait_for_final(thread_id, started_turn["id"])
                return HostResult(child_thread_id=thread_id, final_text=final_text)

    def probe(self) -> dict[str, Any]:
        """Perform the explicit, disposable model-turn capability probe."""
        probe = self.complete(
            role="probe",
            prompt='Return exactly one JSON object: {"probe":"ok"}.',
            target_root=Path.cwd(),
        )
        try:
            result = json.loads(probe.final_text)
        except json.JSONDecodeError as error:
            raise HostTransportError("host-unavailable") from error
        if result != {"probe": "ok"}:
            raise HostTransportError("host-unavailable")
        return {"disposition": "HOST_CAPABILITY_VERIFIED", "child_thread_id": probe.child_thread_id}

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        process = self._process
        if process is None or process.stdin is None:
            raise HostTransportError("host-unavailable")
        request_id = self._next_request_id
        self._next_request_id += 1
        response_queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        self._responses[request_id] = response_queue
        self._send({"id": request_id, "method": method, "params": params})
        try:
            response = response_queue.get(timeout=self.timeout_seconds)
        except queue.Empty as error:
            raise HostTransportError("host-unavailable") from error
        finally:
            self._responses.pop(request_id, None)
        if "error" in response:
            raise HostTransportError("host-rejected")
        result = response.get("result")
        if not isinstance(result, dict):
            raise HostTransportError("host-unavailable")
        return result

    def _wait_for_final(self, thread_id: str, turn_id: str) -> str:
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HostTransportError("host-unavailable")
            try:
                event = self._events.get(timeout=remaining)
            except queue.Empty as error:
                raise HostTransportError("host-unavailable") from error
            method = event.get("method")
            params = event.get("params")
            if not isinstance(params, dict):
                continue
            if method in {"execCommandApproval", "commandExecution/requestApproval", "permissions/requestApproval"}:
                raise HostTransportError("permission-denied")
            if method != "turn/completed" or params.get("threadId") != thread_id:
                continue
            turn = params.get("turn")
            if not isinstance(turn, dict) or turn.get("id") != turn_id:
                continue
            error = turn.get("error")
            if error is not None:
                raise HostTransportError("host-rejected")
            messages = [
                item.get("text")
                for item in turn.get("items", [])
                if isinstance(item, dict) and item.get("type") == "agentMessage" and isinstance(item.get("text"), str)
            ]
            if not messages:
                raise HostTransportError("host-unavailable")
            return messages[-1]

    def _read_stdout(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            return
        for raw_line in process.stdout:
            try:
                message = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            identifier = message.get("id")
            if isinstance(identifier, int) and ("result" in message or "error" in message):
                response_queue = self._responses.get(identifier)
                if response_queue is not None:
                    response_queue.put(message)
                continue
            if isinstance(identifier, int) and "method" in message:
                self._send({
                    "id": identifier,
                    "error": {"code": -32001, "message": "controller does not approve host requests"},
                })
                self._events.put({"method": "permissions/requestApproval", "params": {}})
                continue
            if isinstance(message.get("method"), str):
                self._events.put(message)

    def _send(self, message: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise HostTransportError("host-unavailable")
        try:
            process.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
            process.stdin.flush()
        except OSError as error:
            raise HostTransportError("host-unavailable") from error
