"""End-to-end integration tests for AntigravityCoordinatorHost, cost attribution, CLI prep, and TUI slash commands."""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from hansa import cli, cost  # noqa: E402
from hansa.acp_host import runtime, tui  # noqa: E402
from hansa.desk import write_json  # noqa: E402
from tests.desk_case import DeskCase  # noqa: E402
from tests.kit import REVIEW_NONCE, acp_module_tests, setUpModule, skip_unless_ports, skip_unless_unix_sockets  # noqa: E402,F401

load_tests = acp_module_tests(__name__)

MOCK_COORD_ACP = """
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

sid_counter = 0
model = "gemini-4-neon"
thought = "high"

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
        send({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1, "agentInfo": {"name": "MockAgy", "version": "1.5.19"}}})
    elif method == "session/new":
        sid_counter += 1
        send({
            "jsonrpc": "2.0", "id": req_id,
            "result": {
                "sessionId": f"coord-sess-{sid_counter}",
                "configOptions": [
                    {"id": "model", "name": "Model", "category": "model", "type": "select", "currentValue": model,
                     "options": [{"value": "gemini-4-neon", "name": "Neon"}, {"value": "gemini-4-hydrogen", "name": "Hydrogen"}]},
                    {"id": "thought_level", "name": "T", "category": "thought_level", "type": "select", "currentValue": thought,
                     "options": [{"value": "low", "name": "Low"}, {"value": "medium", "name": "Medium"}, {"value": "high", "name": "High"}, {"value": "xhigh", "name": "XHigh"}]},
                    {"id": "mode", "name": "Mode", "category": "mode", "type": "select", "currentValue": "default",
                     "options": [{"value": "default", "name": "Default"}]},
                ],
            },
        })
    elif method == "session/set_config_option":
        cid = msg["params"]["configId"]
        val = msg["params"]["value"]
        if cid == "model":
            model = val
            opts = [{"value": "gemini-4-neon", "name": "Neon"}, {"value": "gemini-4-hydrogen", "name": "Hydrogen"}]
        elif cid == "thought_level":
            thought = val
            opts = [{"value": "low", "name": "Low"}, {"value": "medium", "name": "Medium"}, {"value": "high", "name": "High"}, {"value": "xhigh", "name": "XHigh"}]
        else:
            opts = [{"value": val, "name": val}]
        send({"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": [
            {"id": cid, "name": cid, "category": cid, "type": "select", "currentValue": val, "options": opts}
        ]}})
    elif method == "session/prompt":
        sid = msg["params"]["sessionId"]
        txt = msg["params"]["prompt"][0]["text"]
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {"sessionUpdate": "usage_update", "used": 12000, "size": 1048576}
        }})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"ACK:{txt[:60]}"}}
        }})
        send({"jsonrpc": "2.0", "id": req_id, "result": {
            "stopReason": "end_turn",
            "usage": {"inputTokens": 1000, "outputTokens": 100, "cachedReadTokens": 500, "thoughtTokens": 50, "totalTokens": 1650},
        }})
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    else:
        send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": method}})
"""


MOCK_RESUME_COORD_ACP = """
import json, os, sys, uuid

STORE = "@STORE@"

def load():
    try:
        with open(STORE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}

def save(db):
    with open(STORE, "w") as fh:
        json.dump(db, fh)

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

def update(sid, upd):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": upd}})

CONFIG = [{"id": "mode", "name": "Mode", "category": "mode", "type": "select", "currentValue": "default",
           "options": [{"value": "default", "name": "Default"}]}]

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    req_id, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if req_id is None:
        continue
    db = load()
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1,
              "agentCapabilities": {"loadSession": True}, "agentInfo": {"name": "MockAgy", "version": "1.5.24"}}})
    elif method == "session/new":
        sid = str(uuid.uuid4())
        db[sid] = []
        save(db)
        send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": sid, "configOptions": CONFIG}})
    elif method == "session/list":
        rows = [{"sessionId": s, "cwd": params.get("cwd"), "title": "t-" + s[:4]} for s in db]
        rows.append({"sessionId": str(uuid.uuid4()), "cwd": params.get("cwd"), "title": "classifier"})
        send({"jsonrpc": "2.0", "id": req_id, "result": {"sessions": rows}})
    elif method == "session/load":
        sid = params["sessionId"]
        if sid not in db:
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32002, "message": "Session not found"}})
            continue
        for kind, text in db[sid]:
            update(sid, {"sessionUpdate": kind, "content": {"type": "text", "text": text}})
        send({"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": CONFIG}})
    elif method == "session/resume":
        if params["sessionId"] not in db:
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": "Internal error"}})
            continue
        send({"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": CONFIG}})
    elif method == "session/set_config_option":
        send({"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": CONFIG}})
    elif method == "session/prompt":
        sid = params["sessionId"]
        txt = params["prompt"][0]["text"]
        db.setdefault(sid, []).extend([["user_message_chunk", txt], ["agent_message_chunk", "ACK:" + txt[:40]]])
        save(db)
        update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "ACK:" + txt[:40]}})
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    else:
        send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": method}})
"""


class MockClassifier:
    async def evaluate(
        self, stage: str, evidence_json: str, extra_policy: str = "", *, nonce: str
    ) -> tuple[str, str, float]:
        return json.dumps({"decision": "allow", "risk": "low", "authorization": "high", "reason": "ok",
                           "nonce": nonce}), "mock-cls", 0.0002

    async def close(self) -> None:
        return None


class AntigravityE2ETest(DeskCase):
    def _configure_ag_coordinator(self) -> None:
        s = self.desk.settings()
        ag_bin = self.tmp / "tools" / "agy"
        ag_bin.parent.mkdir(parents=True, exist_ok=True)
        ag_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        ag_bin.chmod(0o755)
        ag_home = self.tmp / "ag-home"
        ag_home.mkdir(exist_ok=True)
        s["providers"]["ag"] = {
            "kind": "antigravity",
            "model": "gemini-4-neon-high",
            "effort": "",
            "antigravity_path": str(ag_bin),
            "antigravity_home": str(ag_home),
        }
        s["coordinator"] = {"provider": "ag", "model": "gemini-4-neon", "effort": "high"}
        s["prices"]["gemini-4-neon"] = {"in": 2.0, "out": 12.0}
        s["prices"]["gemini-4-hydrogen"] = {"in": 0.5, "out": 2.0}
        self.assertEqual(self.desk.save_settings(s), [])

    def test_cli_coordinator_desk_allows_antigravity(self) -> None:
        self._configure_ag_coordinator()
        plan = cli.coordinator_desk(self.desk, os.getuid(), talk=False)
        self.assertEqual(plan["coordinator_kind"], "antigravity")
        self.assertEqual(plan["provider"], "ag")
        self.assertEqual(plan["model"], "gemini-4-neon")

    def test_agy_acp_classifier_backend_evicts_on_timeout_and_rotates_sessions_and_processes(self) -> None:
        from hansa.auto_approve.backends import AgyACPClassifierBackend

        mock_cls = self.tmp / "mock_cls_acp.py"
        counter_file = self.tmp / "cls_starts.txt"
        closed_file = self.tmp / "cls_closed.txt"
        mock_cls.write_text(
            f"""
import json, pathlib, sys, time
cf = pathlib.Path({str(counter_file)!r})
n = int(cf.read_text().strip()) + 1 if cf.exists() else 1
cf.write_text(str(n))

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

sess = 0
closed = pathlib.Path({str(closed_file)!r})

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
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{"protocolVersion": 1, "agentInfo": {{"name": "ClsMock", "version": "1"}}}}}})
    elif method == "session/new":
        sess += 1
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{"sessionId": f"cls-{{n}}-{{sess}}", "configOptions": []}}}})
    elif method == "session/prompt":
        txt = msg["params"]["prompt"][0]["text"]
        if n == 1:
            time.sleep(5.0)
        used = 1000
        send({{"jsonrpc": "2.0", "method": "session/update", "params": {{
            "sessionId": f"cls-{{n}}-{{sess}}", "update": {{"sessionUpdate": "usage_update", "used": used, "size": 1048576}}
        }}}})
        send({{"jsonrpc": "2.0", "method": "session/update", "params": {{
            "sessionId": f"cls-{{n}}-{{sess}}", "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": json.dumps({{"decision": "allow", "risk": "low", "authorization": "high", "reason": f"proc-{{n}}-s{{sess}}"}})}}}}
        }}}})
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{"stopReason": "end_turn"}}}})
    elif method == "session/close":
        with closed.open("a") as fh:
            fh.write(str(msg["params"].get("sessionId")) + "\\n")
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{}}}})
    else:
        send({{"jsonrpc": "2.0", "id": req_id, "error": {{"code": -32601, "message": method}}}})
""",
            encoding="utf-8",
        )

        async def run() -> None:
            backend = AgyACPClassifierBackend(
                agy_bin="unused",
                cwd=self.tmp,
                env=dict(os.environ),
                max_calls_per_process=2,
                max_context_tokens=120_000,
                command_override=[sys.executable, str(mock_cls)],
            )
            self.assertEqual(backend.max_reviews_per_session, 1)  # F-11: stateless by default
            try:
                # Call 1 times out -> wedged proc #1 MUST be evicted & closed
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(backend.evaluate("fast", "{}", nonce=REVIEW_NONCE), timeout=0.35)
                self.assertNotIn("fast", backend._drivers)

                # Call 2 spawns fresh proc #2 and succeeds in its first session
                raw2, _, _ = await backend.evaluate("fast", "{}", nonce=REVIEW_NONCE)
                self.assertIn("proc-2-s1", raw2)

                # Call 3: same warm process, but the previous review's session is closed and a FRESH one opened
                raw3, _, _ = await backend.evaluate("fast", "{}", nonce=REVIEW_NONCE)
                self.assertIn("proc-2-s2", raw3)
                self.assertIn("cls-2-1", closed_file.read_text().split())

                # Call 4: proc #2 reached max_calls_per_process -> a new process
                raw4, _, _ = await backend.evaluate("fast", "{}", nonce=REVIEW_NONCE)
                self.assertIn("proc-3-s1", raw4)
            finally:
                await backend.close()

        asyncio.run(run())

    def test_reset_and_close_reap_classifier_processes_during_warm_initialize(self) -> None:
        from hansa.auto_approve.backends import AgyACPClassifierBackend

        # Each child reports its PID once initialize arrives, then waits without replying.
        script = self.tmp / "slow_init.py"
        script.write_text(
            'import json, os, pathlib, sys\n'
            'for line in sys.stdin:\n'
            '    if json.loads(line).get("method") == "initialize":\n'
            '        pathlib.Path(str(os.getpid()) + ".starting").touch()\n'
        )

        async def new_pids(seen):
            while True:
                pids = {int(p.stem) for p in self.tmp.glob("*.starting")} - seen
                if len(pids) >= 2:
                    return pids
                await asyncio.sleep(0.01)

        async def run():
            backend = AgyACPClassifierBackend(agy_bin="unused", cwd=self.tmp, env=dict(os.environ),
                                              command_override=[sys.executable, str(script)], warm_up=True)
            seen = set()
            try:
                for stop in (backend.reset, backend.close):
                    backend.schedule_warm_up()
                    pids = await asyncio.wait_for(new_pids(seen), 10)
                    self.assertEqual(backend.warm_status(), {"fast": "warming", "full": "warming"})
                    tasks = list(backend._warm_tasks.values())
                    await asyncio.wait_for(stop(), 10)
                    self.assertTrue(all(t.done() for t in tasks))
                    self.assertEqual(backend.warm_status(), {"fast": "cold", "full": "cold"})
                    for pid in pids:
                        with self.assertRaises(ProcessLookupError):
                            os.kill(pid, 0)
                    seen.update(pids)
            finally:
                await backend.close()

        asyncio.run(run())

    def test_f11_session_reuse_cap_and_context_cap_rotate_sessions(self) -> None:
        mock_cls = self.tmp / "mock_ctx_acp.py"
        used_file = self.tmp / "ctx_used.txt"
        used_file.write_text("1000", encoding="utf-8")
        mock_cls.write_text(
            f"""
import json, pathlib, sys
used_file = pathlib.Path({str(used_file)!r})
sess = 0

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
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{"protocolVersion": 1, "agentInfo": {{"name": "Ctx", "version": "1"}}}}}})
    elif method == "session/new":
        sess += 1
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{"sessionId": f"ctx-{{sess}}", "configOptions": []}}}})
    elif method == "session/prompt":
        sid = msg["params"].get("sessionId")
        used = int(used_file.read_text())
        send({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": sid,
              "update": {{"sessionUpdate": "usage_update", "used": used, "size": 1048576}}}}}})
        text = json.dumps({{"decision": "allow", "risk": "low", "authorization": "high", "reason": f"s{{sess}}"}})
        send({{"jsonrpc": "2.0", "method": "session/update", "params": {{"sessionId": sid,
              "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": text}}}}}}}})
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{"stopReason": "end_turn"}}}})
    elif method == "session/close":
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{}}}})
    else:
        send({{"jsonrpc": "2.0", "id": req_id, "error": {{"code": -32601, "message": method}}}})
""",
            encoding="utf-8",
        )
        from hansa.auto_approve.backends import AgyACPClassifierBackend

        async def run() -> None:
            backend = AgyACPClassifierBackend(
                agy_bin="unused", cwd=self.tmp, env=dict(os.environ), max_reviews_per_session=3,
                max_calls_per_process=50, max_context_tokens=120_000,
                command_override=[sys.executable, str(mock_cls)],
            )
            try:
                seen = []
                for _ in range(4):  # 3 reviews per session, then a fresh one
                    raw, _, _ = await backend.evaluate("fast", "{}", nonce=REVIEW_NONCE)
                    seen.append(json.loads(raw)["reason"])
                self.assertEqual(seen, ["s1", "s1", "s1", "s2"])
                used_file.write_text("150000", encoding="utf-8")  # session 2 crosses the context cap
                raw, _, _ = await backend.evaluate("fast", "{}", nonce=REVIEW_NONCE)
                self.assertEqual(json.loads(raw)["reason"], "s2")
                used_file.write_text("1000", encoding="utf-8")
                raw, _, _ = await backend.evaluate("fast", "{}", nonce=REVIEW_NONCE)
                self.assertEqual(json.loads(raw)["reason"], "s3")  # rotated because of the context cap
            finally:
                await backend.close()

        asyncio.run(run())

    def test_full_runtime_inbox_slash_commands_and_cost_attribution(self) -> None:
        skip_unless_unix_sockets(self)
        self._configure_ag_coordinator()
        mock_acp = self.tmp / "mock_coord_acp.py"
        mock_acp.write_text(MOCK_COORD_ACP, encoding="utf-8")

        async def run() -> None:
            events: list[dict] = []
            host = runtime.AntigravityCoordinatorHost(
                self.desk,
                on_event=lambda ev: events.append(ev),
                classifier_backend=MockClassifier(),
                agy_command_override=[sys.executable, str(mock_acp)],
                enable_notify_follower=False,
            )
            snap = await host.start()
            try:
                self.assertEqual(snap["session_id"], "coord-sess-1")
                self.assertEqual(snap["model"], "gemini-4-neon")
                self.assertTrue((self.desk.state_dir / runtime.COORDINATOR_STATUS_FILE).is_file())
                self.assertTrue((self.desk.state_dir / runtime.ANTIGRAVITY_SESSIONS_FILE).is_file())

                # 1. Principal turn
                r1 = await host.send_prompt("Check desk status", origin="principal")
                self.assertIn("ACK:Check desk status", r1["text"])

                # 2. Deliver an automated [hansa] inbox notification over the Unix socket
                line = json.dumps({"type": "user", "message": {"role": "user", "content": "[hansa] desk test: t0001 done"}}) + "\n"
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.connect(str(host.inbox_socket))
                    sock.sendall(line.encode("utf-8"))
                # Wait up to 3s for idle inbox loop to pick up and deliver
                deadline = time.time() + 3.0
                while time.time() < deadline and not any(e.get("type") == "inbox_received" for e in events):
                    await asyncio.sleep(0.1)
                self.assertTrue(any(e.get("type") == "inbox_received" for e in events))

                # 3. TUI slash commands: /model, /effort, /compact, /clear, /status
                logs: list[str] = []
                await tui._handle_slash_command(host, "/model gemini-4-hydrogen", logs.append)
                self.assertEqual(host.model, "gemini-4-hydrogen")
                # P1-9: HelperBroker coordinator_model stays in sync after /model
                self.assertEqual(host.helper_broker.coordinator_model, "gemini-4-hydrogen")
                await tui._handle_slash_command(host, "/effort low", logs.append)
                self.assertEqual(host.thought_level, "low")
                # P2-3: /effort max maps cleanly to xhigh
                await tui._handle_slash_command(host, "/effort max", logs.append)
                self.assertEqual(host.thought_level, "xhigh")
                await tui._handle_slash_command(host, "/compact", logs.append)
                await tui._handle_slash_command(host, "/clear", logs.append)
                self.assertEqual(host.driver.session_id, "coord-sess-2")
                status_str = tui._format_status_line(self.desk, host.status_snapshot())
                self.assertIn("hansa-acp", status_str)
                self.assertIn("gemini-4-hydrogen", status_str)
            finally:
                await host.close()

        asyncio.run(run())

        # 4. Verify hansa/cost.py aggregates Antigravity transcript + helper + classifier spend
        fake_home = self.tmp / "fake-home"
        tdir = fake_home / ".gemini" / "antigravity-cli" / "brain" / "coord-sess-1" / ".system_generated" / "logs"
        tdir.mkdir(parents=True)
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        (tdir / "transcript.jsonl").write_text(
            json.dumps({
                "type": "PLANNER_RESPONSE",
                "created_at": now_iso,
                "model": "gemini-4-neon",
                "input_tokens": 10000,
                "cache_read_tokens": 50000,
                "output_tokens": 2000,
                "thought_tokens": 500,
            }) + "\n",
            encoding="utf-8",
        )
        write_json(
            self.desk.state_dir / runtime.ANTIGRAVITY_SESSIONS_FILE,
            [{"id": "coord-sess-1", "provider": "ag", "model": "gemini-4-neon", "home": str(fake_home), "at": time.time()}],
        )
        (self.desk.state_dir / "helper-usage.jsonl").write_text(
            json.dumps({
                "ts": time.time(),
                "seat": "helper:scout",
                "role": "scout",
                "model": "gemini-4-hydrogen",
                "turns": 3,
                "usage": {"in": 4000, "out": 800, "cache_read": 0, "cache_write": 0},
            }) + "\n",
            encoding="utf-8",
        )
        (self.desk.state_dir / "approval-audit.jsonl").write_text(
            json.dumps({"timestamp": now_iso, "model": "gemini-2.5-flash-lite", "cost_usd": 0.0005}) + "\n",
            encoding="utf-8",
        )

        rep = cost.report(self.desk, days=1)
        seats = rep["by"]["seat"]
        self.assertIn("coordinator", seats)
        self.assertIn("helper:scout", seats)
        self.assertIn("classifier", seats)
        self.assertGreater(seats["coordinator"]["usd"], 0)
        self.assertGreater(seats["helper:scout"]["usd"], 0)
        self.assertAlmostEqual(seats["classifier"]["usd"], 0.0005, places=6)

    def test_helper_inherits_untrusted_turn_origin_from_coordinator(self) -> None:
        skip_unless_unix_sockets(self)
        self._configure_ag_coordinator()
        mock_acp = self.tmp / "mock_coord_acp2.py"
        mock_acp.write_text(MOCK_COORD_ACP, encoding="utf-8")

        async def run() -> None:
            host = runtime.AntigravityCoordinatorHost(
                self.desk,
                classifier_backend=MockClassifier(),
                agy_command_override=[sys.executable, str(mock_acp)],
                enable_notify_follower=False,
            )
            await host.start()
            try:
                assert host.driver is not None and host.helper_broker is not None
                # Simulate coordinator currently processing an automated [hansa] untrusted turn
                host.driver.turn_origin = "hansa_untrusted"
                from hansa.acp_host.helper_broker import HelperSessionContext
                from hansa.acp_host.session_driver import TranscriptBuffer
                host.helper_broker.active_runs["hlp-untrusted"] = HelperSessionContext(
                    run_id="r-u1",
                    role="operator",
                    session_id="hlp-untrusted",
                    cwd=self.desk.root,
                    transcript=TranscriptBuffer(),
                )
                # Operator attempting `hansa release` during an untrusted [hansa] turn is denied (fail-closed, no ask)
                res = await host._handle_pre_tool_use_rpc({
                    "event": "pre_tool_use",
                    "payload": {
                        "conversationId": "hlp-untrusted",
                        "cwd": str(self.desk.root),
                        "toolCall": {
                            "id": "tc-rel",
                            "name": "run_command",
                            "args": {"CommandLine": "hansa release demo"},
                        },
                    },
                    "meta": {"role": "operator", "helper_run_id": "r-u1"},
                })
                self.assertEqual(res["decision"], "deny")
                self.assertIn("[hansa] turn", res["reason"])
            finally:
                await host.close()

        asyncio.run(run())

    def test_operator_and_coordinator_permissions_resolve_autonomously(self) -> None:
        """ACP permission prompts from the coordinator and the operator helper go through AutoApprovalService
        (no interactive TUI wait, pending count 0); scout/reviewer stay hard-denied; untrusted turns cannot
        launder a release through the operator."""
        from types import SimpleNamespace
        from unittest import mock
        from hansa.acp_host.helper_broker import HelperBroker, HelperSessionContext
        from hansa.acp_host.session_driver import PermissionPromptEvent, TranscriptBuffer
        from hansa.auto_approve import AutoApprovalService

        self._configure_ag_coordinator()

        class CountingClassifier(MockClassifier):
            calls = 0

            async def evaluate(self, stage, evidence_json, extra_policy="", *, nonce):
                CountingClassifier.calls += 1
                return await super().evaluate(stage, evidence_json, extra_policy, nonce=nonce)

        def ev(session_id, role, command, call_id):
            return PermissionPromptEvent(
                session_id=session_id, role=role, tool_call_id=call_id, tool_name="run_command",
                args={"CommandLine": command}, title=command, kind="execute",
                options=[{"optionId": "a1", "name": "Allow", "kind": "allow_once"},
                         {"optionId": "aa", "name": "Always", "kind": "allow_always"},
                         {"optionId": "r1", "name": "Reject", "kind": "reject_once"}],
            )

        async def run() -> None:
            ui_calls: list = []

            async def blocking_ui(_ev):
                ui_calls.append(_ev)
                await asyncio.Event().wait()

            host = runtime.AntigravityCoordinatorHost(
                self.desk, on_permission=blocking_ui, enable_notify_follower=False,
                write_status_file=False, enable_keepalive=False,
            )
            host.auto_approve = AutoApprovalService(
                desk_root=self.desk.root, authorized_repos=[], policy_config={"enabled": True, "two_stage": False},
                backend=CountingClassifier(),
            )
            host.driver = SimpleNamespace(session_id="coord-1", transcript=TranscriptBuffer(),
                                          turn_origin="principal", cancel=mock.AsyncMock())
            host.driver.transcript.record_principal_request("Build the project")
            host.helper_broker = HelperBroker(
                desk=self.desk, command_factory=lambda _r: [], base_env={}, hook_rpc_socket="",
                authorized_repos=[], policy={}, coordinator_model="gemini-4-neon",
                on_permission=host._handle_permission, warm_pool=False,
            )
            for sid, role in (("hlp-op", "operator"), ("hlp-scout", "scout")):
                tb = TranscriptBuffer()
                tb.record_principal_request("[Coordinator -> helper] build it")
                host.helper_broker.active_runs[sid] = HelperSessionContext(
                    run_id=f"r-{sid}", role=role, session_id=sid, cwd=self.desk.root, transcript=tb)

            # Coordinator and operator: classifier allows -> allow once
            self.assertIs(await host._handle_permission(ev("coord-1", "coordinator", "npm run build", "c1")), True)
            op = host.helper_broker._wrap_permission("operator")
            self.assertIs(await op(ev("hlp-op", "helper:operator", "npm run test", "o1")), True)
            self.assertEqual(CountingClassifier.calls, 2)

            # Scout / reviewer: hard-denied without reaching the classifier
            for role in ("scout", "reviewer"):
                self.assertIs(await host.helper_broker._wrap_permission(role)(
                    ev("hlp-scout", f"helper:{role}", "npm run build", f"{role}-1")), False)
            self.assertEqual(CountingClassifier.calls, 2)

            # Untrusted [hansa] coordinator turn: operator release denied at Tier 0
            host.driver.turn_origin = "hansa_untrusted"
            self.assertIs(await op(ev("hlp-op", "helper:operator", "hansa release demo", "o2")), False)

            self.assertEqual(ui_calls, [])
            self.assertEqual(host._pending_permissions_count, 0)
            self.assertEqual(host.auto_approve.metrics.tier0_ask, 0)

        asyncio.run(run())

    def test_proactive_working_compact_hard_rotate_and_stall_retry(self) -> None:
        skip_unless_unix_sockets(self)
        self._configure_ag_coordinator()
        from hansa import coord_antigravity

        self.assertEqual(
            coord_antigravity.save_policy(
                self.desk,
                {
                    "context": {
                        "idle_compact_tokens": 320_000,
                        "working_compact_tokens": 380_000,
                        "hard_rotate_tokens": 440_000,
                        "warn_tokens": 340_000,
                    },
                    "watchdog": {
                        "stall_warn_sec": 0.12,
                        "stall_repeat_sec": 0.10,
                        "stall_abort_sec": 0.25,
                        "stall_max_retries": 1,
                        "inspect_transcript_errors": False,
                    },
                },
            ),
            [],
        )
        smart_mock = self.tmp / "mock_smart_coord.py"
        smart_mock.write_text(
            """
import json, sys, threading, time

lock = threading.Lock()
cancel_ev = threading.Event()
def send(obj):
    with lock:
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

sid_n = 0
stall_once = True
sticky_high = False

def do_prompt(req_id, sid, txt):
    global stall_once, sticky_high
    cancel_ev.clear()
    if txt == "STALL_ONCE" and stall_once:
        stall_once = False
        cancel_ev.wait(timeout=3.0)
        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "cancelled"}})
        return
    if txt == "/compact":
        used = 450000 if sticky_high else 32000
    elif txt == "HIGH_SHRINK":
        sticky_high = False
        used = 390000
    elif txt == "HIGH_STICKY":
        sticky_high = True
        used = 450000
    else:
        used = 10000
    send({"jsonrpc": "2.0", "method": "session/update", "params": {
        "sessionId": sid, "update": {"sessionUpdate": "usage_update", "used": used, "size": 1048576}
    }})
    send({"jsonrpc": "2.0", "method": "session/update", "params": {
        "sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"OK:{txt}"}}
    }})
    send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})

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
        send({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1, "agentInfo": {"name": "SmartMock", "version": "1"}}})
    elif method == "session/new":
        sid_n += 1
        send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": f"smart-sess-{sid_n}", "configOptions": []}})
    elif method == "session/prompt":
        threading.Thread(target=do_prompt, args=(req_id, msg["params"]["sessionId"], msg["params"]["prompt"][0]["text"]), daemon=True).start()
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    else:
        send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": method}})
""",
            encoding="utf-8",
        )

        async def run() -> None:
            events: list[dict] = []
            host = runtime.AntigravityCoordinatorHost(
                self.desk,
                on_event=lambda ev: events.append(ev),
                classifier_backend=MockClassifier(),
                agy_command_override=[sys.executable, str(smart_mock)],
                enable_notify_follower=False,
            )
            await host.start()
            try:
                assert host.driver is not None
                # AGY_CLI_AUTO_COMPACT_OVERRIDE is no longer relied on
                self.assertNotIn("AGY_CLI_AUTO_COMPACT_OVERRIDE", host.env)

                # 1. Stall on first attempt (0 tool calls) -> automatic clean retry succeeds
                r_retry = await host.send_prompt("STALL_ONCE", origin="principal")
                self.assertEqual(r_retry["text"], "OK:STALL_ONCE")
                self.assertTrue(any(e.get("type") == "stall_timeout" for e in events))

                # 2. Exceeding working_compact_tokens (380k) triggers proactive between-turn /compact
                await host.send_prompt("HIGH_SHRINK", origin="principal")
                self.assertEqual(host.driver.context_used, 32_000)
                self.assertEqual(host.driver.session_id, "smart-sess-1")

                # 3. A stale /compact report defers rotation until a real turn confirms high usage.
                await host.send_prompt("HIGH_STICKY", origin="principal")
                self.assertEqual(host.driver.session_id, "smart-sess-1")
                self.assertIs(host.driver.context_used_stale, True)
                await host.send_prompt("HIGH_STICKY", origin="principal")
                self.assertEqual(host.driver.session_id, "smart-sess-2")
                self.assertLess(host.driver.context_used, 440_000)

                # 4. TUI status bar surfaces [HIGH CTX] and [STALL Ns] indicators
                snap = host.status_snapshot()
                snap["context_used"] = 350_000
                snap["stall"] = {"stalled": True, "elapsed_sec": 95.4, "last_upstream_error": "EOF"}
                bar = tui._format_status_line(self.desk, snap)
                self.assertIn("[HIGH CTX]", bar)
                self.assertIn("[STALL 95s]", bar)
            finally:
                await host.close()

        asyncio.run(run())

    def test_runtime_continue_resume_and_clear_across_processes(self) -> None:
        """A second host --continue's the desk's last coordinator session (history replayed, no live events),
        /clear opens a fresh one, /resume switches back, and session/list's foreign sessions never show."""
        skip_unless_unix_sockets(self)
        self._configure_ag_coordinator()
        store = self.tmp / "mock-sessions.json"
        mock_acp = self.tmp / "mock_resume_coord.py"
        mock_acp.write_text(MOCK_RESUME_COORD_ACP.replace("@STORE@", str(store)), encoding="utf-8")

        def host_for(events: list, **kw) -> runtime.AntigravityCoordinatorHost:
            return runtime.AntigravityCoordinatorHost(
                self.desk, on_event=events.append, classifier_backend=MockClassifier(),
                agy_command_override=[sys.executable, str(mock_acp)], enable_notify_follower=False,
                enable_keepalive=False, **kw,
            )

        async def run() -> None:
            ev1: list = []
            h1 = host_for(ev1)
            await h1.start()
            try:
                first = h1.driver.session_id
                await h1.send_prompt("Plan the release", origin="principal")
            finally:
                await h1.close()

            ev2: list = []
            h2 = host_for(ev2, continue_last=True)
            await h2.start()
            try:
                self.assertEqual(h2.driver.session_id, first)
                self.assertEqual(h2.replayed_history[0], {"role": "user", "text": "Plan the release"})
                self.assertFalse(any(e.get("type") in ("text_chunk", "tool_call") for e in ev2))
                # the replayed prompt is history: it is shown in the recap, never a principal request again
                self.assertEqual(h2.driver.transcript.principal_requests, [])
                listed = await h2.list_resumable_sessions()
                self.assertEqual([s["session_id"] for s in listed], [first])
                logs: list[str] = []
                await tui._handle_slash_command(h2, "/resume last", logs.append)
                self.assertIn("Not switched", "\n".join(logs))
                await tui._handle_slash_command(h2, "/clear", logs.append)
                second = h2.driver.session_id
                self.assertNotEqual(second, first)
                res = await h2.switch_session(first[:8])
                self.assertTrue(res["ok"], res)
                self.assertEqual(h2.driver.session_id, first)
                self.assertTrue(any(e.get("type") == "session_resumed" for e in ev2))
                res = await h2.switch_session("99999999-0000-4000-8000-000000000000")
                self.assertFalse(res["ok"])
                self.assertEqual(h2.driver.session_id, first)
            finally:
                await h2.close()

        asyncio.run(run())

    def test_web_ui_includes_lean_readonly_antigravity_status_card(self) -> None:
        ui_html = (REPO_ROOT / "hansa" / "ui.html").read_text(encoding="utf-8")
        self.assertIn("/api/antigravity-status", ui_html)
        self.assertIn("status-antigravity", ui_html)
        self.assertIn("modAntigravity", ui_html)

    def test_notify_session_identity_and_status_row_for_antigravity(self) -> None:
        """P0-3: HANSA_COORDINATOR_PID integrates with notify.session_here() and skips claude agents --json."""
        import hansa
        from unittest import mock
        from hansa import notify

        self.assertTrue(hansa.session_var("HANSA_COORDINATOR_PID"))
        self.assertEqual(hansa.without_session({"PATH": "/bin", "HANSA_COORDINATOR_PID": "999"}), {"PATH": "/bin"})

        with mock.patch.dict(hansa.SESSION, {"HANSA_COORDINATOR_PID": str(os.getpid())}, clear=True), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLAUDE_PID", None)
            os.environ.pop("HANSA_TASK", None)
            sess = notify.session_here()
            self.assertIsNotNone(sess)
            self.assertEqual(sess["pid"], os.getpid())

        # Worker tasks must never inherit coordinator session identity
        with mock.patch.dict(hansa.SESSION, {"HANSA_COORDINATOR_PID": str(os.getpid())}, clear=True), \
                mock.patch.dict(os.environ, {"HANSA_TASK": "t0001"}):
            self.assertIsNone(notify.session_here())

        # _antigravity_status_row reads coordinator-status.json without invoking claude
        snapshot = {"pid": os.getpid(), "updated_at": time.time(), "busy": True,
                    "provider": "ag", "model": "gemini-4-neon"}
        write_json(
            self.desk.state_dir / runtime.COORDINATOR_STATUS_FILE,
            {**snapshot, "pending_permissions": 0},
        )
        row = notify._antigravity_status_row(self.desk, os.getpid())
        self.assertEqual(row, {"pid": os.getpid(), "status": "busy", "name": "ag:gemini-4-neon"})
        write_json(
            self.desk.state_dir / runtime.COORDINATOR_STATUS_FILE,
            {**snapshot, "pending_permissions": 1},
        )
        self.assertEqual(notify._antigravity_status_row(self.desk, os.getpid())["status"], "waiting")
        self.assertIsNone(notify._antigravity_status_row(self.desk, os.getpid() + 999999))

    def test_concurrent_one_off_does_not_clobber_hooks_or_live_status_file(self) -> None:
        """P0-4: run_one_off beside a live coordinator must leave hooks.json PID-free and status intact."""
        skip_unless_unix_sockets(self)
        self._configure_ag_coordinator()
        mock_acp = self.tmp / "mock_coord_oneoff.py"
        mock_acp.write_text(MOCK_COORD_ACP, encoding="utf-8")

        async def run() -> None:
            live_status = self.desk.state_dir / runtime.COORDINATOR_STATUS_FILE
            write_json(live_status, {"pid": 99999999, "provider": "ag", "model": "gemini-4-neon", "busy": False})

            one_off = runtime.AntigravityCoordinatorHost(
                self.desk,
                classifier_backend=MockClassifier(),
                agy_command_override=[sys.executable, str(mock_acp)],
                enable_notify_follower=False,
                write_status_file=False,
            )
            await one_off.start()
            try:
                hooks = json.loads((self.desk.root / ".agents" / "hooks.json").read_text(encoding="utf-8"))
                cmd = hooks["hansa-auto-approve"]["PreToolUse"][0]["hooks"][0]["command"]
                self.assertNotIn("HANSA_HOOK_RPC_SOCKET=", cmd)
                self.assertNotIn("HANSA_COORDINATOR_PID", one_off.env)
                self.assertEqual(one_off.env.get("HANSA_AGY_SESSION"), "1")  # still marked as a session
                # Live coordinator status file was NOT overwritten
                self.assertEqual(json.loads(live_status.read_text(encoding="utf-8"))["pid"], 99999999)
                res = await one_off.send_prompt("ping", origin="principal")
                self.assertIn("ACK:ping", res["text"])
            finally:
                await one_off.close()

            # Closing one-off host must NOT unlink the live coordinator's status file
            self.assertTrue(live_status.is_file())
            self.assertEqual(json.loads(live_status.read_text(encoding="utf-8"))["pid"], 99999999)

        asyncio.run(run())

    def test_antigravity_up_plugin_status_and_explain_integration(self) -> None:
        """P0-7: Antigravity coordinator records start for hansa up, avoids false mod warnings & Claude thresholds."""
        from hansa import coord_antigravity, plugin, up, views

        self._configure_ag_coordinator()
        plan = cli.coordinator_desk(self.desk, os.getuid(), talk=True)
        self.assertEqual(plan["coordinator_kind"], "antigravity")
        self.assertEqual(
            plugin.record(
                self.desk,
                {
                    "kind": "antigravity",
                    "start": plan["started"],
                    "loaded": True,
                    "clear_daily": "04-09",
                    "provider": "ag",
                    "model": "gemini-4-neon",
                    "effort": "high",
                    "page_provider": "ag",
                    "page_model": "gemini-4-neon",
                    "page_effort": "high",
                },
            ),
            "",
        )
        self.assertEqual(up.record_coordinator(self.desk, "04-09", ["--plain"], coordinator_kind="antigravity"), "")

        rec = up.read_coordinator(self.desk)
        self.assertEqual(rec.get("coordinator_kind"), "antigravity")
        write_json(self.desk.state_dir / up.COORDINATOR_STATUS, {
            **rec["session"], "updated_at": time.time(),
            "context_limits": coord_antigravity.DEFAULT_POLICY["context"],
        })
        rplan = up.restart_plan(self.desk, rec)
        self.assertIn("--plain", rplan["cmd"])
        self.assertIn("--clear-daily", rplan["cmd"])
        self.assertNotIn("--resume", rplan["cmd"])
        self.assertNotIn("--continue", rplan["cmd"])

        mod_st = plugin.status(self.desk)
        self.assertIsNotNone(mod_st)
        self.assertEqual(mod_st["kind"], "antigravity")
        self.assertTrue(mod_st["loaded"])
        self.assertNotIn("not known", plugin.status_line(mod_st))
        self.assertIn("Antigravity ACP coordinator", plugin.status_line(mod_st))
        self.assertNotIn("not known", plugin.clear_line(mod_st))
        self.assertIn("04-09", plugin.clear_line(mod_st))

        comp_line = plugin.settings_line(self.desk.settings(), mod_st)
        self.assertIn("320,000", comp_line)
        self.assertIn("380,000", comp_line)
        self.assertNotIn("400,000", comp_line)
        self.assertNotIn("550,000", comp_line)

        st_view = views.status(self.desk)
        self.assertEqual(st_view["helpers"]["state"], "current")
        st_txt = views.status_text(st_view)
        self.assertNotIn("not known", st_txt)
        self.assertNotIn("hansa up starts no coordinator", st_txt)

        exp = views.explain_text(self.desk)
        self.assertIn("hansa_helper", exp)
        self.assertNotIn("Claude's Agent tool", exp.replace("not .claude/agents/ or Claude's Agent tool", ""))

    def test_antigravity_cli_flag_parser_and_cost_robustness(self) -> None:
        """P2-4 & P2-6: CLI flag parsing, cost dedup/malformed values/thinking_tokens/classifier seat/turns."""
        # P2-4: flag parsing edge cases
        p_ver = cli._parse_antigravity_coordinator_args(["--version"])
        self.assertTrue(p_ver["version"])
        self.assertFalse(p_ver["print"])

        p_mod = cli._parse_antigravity_coordinator_args(["--model", "gemini-4-hydrogen", "--effort", "low", "-p", "- check this"])
        self.assertTrue(p_mod["print"])
        self.assertEqual(p_mod["model"], "gemini-4-hydrogen")
        self.assertEqual(p_mod["effort"], "low")
        self.assertEqual(p_mod["prompt"], "- check this")

        p_int = cli._parse_antigravity_coordinator_args(["--plain", "--model=gemini-4-neon", "--effort=high"])
        self.assertTrue(p_int["plain"])
        self.assertFalse(p_int["print"])
        self.assertEqual(p_int["model"], "gemini-4-neon")
        self.assertEqual(p_int["effort"], "high")

        # P2-6: coordinator_dirs skips antigravity; antigravity_rows deduplicates & survives bad types
        self._configure_ag_coordinator()
        self.assertFalse(any(name == "ag" for name, _ in cost.coordinator_dirs(self.desk)))

        fake_home = self.tmp / "cost-robust-home"
        tdir = fake_home / ".gemini" / "antigravity-cli" / "brain" / "dup-s1" / ".system_generated" / "logs"
        tdir.mkdir(parents=True)
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        (tdir / "transcript.jsonl").write_text(
            "\n".join([
                json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "created_at": now_iso,
                    "model": "gemini-4-neon",
                    "input_tokens": 2000,
                    "output_tokens": 300,
                    "thinking_tokens": 150,
                }),
                json.dumps({
                    "type": "PLANNER_RESPONSE",
                    "created_at": now_iso,
                    "model": "gemini-4-neon",
                    "input_tokens": "bad-number",
                    "output_tokens": None,
                }),
            ]) + "\n",
            encoding="utf-8",
        )
        # Duplicate session entry must NOT double-count
        write_json(
            self.desk.state_dir / runtime.ANTIGRAVITY_SESSIONS_FILE,
            [
                {"id": "dup-s1", "provider": "ag", "model": "gemini-4-neon", "home": str(fake_home), "at": time.time()},
                {"id": "dup-s1", "provider": "ag", "model": "gemini-4-neon", "home": str(fake_home), "at": time.time()},
            ],
        )
        (self.desk.state_dir / "approval-audit.jsonl").write_text(
            json.dumps({"timestamp": now_iso, "model": "gemini-2.5-flash-lite", "cost_usd": 0.001}) + "\n",
            encoding="utf-8",
        )
        rep = cost.report(self.desk, days=1)
        self.assertEqual(rep["work"]["coordinator_turns"], 2)
        # Deduped: 2000 + 300 + 150 = 2450 tokens (not 4900!)
        self.assertEqual(rep["by"]["seat"]["coordinator"]["tokens"], 2450)
        # Classifier seat rolls up to (coordinator), NOT (none)
        self.assertNotIn("(none)", rep["by"]["lane"])
        self.assertIn("(coordinator)", rep["by"]["lane"])

    def test_web_antigravity_status_verifies_live_pid_and_handles_non_dict_policy(self) -> None:
        """P2-5 & P1-5: /api/antigravity-status checks live PID, survives non-dict auto_approve, and POST rejects oversized/truncated."""
        skip_unless_ports(self)
        import http.client
        from hansa import coord_antigravity, web

        self._configure_ag_coordinator()
        # Write stale dead-PID status + corrupt non-dict auto_approve
        write_json(self.desk.state_dir / runtime.COORDINATOR_STATUS_FILE, {"pid": 99999999, "updated_at": time.time()})
        coord_antigravity.policy_path(self.desk).write_text(json.dumps({"auto_approve": "broken"}), encoding="utf-8")

        srv = web.start_web(self.desk, "127.0.0.1", 0)
        port = srv.server_address[1]
        token = self.desk.web_token()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/antigravity-status", headers={"Authorization": f"Bearer {token}"})
            r1 = conn.getresponse()
            body1 = json.loads(r1.read().decode("utf-8"))
            self.assertEqual(r1.status, 200)
            self.assertFalse(body1["running"])

            # Live PID + fresh timestamp -> running: True
            write_json(self.desk.state_dir / runtime.COORDINATOR_STATUS_FILE, {"pid": os.getpid(), "updated_at": time.time(), "busy": False})
            conn.request("GET", "/api/antigravity-status", headers={"Authorization": f"Bearer {token}"})
            r2 = conn.getresponse()
            body2 = json.loads(r2.read().decode("utf-8"))
            self.assertEqual(r2.status, 200)
            self.assertTrue(body2["running"])

            # P1-5: Oversized local POST body is rejected with 413
            conn.request(
                "POST",
                "/api/pause",
                body=b"",
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Hansa": "1",
                    "Content-Length": str(web.FORWARD_BODY_LIMIT + 1),
                },
            )
            r3 = conn.getresponse()
            r3.read()
            self.assertEqual(r3.status, 413)
            conn.close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
