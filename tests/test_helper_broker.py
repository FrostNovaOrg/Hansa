"""Tests for Pseudo-Subagent HelperBroker & helper_mcp stdio proxy."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from hansa.acp_host import helper_broker, hook_rpc  # noqa: E402
from hansa.coord_antigravity import DEFAULT_POLICY  # noqa: E402
from tests.desk_case import DeskCase  # noqa: E402
from tests.kit import acp_module_tests, setUpModule, skip_unless_unix_sockets  # noqa: E402,F401

load_tests = acp_module_tests(__name__)

MOCK_HELPER_ACP = """
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

sys_append = ""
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
        send({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1, "agentInfo": {"name": "MockHelper", "version": "1"}}})
    elif method == "session/new":
        meta = msg["params"].get("_meta") or {}
        sys_append = ((meta.get("antigravity") or {}).get("systemPrompt") or {}).get("append", "")
        send({
            "jsonrpc": "2.0", "id": req_id,
            "result": {
                "sessionId": "hlp-sess-42",
                "configOptions": [
                    {"id": "model", "name": "Model", "category": "model", "type": "select", "currentValue": model,
                     "options": [{"value": "gemini-4-hydrogen", "name": "H"}, {"value": "gemini-4-neon", "name": "N"}]},
                    {"id": "thought_level", "name": "T", "category": "thought_level", "type": "select", "currentValue": thought,
                     "options": [{"value": "low", "name": "L"}, {"value": "medium", "name": "M"}, {"value": "high", "name": "H"}]},
                    {"id": "mode", "name": "Mode", "category": "mode", "type": "select", "currentValue": "default",
                     "options": [{"value": "default", "name": "D"}]},
                ],
            },
        })
    elif method == "session/set_config_option":
        cid = msg["params"]["configId"]
        val = msg["params"]["value"]
        if cid == "model":
            model = val
        elif cid == "thought_level":
            thought = val
        send({"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": [
            {"id": cid, "name": cid, "category": cid, "type": "select", "currentValue": val, "options": [{"value": val, "name": val}]}
        ]}})
    elif method == "session/prompt":
        sid = msg["params"]["sessionId"]
        txt = msg["params"]["prompt"][0]["text"]
        first_line = sys_append.splitlines()[0] if sys_append else ""
        reply = f"ROLE_HDR={first_line} MODEL={model} THOUGHT={thought} PROMPT={txt}"
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}}
        }})
        send({"jsonrpc": "2.0", "id": req_id, "result": {
            "stopReason": "end_turn",
            "usage": {"inputTokens": 500, "outputTokens": 40, "cachedReadTokens": 100, "thoughtTokens": 10, "totalTokens": 650},
        }})
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    else:
        send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": method}})
"""


class HelperBrokerTest(DeskCase):
    def test_load_helper_definitions_and_role_spec(self) -> None:
        for role in ("scout", "reviewer", "operator"):
            meta, body = helper_broker.load_helper_definition(role)
            self.assertTrue(body.strip(), role)
            model, thought, max_turns, prompt = helper_broker.resolve_helper_spec(
                role,
                coordinator_model="gemini-4-neon",
                desk_settings=self.desk.settings(),
                policy=DEFAULT_POLICY,
            )
            self.assertEqual(model, "gemini-4-neon")
            self.assertIn(f"[Hansa Helper Role: {role}]", prompt)
            self.assertGreaterEqual(max_turns, 1)
            self.assertIn(thought, ("low", "medium", "high", "xhigh"))

        # P1-9: Web page helpers_effort takes precedence over DEFAULT_POLICY per-role thought_level
        s_eff = self.desk.settings()
        s_eff["helpers_effort"] = "max"
        _, thought_max, _, _ = helper_broker.resolve_helper_spec(
            "scout",
            coordinator_model="gemini-4-neon",
            desk_settings=s_eff,
            policy=DEFAULT_POLICY,
        )
        self.assertEqual(thought_max, "xhigh")

    def test_broker_warm_pool_dispatch_usage_and_mcp_proxy(self) -> None:
        skip_unless_unix_sockets(self)
        mock_script = self.tmp / "mock_helper_acp.py"
        mock_script.write_text(MOCK_HELPER_ACP, encoding="utf-8")
        repo_dir = self.tmp / "repo-a"
        repo_dir.mkdir()

        async def run() -> None:
            sock = self.tmp / "broker-rpc.sock"
            srv = hook_rpc.HookRPCServer(sock)
            broker = helper_broker.HelperBroker(
                desk=self.desk,
                command_factory=lambda _role: [sys.executable, str(mock_script)],
                base_env=dict(os.environ),
                hook_rpc_socket=str(sock),
                authorized_repos=[repo_dir],
                policy=DEFAULT_POLICY,
                coordinator_model="gemini-4-neon",
                warm_pool=True,
                provider_name="ag",
            )
            helper_token = "per-launch-helper-token"
            srv.register("helper_call", lambda req: broker.run_helper(**(req.get("arguments") or {})),
                         token=helper_token)
            await srv.start()
            await broker.warm_up()
            try:
                # Reject outside-desk/outside-repo cwd
                bad = await broker.run_helper(role="scout", prompt="hi", cwd="/etc")
                self.assertFalse(bad["ok"])
                self.assertIn("outside", bad["error"])

                # Call via helper_mcp.py stdio subprocess -> Unix RPC -> warm standby HelperBroker
                env = {k: v for k, v in os.environ.items() if k != "HANSA_HELPER_RPC_TOKEN"}
                env["HANSA_HOOK_RPC_SOCKET"] = str(sock)
                rpc_req = json.dumps({
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {
                        "name": "hansa_helper",
                        "arguments": {
                            "role": "scout",
                            "prompt": "Find all TODOs",
                            "cwd": str(repo_dir),
                            "model": "gemini-4-hydrogen",
                            "thought_level": "low",
                        },
                    },
                }) + "\n"
                loop = asyncio.get_running_loop()

                def call_mcp(call_env):
                    return subprocess.run(
                        [sys.executable, str(REPO_ROOT / "hansa" / "acp_host" / "helper_mcp.py")],
                        input=rpc_req,
                        text=True,
                        capture_output=True,
                        env=call_env,
                        timeout=15,
                        check=True,
                    )

                # F-02: without the per-launch token the MCP proxy refuses (no helper run, no usage row)
                proc = await loop.run_in_executor(None, lambda: call_mcp(env))
                resp = json.loads(proc.stdout.strip())
                self.assertTrue(resp["result"]["isError"])
                self.assertIn("HANSA_HELPER_RPC_TOKEN", resp["result"]["content"][0]["text"])
                # a wrong token reaches the socket and is rejected there
                proc = await loop.run_in_executor(
                    None, lambda: call_mcp({**env, "HANSA_HELPER_RPC_TOKEN": "wrong"}))
                resp = json.loads(proc.stdout.strip())
                self.assertTrue(resp["result"]["isError"])
                self.assertIn("unauthorized", resp["result"]["content"][0]["text"])
                usage_path = self.desk.state_dir / helper_broker.HELPER_USAGE_FILE
                self.assertFalse(usage_path.exists())

                proc = await loop.run_in_executor(
                    None, lambda: call_mcp({**env, "HANSA_HELPER_RPC_TOKEN": helper_token}))
                resp = json.loads(proc.stdout.strip())
                self.assertFalse(resp["result"]["isError"])
                text = resp["result"]["content"][0]["text"]
                self.assertIn("ROLE_HDR=[Hansa Helper Role: scout]", text)
                self.assertIn("MODEL=gemini-4-hydrogen", text)
                self.assertIn("THOUGHT=low", text)

                # Verify helper usage logged for hansa cost attribution
                self.assertTrue(usage_path.is_file())
                rec = json.loads(usage_path.read_text(encoding="utf-8").splitlines()[-1])
                self.assertEqual(rec["seat"], "helper:scout")
                self.assertEqual(rec["provider"], "ag")  # A10
                self.assertEqual(rec["usage"]["in"], 500)
                self.assertEqual(rec["usage"]["out"], 50)
            finally:
                await broker.close()
                await srv.close()

        asyncio.run(run())


class _FakeStandby:
    def __init__(self, env):
        self.env = env
        self.is_running = True
        self.closed = 0
        self.fail_close = False

    async def close(self, **kw):
        self.closed += 1
        self.is_running = False
        if self.fail_close:
            raise RuntimeError("agy acp did not exit cleanly")


class HelperBrokerResetTest(DeskCase):
    """g4 Part 2: /login and /reconnect replace the idle warm helper standby; active helper runs are left alone."""

    def _broker(self, *, spawn_gate: asyncio.Event | None = None):
        spawned: list = []

        class Broker(helper_broker.HelperBroker):
            async def _spawn_driver(self, role, run_id, cwd):
                if spawn_gate is not None:
                    await spawn_gate.wait()
                drv = _FakeStandby(self._helper_env(role, run_id))
                spawned.append(drv)
                return drv

        broker = Broker(desk=self.desk, command_factory=lambda _role: ["agy"], base_env={"HOME": "/old/home"},
                        hook_rpc_socket="/tmp/h.sock", authorized_repos=[], policy=DEFAULT_POLICY,
                        coordinator_model="gemini-4-neon", warm_pool=True)
        return broker, spawned

    @staticmethod
    async def _settle(broker) -> None:
        task = broker._warm_task
        if task is not None:
            await asyncio.wait_for(task, timeout=10)

    def test_reset_replaces_the_idle_standby_with_one_on_the_new_env(self) -> None:
        async def run() -> None:
            broker, spawned = self._broker()
            await broker.warm_up()
            old = broker._standby
            self.assertEqual(old.env["HOME"], "/old/home")
            old.fail_close = True  # a failing close never stops the reset
            await broker.reset_warm_pool(base_env={"HOME": "/new/home", "HANSA_HELPER_RPC_TOKEN": "x"})
            self.assertEqual(old.closed, 1)
            self.assertEqual(broker.base_env["HOME"], "/new/home")
            await self._settle(broker)
            new = broker._standby
            self.assertIsNot(new, old)
            self.assertEqual(new.env["HOME"], "/new/home")
            self.assertNotIn("HANSA_HELPER_RPC_TOKEN", new.env)  # helpers never get the helper RPC token
            self.assertEqual(new.env["PROJECT_MEMORY_MODE"], "readonly")
            self.assertEqual(len(spawned), 2)
            await broker.close()

        asyncio.run(run())

    def test_reset_never_touches_an_active_helper_run(self) -> None:
        async def run() -> None:
            broker, _ = self._broker()
            active = _FakeStandby({"HOME": "/old/home"})
            broker._active_drivers["run-1"] = active
            await broker.reset_warm_pool(base_env={"HOME": "/new/home"})
            await self._settle(broker)
            self.assertEqual(active.closed, 0)
            self.assertIs(broker._active_drivers["run-1"], active)
            broker._active_drivers.clear()
            await broker.close()

        asyncio.run(run())

    def test_reset_cancels_a_warm_up_in_flight_and_a_closed_broker_does_not_rewarm(self) -> None:
        async def run() -> None:
            gate = asyncio.Event()
            broker, spawned = self._broker(spawn_gate=gate)
            broker.schedule_warm_up()
            first = broker._warm_task
            await asyncio.sleep(0)
            await broker.reset_warm_pool(base_env={"HOME": "/new/home"})
            self.assertTrue(first.done())  # the stale warm-up was stopped, not left to finish on the old env
            self.assertIsNotNone(broker._warm_task)
            self.assertIsNot(broker._warm_task, first)
            gate.set()
            await self._settle(broker)
            self.assertEqual([d.env["HOME"] for d in spawned], ["/new/home"])
            await broker.close()
            self.assertIsNone(broker._standby)
            await broker.reset_warm_pool(base_env={"HOME": "/x"})
            self.assertIsNone(broker._warm_task)  # closed: nothing is warmed again
            self.assertEqual(len(spawned), 1)

        asyncio.run(run())

    def test_t0114_reset_awaits_the_cancelled_warm_up_and_empties_the_slot_before_closing(self) -> None:
        """reset_warm_pool returns only once the cancelled warm-up has finished unwinding (no stale spawn on the old
        env can land later), and the old standby is closed with the slot already empty and the standby lock held,
        so a helper run cannot claim it meanwhile."""
        async def run() -> None:
            broker, _ = self._broker()
            await broker.warm_up()
            old = broker._standby
            seen: dict = {}
            real_close = old.close

            async def close(**kw):
                seen["slot"] = broker._standby
                seen["locked"] = broker._standby_lock.locked()
                await real_close(**kw)

            old.close = close
            unwound = asyncio.Event()

            async def slow_warm_up():
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    await asyncio.sleep(0.05)  # the cancelled warm-up takes a moment to unwind
                    unwound.set()
                    raise

            warm = asyncio.ensure_future(slow_warm_up())
            broker._warm_task = warm
            await asyncio.sleep(0)
            gate = asyncio.Event()  # keep the rescheduled warm-up from refilling the slot during the checks
            real_spawn = broker._spawn_driver

            async def gated_spawn(*a, **kw):
                await gate.wait()
                return await real_spawn(*a, **kw)

            broker._spawn_driver = gated_spawn
            await broker.reset_warm_pool(base_env={"HOME": "/new/home"})
            self.assertTrue(unwound.is_set())  # awaited, not only cancelled
            self.assertTrue(warm.cancelled())
            self.assertEqual(seen, {"slot": None, "locked": True})
            self.assertEqual(old.closed, 1)
            self.assertIsNone(broker._standby)
            self.assertIsNot(broker._warm_task, warm)
            gate.set()
            await self._settle(broker)
            self.assertEqual(broker._standby.env["HOME"], "/new/home")
            await broker.close()

        asyncio.run(run())


# helper_mcp.py run as its own process with _call_broker replaced by a delay (no socket): stdio, threads and framing
MCP_DELAY_WRAPPER = """
import json, sys, threading, time
sys.path.insert(0, sys.argv[1])
from hansa.acp_host import helper_mcp

delay = float(sys.argv[2])
running = {"now": 0, "peak": 0}
lock = threading.Lock()

def fake_call(arguments):
    with lock:
        running["now"] += 1
        running["peak"] = max(running["peak"], running["now"])
    time.sleep(delay)
    with lock:
        peak = running["peak"]
        running["now"] -= 1
    return {"content": [{"type": "text", "text": f"{arguments.get('prompt')} peak={peak}"}], "isError": False}

helper_mcp._call_broker = fake_call
raise SystemExit(helper_mcp.main())
"""


def _tool_call(req_id, prompt, **extra):
    return {"jsonrpc": "2.0", "id": req_id, "method": "tools/call",
            "params": {"name": "hansa_helper", "arguments": {"role": "scout", "prompt": prompt, **extra}}}


class HelperMCPConcurrencyTest(unittest.TestCase):
    """g10 Part 1: parallel hansa_helper calls run at the same time; response frames never interleave."""

    def _run_main(self, data: bytes, fake_call):
        import io
        import time
        from unittest import mock

        from hansa.acp_host import helper_mcp

        stdin = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8")
        out = io.BytesIO()
        stdout = io.TextIOWrapper(out, encoding="utf-8")
        with mock.patch.object(helper_mcp, "_call_broker", fake_call), \
                mock.patch.object(sys, "stdin", stdin), mock.patch.object(sys, "stdout", stdout):
            t0 = time.monotonic()
            rc = helper_mcp.main()
            took = time.monotonic() - t0
        self.assertEqual(rc, 0)
        return out.getvalue(), took

    def test_two_overlapping_tool_calls_run_concurrently_in_process(self) -> None:
        import threading
        import time

        delay = 0.8
        both_in = threading.Barrier(2, timeout=10)  # broken (and the test failed) if the calls ran one after another

        def fake_call(arguments):
            both_in.wait()
            time.sleep(delay)
            return {"content": [{"type": "text", "text": arguments["prompt"]}], "isError": False}

        data = "".join(json.dumps(m) + "\n" for m in (
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            _tool_call(11, "first"),
            _tool_call(12, "second"),
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        )).encode("utf-8")
        raw, took = self._run_main(data, fake_call)
        frames = [json.loads(line) for line in raw.decode("utf-8").splitlines()]  # each line one whole frame
        by_id = {f["id"]: f for f in frames}
        self.assertEqual(sorted(by_id), [1, 2, 11, 12])
        self.assertEqual(len(frames), 4)
        self.assertEqual(by_id[11]["result"]["content"][0]["text"], "first")
        self.assertEqual(by_id[12]["result"]["content"][0]["text"], "second")
        for f in frames:
            self.assertEqual(f["jsonrpc"], "2.0")
        self.assertLess(took, 2 * delay)  # wall time under the sum of the two delays
        # the light ping is answered inline before the slow tool calls finish
        self.assertLess([f["id"] for f in frames].index(2), [f["id"] for f in frames].index(11))

    def test_lsp_framed_calls_answer_whole_frames(self) -> None:
        import threading

        both_in = threading.Barrier(2, timeout=10)

        def fake_call(arguments):
            both_in.wait()
            return {"content": [{"type": "text", "text": arguments["prompt"] * 2000}], "isError": False}

        data = b""
        for msg in (_tool_call("a", "x"), _tool_call("b", "y")):
            body = json.dumps(msg).encode("utf-8")
            data += f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
        raw, _ = self._run_main(data, fake_call)
        got = {}
        while raw:
            head, _, rest = raw.partition(b"\r\n\r\n")
            self.assertTrue(head.startswith(b"Content-Length: "), head[:40])
            length = int(head.split(b":", 1)[1])
            frame = json.loads(rest[:length].decode("utf-8"))
            got[frame["id"]] = frame["result"]["content"][0]["text"]
            raw = rest[length:]
        self.assertEqual(got, {"a": "x" * 2000, "b": "y" * 2000})

    def test_a_failing_tool_call_still_answers_its_own_id(self) -> None:
        def fake_call(arguments):
            raise RuntimeError("boom")

        raw, _ = self._run_main((json.dumps(_tool_call(5, "x")) + "\n").encode("utf-8"), fake_call)
        frame = json.loads(raw.decode("utf-8"))
        self.assertEqual(frame["id"], 5)
        self.assertEqual(frame["error"]["code"], -32603)

    def test_two_overlapping_tool_calls_run_concurrently_over_real_stdio(self) -> None:
        import tempfile
        import time

        delay = 1.0
        with tempfile.TemporaryDirectory() as tmp:
            wrapper = Path(tmp) / "mcp_delay_wrapper.py"
            wrapper.write_text(MCP_DELAY_WRAPPER, encoding="utf-8")
            data = "".join(json.dumps(m) + "\n" for m in (_tool_call(1, "one"), _tool_call(2, "two")))
            t0 = time.monotonic()
            proc = subprocess.run([sys.executable, str(wrapper), str(REPO_ROOT), str(delay)], input=data, text=True,
                                  capture_output=True, timeout=30, check=True)
            took = time.monotonic() - t0
        frames = [json.loads(line) for line in proc.stdout.splitlines()]
        texts = {f["id"]: f["result"]["content"][0]["text"] for f in frames}
        self.assertEqual(sorted(texts), [1, 2])
        self.assertTrue(texts[1].startswith("one "))
        self.assertTrue(texts[2].startswith("two "))
        self.assertIn("peak=2", " ".join(texts.values()))  # both calls were in flight at once
        self.assertLess(took, 2 * delay + 1.5)  # under the serialized sum plus interpreter start-up room

    def test_background_response_and_schema(self) -> None:
        from unittest import mock

        from hansa.acp_host import helper_mcp

        props = helper_mcp.TOOLS[0]["inputSchema"]["properties"]
        self.assertEqual(props["background"]["type"], "boolean")
        self.assertIn("run_id", props["background"]["description"])
        self.assertNotIn("background", helper_mcp.TOOLS[0]["inputSchema"]["required"])
        # background is the default; background=false is the opt-in inline wait
        self.assertIs(props["background"]["default"], True)
        for word in ("background by default", "background=false", "inline"):
            self.assertIn(word, props["background"]["description"])
        desc = helper_mcp.TOOLS[0]["description"]
        for word in ("background by default", "run_id", "background=false", "HANSA_HELPER_BASH", "hansa show",
                     "grep/find/ls/cat/head/wc", "NOT raw git", "desk root", "hansa diff"):
            self.assertIn(word, desc)

        replies = [
            {"ok": True, "background": True, "run_id": "abc123def456", "role": "scout", "model": "gemini-4-hydrogen",
             "thought_level": "low", "status": "running"},
            {"ok": True, "role": "scout", "model": "gemini-4-neon", "thought_level": "high", "tool_calls": 3,
             "duration_ms": 120, "output": "the report"},
        ]

        class FakeSock:
            def __init__(self, *_a):
                self._reply = json.dumps(replies.pop(0)).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def settimeout(self, _t): ...
            def connect(self, _p): ...
            def sendall(self, _d): ...
            def shutdown(self, _h): ...

            def recv(self, _n):
                out, self._reply = self._reply, b""
                return out

        env = {"HANSA_HOOK_RPC_SOCKET": "/x.sock", helper_mcp.TOKEN_ENV: "t"}
        with mock.patch.object(helper_mcp.socket, "socket", FakeSock), mock.patch.dict(os.environ, env):
            bg = helper_mcp._call_broker({"role": "scout", "prompt": "p", "background": True})
            sync = helper_mcp._call_broker({"role": "scout", "prompt": "p"})
        self.assertFalse(bg["isError"])
        text = bg["content"][0]["text"]
        for word in ("scout", "abc123def456", "gemini-4-hydrogen", "low", "background", "[hansa]"):
            self.assertIn(word, text)
        # the synchronous answer keeps its format
        self.assertEqual(sync["content"][0]["text"],
                         "[hansa_helper:scout | model=gemini-4-neon | thought=high | calls=3 | 120ms]\n\nthe report")


class HelperBrokerBackgroundTest(DeskCase):
    """g10 Part 1: the broker side of background runs (run id, flags, events tagged with the run id)."""

    def _broker(self, events):
        return helper_broker.HelperBroker(
            desk=self.desk, command_factory=lambda _r: [], base_env={}, hook_rpc_socket="", authorized_repos=[],
            policy={}, coordinator_model="gemini-4-neon", on_event=events.append, warm_pool=True)

    def test_prepare_call_checks_without_starting_anything(self) -> None:
        broker = self._broker([])
        self.assertFalse(broker.prepare_call(role="builder", prompt="x")["ok"])
        self.assertFalse(broker.prepare_call(role="scout", prompt=" ")["ok"])
        self.assertIn("outside", broker.prepare_call(role="scout", prompt="x", cwd="/etc")["error"])
        for turns in (500, 0, 1.5, True, "2.5", "9" * 5000, "0" * 5000, "-0", "+" + "0" * 4000 + "201"):
            self.assertIn("max_turns", broker.prepare_call(role="scout", prompt="x", max_turns=turns)["error"])
        self.assertIn("cwd", broker.prepare_call(role="scout", prompt="x", cwd=False)["error"])
        self.assertEqual(helper_broker.parse_max_turns("0" * 5000 + "1"), (1, ""))
        self.assertEqual(helper_broker.parse_max_turns("+" + "0" * 5000 + "200"), (200, ""))
        spec = broker.prepare_call(role=" Reviewer ", prompt="x", max_turns="200")
        self.assertTrue(spec["ok"])
        self.assertEqual((spec["role"], spec["max_turns"], spec["cwd"]), ("reviewer", 200, self.desk.root))
        self.assertIsNone(broker._standby)
        self.assertEqual(broker.active_runs, {})

    def test_prepare_call_refuses_non_string_arguments_cleanly(self) -> None:
        broker = self._broker([])
        for role in (123, ["scout"], True, None, {"r": "scout"}, 1.5):
            with self.subTest(role=role):
                res = broker.prepare_call(role=role, prompt="x")
                self.assertFalse(res["ok"])
                self.assertIn("role", res["error"])
        for prompt in (123, ["look"], True, None, {"p": "x"}, 0):
            with self.subTest(prompt=prompt):
                res = broker.prepare_call(role="scout", prompt=prompt)
                self.assertFalse(res["ok"])
                self.assertIn("prompt", res["error"])
        for name in ("model", "thought_level"):
            for value in (123, ["gemini-4-neon"], True, False, {"x": 1}, 2.5):
                with self.subTest(name=name, value=value):
                    res = broker.prepare_call(role="scout", prompt="x", **{name: value})
                    self.assertFalse(res["ok"])
                    self.assertIn(name, res["error"])
                    self.assertIn("string", res["error"])
        long = broker.prepare_call(role=list(range(1000)), prompt="x")["error"]
        self.assertLess(len(long), 200)  # a refused value is shown bounded
        # None or a string still passes for model and thought_level
        for model, thought in ((None, None), ("", ""), ("gemini-4-hydrogen", "low")):
            with self.subTest(model=model, thought=thought):
                self.assertTrue(broker.prepare_call(role="scout", prompt="x", model=model, thought_level=thought)["ok"])
        spec = broker.prepare_call(role="scout", prompt="x", model="gemini-4-hydrogen", thought_level="low")
        self.assertEqual((spec["model"], spec["thought_level"]), ("gemini-4-hydrogen", "low"))
        # run_helper refuses the same way, before starting anything
        res = asyncio.run(broker.run_helper(role="scout", prompt=["x"]))
        self.assertFalse(res["ok"])
        self.assertIn("prompt", res["error"])
        self.assertIsNone(broker._standby)
        self.assertEqual(broker.active_runs, {})

    def test_event_callback_tags_the_run_id(self) -> None:
        events: list = []
        broker = self._broker(events)
        cb = broker._event_callback("run-a")
        cb({"type": "text_chunk", "role": "helper:scout", "session_id": "s"})
        cb({"type": "text_chunk", "run_id": "kept"})
        self.assertEqual([e["run_id"] for e in events], ["run-a", "kept"])
        self.assertEqual(broker._event_callback(helper_broker.STANDBY_RUN_ID), events.append)  # a standby has no run

    def test_a_claimed_standby_runs_in_the_background_with_its_events_tagged(self) -> None:
        events: list = []
        broker = self._broker(events)

        class Standby:
            def __init__(self):
                self.is_running = True
                self.session_id = ""
                self.transcript = None
                self.role = "helper:standby"
                self._on_event = broker._event_callback(helper_broker.STANDBY_RUN_ID)
                self._on_permission = None
                self.closed = False

            async def new_session(self, **_kw):
                from hansa.acp_host.session_driver import TranscriptBuffer

                self.session_id = "hlp-standby"
                self.transcript = TranscriptBuffer()

            async def prompt(self, text, **kw):
                self.ctx = broker.lookup_session(self.session_id, helper_broker.STANDBY_RUN_ID)
                res = self._on_event({"type": "text_chunk", "role": self.role, "session_id": self.session_id})
                if asyncio.iscoroutine(res):
                    await res
                return {"text": "done", "usage": {}, "tool_calls_count": 0}

            async def close(self, **_kw):
                self.closed = True

        standby = Standby()
        broker._standby = standby
        broker.schedule_warm_up = lambda: None

        res = asyncio.run(broker.run_helper(role="scout", prompt="look", run_id="given-run-id", background=True,
                                            launch_origin="principal"))
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["run_id"], "given-run-id")
        self.assertTrue(res["background"])
        self.assertTrue(standby.ctx.background)
        self.assertTrue(standby.ctx.from_standby)
        self.assertEqual(standby.ctx.launch_origin, "principal")
        self.assertEqual(events, [{"type": "text_chunk", "role": "helper:scout", "session_id": "hlp-standby",
                                   "run_id": "given-run-id"}])
        self.assertTrue(standby.closed)


if __name__ == "__main__":
    unittest.main()
