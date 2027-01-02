#!/usr/bin/env python3
"""Taking a machine out of service.

M1: the admin API — GET /admin/machines, POST /admin/machines/<name> — and the
JSON file the marks live in. M2: a machine out of service refuses chats and
switches with 503 machine_out_of_service (no switch request ever reaches its
rig-switch), any/<family> is answered by another machine, and the listings
say "out_of_service" with the note.

Nothing real: hand-written fakes on ephemeral 127.0.0.1 ports the OS assigns
(the pattern of tests/test_engine_door.py) — two rig-switches (CA-1 = main,
CA-2 = second) and two engines, every one recording its requests — and the
gateway's own public and admin listeners, also on ephemeral ports.
"""
import json
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
for p in (str(HERE), str(HERE.parent)):
    if p not in sys.path:
        sys.path.insert(0, p)

import gateway  # noqa: E402

ADMIN_TOKEN = "admin-token-not-real-m1m2"


def _json(self, code, obj):
    body = json.dumps(obj).encode()
    self.send_response(code)
    self.send_header("Content-Type", "application/json")
    self.send_header("Content-Length", str(len(body)))
    self.end_headers()
    self.wfile.write(body)


def serve(handler_cls, **attrs):
    """A fake HTTP server on a free loopback port; .hits records requests."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    srv.hits = []
    for k, v in attrs.items():
        setattr(srv, k, v)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class RigSwitch(BaseHTTPRequestHandler):
    """GET /api/catalog -> the machine's models; POST /api/switch -> recorded."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.server.hits.append(("catalog", self.path))
        _json(self, 200, {"machine": self.server.machine, "models": self.server.models})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n) or b"{}")
        self.server.hits.append(("switch", body.get("to")))
        _json(self, 200, {"kind": "noop", "state": "already_running", "model": body.get("to")})


class Engine(BaseHTTPRequestHandler):
    """An OpenAI-style engine: /v1/models and a non-streaming chat."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.server.hits.append(("GET", self.path))
        _json(self, 200, {"object": "list", "data": [{"id": i} for i in self.server.ids]})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n) or b"{}")
        self.server.hits.append(("POST", self.path, body.get("model")))
        _json(self, 200, {"id": "c1", "object": "chat.completion", "created": 1,
                          "model": body.get("model"),
                          "choices": [{"index": 0, "finish_reason": "stop",
                                       "message": {"role": "assistant",
                                                   "content": f"reply from {self.server.name}"}}],
                          "usage": {"prompt_tokens": 3, "completion_tokens": 2}})


def req(url, method="GET", body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        r.add_header("Content-Type", "application/json")
    if token:
        r.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, json.loads(resp.read() or b"{}"), dict(resp.headers)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw or b"{}"), dict(e.headers)
        except ValueError:
            return e.code, {"raw": raw.decode(errors="replace")}, dict(e.headers)


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="rgw-maint-"))
        self.addCleanup(shutil.rmtree, self.dir, True)

        self.eng1 = serve(Engine, name="CA-1", ids=["qwen", "strata"])
        self.eng2 = serve(Engine, name="CA-2", ids=["qwen2"])
        # CA-1: a running family member and a model that is down (a chat to
        # it would switch); CA-2: a running member of the same family.
        self.rs1 = serve(RigSwitch, machine="main", models=[
            {"id": "qwen", "label": "Qwen", "state": "active", "restricted": False, "is_chat": True, "family": "fam"},
            {"id": "strata", "label": "Strata", "state": "inactive", "restricted": False, "is_chat": True},
        ])
        self.rs2 = serve(RigSwitch, machine="second", models=[
            {"id": "qwen2", "label": "Qwen 2", "state": "active", "restricted": False, "is_chat": True, "family": "fam"},
        ])
        for s in (self.eng1, self.eng2, self.rs1, self.rs2):
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)

        (self.dir / "admin.token").write_text(ADMIN_TOKEN + "\n")
        self.mfile = self.dir / "maintenance.json"
        self.log_path = self.dir / "usage.jsonl"
        self.cfg_path = self.dir / "gateway.toml"
        self.cfg_path.write_text(f'''
bind = "127.0.0.1"
catalog_ttl_s = 0.05
switch_timeout_s = 3
ready_timeout_s = 2
read_timeout_s = 10
admin_token_file = "{self.dir / 'admin.token'}"
maintenance_file = "{self.mfile}"
usage_log = "{self.log_path}"

[[machine]]
name = "main"
display_name = "CA-1"
catalog = "http://127.0.0.1:{self.rs1.server_address[1]}"
auto_switch = true
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:{self.eng1.server_address[1]}/v1"

[[machine]]
name = "second"
display_name = "CA-2"
catalog = "http://127.0.0.1:{self.rs2.server_address[1]}"
auto_switch = true
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:{self.eng2.server_address[1]}/v1"
''')
        self.users = gateway.Users(self.dir / "users.json")
        self.key = self.users.add("owner", switch=True)
        self.cfg = gateway.load_config(self.cfg_path)
        self.gw = gateway.Gateway(self.cfg, self.users,
                                  gateway.UsageLog(self.log_path, self.cfg.secrets, echo=False))
        self.pub = gateway.make_server(self.gw, "127.0.0.1", 0)
        self.adm = gateway.make_admin_server(self.gw, "127.0.0.1", 0)
        for s in (self.pub, self.adm):
            threading.Thread(target=s.serve_forever, daemon=True).start()
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)
        self.base = f"http://127.0.0.1:{self.pub.server_address[1]}"
        self.admin_base = f"http://127.0.0.1:{self.adm.server_address[1]}"

    # -- helpers

    def admin(self, method, path, body=None, token=ADMIN_TOKEN):
        return req(self.admin_base + path, method, body, token)[:2]

    def take_out(self, name="CA-1", note="testing"):
        code, body = self.admin("POST", f"/admin/machines/{name}", {"in_service": False, "note": note})
        self.assertEqual(code, 200, body)
        return body

    def api(self, method, path, body=None):
        return req(self.base + path, method, body, self.key)

    def clear_hits(self):
        for s in (self.eng1, self.eng2, self.rs1, self.rs2):
            s.hits.clear()

    def switches(self, srv):
        return [h for h in srv.hits if h[0] == "switch"]

    def log_lines(self):
        if not self.log_path.exists():
            return []
        out = []
        for line in self.log_path.read_text().splitlines():
            if line.strip():
                out.append(json.loads(line))
        return out

    def models_by_id(self):
        code, body, _ = self.api("GET", "/v1/models")
        self.assertEqual(code, 200, body)
        return {m["id"]: m for m in body["data"]}

    # -- T1

    def test_t1_every_machine_in_service_by_default(self):
        code, body = self.admin("GET", "/admin/machines")
        self.assertEqual(code, 200, body)
        self.assertEqual({m["name"] for m in body["machines"]}, {"CA-1", "CA-2"})
        for m in body["machines"]:
            self.assertIs(m["in_service"], True)
            self.assertIsNone(m["note"])
            self.assertIsNone(m["since"])

    # -- T2

    def test_t2_out_needs_a_note_and_the_mark_survives_a_restart(self):
        code, body = self.admin("POST", "/admin/machines/CA-1", {"in_service": False})
        self.assertEqual(code, 400, body)
        self.assertFalse(self.mfile.exists())

        body = self.take_out()
        self.assertEqual(body["name"], "CA-1")
        self.assertIs(body["in_service"], False)
        self.assertEqual(body["note"], "testing")
        self.assertTrue(body["since"])

        self.assertTrue(self.mfile.exists())
        saved = json.loads(self.mfile.read_text())
        self.assertIs(saved["machines"]["CA-1"]["in_service"], False)
        self.assertEqual(saved["machines"]["CA-1"]["note"], "testing")

        listed = {m["name"]: m for m in self.admin("GET", "/admin/machines")[1]["machines"]}
        self.assertIs(listed["CA-1"]["in_service"], False)
        self.assertIs(listed["CA-2"]["in_service"], True)

        # a new Gateway on the same config: CA-1 is still out
        gw2 = gateway.Gateway(gateway.load_config(self.cfg_path), self.users)
        self.assertTrue(gw2.maintenance.is_out("CA-1"))
        self.assertEqual(gw2.maintenance.state("CA-1")["note"], "testing")
        self.assertFalse(gw2.maintenance.is_out("CA-2"))

    # -- T3

    def test_t3_back_in_service_drops_the_note(self):
        self.take_out()
        code, body = self.admin("POST", "/admin/machines/CA-1", {"in_service": True})
        self.assertEqual(code, 200, body)
        self.assertIs(body["in_service"], True)
        self.assertIsNone(body["note"])
        listed = {m["name"]: m for m in self.admin("GET", "/admin/machines")[1]["machines"]}
        self.assertIs(listed["CA-1"]["in_service"], True)
        self.assertIsNone(listed["CA-1"]["note"])
        self.assertIsNone(json.loads(self.mfile.read_text())["machines"]["CA-1"]["note"])

    def test_t3_refusals(self):
        code, body = self.admin("POST", "/admin/machines/NOPE", {"in_service": False, "note": "x"})
        self.assertEqual(code, 404, body)
        self.assertEqual(body["error"]["code"], "no_such_machine")

        code, body = self.admin("POST", "/admin/machines/CA-1",
                                {"in_service": False, "note": "x", "rate": 5})
        self.assertEqual(code, 400, body)

        code, body = self.admin("POST", "/admin/machines/CA-1", {"note": "x"})
        self.assertEqual(code, 400, body)
        self.assertEqual(body["error"]["code"], "in_service_required")

        code, body = self.admin("POST", "/admin/machines/CA-1",
                                {"in_service": False, "note": "n" * 201})
        self.assertEqual(code, 400, body)
        # exactly at the limit is fine
        code, body = self.admin("POST", "/admin/machines/CA-1",
                                {"in_service": False, "note": "n" * 200})
        self.assertEqual(code, 200, body)
        self.admin("POST", "/admin/machines/CA-1", {"in_service": True})

        for token in (None, "wrong-token"):
            code, body = self.admin("POST", "/admin/machines/CA-1",
                                    {"in_service": False, "note": "x"}, token=token)
            self.assertEqual(code, 401, body)
            code, body = self.admin("GET", "/admin/machines", token=token)
            self.assertEqual(code, 401, body)
        # none of the refusals took the machine down
        self.assertFalse(self.gw.maintenance.is_out("CA-1"))
        # and the public listener has no admin route
        self.assertEqual(self.api("GET", "/admin/machines")[0], 404)

    # -- T4

    def test_t4_corrupt_or_missing_file_means_in_service(self):
        self.assertFalse(self.mfile.exists())
        self.assertFalse(gateway.Maintenance(self.mfile).is_out("CA-1"))
        for junk in ("{not json", "[]", '{"machines": 7}', '{"machines": {"CA-1": "out"}}', ""):
            self.mfile.write_text(junk)
            gw2 = gateway.Gateway(gateway.load_config(self.cfg_path), self.users)
            for name in ("CA-1", "CA-2"):
                self.assertEqual(gw2.maintenance.state(name),
                                 {"in_service": True, "note": None, "since": None}, junk)

    def test_t4_unwritable_path_is_500_and_memory_unchanged(self):
        self.take_out()          # CA-1 out, in memory and on disk
        bad = self.dir / "no-such-dir" / "maintenance.json"
        m = gateway.Maintenance(bad)
        m._states = dict(self.gw.maintenance._states)
        self.gw.maintenance = m
        before = m.state("CA-1")
        code, body = self.admin("POST", "/admin/machines/CA-1", {"in_service": True})
        self.assertEqual(code, 500, body)
        self.assertEqual(m.state("CA-1"), before)
        code, body = self.admin("POST", "/admin/machines/CA-2", {"in_service": False, "note": "x"})
        self.assertEqual(code, 500, body)
        self.assertFalse(m.is_out("CA-2"))
        self.assertFalse(bad.exists())

    # -- T5

    def test_t5_chat_to_an_out_machine_is_503_and_never_switches(self):
        self.take_out()
        self.clear_hits()
        code, body, _ = self.api("POST", "/v1/chat/completions",
                                 {"model": "CA-1/strata",
                                  "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(code, 503, body)
        self.assertEqual(body["error"]["code"], "machine_out_of_service")
        self.assertEqual(body["error"]["message"], "CA-1 is out of service: testing")
        self.assertEqual(self.switches(self.rs1), [])
        self.assertEqual(self.eng1.hits, [])
        lines = [l for l in self.log_lines() if l.get("error_code") == "machine_out_of_service"]
        self.assertEqual(len(lines), 1, self.log_lines())
        self.assertEqual(lines[0]["machine"], "main")
        self.assertEqual(lines[0]["status"], 503)
        self.assertEqual(lines[0]["model"], "CA-1/strata")

    # -- T6

    def test_t6_switch_endpoint_for_an_out_machine_is_503(self):
        self.take_out()
        self.clear_hits()
        code, body, _ = self.api("POST", "/switch", {"model": "CA-1/strata"})
        self.assertEqual(code, 503, body)
        self.assertEqual(body["error"]["code"], "machine_out_of_service")
        self.assertEqual(self.switches(self.rs1), [])
        self.assertEqual(self.switches(self.rs2), [])

    # -- T7

    def test_t7_any_family_is_served_by_the_other_machine(self):
        self.take_out()
        self.clear_hits()
        code, body, headers = self.api("POST", "/v1/chat/completions",
                                       {"model": "any/fam",
                                        "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(code, 200, body)
        self.assertEqual(body["choices"][0]["message"]["content"], "reply from CA-2")
        self.assertEqual(headers.get("X-Rig-Machine"), "CA-2")
        self.assertEqual(self.eng1.hits, [])
        self.assertEqual(self.switches(self.rs1), [])
        self.assertTrue(any(h[0] == "POST" for h in self.eng2.hits), self.eng2.hits)

    # -- T8

    def test_t8_listings_show_out_of_service_then_normal_again(self):
        self.take_out()
        models = self.models_by_id()
        for mid in ("CA-1/qwen", "CA-1/strata"):
            self.assertIn(mid, models)
            self.assertEqual(models[mid]["state"], "out_of_service", models[mid])
            self.assertEqual(models[mid]["note"], "testing", models[mid])
        self.assertEqual(models["CA-2/qwen2"]["state"], "active")
        self.assertNotIn("note", models["CA-2/qwen2"])

        code, cat, _ = self.api("GET", "/catalog")
        self.assertEqual(code, 200, cat)
        machines = {m["name"]: m for m in cat["machines"]}
        self.assertIs(machines["CA-1"]["in_service"], False)
        self.assertEqual(machines["CA-1"]["note"], "testing")
        self.assertIs(machines["CA-2"]["in_service"], True)

        self.admin("POST", "/admin/machines/CA-1", {"in_service": True})
        models = self.models_by_id()
        self.assertEqual(models["CA-1/qwen"]["state"], "active")
        self.assertEqual(models["CA-1/strata"]["state"], "inactive")
        self.assertNotIn("note", models["CA-1/qwen"])
        code, cat, _ = self.api("GET", "/catalog")
        machines = {m["name"]: m for m in cat["machines"]}
        self.assertIs(machines["CA-1"]["in_service"], True)
        self.assertNotIn("note", machines["CA-1"])


if __name__ == "__main__":
    unittest.main()
