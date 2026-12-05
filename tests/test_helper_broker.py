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
from tests.kit import setUpModule, skip_unless_unix_sockets  # noqa: E402,F401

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


if __name__ == "__main__":
    unittest.main()
