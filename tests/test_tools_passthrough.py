#!/usr/bin/env python3
"""tools, tool_choice and parallel_tool_calls pass through the gateway untouched.

The Chat tool loop (TASK-tools.md part 1) needs three things proven against a
mock engine — no rig-switch, no real port, everything on 127.0.0.1 ephemeral:

  * a non-streaming request carries `tools`, `tool_choice` and
    `parallel_tool_calls` to the engine byte-identical, and the JSON reply's
    `tool_calls` comes back to the client untouched (only `model` is rewritten
    to the gateway id);
  * a streaming request's SSE passes through line-for-line, including
    `tool_call` deltas split across chunks;
  * a follow-up request with `role: "tool"` messages and an assistant message
    carrying `tool_calls` is forwarded unchanged.

Run:  /usr/bin/python3.12 -m unittest tests.test_tools_passthrough -v
"""
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import gateway  # noqa: E402

LIVE_ID = "qwen4-tools-mock"

# A tools request, as aiui's Chat sends it: two function tools, tool_choice
# and parallel_tool_calls set, plus a system+user conversation.
TOOLS = [
    {"type": "function", "function": {
        "name": "web_search",
        "description": "Search the web.",
        "parameters": {"type": "object",
                       "properties": {"query": {"type": "string"}},
                       "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "fetch_url",
        "description": "Read one URL as text.",
        "parameters": {"type": "object",
                       "properties": {"url": {"type": "string"}},
                       "required": ["url"]}}},
]
MESSAGES = [
    {"role": "system", "content": "You are a helpful, precise assistant."},
    {"role": "user", "content": "What is the weather in Montreal?"},
]
# The follow-up: the assistant's tool call, then the tool's answer.
FOLLOWUP_MESSAGES = MESSAGES + [
    {"role": "assistant", "content": None, "tool_calls": [
        {"id": "call_1", "type": "function",
         "function": {"name": "web_search",
                      "arguments": "{\"query\": \"Montreal weather\"}"}}]},
    {"role": "tool", "tool_call_id": "call_1",
     "content": "Snow, -4C in Montreal."},
]


def sse_chunk(delta: dict, finish=None, usage=None) -> bytes:
    return b"data: " + json.dumps(
        {"id": "c1", "object": "chat.completion.chunk", "created": 1,
         "model": LIVE_ID,
         "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
         **({"usage": usage} if usage else {})}).encode() + b"\n\n"


class EngineState:
    """What the mock engine does and what it saw."""

    def __init__(self):
        self.lock = threading.Lock()
        self.seen: list[dict] = []
        self.mode = "json_tools"     # json_tools | sse_tools | plain


class Engine(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state: EngineState = None

    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            return self._json(200, {"object": "list", "data": [{"id": LIVE_ID}]})
        return self._json(404, {"error": "no route"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n) or b"{}")
        with self.state.lock:
            self.state.seen.append(body)
        mode = self.state.mode
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            if mode == "sse_tools":
                # A tool call assembled from three deltas, then [DONE]. The
                # arguments arrive split, exactly like a real engine streams.
                self.wfile.write(sse_chunk(
                    {"role": "assistant", "tool_calls": [
                        {"index": 0, "id": "call_9", "type": "function",
                         "function": {"name": "web_search", "arguments": ""}}]}))
                self.wfile.write(sse_chunk(
                    {"tool_calls": [{"index": 0,
                                     "function": {"arguments": "{\"que"}}]}))
                self.wfile.write(sse_chunk(
                    {"tool_calls": [{"index": 0,
                                     "function": {"arguments": "ry\": \"Montreal\"}"}}]}))
                self.wfile.write(sse_chunk({}, finish="tool_calls"))
            else:
                self.wfile.write(sse_chunk({"role": "assistant", "content": "ok"}))
                self.wfile.write(sse_chunk({}, finish="stop",
                                           usage={"prompt_tokens": 3, "completion_tokens": 1}))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return
        if mode == "json_tools":
            return self._json(200, {
                "id": "c1", "object": "chat.completion", "created": 1,
                "model": LIVE_ID,
                "choices": [{"index": 0, "finish_reason": "tool_calls",
                             "message": {
                                 "role": "assistant", "content": None,
                                 "tool_calls": [
                                     {"id": "call_1", "type": "function",
                                      "function": {"name": "web_search",
                                                   "arguments": "{\"query\": \"Montreal weather\"}"}}]}}],
                "usage": {"prompt_tokens": 40, "completion_tokens": 12}})
        return self._json(200, {
            "id": "c1", "object": "chat.completion", "created": 1,
            "model": LIVE_ID,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "Snow, -4C."}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 4}})


def call(url, body=None, token=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    if data:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            ctype = r.headers.get("Content-Type", "")
            return r.status, (json.loads(raw) if "json" in ctype else raw), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


class ToolsPassthroughTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="rgw-tools-")
        cls.state = EngineState()
        cls.engine = ThreadingHTTPServer(("127.0.0.1", 0),
                                         type("Bound", (Engine,), {"state": cls.state}))
        threading.Thread(target=cls.engine.serve_forever, daemon=True).start()
        eport = cls.engine.server_address[1]

        # The gateway in-process: one machine, no rig-switch (nothing to
        # switch — the engine is up), one catch-all upstream at the mock.
        cfg_text = f"""
bind = "127.0.0.1"
port = 0
users_file = "{Path(cls.tmp.name) / 'users.json'}"
usage_log = "{Path(cls.tmp.name) / 'usage.jsonl'}"
catalog_ttl_s = 0
ready_timeout_s = 5
read_timeout_s = 20

[[machine]]
name = "mock"
display_name = "MOCK-1"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:{eport}/v1"
"""
        cfg_path = Path(cls.tmp.name) / "gateway.toml"
        cfg_path.write_text(cfg_text)
        cfg = gateway.load_config(cfg_path)
        users = gateway.Users(Path(cls.tmp.name) / "users.json")
        cls.key = users.add("tester")
        usage = gateway.UsageLog(Path(cls.tmp.name) / "usage.jsonl", cfg.secrets)
        gw = gateway.Gateway(cfg, users, usage)
        cls.srv = gateway.make_server(gw, "127.0.0.1", 0)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.gw_port = cls.srv.server_address[1]
        cls.url = f"http://127.0.0.1:{cls.gw_port}/v1/chat/completions"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.engine.shutdown()
        cls.engine.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        with self.state.lock:
            self.state.seen.clear()
            self.state.mode = "json_tools"

    def send(self, body, stream=False):
        payload = {"model": "MOCK-1/" + LIVE_ID, **body}
        if stream:
            payload["stream"] = True
        code, raw, headers = call(self.url, payload, token=self.key)
        self.assertEqual(code, 200, raw if isinstance(raw, bytes) else "")
        return raw, headers

    # -- 1. tools, tool_choice, parallel_tool_calls reach the engine unchanged
    def test_tool_fields_reach_the_engine_byte_identical(self):
        body = {"messages": MESSAGES, "tools": TOOLS,
                "tool_choice": "auto", "parallel_tool_calls": True,
                "temperature": 0.3}
        self.send(body)
        seen = self.state.seen[-1]
        self.assertEqual(seen["tools"], TOOLS)
        self.assertEqual(seen["tool_choice"], "auto")
        self.assertIs(seen["parallel_tool_calls"], True)
        self.assertEqual(seen["temperature"], 0.3)
        self.assertEqual(seen["messages"], MESSAGES)
        # only the model is rewritten; nothing else is added or dropped
        self.assertEqual(seen["model"], LIVE_ID)
        self.assertEqual(set(seen), {"model", "messages", "tools", "tool_choice",
                                     "parallel_tool_calls", "temperature"})

    def test_tool_choice_none_and_forced_function_survive(self):
        for choice in ("none", {"type": "function",
                                "function": {"name": "fetch_url"}}):
            with self.subTest(choice=choice):
                self.send({"messages": MESSAGES, "tools": TOOLS, "tool_choice": choice})
                self.assertEqual(self.state.seen[-1]["tool_choice"], choice)

    # -- 2. the JSON reply's tool_calls come back untouched
    def test_json_reply_tool_calls_pass_back_unchanged(self):
        raw, _ = self.send({"messages": MESSAGES, "tools": TOOLS,
                            "tool_choice": "auto"})
        msg = raw["choices"][0]["message"]
        self.assertEqual(msg["tool_calls"], [
            {"id": "call_1", "type": "function",
             "function": {"name": "web_search",
                          "arguments": "{\"query\": \"Montreal weather\"}"}}])
        self.assertEqual(raw["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(raw["model"], "MOCK-1/" + LIVE_ID)  # the gateway id

    # -- 3. SSE passes through line for line, tool_call deltas included
    def test_streamed_tool_call_deltas_pass_through_untouched(self):
        self.state.mode = "sse_tools"
        raw, _ = self.send({"messages": MESSAGES, "tools": TOOLS}, stream=True)
        lines = [ln for ln in raw.decode().split("\n\n") if ln.startswith("data:")]
        self.assertEqual(len(lines), 5)          # 4 chunks + [DONE]
        # reassemble the streamed arguments: what the client got must be the
        # engine's own chunks, unmodified
        args = ""
        for ln in lines[:-1]:
            chunk = json.loads(ln[len("data: "):])
            for tc in chunk["choices"][0]["delta"].get("tool_calls") or []:
                args += tc["function"].get("arguments", "")
                if "id" in tc:
                    self.assertEqual(tc["id"], "call_9")   # id present, untouched
                    self.assertEqual(tc["function"]["name"], "web_search")
        self.assertEqual(json.loads(args), {"query": "Montreal"})
        self.assertEqual(lines[-1], "data: [DONE]")

    # -- 4. role "tool" messages and assistant tool_calls are forwarded as-is
    def test_followup_with_tool_messages_is_forwarded(self):
        self.state.mode = "plain"
        body = {"messages": FOLLOWUP_MESSAGES, "tools": TOOLS,
                "tool_choice": "auto", "parallel_tool_calls": False}
        raw, _ = self.send(body)
        seen = self.state.seen[-1]
        self.assertEqual(seen["messages"], FOLLOWUP_MESSAGES)
        self.assertEqual(seen["parallel_tool_calls"], False)
        self.assertEqual(raw["choices"][0]["message"]["content"], "Snow, -4C.")

    def test_streamed_followup_with_tool_messages_is_forwarded(self):
        self.state.mode = "plain"
        self.send({"messages": FOLLOWUP_MESSAGES, "tools": TOOLS}, stream=True)
        self.assertEqual(self.state.seen[-1]["messages"], FOLLOWUP_MESSAGES)

    # -- 5. no tool content leaks into the usage log
    def test_usage_log_carries_no_message_content(self):
        marker = "UNIQUE-QUERY-markers-4471"
        self.send({"messages": [{"role": "user", "content": marker}], "tools": TOOLS})
        log = Path(self.tmp.name) / "usage.jsonl"
        for line in log.read_text().splitlines():
            self.assertNotIn(marker, line)
            rec = json.loads(line)
            self.assertNotIn("messages", rec)
            self.assertNotIn("tools", rec)


if __name__ == "__main__":
    unittest.main(verbosity=2)