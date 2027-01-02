#!/usr/bin/env python3
"""POST /v1/tokenize: the count, in the shapes of Strata and llama.cpp, and that the route
is held to what a chat is. A mock engine and a mock rig-switch, ephemeral ports."""
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path

HERE = Path(__file__).resolve().parent
for p in (str(HERE), str(HERE.parent)):
    if p not in sys.path:
        sys.path.insert(0, p)

import gateway  # noqa: E402
from test_maintenance import RigSwitch, _json, serve  # noqa: E402

TEXT = "a private sentence, é"
STRATA = {"count": 7, "tokens": [1, 2, 3, 4, 5, 6, 7], "max_model_len": 4096, "token_strs": None}


class Engine(BaseHTTPRequestHandler):
    """.reply and .wait are the answer to /tokenize; .asked is what came to it."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        _json(self, 200, {"object": "list", "data": [{"id": "m"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/chat/completions":
            return _json(self, 200, {"choices": [], "usage": {"prompt_tokens": 40,
                                                              "completion_tokens": 20}})
        if self.path != "/tokenize":                # not under /v1: llama.cpp has it at the root
            return _json(self, 404, {"error": {"message": "File Not Found"}})
        self.server.asked.append(body)
        self.server.gone.wait(self.server.wait)
        try:
            _json(self, *self.server.reply)
        except OSError:
            pass                                    # the gateway had stopped waiting


class TokenizeTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="rgw-tokenize-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.engine = serve(Engine, asked=[], reply=(200, STRATA), wait=0, gone=threading.Event())
        self.rig = serve(RigSwitch, machine="main", models=[
            {"id": "m", "label": "M", "engine": "strata", "state": "active", "restricted": False},
            {"id": "stopped", "label": "S", "engine": "strata", "state": "inactive", "restricted": False}])
        self.cfg = self.dir / "gateway.toml"
        self.cfg.write_text(f'''
region_policy = "enforce"
users_file = "{self.dir / 'users.json'}"
usage_log = "{self.dir / 'usage.jsonl'}"
[[machine]]
name = "main"
display_name = "CA-1"
region = "CA"
catalog = "http://127.0.0.1:{self.rig.server_address[1]}"
auto_switch = true
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:{self.engine.server_address[1]}/v1"
''')
        cfg = gateway.load_config(self.cfg)
        self.users = gateway.Users(self.dir / "users.json")
        self.key = self.users.add("owner", switch=True, regions=["CA"])
        self.gw = gateway.Gateway(cfg, self.users, gateway.UsageLog(
            self.dir / "usage.jsonl", cfg.secrets, echo=False))
        self.srv = gateway.make_server(self.gw, "127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        for s in (self.engine, self.rig, self.srv):
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)
        self.addCleanup(self.engine.gone.set)

    def ask(self, key="", model="CA-1/m", path="/v1/tokenize", **body):
        body = {"model": model, **(body or {"content": TEXT})}
        headers = {"Content-Type": "application/json"}
        if key is not None:
            headers["Authorization"] = f"Bearer {key or self.key}"
        r = urllib.request.Request(f"http://127.0.0.1:{self.srv.server_address[1]}{path}",
                                   json.dumps(body).encode(), headers)
        try:
            with urllib.request.urlopen(r, timeout=30) as got:
                return got.status, json.loads(got.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())["error"].get("code")

    def lines(self):
        log = self.dir / "usage.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def customer(self, **terms):
        return self.users.create_key("a@example.com", "l", gateway.KeyDefaults(
            {"regions": ["CA"], **terms}))[0]

    def test_the_count_of_strata(self):
        self.assertEqual(self.ask(), (200, {"model": "CA-1/m", "count": 7}))     # and no token ids
        self.assertEqual(self.engine.asked, [{"content": TEXT}])

    def test_the_count_of_llama_cpp(self):
        self.engine.reply = (200, {"tokens": [5, 6, 7]})
        self.assertEqual(self.ask(), (200, {"model": "CA-1/m", "count": 3}))
        self.engine.reply = (200, {"tokens": []})
        self.assertEqual(self.ask(content=""), (200, {"model": "CA-1/m", "count": 0}))

    def test_no_key_is_401(self):
        self.assertEqual(self.ask(key=None)[0], 401)
        self.assertEqual(self.ask(key="not-a-key")[0], 401)
        self.assertEqual(self.engine.asked, [])

    def test_another_region_is_403(self):
        key = self.users.add("abroad", regions=["US"])
        self.assertEqual(self.ask(key=key), (403, "region_not_allowed"))
        self.assertEqual(self.engine.asked, [])

    def test_an_unknown_model_is_404(self):
        self.assertEqual(self.ask(model="CA-1/none"), (404, "model_not_found"))
        self.assertEqual(self.engine.asked, [])

    def test_a_stopped_model_is_409_and_is_not_started(self):
        """Even for a key that may switch: a chat by it would start the model."""
        self.assertEqual(self.ask(model="CA-1/stopped"), (409, "model_not_running"))
        switches = lambda: [h for h in self.rig.hits if h[0] == "switch"]    # noqa: E731
        self.assertEqual((switches(), self.engine.asked), ([], []))
        self.assertEqual(self.ask(model="CA-1/stopped", path="/v1/chat/completions", messages=[])[0], 200)
        self.assertEqual(switches(), [("switch", "stopped")])

    def test_used_up_daily_tokens_are_429_and_a_count_spends_none(self):
        key = self.customer(daily_token_budget=50)
        for _ in range(3):
            self.assertEqual(self.ask(key=key)[0], 200)
        self.assertEqual(self.gw.quota.used("person:a@example.com"), 0)
        self.assertEqual(self.ask(key=key, path="/v1/chat/completions", messages=[])[0], 200)
        self.assertEqual(self.ask(key=key), (429, "person_daily_tokens"))
        self.assertEqual(len(self.engine.asked), 3)

    def test_it_shares_the_rate_limit_of_chats(self):
        key = self.customer(rate_limit_per_min=2)
        self.assertEqual(self.ask(key=key, path="/v1/chat/completions", messages=[])[0], 200)
        self.assertEqual(self.ask(key=key)[0], 200)
        self.assertEqual(self.ask(key=key), (429, "person_rate_limited"))

    def test_too_large_is_413_before_a_rate_slot_is_taken(self):
        key = self.customer(rate_limit_per_min=1)
        most = gateway.TOKENIZE_MAX_BYTES
        self.assertEqual(most, 8 * 1024 * 1024)
        self.assertEqual(self.ask(key=key, content="x" * (most + 1)), (413, "too_large"))
        # bytes, not characters
        self.assertEqual(self.ask(key=key, content="é" * (most // 2 + 1)), (413, "too_large"))
        self.assertEqual(self.engine.asked, [])
        self.assertEqual(self.ask(key=key, content="x" * most)[0], 200)      # the one slot

    def test_what_is_not_text_is_400(self):
        for body in ({"content": None}, {"content": ["x"]}, {"messages": []}):
            self.assertEqual(self.ask(**body), (400, "bad_content"))

    def test_no_count_from_the_engine_is_502(self):
        for reply in ((200, {"x": 1}), (200, []), (200, {"count": True}), (200, {"count": "7"}),
                      (400, {"error": {"message": TEXT}}), (500, None)):
            self.engine.reply = reply
            self.assertEqual(self.ask(), (502, "upstream_error"), reply)

    def test_an_engine_that_does_not_answer_is_502(self):
        before, gateway.TOKENIZE_TIMEOUT_S = gateway.TOKENIZE_TIMEOUT_S, 0.3
        self.addCleanup(setattr, gateway, "TOKENIZE_TIMEOUT_S", before)
        self.engine.wait = 10
        started = time.monotonic()
        self.assertEqual(self.ask(), (502, "upstream_error"))
        self.assertLess(time.monotonic() - started, 5)

    def test_the_text_is_never_in_the_usage_log(self):
        self.ask()
        self.ask(model="CA-1/none")
        self.ask(model="CA-1/stopped")
        self.engine.reply = (400, {"error": {"message": f"cannot read {TEXT}"}})
        self.ask()
        lines = self.lines()
        self.assertEqual([x["status"] for x in lines], [200, 404, 409, 400])
        self.assertEqual([(x["tokens_in"], x["tokens_out"]) for x in lines], [(0, 0)] * 4)
        raw = (self.dir / "usage.jsonl").read_text()
        for part in (TEXT, json.dumps(TEXT)[1:-1], "private", "sentence"):
            self.assertNotIn(part, raw)


if __name__ == "__main__":
    unittest.main()
