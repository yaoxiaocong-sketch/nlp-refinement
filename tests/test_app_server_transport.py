from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from nlp_refinement.app_server_transport import CodexAppServerTransport
from nlp_refinement.controller import HostTransportError


SERVER = '''#!/usr/bin/env python3
import json
import sys

for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if method == "initialize":
        result = {"platformOs": "test", "userAgent": "fake", "codexHome": "/tmp"}
    elif method == "thread/start":
        result = {"thread": {"id": "thread-test"}}
    elif method == "turn/start":
        result = {"turn": {"id": "turn-test"}}
        print(json.dumps({"method": "turn/completed", "params": {"threadId": "thread-test", "turn": {"id": "turn-test", "error": None, "items": [{"type": "agentMessage", "text": "{\\\"ok\\\":true}"}]}}}), flush=True)
    else:
        print(json.dumps({"id": request["id"], "error": {"code": -1}}), flush=True)
        continue
    print(json.dumps({"id": request["id"], "result": result}), flush=True)
'''


class AppServerTransportTests(unittest.TestCase):
    def test_stdio_transport_initializes_starts_a_thread_and_collects_final_message(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "fake-codex"
            executable.write_text(SERVER, encoding="utf-8")
            executable.chmod(0o700)
            transport = CodexAppServerTransport(codex_executable=str(executable), timeout_seconds=5)
            try:
                result = transport.complete(role="reviewer", prompt="return json", target_root=Path(directory))
            finally:
                transport.close()

        self.assertEqual(result.child_thread_id, "thread-test")
        self.assertEqual(json.loads(result.final_text), {"ok": True})

    def test_transport_discards_untrusted_host_stderr_without_an_unread_pipe(self) -> None:
        with patch("nlp_refinement.app_server_transport.subprocess.Popen") as popen:
            popen.side_effect = OSError("unavailable")
            with self.assertRaisesRegex(HostTransportError, "host-unavailable"):
                CodexAppServerTransport().connect()

        self.assertEqual(popen.call_args.kwargs["stderr"], subprocess.DEVNULL)
