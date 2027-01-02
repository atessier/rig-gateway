#!/usr/bin/env python3
"""The real context (F1), no duplicate ids (F2), structured
429s (F3) and `explain` (F4), against fakes with the live shapes.

The fakes answer exactly the paths the real engines do and 404 any other: an
OpenAI API under /v1, and /props at the root only (llama.cpp's
server_register_routes). A mock that took any path ending in /props is what
hid F1. Everything listens on ephemeral 127.0.0.1 ports.
"""
import contextlib
import datetime
import io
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
from test_maintenance import RigSwitch, _json, req, serve  # noqa: E402

ENGINE_KEY = "engine-key-not-real-f1"


class RealPathsEngine(BaseHTTPRequestHandler):
    """.ids, .n_ctx, and .key when it wants one (on every path, /props too)."""

    def log_message(self, *a):
        pass

    def _open(self):
        self.server.hits.append((self.command, self.path, self.headers.get("Authorization")))
        if self.server.key and self.headers.get("Authorization") != f"Bearer {self.server.key}":
            _json(self, 401, {"error": {"message": "Invalid API Key"}})
            return False
        return True

    def do_GET(self):
        if not self._open():
            return
        if self.path == "/v1/models":
            return _json(self, 200, {"object": "list",
                                     "data": [{"id": i} for i in self.server.ids]})
        if self.path == "/props":
            return _json(self, 200, {"default_generation_settings": {"n_ctx": self.server.n_ctx}})
        _json(self, 404, {"error": {"message": "File Not Found"}})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if not self._open():
            return
        _json(self, 200, {"id": "c1", "object": "chat.completion", "choices": [],
                          "usage": {"prompt_tokens": 11, "completion_tokens": 2}})


class LiveShape(unittest.TestCase):
    """CA-1: strata runs on a door of its own without a key, everything else
    behind "*". CA-2: llama.cpp behind "*", with a key."""

    app_keys = "[]"

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="rgw-fixes-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.strata = serve(RealPathsEngine, ids=["strata"], n_ctx=1048576, key=None)
        self.shared = serve(RealPathsEngine, ids=["qwen"], n_ctx=131072, key=ENGINE_KEY)
        self.llama = serve(RealPathsEngine, ids=["qwen4.gguf"], n_ctx=65536, key=ENGINE_KEY)
        port = lambda s: s.server_address[1]    # noqa: E731
        self.rs1 = serve(RigSwitch, machine="main", models=[
            {"id": "strata", "label": "Strata", "engine": "strata", "state": "active", "restricted": False,
             "family": "qwen4", "port": port(self.shared), "local_port": port(self.strata)},
            {"id": "qwen", "label": "Qwen4", "engine": "llama.cpp", "state": "inactive", "restricted": False,
             "family": "qwen4", "port": port(self.shared), "start_timeout": 240},
            {"id": "nemochonk", "label": "Nemochonk", "engine": "llama.cpp", "state": "inactive", "restricted": False,
             "family": "nemochonk", "port": port(self.shared)}])
        self.rs2 = serve(RigSwitch, machine="second", models=[
            {"id": "llama-qwen4", "label": "Qwen4", "engine": "llama.cpp", "state": "active", "restricted": False,
             "port": port(self.llama)},
            {"id": "llama-35b", "label": "Neon", "engine": "llama.cpp", "state": "inactive", "restricted": False,
             "family": "nemochonk", "port": port(self.llama)}])
        for s in (self.strata, self.shared, self.llama, self.rs1, self.rs2):
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)
        self.key_file = self.dir / "engine.key"
        self.key_file.write_text(ENGINE_KEY + "\n")
        self.cfg_path = self.dir / "gateway.toml"
        self.cfg_path.write_text(f'''
catalog_ttl_s = 0.01
ready_timeout_s = 90
app_keys = {self.app_keys}
users_file = "{self.dir / 'users.json'}"
usage_log = "{self.dir / 'usage.jsonl'}"
maintenance_file = "{self.dir / 'maintenance.json'}"

[[machine]]
name = "main"
display_name = "CA-1"
catalog = "http://127.0.0.1:{port(self.rs1)}"
auto_switch = true
  [[machine.upstream]]
  model = "strata"
  url = "http://127.0.0.1:{port(self.strata)}/v1"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:{port(self.shared)}/v1"
  key_file = "{self.key_file}"

[[machine]]
name = "second"
display_name = "CA-2"
catalog = "http://127.0.0.1:{port(self.rs2)}"
auto_switch = false
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:{port(self.llama)}/v1"
  key_file = "{self.key_file}"
''')
        self.users = gateway.Users(self.dir / "users.json")
        self.key = self.users.add("owner", restricted=True, switch=True)
        self.cfg = gateway.load_config(self.cfg_path)
        self.gw = gateway.Gateway(self.cfg, self.users, gateway.UsageLog(
            self.dir / "usage.jsonl", self.cfg.secrets, echo=False))
        srv = gateway.make_server(self.gw, "127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.base = f"http://127.0.0.1:{srv.server_address[1]}"

    def models(self):
        code, body, _ = req(f"{self.base}/v1/models", token=self.key)
        self.assertEqual(code, 200)
        return body["data"]

    def catalog(self):
        code, body, _ = req(f"{self.base}/catalog", token=self.key)
        self.assertEqual(code, 200)
        return {m["name"]: m for m in body["machines"]}, body


class ContextTests(LiveShape):
    def test_a_running_model_carries_its_engine_s_context(self):
        listed = {m["id"]: m for m in self.models()}
        self.assertEqual(listed["CA-1/strata"].get("context"), 1048576)
        self.assertEqual(listed["CA-2/llama-qwen4"].get("context"), 65536)
        for stopped in ("CA-1/qwen", "CA-1/nemochonk", "CA-2/llama-35b"):
            self.assertNotIn("context", listed[stopped])
        machines, _ = self.catalog()
        ctx = {m["id"]: m.get("context") for c in machines.values() for m in c["models"]}
        self.assertEqual((ctx["CA-1/strata"], ctx["CA-2/llama-qwen4"], ctx["CA-1/qwen"]),
                         (1048576, 65536, None))

    def test_the_key_goes_to_the_engine_that_wants_one_and_no_other(self):
        self.models()
        seen = lambda s: {(p, a) for _, p, a in s.hits if p.endswith("props")}  # noqa: E731
        self.assertEqual(seen(self.strata), {("/props", None)})
        self.assertEqual(seen(self.llama), {("/props", f"Bearer {ENGINE_KEY}")})

    def test_a_family_carries_its_running_member_s_context(self):
        """Its door is the member's: without a local_port, "qwen4" itself would
        lead to the "*" engine, which runs something else."""
        del self.rs1.models[0]["local_port"]
        listed = {m["id"]: m for m in self.models()}
        self.assertEqual(listed["CA-1/qwen4"].get("context"), 1048576)

    def test_the_root_of_an_engine(self):
        for url, root in (("http://h:1/v1", "http://h:1"), ("http://h:1/v1/", "http://h:1"),
                          ("http://h:1", "http://h:1"), ("http://h:1/llm/v1", "http://h:1/llm"),
                          ("http://h:1/xv1", "http://h:1/xv1")):
            self.assertEqual(gateway.Upstream("m", url, None).root, root)


class DuplicateIdTests(LiveShape):
    def test_a_family_named_like_a_model_is_not_listed_beside_it(self):
        ids = [m["id"] for m in self.models()]
        self.assertEqual(sorted(ids), sorted(set(ids)))
        self.assertEqual(ids.count("CA-1/nemochonk"), 1)
        # another machine's family of that name, and other families, stay
        self.assertIn("CA-2/nemochonk", ids)
        self.assertIn("CA-1/qwen4", ids)
        self.assertIn("any/nemochonk", ids)

    def test_the_catalogue_offers_it_once_too(self):
        machines, body = self.catalog()
        ca1, ca2 = machines["CA-1"], machines["CA-2"]
        self.assertEqual([ca1["families"], ca2["families"]], [["qwen4"], ["nemochonk"]])
        for k in ("family_labels", "family_vision"):
            self.assertEqual(list(ca1[k]), ["qwen4"])
        self.assertEqual([m["family"] for m in ca1["models"]], ["qwen4", "qwen4", "nemochonk"])
        any_ = next(f for f in body["families"] if f["id"] == "any/nemochonk")
        self.assertEqual({m["id"] for m in any_["members"]}, {"CA-1/nemochonk", "CA-2/llama-35b"})

    def test_a_model_this_key_may_not_see_does_not_come_back_as_a_family(self):
        """resolve() takes the id for the model, so listing the family under it
        would offer what a chat then refuses."""
        self.rs1.models[2]["restricted"] = True
        self.rs1.models[1]["family"] = "nemochonk"
        self.key = self.users.add("plain")
        self.assertNotIn("CA-1/nemochonk", [m["id"] for m in self.models()])


class LabelTests(LiveShape):
    def test_a_model_has_its_own_label_and_a_family_the_family_s(self):
        self.cfg.family_labels["qwen4"] = "Qwen4, any size"
        self.rs2.models[1]["label"] = ""                         # a catalogue without one
        labels = {m["id"]: m["label"] for m in self.models()}
        self.assertEqual(labels, {
            "CA-1/strata": "Strata", "CA-1/qwen": "Qwen4", "CA-1/nemochonk": "Nemochonk",
            "CA-2/llama-qwen4": "Qwen4", "CA-2/llama-35b": "llama-35b",
            "CA-1/qwen4": "Qwen4, any size", "CA-2/nemochonk": "nemochonk",
            "any/nemochonk": "nemochonk"})
        families = {m["id"]: m.get("family") for m in self.models()}
        self.assertEqual(families["CA-1/strata"], "qwen4")       # still says which it is in


class LimitTests(LiveShape):
    app_keys = '["app"]'
    PERSON = "someone@example.com"

    def refused(self, rate=0, budget=0, person_rate=0, person_budget=0):
        """Chats by the app for a person until one of the limits says no."""
        app = self.users.add("app")
        self.users.set_limits("app", rate=rate, daily_tokens=budget)
        _key, view = self.users.create_key(self.PERSON, "laptop", gateway.KeyDefaults(
            rate_limit_per_min=person_rate, daily_token_budget=person_budget))
        for _ in range(4):
            before = time.time()
            r = urllib.request.Request(
                f"{self.base}/v1/chat/completions", method="POST",
                data=json.dumps({"model": "CA-1/strata", "messages": []}).encode(),
                headers={"Authorization": f"Bearer {app}", "Content-Type": "application/json",
                         "X-Rig-End-User": self.PERSON})
            try:
                urllib.request.urlopen(r, timeout=20).read()
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, 429)
                return json.loads(e.read())["error"], e.headers, before
        self.fail("never refused")

    def check(self, code, limit, window, message, **limits):
        err, headers, before = self.refused(**limits)
        self.assertEqual((err["code"], err["limit"], err["window"]), (code, limit, window))
        self.assertIs(type(err["limit"]), int)
        self.assertRegex(err["message"], message)
        wait = err["retry_after_s"]
        self.assertEqual(headers["Retry-After"], str(wait))
        self.assertRegex(headers["Retry-After"], r"^[1-9][0-9]*$")
        self.assertRegex(err["resets_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        at = datetime.datetime.fromisoformat(err["resets_at"]).timestamp()
        self.assertAlmostEqual(at, before + wait, delta=3)
        if window == "minute":
            self.assertLessEqual(wait, 60)
        else:
            self.assertEqual(at % 86400, 0)                      # the next UTC midnight
            self.assertLessEqual(wait, 86400)

    def test_app_rate(self):
        self.check("app_rate_limited", 2, "minute",
                   r"^app rate limit reached \(2 per minute\), resets in [0-9.]+s$", rate=2)

    def test_person_rate(self):
        self.check("person_rate_limited", 1, "minute",
                   r"^person rate limit reached \(1 per minute\), resets in [0-9.]+s$",
                   person_rate=1)

    def test_app_tokens(self):
        self.check("app_daily_tokens", 20, "day",
                   r"^app daily token limit reached \(20 tokens\), resets at 20", budget=20)

    def test_person_tokens(self):
        self.check("person_daily_tokens", 13, "day",
                   r"^person daily token limit reached \(13 tokens\), resets at 20",
                   person_budget=13)

    def test_a_wait_is_never_reported_as_nothing(self):
        t = {"who": "app", "rate_code": "c", "day_code": "d"}
        for wait, want in ((0.0, 1), (0.2, 1), (42.1, 43), (60.0, 60)):
            err = gateway._limit_error(t, "rate", 60.0, "x", wait)
            self.assertEqual((err["retry_after_s"], err["limit"]), (want, 60))
        self.assertEqual(gateway._limit_error(t, "rate", 0.5, "x", 1)["limit"], 0.5)


class ExplainTests(LiveShape):
    def explain(self, model_id, cfg=None):
        out, err = io.StringIO(), io.StringIO()
        servers = (self.rs1, self.rs2, self.strata, self.shared, self.llama)
        for s in servers:
            s.hits.clear()
        before = sorted((p.name, p.read_bytes()) for p in self.dir.iterdir())
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gateway.main(["--config", str(cfg or self.cfg_path), "explain", model_id])
        # read-only: no switch, no chat, no file written, and no key shown
        for s in servers:
            self.assertFalse([h for h in s.hits if h[0] in ("switch", "POST")])
        self.assertEqual(sorted((p.name, p.read_bytes()) for p in self.dir.iterdir()), before)
        self.assertNotIn(ENGINE_KEY, out.getvalue() + err.getvalue())
        return code, dict(line.split(": ", 1) for line in out.getvalue().splitlines())

    def url(self, server):
        return f"http://127.0.0.1:{server.server_address[1]}"

    def test_a_running_model_without_a_key(self):
        code, said = self.explain("CA-1/strata")
        self.assertEqual(code, 0)
        self.assertEqual(said["engine"], self.url(self.strata) + "/v1")
        self.assertEqual(said["authorization header"], "no")
        self.assertEqual(said["catalogue state"], "active")
        self.assertEqual(said["context"], f"1048576, from GET {self.url(self.strata)}/props")
        self.assertEqual(said["ready budget"], "90s, the config's ready_timeout_s")
        self.assertEqual(said["decision"], "use now")

    def test_a_running_model_behind_a_key(self):
        code, said = self.explain("CA-2/llama-qwen4")
        self.assertEqual((code, said["authorization header"], said["decision"]),
                         (0, "yes", "use now"))
        self.assertTrue(said["context"].startswith("65536, from "))

    def test_a_key_file_that_cannot_be_read_is_said(self):
        self.key_file.unlink()
        _code, said = self.explain("CA-2/llama-qwen4")
        self.assertRegex(said["authorization header"], r"^no \(.*engine\.key cannot be read")
        self.assertTrue(said["context"].startswith("none"))

    def test_a_stopped_model_that_a_chat_would_start(self):
        code, said = self.explain("CA-1/qwen")
        self.assertEqual((code, said["catalogue state"]), (0, "inactive"))
        self.assertEqual(said["context"], "none: only a running model has one")
        self.assertEqual(said["ready budget"], "240s, the model's start_timeout")
        self.assertTrue(said["decision"].startswith("switch"))

    def test_a_stopped_model_on_a_machine_without_auto_switch(self):
        code, said = self.explain("CA-2/llama-35b")
        self.assertEqual(code, 1)
        self.assertRegex(said["decision"], "^refuse.*auto_switch")

    def test_families_say_which_member_answers(self):
        self.assertEqual(self.explain("CA-1/qwen4")[1]["answered by"], "CA-1/strata")
        code, said = self.explain("any/nemochonk")
        self.assertEqual((code, said["answered by"]), (0, "CA-1/nemochonk"))
        self.assertTrue(said["decision"].startswith("switch"))

    def test_what_is_refused_outright(self):
        for model_id, why in (("CA-1/nothing", "unknown model"), ("strata", "must be"),
                              ("CA-9/x", "unknown model")):
            code, said = self.explain(model_id)
            self.assertEqual(code, 1)
            self.assertRegex(said["decision"], f"^refuse.*{why}")
        self.gw.maintenance.set("CA-1", False, "disk swap")
        code, said = self.explain("CA-1/strata")
        self.assertEqual(code, 1)
        self.assertRegex(said["decision"], "^refuse.*disk swap")

    def test_an_engine_that_is_still_loading(self):
        self.llama.key = "another-key-not-real"             # answers, but not 200
        code, said = self.explain("CA-2/llama-qwen4")
        self.assertEqual(code, 0)
        self.assertRegex(said["decision"], "^use now, once the engine answers.*90s")

    def test_a_rig_switch_that_does_not_answer(self):
        cfg = self.dir / "down.toml"
        cfg.write_text(self.cfg_path.read_text().replace(self.url(self.rs1), "http://127.0.0.1:9"))
        _code, said = self.explain("CA-1/strata", cfg)
        self.assertRegex(said["catalogue state"], "^unknown.*did not answer")


if __name__ == "__main__":
    unittest.main()
