"""Tests for Hansa Python ACP Host core (hook_shim, hook_rpc, inbox_bridge, lifecycle, session_driver)."""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from hansa import notify  # noqa: E402
from hansa.acp_host import hook_rpc, hook_shim, inbox_bridge, lifecycle, session_driver  # noqa: E402
from hansa.desk import Desk, default_settings  # noqa: E402
from tests.desk_case import DeskCase  # noqa: E402
from tests.kit import setUpModule, skip_unless_unix_sockets  # noqa: E402,F401

MOCK_ACP_AGENT = """
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    req_id = msg.get("id")
    method = msg.get("method")
    if req_id is None:
        continue
    if method == "initialize":
        send({
            "jsonrpc": "2.0", "id": req_id,
            "result": {
                "protocolVersion": 1,
                "agentCapabilities": {"_meta": {"antigravity": {"systemPrompt": {"append": True}}}},
                "agentInfo": {"name": "Mock ACP", "version": "0.1"},
            },
        })
    elif method == "session/new":
        send({
            "jsonrpc": "2.0", "id": req_id,
            "result": {
                "sessionId": "mock-sess-1",
                "configOptions": [
                    {"id": "model", "name": "Model", "category": "model", "type": "select", "currentValue": "gemini-4-neon",
                     "options": [{"value": "gemini-4-neon", "name": "Neon"}, {"value": "gemini-4-hydrogen", "name": "Hydrogen"}]},
                    {"id": "thought_level", "name": "Thinking", "category": "thought_level", "type": "select", "currentValue": "high",
                     "options": [{"value": "low", "name": "Low"}, {"value": "high", "name": "High"}]},
                    {"id": "mode", "name": "Mode", "category": "mode", "type": "select", "currentValue": "default",
                     "options": [{"value": "default", "name": "Default"}, {"value": "auto", "name": "Auto"}]},
                ],
            },
        })
    elif method == "session/set_config_option":
        cid = msg["params"]["configId"]
        val = msg["params"]["value"]
        send({
            "jsonrpc": "2.0", "id": req_id,
            "result": {
                "configOptions": [
                    {"id": cid, "name": cid, "category": cid, "type": "select", "currentValue": val,
                     "options": [{"value": val, "name": val}]},
                ]
            },
        })
    elif method == "session/prompt":
        txt = msg["params"]["prompt"][0]["text"]
        sid = msg["params"]["sessionId"]
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid,
            "update": {"sessionUpdate": "usage_update", "used": 4200, "size": 1048576},
        }})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid,
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"ECHO:{txt}"}},
        }})
        send({
            "jsonrpc": "2.0", "id": req_id,
            "result": {"stopReason": "end_turn", "usage": {"inputTokens": 100, "outputTokens": 20, "totalTokens": 120}},
        })
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    else:
        send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": method}})
"""


MOCK_RESUME_AGENT = """
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

def update(sid, upd):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": upd}})

def text(kind, t):
    return {"sessionUpdate": kind, "content": {"type": "text", "text": t}}

CONFIG = [
    {"id": "model", "name": "Model", "category": "model", "type": "select", "currentValue": "gemini-4-hydrogen",
     "options": [{"value": "gemini-4-neon", "name": "Neon"}, {"value": "gemini-4-hydrogen", "name": "Hydrogen"}]},
    {"id": "mode", "name": "Mode", "category": "mode", "type": "select", "currentValue": "default",
     "options": [{"value": "default", "name": "Default"}]},
]
KNOWN = "0a0a0a0a-1111-4222-8333-444455556666"

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    req_id, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if req_id is None:
        continue
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1,
              "agentCapabilities": {"loadSession": True}, "agentInfo": {"name": "MockResume", "version": "1"}}})
    elif method == "session/list":
        send({"jsonrpc": "2.0", "id": req_id, "result": {"sessions": [
            {"sessionId": KNOWN, "cwd": params.get("cwd"), "title": "Release plan", "updatedAt": "2026-12-01T00:00:00Z"},
            {"sessionId": "classifier-x", "cwd": params.get("cwd"), "title": "classifier"},
        ]}})
    elif method == "session/load":
        sid = params["sessionId"]
        if sid != KNOWN:
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32002, "message": "Session not found"}})
            continue
        for i in range(30):
            update(sid, text("user_message_chunk", f"question {i}"))
            update(sid, text("agent_thought_chunk", "thinking"))
            update(sid, {"sessionUpdate": "tool_call", "toolCallId": f"tc-{i}", "title": "view_file",
                         "rawInput": {"AbsolutePath": "/f"}, "status": "in_progress"})
            update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": f"tc-{i}", "status": "completed",
                         "rawOutput": "body"})
            update(sid, text("agent_message_chunk", f"answer {i}"))
            if i == 15:
                update(sid, text("user_message_chunk", '[hansa cache-keepalive] Reply "." only.'))
                update(sid, text("agent_message_chunk", "."))
        update(sid, {"sessionUpdate": "usage_update", "used": 77000, "size": 1048576})
        send({"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": CONFIG}})
    elif method == "session/resume":
        if params["sessionId"] != KNOWN:
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": "Internal error"}})
            continue
        send({"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": CONFIG}})
    elif method == "session/set_config_option":
        cid, val = params["configId"], params["value"]
        send({"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": [
            {"id": cid, "name": cid, "category": cid, "type": "select", "currentValue": val,
             "options": [{"value": v, "name": v} for v in ("gemini-4-neon", "gemini-4-hydrogen", "default")]}]}})
    elif method == "session/prompt":
        sid = params["sessionId"]
        update(sid, {"sessionUpdate": "usage_update", "used": 78000, "size": 1048576})
        update(sid, text("agent_message_chunk", "ECHO:" + params["prompt"][0]["text"]))
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    else:
        send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": method}})
"""


class ACPHostCoreTest(DeskCase):
    def test_hook_shim_classifier_bypass_hard_denies_all_tools(self) -> None:
        res = hook_shim.handle_pre_tool_use(
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}},
            env={"HANSA_CLASSIFIER_BYPASS": "1"},
        )
        self.assertEqual(res["decision"], "deny")

    def test_hook_shim_fail_safe_when_socket_missing(self) -> None:
        res = hook_shim.handle_pre_tool_use(
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}},
            env={"HANSA_HOOK_RPC_SOCKET": "/nonexistent/hansa.sock"},
        )
        self.assertEqual(res["decision"], "deny")
        self.assertIn("fail-closed", res["reason"])

    def test_hook_shim_every_failure_denies_and_never_asks(self) -> None:
        """Missing env var, connect error, timeout, empty / error / malformed / force_ask replies -> deny."""
        from unittest import mock

        class FakeSock:
            reply: bytes = b""
            connect_exc: BaseException | None = None
            recv_exc: BaseException | None = None
            timeouts: list = []

            def __init__(self, *_a):
                self._sent = False

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def settimeout(self, t):
                FakeSock.timeouts.append(t)

            def connect(self, _path):
                if FakeSock.connect_exc is not None:
                    raise FakeSock.connect_exc

            def sendall(self, _data):
                return None

            def shutdown(self, _how):
                return None

            def recv(self, _n):
                if FakeSock.recv_exc is not None:
                    raise FakeSock.recv_exc
                if self._sent:
                    return b""
                self._sent = True
                return FakeSock.reply

        payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}
        env = {"HANSA_HOOK_RPC_SOCKET": "/fake/hansa.sock"}
        self.assertEqual(hook_shim.handle_pre_tool_use(payload, env={})["decision"], "deny")
        cases = [
            ("connect refused", b"", ConnectionRefusedError(61, "refused"), None),
            ("timeout", b"", None, socket.timeout("timed out")),
            ("empty reply", b"", None, None),
            ("error reply", b'{"error": "RuntimeError: boom"}\n', None, None),
            ("error with allow", b'{"error": "boom", "decision": "auto_approve", "reason": "x"}\n', None, None),
            ("not json", b"<html>", None, None),
            ("force_ask reply", b'{"decision": "force_ask", "reason": "ask"}\n', None, None),
            ("no decision", b'{"reason": "x"}\n', None, None),
            ("list reply", b"[1, 2]\n", None, None),
        ]
        with mock.patch.object(hook_shim.socket, "socket", FakeSock):
            for label, reply, cexc, rexc in cases:
                FakeSock.reply, FakeSock.connect_exc, FakeSock.recv_exc = reply, cexc, rexc
                res = hook_shim.handle_pre_tool_use(payload, env=env)
                self.assertEqual(res["decision"], "deny", label)
                self.assertTrue(res["reason"], label)
            FakeSock.reply, FakeSock.connect_exc, FakeSock.recv_exc = (
                b'{"decision": "auto_approve", "reason": "ok"}\n', None, None)
            self.assertEqual(hook_shim.handle_pre_tool_use(payload, env=env),
                             {"decision": "auto_approve", "reason": "ok"})
        # Shim socket timeout stays strictly above the service's 15s default total deadline
        self.assertGreater(hook_shim.RPC_TIMEOUT_SEC, 15.0)
        self.assertTrue(all(t > 15.0 for t in FakeSock.timeouts))
        self.assertEqual(hook_shim._rpc_timeout({"HANSA_HOOK_RPC_TIMEOUT": "3"}), hook_shim.RPC_TIMEOUT_SEC)
        self.assertEqual(hook_shim._rpc_timeout({"HANSA_HOOK_RPC_TIMEOUT": "40"}), 40.0)

    def test_hook_rpc_roundtrip(self) -> None:
        skip_unless_unix_sockets(self)

        async def run() -> None:
            sock = self.tmp / "rpc.sock"
            srv = hook_rpc.HookRPCServer(sock)

            async def on_pre(req: dict) -> dict:
                name = req["payload"]["toolCall"]["name"]
                return {"decision": "auto_approve", "reason": f"ok:{name}"}

            srv.register("pre_tool_use", on_pre)
            await srv.start()
            try:
                loop = asyncio.get_running_loop()
                out = await loop.run_in_executor(
                    None,
                    lambda: hook_shim.handle_pre_tool_use(
                        {"toolCall": {"name": "read_file", "args": {"Path": "/tmp/a"}}},
                        env={"HANSA_HOOK_RPC_SOCKET": str(sock), "HANSA_ROLE": "coordinator"},
                    ),
                )
                self.assertEqual(out["decision"], "auto_approve")
                self.assertEqual(out["reason"], "ok:read_file")
            finally:
                await srv.close()

        asyncio.run(run())

    def test_inbox_bridge_receives_notify_wire_format(self) -> None:
        skip_unless_unix_sockets(self)

        async def run() -> None:
            sock = self.tmp / "inbox.sock"
            bridge = inbox_bridge.InboxBridge(sock)
            await bridge.start()
            try:
                # Write exact notify.py NDJSON frame
                line = json.dumps({"type": "user", "message": {"role": "user", "content": "[hansa] desk test: t1 done"}}) + "\n"
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.connect(str(sock))
                    s.sendall(line.encode("utf-8"))
                msg = await asyncio.wait_for(bridge.get(), timeout=3.0)
                self.assertEqual(msg.origin, "hansa_untrusted")
                self.assertIn("t1 done", msg.content)
            finally:
                await bridge.close()

        asyncio.run(run())

    def test_lifecycle_decide_compact_and_clear(self) -> None:
        # Below idle_at -> nothing
        self.assertEqual(
            lifecycle.decide_action(tokens_used=100_000, idle_sec=120, idle_at=400_000, tried_compact=False, clear_status=None),
            (None, None),
        )
        # Above idle_at, idle < 60s -> wait remainder
        act, wait = lifecycle.decide_action(tokens_used=450_000, idle_sec=20, idle_at=400_000, tried_compact=False, clear_status=None)
        self.assertIsNone(act)
        self.assertAlmostEqual(wait or 0.0, 40.0, places=1)
        # Above idle_at, idle >= 60s -> compact
        self.assertEqual(
            lifecycle.decide_action(tokens_used=450_000, idle_sec=65, idle_at=400_000, tried_compact=False, clear_status=None),
            ("compact", None),
        )
        # Inside daily clear window -> clear waits for 5 min (suppressing idle compact)
        cs = lifecycle.WindowStatus(opened_ts=1000.0, ends_in_sec=3600.0)
        act2, wait2 = lifecycle.decide_action(tokens_used=500_000, idle_sec=120, idle_at=400_000, tried_compact=False, clear_status=cs)
        self.assertIsNone(act2)
        self.assertAlmostEqual(wait2 or 0.0, 180.0, places=1)
        self.assertEqual(
            lifecycle.decide_action(tokens_used=500_000, idle_sec=301, idle_at=400_000, tried_compact=False, clear_status=cs),
            ("clear", None),
        )

    def test_session_driver_against_mock_acp_agent(self) -> None:
        script = self.tmp / "mock_acp.py"
        script.write_text(MOCK_ACP_AGENT, encoding="utf-8")

        async def run() -> None:
            events: list[dict] = []
            drv = session_driver.ACPProcessDriver(
                command=[sys.executable, str(script)],
                cwd=self.tmp,
                on_event=lambda ev: events.append(ev),
            )
            await drv.start()
            try:
                self.assertEqual(drv.agent_info.get("name"), "Mock ACP")
                await drv.new_session(model="gemini-4-hydrogen", thought_level="low", lock_mode="default")
                self.assertEqual(drv.session_id, "mock-sess-1")
                self.assertEqual(drv.current_model, "gemini-4-hydrogen")
                self.assertEqual(drv.current_thought_level, "low")
                res = await drv.prompt("hello world", origin="principal")
                self.assertEqual(res["text"], "ECHO:hello world")
                self.assertEqual(drv.context_used, 4200)
                self.assertEqual(drv.transcript.principal_requests, ["hello world"])
                # Untrusted hansa turn must NOT enter principal_requests
                res2 = await drv.prompt("[hansa] t1 done", origin="hansa_untrusted")
                self.assertEqual(res2["text"], "ECHO:[hansa] t1 done")
                self.assertEqual(drv.transcript.principal_requests, ["hello world"])
            finally:
                await drv.close()

        asyncio.run(run())

    def test_session_driver_load_list_and_resume_over_the_wire(self) -> None:
        """session/load replays history through real session/update frames: recap + transcript, no live events;
        session/resume reattaches silently; -32002 / -32603 surface as errors; session/list is normalized."""
        script = self.tmp / "mock_resume_acp.py"
        script.write_text(MOCK_RESUME_AGENT, encoding="utf-8")
        sid = "0a0a0a0a-1111-4222-8333-444455556666"

        async def run() -> None:
            from acp import RequestError

            events: list[dict] = []
            drv = session_driver.ACPProcessDriver(
                command=[sys.executable, str(script)], cwd=self.tmp, on_event=lambda ev: events.append(ev),
            )
            await drv.start()
            try:
                self.assertTrue(drv.agent_capabilities.get("loadSession"))
                listed = await drv.list_sessions(cwd=self.tmp)
                self.assertEqual([s["session_id"] for s in listed], [sid, "classifier-x"])
                self.assertEqual(listed[0]["title"], "Release plan")

                res = await drv.resume_session(sid, system_prompt_append="bridge")
                self.assertEqual(events, [])
                self.assertEqual(len(res["replayed_messages"]), session_driver.REPLAY_MAX_MESSAGES)
                self.assertEqual(res["replayed_messages"][-1], {"role": "assistant", "text": "answer 29"})
                self.assertFalse(any("keepalive" in m["text"] for m in res["replayed_messages"]))
                self.assertEqual(drv.transcript.principal_requests[-1], "question 29")
                self.assertNotIn('[hansa cache-keepalive] Reply "." only.', drv.transcript.principal_requests)
                self.assertEqual(len(drv.transcript.tool_calls), 30)
                self.assertEqual(drv.context_used, 77_000)
                self.assertEqual(drv.current_model, "gemini-4-hydrogen")  # kept: no model passed
                self.assertEqual(drv.session_id, sid)

                # live turn after replay streams normally
                out = await drv.prompt("next", origin="principal")
                self.assertEqual(out["text"], "ECHO:next")
                self.assertEqual([e["type"] for e in events], ["usage_update", "text_chunk"])

                with self.assertRaises(RequestError) as missing_load:
                    await drv.resume_session("missing-1")
                self.assertEqual(missing_load.exception.code, -32002)
                with self.assertRaises(RequestError) as missing_resume:
                    await drv.resume_session("missing-1", replay_history=False)
                self.assertEqual(missing_resume.exception.code, -32603)
                res2 = await drv.resume_session(sid, replay_history=False, model="gemini-4-neon")
                self.assertEqual(res2["replayed_messages"], [])
                self.assertEqual(drv.current_model, "gemini-4-neon")
            finally:
                await drv.close()

        asyncio.run(run())

    def test_lifecycle_antigravity_defaults_override_claude_400k(self) -> None:
        async def noop() -> None:
            return None

        lc = lifecycle.ContextLifecycleManager(
            self.desk,
            context_policy={
                "idle_compact_tokens": 320_000,
                "working_compact_tokens": 380_000,
                "hard_rotate_tokens": 440_000,
                "warn_tokens": 340_000,
            },
            on_compact=noop,
            on_clear=noop,
        )
        # Must NOT inherit Claude Code's 400k/550k desk defaults when desk has no explicit override
        self.assertEqual(lc.current_idle_at(), 320_000)
        self.assertEqual(lc.current_working_at(), 380_000)
        self.assertEqual(lc.hard_rotate_tokens(), 440_000)
        self.assertFalse(lc.needs_working_compact(379_999))
        self.assertTrue(lc.needs_working_compact(380_000))

        # Lower explicit desk setting wins via min()
        s = self.desk.settings()
        s["coordinator_compact"] = {"idle_at": 200_000, "working_at": 300_000}
        self.desk.settings_path.write_text(json.dumps(s), encoding="utf-8")
        self.assertEqual(lc.current_idle_at(), 200_000)
        self.assertEqual(lc.current_working_at(), 300_000)

    def test_session_driver_stall_watchdog_transcript_tail_and_tool_pause(self) -> None:
        stall_script = self.tmp / "mock_stall_acp.py"
        stall_script.write_text(
            """
import json, os, pathlib, sys, threading, time

lock = threading.Lock()
cancel_ev = threading.Event()
def send(obj):
    with lock:
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

home = pathlib.Path(os.environ["MOCK_TRANSCRIPT_HOME"])
tpath = home / ".gemini" / "antigravity-cli" / "brain" / "mock-stall-1" / ".system_generated" / "logs" / "transcript.jsonl"
tpath.parent.mkdir(parents=True, exist_ok=True)
tpath.write_text("", encoding="utf-8")

def handle_prompt(req_id, sid, txt):
    cancel_ev.clear()
    if txt == "SLOW_TOOL":
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {"sessionUpdate": "tool_call", "toolCallId": "tc-1", "title": "run_command", "name": "run_command", "status": "in_progress"}
        }})
        time.sleep(0.55)
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {"sessionUpdate": "tool_call_update", "toolCallId": "tc-1", "status": "completed"}
        }})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "TOOL_OK"}}
        }})
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
        return
    # Simulate hidden agy ERROR_MESSAGE written while SSE hangs silently
    time.sleep(0.08)
    with open(tpath, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "ERROR_MESSAGE", "error": "Post streamGenerateContent?alt=sse: EOF"}) + "\\n")
    cancel_ev.wait(timeout=3.0)
    send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "cancelled"}})

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    req_id = msg.get("id")
    method = msg.get("method")
    if method == "session/cancel":
        cancel_ev.set()
        continue
    if req_id is None:
        continue
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1, "agentInfo": {"name": "StallMock", "version": "1"}}})
    elif method == "session/new":
        send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": "mock-stall-1", "configOptions": []}})
    elif method == "session/prompt":
        threading.Thread(target=handle_prompt, args=(req_id, msg["params"]["sessionId"], msg["params"]["prompt"][0]["text"]), daemon=True).start()
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": req_id, "result": {}})
""",
            encoding="utf-8",
        )

        async def run() -> None:
            fake_home = self.tmp / "stall-home"
            events: list[dict] = []
            drv = session_driver.ACPProcessDriver(
                command=[sys.executable, str(stall_script)],
                cwd=self.tmp,
                env={**os.environ, "MOCK_TRANSCRIPT_HOME": str(fake_home)},
                on_event=lambda ev: events.append(ev),
                transcript_home=fake_home,
            )
            await drv.start()
            try:
                await drv.new_session(lock_mode="")
                # 1. Slow in-flight tool call MUST pause watchdog (no false stall_warning/timeout)
                ok_res = await drv.prompt(
                    "SLOW_TOOL",
                    stall_warn_sec=0.15,
                    stall_abort_sec=0.30,
                    inspect_transcript_errors=True,
                    watchdog_poll_sec=0.03,
                )
                self.assertEqual(ok_res["text"], "TOOL_OK")
                self.assertFalse(any(e.get("type") in ("stall_warning", "stall_timeout") for e in events))

                # 2. Pure model-wait stall surfaces hidden transcript ERROR_MESSAGE, warns, then aborts cleanly
                with self.assertRaises(session_driver.ACPStallTimeoutError) as ctx:
                    await drv.prompt(
                        "HANG_MODEL",
                        stall_warn_sec=0.12,
                        stall_repeat_sec=0.1,
                        stall_abort_sec=0.30,
                        inspect_transcript_errors=True,
                        cancel_grace_sec=1.5,
                        watchdog_poll_sec=0.03,
                    )
                self.assertFalse(ctx.exception.wedged)
                self.assertEqual(ctx.exception.tool_calls_started, 0)
                self.assertIn("EOF", ctx.exception.last_upstream_error)
                etypes = [e.get("type") for e in events]
                self.assertIn("upstream_error", etypes)
                self.assertIn("stall_warning", etypes)
                self.assertIn("stall_timeout", etypes)
            finally:
                await drv.close()

        asyncio.run(run())

    def test_hook_rpc_and_inbox_bridge_handle_large_af_unix_payloads(self) -> None:
        """P0-2: >8 KB payloads (exceeding macOS AF_UNIX sendspace=8192) must not truncate."""
        skip_unless_unix_sockets(self)

        async def run() -> None:
            rpc_sock = self.tmp / "rpc-large.sock"
            inbox_sock = self.tmp / "inbox-large.sock"
            rpc = hook_rpc.HookRPCServer(rpc_sock)
            seen_len: list[int] = []

            async def handle_pre(req: dict) -> dict:
                seen_len.append(len(req["payload"]["blob"]))
                return {"decision": "auto_approve", "size": len(req["payload"]["blob"])}

            rpc.register("pre_tool_use", handle_pre)
            bridge = inbox_bridge.InboxBridge(inbox_sock)
            await rpc.start()
            await bridge.start()
            try:
                blob = "A" * 32_768
                req_bytes = (json.dumps({"event": "pre_tool_use", "payload": {"blob": blob}}) + "\n").encode("utf-8")
                reader, writer = await asyncio.open_unix_connection(str(rpc_sock))
                writer.write(req_bytes)
                await writer.drain()
                writer.write_eof()
                raw_resp = await reader.readline()
                writer.close()
                await writer.wait_closed()
                resp = json.loads(raw_resp.decode("utf-8"))
                self.assertEqual(resp["decision"], "auto_approve")
                self.assertEqual(resp["size"], 32_768)
                self.assertEqual(seen_len, [32_768])

                big_msg = "[hansa] desk test: " + ("B" * 24_576)
                line1 = json.dumps({"type": "user", "message": {"role": "user", "content": big_msg}}) + "\n"
                line2 = json.dumps({"type": "user", "message": {"role": "user", "content": "[hansa] second line"}}) + "\n"
                _, iw = await asyncio.open_unix_connection(str(inbox_sock))
                iw.write((line1 + line2).encode("utf-8"))
                await iw.drain()
                iw.close()
                await iw.wait_closed()

                got1 = await asyncio.wait_for(bridge.get(), timeout=3.0)
                got2 = await asyncio.wait_for(bridge.get(), timeout=3.0)
                self.assertEqual(got1.content, big_msg)
                self.assertEqual(got2.content, "[hansa] second line")
            finally:
                await bridge.close()
                await rpc.close()

        asyncio.run(run())

    def test_watchdog_abort_is_not_swallowed_when_prompt_resolves_on_cancel(self) -> None:
        """P0-5: Even if cancel() resolves prompt_task immediately on the same tick, raise ACPStallTimeoutError."""
        async def run() -> None:
            drv = session_driver.ACPProcessDriver(command=["/bin/true"], cwd=self.tmp)
            drv.session_id = "race-sess"
            cancel_called = False
            prompt_fut: asyncio.Future = asyncio.get_running_loop().create_future()

            class FakeConn:
                async def prompt(self, **_kwargs):
                    return await prompt_fut

                async def cancel(self, **_kwargs):
                    nonlocal cancel_called
                    cancel_called = True
                    if not prompt_fut.done():
                        prompt_fut.set_result({"stopReason": "cancelled"})

            drv._conn = FakeConn()
            with self.assertRaises(session_driver.ACPStallTimeoutError) as ctx:
                await drv.prompt(
                    "HANG",
                    stall_warn_sec=0.04,
                    stall_abort_sec=0.08,
                    cancel_grace_sec=0.5,
                    watchdog_poll_sec=0.02,
                    inspect_transcript_errors=False,
                )
            self.assertTrue(cancel_called)
            self.assertFalse(ctx.exception.wedged)

        asyncio.run(run())

    def test_lifecycle_action_not_self_cancelled_by_mid_action_permission_or_helper(self) -> None:
        """P1-6: set_pending_permissions(1) during pre-compact flush must NOT cancel the running action."""
        async def run() -> None:
            compacted = False
            now_val = [1000.0]

            async def on_compact() -> None:
                nonlocal compacted
                # Simulate a permission prompt firing mid-compact flush
                lc.set_pending_permissions(1)
                await asyncio.sleep(0.02)
                lc.set_pending_permissions(0)
                compacted = True

            async def on_clear() -> None:
                return None

            lc = lifecycle.ContextLifecycleManager(
                self.desk,
                context_policy={"idle_compact_tokens": 100_000, "working_compact_tokens": 200_000},
                on_compact=on_compact,
                on_clear=on_clear,
                clock=lambda: now_val[0],
            )
            lc.context_used = 150_000
            lc.idle_since = 900.0  # already idle > 60s
            lc.schedule_check()
            await asyncio.sleep(0.08)
            self.assertTrue(compacted)
            await lc.aclose()

        asyncio.run(run())

    def test_transcript_error_tailer_recovers_past_oversized_64kb_line(self) -> None:
        """P2-1: A single >64 KB transcript JSONL line must not wedge subsequent ERROR_MESSAGE polling."""
        fake_home = self.tmp / "tail-home"
        tpath = fake_home / ".gemini" / "antigravity-cli" / "brain" / "s-big" / ".system_generated" / "logs" / "transcript.jsonl"
        tpath.parent.mkdir(parents=True, exist_ok=True)
        tpath.write_text("", encoding="utf-8")

        tailer = session_driver._TranscriptErrorTailer(fake_home, "s-big")
        huge_line = json.dumps({"type": "TOOL_OUTPUT", "output": "X" * 140_000}) + "\n"
        err_line = json.dumps({"type": "ERROR_MESSAGE", "error": "upstream 503 overloaded"}) + "\n"
        with open(tpath, "a", encoding="utf-8") as fh:
            fh.write(huge_line)
            fh.write(err_line)

        errs = tailer.poll_new_errors(max_bytes=65_536)
        self.assertEqual(errs, ["upstream 503 overloaded"])

    def test_ui_bridge_ndjson_roundtrip_and_private_socket(self):
        """UIBridgeServer buffers pre-connect events, preserves 0600 mode, and exchanges NDJSON."""
        skip_unless_unix_sockets(self)
        import stat
        from hansa.acp_host.ui_bridge import UIBridgeServer

        async def _run():
            received = []
            sock = self.tmp / "ui-test.sock"
            bridge = UIBridgeServer(sock, on_client_message=lambda msg: received.append(msg))
            await bridge.start()
            try:
                mode = stat.S_IMODE(sock.stat().st_mode)
                self.assertEqual(mode, 0o600)
                await bridge.send({"type": "boot", "desk_name": "Demo"})
                reader, writer = await asyncio.open_unix_connection(str(sock))
                try:
                    raw = await asyncio.wait_for(reader.readline(), timeout=3.0)
                    self.assertEqual(json.loads(raw.decode()), {"type": "boot", "desk_name": "Demo"})
                    writer.write((json.dumps({"type": "prompt", "text": "hello pi-tui"}) + "\n").encode())
                    await writer.drain()
                    await bridge.send({"type": "text_chunk", "role": "coordinator", "text": "world"})
                    raw2 = await asyncio.wait_for(reader.readline(), timeout=3.0)
                    self.assertEqual(json.loads(raw2.decode())["text"], "world")
                finally:
                    writer.close()
                    await writer.wait_closed()
                self.assertEqual(received, [{"type": "prompt", "text": "hello pi-tui"}])
            finally:
                await bridge.close()
            self.assertFalse(sock.exists())

        asyncio.run(_run())

    def test_runtime_syncs_fallback_model_and_exposes_choices(self):
        """When agy falls back from requested model, runtime syncs self.model and exposes config choices."""
        from types import SimpleNamespace
        from hansa.acp_host.runtime import AntigravityCoordinatorHost

        host = AntigravityCoordinatorHost(self.desk, model_override="missing-model")
        host.driver = SimpleNamespace(
            current_model="gemini-4-neon",
            current_thought_level="high",
            config_options=[
                {
                    "id": "model",
                    "currentValue": "gemini-4-neon",
                    "options": [
                        {"value": "gemini-4-neon", "name": "Gemini 4 Neon", "description": "Default"},
                        {"value": "gemini-3.1-pro", "name": "Gemini 3.1 Pro"},
                    ],
                },
                {
                    "id": "thought_level",
                    "currentValue": "high",
                    "options": [
                        {"value": "low", "name": "Low"},
                        {"value": "high", "name": "High"},
                    ],
                },
            ],
        )
        models = host.available_models()
        efforts = host.available_efforts()
        self.assertEqual([m["value"] for m in models], ["gemini-4-neon", "gemini-3.1-pro"])
        self.assertEqual([e["value"] for e in efforts], ["low", "high"])

    def test_keepalive_idle_cap_worker_extension_rate_limit_and_miss_stop(self):
        """CacheKeepaliveManager enforces min_context, 30m idle pause, worker extension, hourly cap, and miss stop."""
        from hansa.acp_host.keepalive import CacheKeepaliveManager, parse_duration_minutes

        self.assertEqual(parse_duration_minutes("30m"), 30.0)
        self.assertEqual(parse_duration_minutes("1.5h"), 90.0)
        self.assertEqual(parse_duration_minutes("45"), 45.0)
        self.assertIsNone(parse_duration_minutes("0m"))
        self.assertIsNone(parse_duration_minutes("999h"))
        self.assertIsNone(parse_duration_minutes("abc"))

        async def _run():
            now = [1000.0]
            workers = [False]
            ping_replies = [
                {"ok": True, "cached_read_tokens": 45_000, "input_tokens": 46_000, "output_tokens": 10},
                {"ok": True, "cached_read_tokens": 46_000, "input_tokens": 47_000, "output_tokens": 10},
                {"ok": True, "cached_read_tokens": 0, "input_tokens": 48_000, "output_tokens": 10},
                {"ok": True, "cached_read_tokens": 0, "input_tokens": 49_000, "output_tokens": 10},
            ]
            logs = []

            async def fake_ping(_prompt: str):
                return ping_replies.pop(0) if ping_replies else {"ok": True, "cached_read_tokens": 40_000}

            ka = CacheKeepaliveManager(
                policy={
                    "enabled": True,
                    "ttl_sec": 300,
                    "interval_sec": 240,
                    "max_idle_minutes": 30,
                    "extend_while_workers_active": True,
                    "max_pings_per_hour": 15,
                    "min_context_tokens": 16_000,
                    "stop_on_consecutive_misses": 2,
                },
                on_ping=fake_ping,
                can_ping=lambda: True,
                workers_active=lambda: workers[0],
                on_log=logs.append,
                clock=lambda: now[0],
            )
            try:
                # Below min_context_tokens stays standby
                ka.on_real_turn_end(5_000)
                self.assertEqual(ka.status_dict()["state"], "standby")

                # Above min_context_tokens arms timer
                ka.on_real_turn_end(50_000)
                self.assertEqual(ka.status_dict()["state"], "active")
                self.assertAlmostEqual(ka.status_dict()["next_ping_in_sec"], 240.0, places=0)

                # Advance 4 min -> ping hits cache
                now[0] += 240.0
                r1 = await ka.ping_now()
                self.assertTrue(r1["ok"])
                self.assertEqual(ka.cache_hits, 1)
                self.assertEqual(ka.total_cached_read_tokens, 45_000)

                # Past 30 min idle WITH workers active -> stays active & extends!
                now[0] = 1000.0 + 35 * 60.0
                workers[0] = True
                dec, _ = ka._evaluate(now[0])
                self.assertEqual(dec, "ping")
                self.assertTrue(ka.status_dict()["workers_extending"])

                # Workers finish -> immediately pauses for idle_expired!
                workers[0] = False
                dec2, _ = ka._evaluate(now[0])
                self.assertEqual(dec2, "pause:idle_expired")
                ka.reschedule()
                self.assertEqual(ka.status_dict()["state"], "paused")
                self.assertEqual(ka.paused_reason, "idle_expired")

                # New real turn re-arms automatically
                now[0] += 60.0
                ka.on_real_turn_end(52_000)
                self.assertEqual(ka.status_dict()["state"], "active")
                self.assertEqual(ka.paused_reason, "")

                # Hit once, then 2 consecutive cache misses -> auto-pauses with cache_misses
                r2 = await ka.ping_now()
                self.assertEqual(ka.cache_hits, 2)
                await ka.ping_now()  # miss #1
                self.assertEqual(ka.paused_reason, "")
                await ka.ping_now()  # miss #2 -> pauses
                self.assertEqual(ka.paused_reason, "cache_misses")
                self.assertEqual(ka.status_dict()["state"], "paused")
                self.assertTrue(any("未命中缓存" in m for m in logs))
            finally:
                await ka.aclose()

        asyncio.run(_run())

    def test_keepalive_hard_blocks_tools_and_handles_slash_commands(self):
        """During silent keepalive, PreToolUse & permission prompts are hard-denied; /keepalive toggles live."""
        from types import SimpleNamespace
        from unittest import mock
        from hansa.acp_host.keepalive import CacheKeepaliveManager
        from hansa.acp_host.runtime import AntigravityCoordinatorHost
        from hansa.acp_host.session_driver import PermissionPromptEvent
        from hansa.acp_host.tui import _handle_slash_command

        async def _run():
            host = AntigravityCoordinatorHost(self.desk)
            host.auto_approve = mock.AsyncMock()
            host.driver = SimpleNamespace(session_id="sess-ka", is_running=True)
            self.assertTrue(host._can_run_keepalive())
            host._keepalive_in_progress = True

            # PreToolUse RPC hard-denies without touching classifier
            dec = await host._handle_pre_tool_use_rpc({
                "payload": {
                    "conversationId": "sess-ka",
                    "cwd": str(self.desk.root),
                    "toolCall": {"id": "tc-1", "name": "run_command", "args": {"command": "echo hi"}},
                }
            })
            self.assertEqual(dec["decision"], "deny")
            self.assertIn("cache-keepalive", dec["reason"])
            host.auto_approve.evaluate_pre_tool_use.assert_not_called()

            # Permission prompt also hard-denies silently without invoking UI handler
            perm_called = []
            host._on_permission = lambda _ev: perm_called.append(True)
            ans = await host._handle_permission(PermissionPromptEvent(
                role="coordinator", session_id="sess-ka", tool_call_id="tc-1",
                tool_name="run_command", title="echo hi", kind="execute", args={}, options=[],
            ))
            self.assertIs(ans, False)
            self.assertEqual(perm_called, [])
            host.auto_approve.evaluate_permission_request.assert_not_called()
            host._keepalive_in_progress = False

            # Slash command /keepalive controls
            async def fake_ping(_p):
                return {"ok": True, "cached_read_tokens": 32_000, "input_tokens": 33_000, "output_tokens": 8}

            host.keepalive = CacheKeepaliveManager(on_ping=fake_ping)
            try:
                out = []
                self.assertFalse(await _handle_slash_command(host, "/keepalive status", out.append))
                self.assertIn("state=", out[-1])
                self.assertFalse(await _handle_slash_command(host, "/keepalive 60m", out.append))
                self.assertEqual(host.keepalive.max_idle_minutes, 60.0)
                self.assertFalse(await _handle_slash_command(host, "/keepalive now", out.append))
                self.assertIn("cached_read=32,000", out[-1])
                self.assertFalse(await _handle_slash_command(host, "/keepalive off", out.append))
                self.assertFalse(host.keepalive.enabled)
            finally:
                await host.keepalive.aclose()

        asyncio.run(_run())


    # ------------------------------------------------------------------ Phase 1: autonomous permissions

    def test_pick_option_allow_once_reject_once_never_always(self) -> None:
        pick = session_driver.pick_option
        full = [
            {"optionId": "allow-always", "name": "Always", "kind": "allow_always"},
            {"optionId": "allow-1", "name": "Allow", "kind": "allow_once"},
            {"optionId": "reject-always", "name": "Never", "kind": "reject_always"},
            {"optionId": "reject-1", "name": "Reject", "kind": "reject_once"},
        ]
        self.assertEqual(pick(full, True), "allow-1")
        self.assertEqual(pick(full, False), "reject-1")
        # Only allow_always offered: never whitelist permanently
        self.assertIsNone(pick([{"optionId": "aa", "kind": "allow_always"}], True))
        # Only reject_always offered: never pick it -> DeniedOutcome
        self.assertIsNone(pick([{"optionId": "ra", "kind": "reject_always"}], False))
        # Exact ids work when kinds are missing; optionId "deny" counts as reject_once
        self.assertEqual(pick([{"optionId": "allow_once", "kind": ""}], True), "allow_once")
        self.assertEqual(pick([{"optionId": "deny", "kind": ""}], False), "deny")
        self.assertIsNone(pick([{"optionId": "deny", "kind": "reject_always"}], False))
        self.assertIsNone(pick([], True))
        self.assertIsNone(pick([], False))

    def test_request_permission_resolves_without_blocking_and_never_always(self) -> None:
        from types import SimpleNamespace

        def opts(*pairs):
            return [SimpleNamespace(model_dump=lambda o=o, kd=kd, **_k: {"optionId": o, "name": o, "kind": kd})
                    for o, kd in pairs]

        full = opts(("aa", "allow_always"), ("a1", "allow_once"), ("ra", "reject_always"), ("r1", "reject_once"))

        def outcome(resp):
            d = resp.outcome.model_dump(by_alias=True)
            return d.get("optionId") or d.get("outcome")

        async def run() -> None:
            for verdict, options, want in [
                (True, full, "a1"),
                (False, full, "r1"),
                (None, full, "r1"),
                ("aa", full, "a1"),              # legacy id: allow intent, still only allow_once
                ("ra", full, "r1"),              # legacy id: reject intent, never reject_always
                ("bogus", full, "r1"),
                (True, opts(("aa", "allow_always"), ("r1", "reject_once")), "r1"),
                (True, opts(("aa", "allow_always")), "cancelled"),
                (False, opts(("ra", "reject_always")), "cancelled"),
            ]:
                async def handler(_ev, v=verdict):
                    return v

                drv = session_driver.ACPProcessDriver(command=["/bin/true"], cwd=self.tmp, on_permission=handler)
                client = session_driver._HansaACPClient(drv)
                resp = await client.request_permission(full if options is full else options, "s1",
                                                       {"toolCallId": "t1", "title": "run_command"})
                self.assertEqual(outcome(resp), want, (verdict, want))
                self.assertFalse(drv._waiting_permission)

            # Missing handler and raising handler resolve cleanly to reject
            drv_none = session_driver.ACPProcessDriver(command=["/bin/true"], cwd=self.tmp)
            resp = await session_driver._HansaACPClient(drv_none).request_permission(full, "s1", {"toolCallId": "t"})
            self.assertEqual(outcome(resp), "r1")

            async def boom(_ev):
                raise RuntimeError("ui gone")

            drv_err = session_driver.ACPProcessDriver(command=["/bin/true"], cwd=self.tmp, on_permission=boom)
            resp = await session_driver._HansaACPClient(drv_err).request_permission(full, "s1", {"toolCallId": "t"})
            self.assertEqual(outcome(resp), "r1")

        asyncio.run(run())

    def _autonomous_host(self, backend, **cfg):
        from types import SimpleNamespace
        from unittest import mock
        from hansa.acp_host.runtime import AntigravityCoordinatorHost
        from hansa.auto_approve import AutoApprovalService

        events: list[dict] = []
        host = AntigravityCoordinatorHost(
            self.desk, on_event=events.append, enable_notify_follower=False,
            write_status_file=False, enable_keepalive=False,
        )
        conf = {"enabled": True, "two_stage": False}
        conf.update(cfg)
        host.auto_approve = AutoApprovalService(
            desk_root=self.desk.root, authorized_repos=[], policy_config=conf, backend=backend,
            on_challenge=host._on_denial_challenge, on_lockdown=host._on_lockdown_event, on_alert=host._on_alert_event,
        )
        host.driver = SimpleNamespace(
            session_id="coord-1", transcript=session_driver.TranscriptBuffer(), turn_origin="principal",
            cancel=mock.AsyncMock(), current_model="test-model", current_thought_level="low", current_mode="default",
            context_used=0, context_size=10_000, is_stalled=False, stall_elapsed_sec=0, last_upstream_error="",
        )
        host.driver.transcript.record_principal_request("Keep the desk moving")
        return host, events

    @staticmethod
    def _perm(command: str, call_id: str, session_id: str = "coord-1", role: str = "coordinator"):
        return session_driver.PermissionPromptEvent(
            session_id=session_id, role=role, tool_call_id=call_id, tool_name="run_command",
            args={"CommandLine": command}, title=command, kind="execute",
            options=[{"optionId": "a1", "name": "Allow", "kind": "allow_once"},
                     {"optionId": "r1", "name": "Reject", "kind": "reject_once"}],
        )

    @staticmethod
    async def _drain_bg(host) -> None:
        for _ in range(50):
            if not host._bg_tasks:
                return
            await asyncio.gather(*list(host._bg_tasks), return_exceptions=True)

    def test_runtime_permission_routes_through_service_with_zero_pending(self) -> None:
        deny_json = json.dumps({"decision": "deny", "risk": "high", "authorization": "low", "reason": "unsafe"})

        class SlowDeny:
            calls = 0

            async def evaluate(self, stage, evidence_json, extra_policy=""):
                SlowDeny.calls += 1
                await asyncio.sleep(0.2)
                return deny_json, "m", 0.0

            async def close(self):
                return None

        async def run() -> None:
            host, events = self._autonomous_host(SlowDeny())
            ui_calls: list = []

            async def interactive_ui(_ev):  # an old modal: would wait forever
                ui_calls.append(_ev)
                await asyncio.Event().wait()

            host._on_permission = interactive_ui
            seen_pending: list[int] = []

            async def sample() -> None:
                while True:
                    seen_pending.append(host._pending_permissions_count)
                    await asyncio.sleep(0.01)

            sampler = asyncio.create_task(sample())
            try:
                denied = await host._handle_permission(self._perm("terraform apply", "tc-1"))
                allowed = await host._handle_permission(session_driver.PermissionPromptEvent(
                    session_id="coord-1", role="coordinator", tool_call_id="tc-2", tool_name="read_file",
                    args={"Path": str(self.desk.root / "notes" / "plan.md")}, title="read", kind="read", options=[],
                ))
            finally:
                sampler.cancel()
            self.assertIs(denied, False)
            self.assertIs(allowed, True)
            self.assertEqual(ui_calls, [])
            self.assertEqual(SlowDeny.calls, 1)
            self.assertTrue(seen_pending)
            self.assertEqual(set(seen_pending), {0})
            await self._drain_bg(host)
            decisions = [e for e in events if e.get("type") == "auto_approve_decision"]
            self.assertEqual([(e["source"], e["decision"]) for e in decisions],
                             [("permission", "deny"), ("permission", "auto_approve")])

            # A PreToolUse verdict for the identical call is reused by the following ACP prompt
            await host._handle_pre_tool_use_rpc({
                "payload": {"conversationId": "coord-1", "cwd": str(self.desk.root),
                            "toolCall": {"id": "tc-3", "name": "run_command", "args": {"CommandLine": "make x"}}},
            })
            self.assertEqual(SlowDeny.calls, 2)
            self.assertIs(await host._handle_permission(self._perm("make x", "tc-3")), False)
            self.assertEqual(SlowDeny.calls, 2)
            self.assertEqual(host.auto_approve.metrics.ledger_hits, 1)

            # A broken service never leaks: PreToolUse denies, permission rejects
            host.auto_approve.evaluate_pre_tool_use = None
            host.auto_approve.evaluate_permission_request = None
            res = await host._handle_pre_tool_use_rpc({"payload": {"conversationId": "coord-1",
                                                                   "toolCall": {"name": "run_command"}}})
            self.assertEqual(res["decision"], "deny")
            self.assertIs(await host._handle_permission(self._perm("make y", "tc-4")), False)

        asyncio.run(run())

    def test_inbox_delivery_is_not_blocked_after_a_denial(self) -> None:
        from hansa.acp_host.inbox_bridge import InboxBridge, InboxMessage
        from hansa.acp_host.tui import _approval_notice, _handle_slash_command

        async def run() -> None:
            host, events = self._autonomous_host(None)  # no backend: Tier-0-only fallback denies
            delivered: list[tuple[str, str]] = []

            async def fake_send_prompt(text, *, origin="principal"):
                delivered.append((text, origin))
                return {"text": ""}

            host.send_prompt = fake_send_prompt
            host.inbox_bridge = InboxBridge(self.tmp / "unused-inbox.sock")  # never started: no socket
            self.assertIs(await host._handle_permission(self._perm("npm run build", "tc-1")), False)
            self.assertEqual(host._pending_permissions_count, 0)
            await self._drain_bg(host)
            banners = [_approval_notice(e) for e in events if e["type"] == "approval_alert"]
            self.assertEqual(len(banners), 1)
            self.assertIn("Tier-0", banners[0])
            self.assertIn("hansa ask", banners[0])
            lines = []
            await _handle_slash_command(host, "/autoreview status", lines.append)
            self.assertIn("tier0_only", lines[0])
            await _handle_slash_command(host, "/approval", lines.append)
            self.assertTrue(any("tc-1" in line and "Tier-0-only" in line for line in lines))
            host.inbox_bridge._queue.put_nowait(InboxMessage(content="[hansa] desk test: t0001 done"))
            task = asyncio.create_task(host._inbox_delivery_loop())
            try:
                deadline = asyncio.get_running_loop().time() + 10.0
                while not delivered and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.05)
            finally:
                host._closed = True
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self.assertEqual(delivered, [("[hansa] desk test: t0001 done", "hansa_untrusted")])

        asyncio.run(run())

    def test_runtime_lockdown_banner_single_ask_and_turn_cancel(self) -> None:
        from hansa.acp_host.tui import _approval_notice

        deny_json = json.dumps({"decision": "deny", "risk": "high", "authorization": "low", "reason": "unsafe"})

        class AlwaysDeny:
            calls = 0

            async def evaluate(self, stage, evidence_json, extra_policy=""):
                AlwaysDeny.calls += 1
                return deny_json, "m", 0.0

            async def close(self):
                return None

        async def run() -> None:
            host, events = self._autonomous_host(AlwaysDeny(), consecutive_denials_stop=1)
            asks_before = len(self.desk.asks())
            self.assertIs(await host._handle_permission(self._perm("terraform apply", "t0")), False)
            await self._drain_bg(host)
            self.assertTrue(host.auto_approve.is_locked_down("coord-1"))
            banners = [_approval_notice(e) for e in events if e.get("type") == "approval_lockdown"]
            self.assertEqual(len(banners), 1)
            self.assertIn("LOCKDOWN", banners[0])
            self.assertIn("/approval", banners[0])
            self.assertEqual(len(self.desk.asks()) - asks_before, 1)
            self.assertIn("locked down", self.desk.asks()[-1]["text"])

            # A second lockdown event for the same session records no second to-do
            host._on_lockdown_event({"type": "lockdown", "session_id": "coord-1", "role": "coordinator", "reason": "x"})
            await self._drain_bg(host)
            self.assertEqual(len(self.desk.asks()) - asks_before, 1)

            # 5 more denials in lockdown -> the active coordinator turn is cancelled (once)
            for i in range(5):
                self.assertIs(await host._handle_permission(self._perm(f"make deploy{i}", f"t{i + 1}")), False)
            await self._drain_bg(host)
            self.assertEqual(AlwaysDeny.calls, 1)
            host.driver.cancel.assert_awaited_once()
            self.assertEqual(host._pending_permissions_count, 0)
            self.assertEqual(host.auto_approve.lockdown_sessions(), ["coord-1"])

        asyncio.run(run())

    def test_autoreview_status_unlock_and_passive_challenge(self) -> None:
        from hansa.acp_host.tui import _approval_notice, _handle_slash_command

        class Reviewer:
            async def evaluate(self, stage, evidence_json, extra_policy=""):
                approved = bool(json.loads(evidence_json).get("verified_one_time_user_approval"))
                return json.dumps({"decision": "allow" if approved else "deny", "risk": "high",
                                   "authorization": "high" if approved else "low", "reason": "example review"}), "m", 0.0

        async def run() -> None:
            host, events = self._autonomous_host(Reviewer(), consecutive_denials_stop=2)

            async def slash(command):
                lines = []
                self.assertFalse(await _handle_slash_command(host, command, lines.append))
                return "\n".join(lines)

            send_notice = asyncio.Event()
            record_event = host._on_event

            async def slow_frontend(event):
                if event["type"] == "auto_approve_decision":
                    await send_notice.wait()
                record_event(event)

            host._on_event = slow_frontend
            first = self._perm("make deploy", "retry-id")
            self.assertFalse(await asyncio.wait_for(host._handle_permission(first), timeout=10))
            self.assertIn("make deploy", await slash("/approval retry-id"))
            self.assertIn("retry-id", await slash("/autoreview"))
            self.assertFalse(await host._handle_permission(self._perm("make release", "trip-id")))
            snapshot = host.status_snapshot()["auto_approve"]
            self.assertEqual((snapshot["mode"], snapshot["lockdown"]["count"], snapshot["tier2_deny"]), ("lockdown", 1, 2))
            self.assertIn("example review", snapshot["lockdown"]["sessions"][0]["reason"])
            locked = await slash("/autoreview status")
            for word in ("lockdown", "Tier 0", "Tier 1", "Tier 2", "Daily HTTP budget", "retry-id"):
                self.assertIn(word, locked)
            self.assertIn("Unlock coord-1", await slash("/approve retry-id"))
            self.assertIn("No active lockdown", await slash("/autoreview unlock another-session"))
            self.assertIn("autonomous", await slash("/autoreview unlock"))
            self.assertTrue(await host._handle_permission(self._perm("make deploy", "new-call-id")))
            self.assertFalse(await host._handle_permission(self._perm("make deploy", "next-call-id")))
            send_notice.set()
            await self._drain_bg(host)
            banner = next(_approval_notice(e) for e in events if e["type"] == "approval_lockdown")
            self.assertIn("retry-id", banner)
            self.assertIn("/approval", banner)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
