#!/usr/bin/env python3
"""Tests for customer API keys: the records, the admin API and the quotas.

Nothing real: the records are unit-tested against a users file in a temporary
directory, the live ones run a gateway on 127.0.0.1:8609 with its admin API on
8610, in front of the mock engine from test_gateway.py (8607) and a mock
rig-switch (8603). No port outside 8603-8610, nothing on 8090-8110.

Run:  /usr/bin/python3.12 -m unittest discover -s tests -v
"""
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
for p in (str(HERE), str(HERE.parent)):
    if p not in sys.path:
        sys.path.insert(0, p)

import gateway                                       # noqa: E402
import test_gateway as tg                           # noqa: E402  (mocks, ports, helpers)

P_ADMIN = 8610       # the admin listener, on its own port next to the gateway's


class KeyRecordTests(unittest.TestCase):
    """The records in the users file: format, hash-only storage, subject,
    status, last_used, limits — and the operator's own keys left alone."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="rgw-keys-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.users_path = Path(self.dir) / "users.json"
        self.users = gateway.Users(self.users_path)

    def raw(self):
        return self.users_path.read_text()

    def make(self, subject="cust@example.com", label="laptop", **kw):
        return self.users.create_key(subject, label, gateway.KeyDefaults(**kw))

    # -- format and storage
    def test_a_new_key_is_brg_and_its_id_is_the_first_six_characters(self):
        key, view = self.make()
        self.assertTrue(key.startswith("brg_"))
        self.assertEqual(len(key), 4 + 43)                 # token_urlsafe(32) is 43 chars
        self.assertEqual(view["key_id"], "brg_" + key[4:10])
        self.assertEqual(len(view["key_id"]), 10)
        self.assertNotEqual(self.make()[0], key)           # every key is its own

    def test_only_the_hash_is_stored(self):
        key, view = self.make()
        raw = self.raw()
        self.assertIn(gateway.hash_key(key), raw)
        self.assertNotIn(key, raw)                         # not the key ...
        self.assertNotIn(key[4:], raw)                     # ... nor any part of it
        self.assertIn(view["key_id"], raw)                 # the id is not a secret
        for row in self.users.list_keys() + [view]:
            self.assertNotIn("key_sha256", row)            # and none leaves the class

    def test_a_key_authenticates_and_carries_its_record(self):
        key, view = self.make("cust@example.com", "laptop")
        user = self.users.authenticate(f"Bearer {key}")
        self.assertEqual(user["kind"], "customer")
        self.assertEqual(user["key_id"], view["key_id"])
        self.assertEqual(user["subject"], "cust@example.com")
        self.assertEqual(user["label"], "laptop")
        self.assertIsNone(user["name"])                    # no operator name invented
        self.assertEqual(user["regions"], ["CA"])          # what [key_defaults] says
        self.assertFalse(user["restricted"] or user["switch"])
        self.assertEqual((user["rate_limit_per_min"], user["daily_token_budget"]), (60.0, 200000))
        self.assertIsNone(self.users.authenticate("Bearer brg_nonsense"))

    # -- the operator's own keys keep working, unchanged
    def test_a_file_written_before_customer_keys_still_works(self):
        """No "keys" in the file is not an error: it loads as it was."""
        path = Path(self.dir) / "old.json"
        path.write_text(json.dumps({"users": {"bob": {
            "key_sha256": gateway.hash_key("rgw_bob_old_key"), "restricted": False,
            "switch": True, "created": 1}}}) + "\n")
        fresh = gateway.Users(path)
        self.assertEqual(fresh.list_keys(), [])
        self.assertEqual(fresh.authenticate("Bearer rgw_bob_old_key")["name"], "bob")
        self.assertTrue(fresh.authenticate("Bearer rgw_bob_old_key")["switch"])
        self.assertEqual([u["name"] for u in fresh.describe()], ["bob"])

    def test_adding_a_customer_key_leaves_the_operators_alone(self):
        old = self.users.add("alice", restricted=True)
        key, view = self.make()
        again = gateway.Users(self.users_path)
        self.assertEqual(again.authenticate(f"Bearer {old}")["name"], "alice")
        self.assertEqual(again.authenticate(f"Bearer {key}")["key_id"], view["key_id"])
        self.assertEqual([u["name"] for u in again.describe()], ["alice"])
        self.assertTrue(again.revoke("alice"))
        self.assertIsNone(again.authenticate(f"Bearer {old}"))
        self.assertIsNotNone(again.authenticate(f"Bearer {key}"))

    def test_describe_never_shows_a_key(self):
        self.make()
        self.users.add("carol")
        out = json.dumps(self.users.describe())
        self.assertNotIn("brg_", out)
        self.assertNotIn("key_sha256", out)

    # -- subject and label are checked
    def test_a_subject_must_be_an_email_and_a_label_is_bounded(self):
        for bad in ("", "nobody", "a@b", "two words@example.com", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.make(bad)
        with self.assertRaises(ValueError):
            self.make("x@example.com", "a" * 121)
        _key, view = self.make("x@example.com", "  my laptop  ")
        self.assertEqual(view["label"], "my laptop")
        self.assertEqual(view["subject"], "x@example.com")

    # -- status and the subject's ceiling
    def test_max_keys_per_subject(self):
        defaults = gateway.KeyDefaults(max_keys_per_subject=2)
        self.users.create_key("a@example.com", "one", defaults)
        self.users.create_key("a@example.com", "two", defaults)
        with self.assertRaises(LookupError):
            self.users.create_key("a@example.com", "three", defaults)
        self.users.create_key("b@example.com", "another subject", defaults)   # the ceiling is per subject
        self.assertEqual(len(self.users.list_keys("a@example.com")), 2)
        self.assertEqual(len(self.users.list_keys()), 3)

    def test_a_revoked_key_stops_working_and_frees_its_place(self):
        key, view = self.make("a@example.com")
        self.assertEqual(self.users.revoke_key(view["key_id"], "a@example.com"), "ok")
        self.assertIsNone(self.users.authenticate(f"Bearer {key}"))
        rows = self.users.list_keys("a@example.com")
        self.assertEqual(rows[0]["status"], "revoked")
        self.assertNotIn("key_sha256", rows[0])
        defaults = gateway.KeyDefaults(max_keys_per_subject=1)
        self.users.create_key("a@example.com", "fresh", defaults)   # revoked is not held

    def test_only_the_subject_may_revoke_a_key(self):
        _key, view = self.make("a@example.com")
        self.assertEqual(self.users.revoke_key(view["key_id"], "b@example.com"), "subject_mismatch")
        self.assertEqual(self.users.get_key(view["key_id"])["status"], "active")
        self.assertEqual(self.users.revoke_key("brg_nosuch", "a@example.com"), "no_such_key")

    def test_last_used_moves_at_most_once_a_minute(self):
        key, view = self.make()
        start = int(time.time())
        clock = [float(start)]
        self.users.touch(view["key_id"], now=lambda: clock[0])
        self.assertEqual(self.users.get_key(view["key_id"])["last_used"], start)
        self.users.authenticate(f"Bearer {key}")            # a real use, in the same minute
        self.assertEqual(self.users.get_key(view["key_id"])["last_used"], start)
        clock[0] = start + 61
        self.users.touch(view["key_id"], now=lambda: clock[0])
        self.assertEqual(self.users.get_key(view["key_id"])["last_used"], start + 61)
        self.users.touch("brg_nosuch")                      # an unknown id: nothing happens

    def test_a_misspelled_key_default_is_refused(self):
        gateway.KeyDefaults(regions=["CA-QC"], rate_limit_per_min=5, daily_token_budget=0,
                            max_keys_per_subject=1)      # every field, as the config may set it
        for bad in ({"daily_token_budgets": 5}, {"regions": ["canada"]}, {"swtich": True}):
            with self.assertRaises(ValueError, msg=str(bad)):
                gateway.KeyDefaults(**bad)
        with self.assertRaises(ValueError):              # ... and a config that says so
            gateway.load_config(self._cfg_with("[key_defaults]\ndaily_token_budgets = 5\n"))

    def _cfg_with(self, table):
        cfg = Path(self.dir) / "cfg.toml"
        cfg.write_text(table + """
[[machine]]
name = "m"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:1/v1"
""")
        return cfg

    # -- limits: the CLI's business, never the admin API's
    def test_set_limits_by_key_id_or_by_name(self):
        _key, view = self.make()
        self.users.add("carol")
        self.assertEqual(self.users.set_limits(view["key_id"], rate=5, daily_tokens=1000), "key")
        self.assertEqual(self.users.set_limits("carol", daily_tokens=7), "user")
        row = self.users.list_keys()[0]
        self.assertEqual((row["rate_limit_per_min"], row["daily_token_budget"]), (5.0, 1000))
        self.assertEqual(self.users.set_limits("nobody", rate=1), "no_such")
        self.assertEqual(self.raw().count("rate_limit_per_min"), 1)   # only the key record has one


class UsageLineTests(unittest.TestCase):
    """A usage line names a customer key by its id: no email, no key."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="rgw-usage-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        cfg_path = Path(self.dir) / "gateway.toml"
        cfg_path.write_text("""
port = 8609
[[machine]]
name = "main"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:8607/v1"
""")
        self.users = gateway.Users(Path(self.dir) / "users.json")
        self.cfg = gateway.load_config(cfg_path)
        self.log_path = Path(self.dir) / "usage.jsonl"
        self.gw = gateway.Gateway(self.cfg, self.users,
                                  gateway.UsageLog(self.log_path, self.cfg.secrets, echo=False))

    def lines(self):
        return [json.loads(x) for x in self.log_path.read_text().splitlines() if x.strip()]

    def raw(self):
        return self.log_path.read_text()

    def test_a_customer_key_is_logged_by_its_id(self):
        key, view = self.users.create_key("cust@example.com", "laptop", gateway.KeyDefaults())
        user = self.users.authenticate(f"Bearer {key}")
        self.gw.log(user, None, 200, {"prompt_tokens": 11, "completion_tokens": 4}, 12.5)
        line = self.lines()[-1]
        self.assertEqual(line["key_id"], view["key_id"])
        self.assertNotIn("user", line)                       # no name, no email
        self.assertNotIn("cust@example.com", self.raw())
        self.assertNotIn(key, self.raw())
        self.assertEqual((line["tokens_in"], line["tokens_out"], line["status"]), (11, 4, 200))

    def test_an_operator_key_is_logged_by_its_name_as_before(self):
        old = self.users.add("alice")
        self.gw.log(self.users.authenticate(f"Bearer {old}"), None, 200, None, 1.0)
        line = self.lines()[-1]
        self.assertEqual(line["user"], "alice")
        self.assertNotIn("key_id", line)
        self.assertNotIn(old, self.raw())


ADMIN_TOKEN = "admin-token-not-real-9f3a"


def req(url: str, method: str = "GET", body: dict | None = None, token: str | None = None,
        headers: dict | None = None):
    """Any method, JSON in and out: (status, parsed body)."""
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        r.add_header("Content-Type", "application/json")
    if token:
        r.add_header("Authorization", f"Bearer {token}")
    for k, v in (headers or {}).items():
        r.add_header(k, v)
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            raw = resp.read()
            try:
                return resp.status, (json.loads(raw) if raw else None)
            except ValueError:
                return resp.status, raw.decode("utf-8", "replace")   # an SSE stream, say
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw


class LiveBase(unittest.TestCase):
    """A gateway on 8609 with its admin API on 8610, in front of the mock engine
    from test_gateway.py on 8607 — nothing else, nothing real. A subclass may
    narrow its own [key_defaults]; the quota tests do."""

    key_defaults = """
restricted = false
switch = false
regions = ["CA"]
rate_limit_per_min = 60
daily_token_budget = 200000
max_keys_per_subject = 2
"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="rgw-admin-"))
        busy = [p for p in (tg.P_ENGINE, tg.P_GW, P_ADMIN) if not tg.port_free(p)]
        if busy:
            shutil.rmtree(cls.tmp, ignore_errors=True)
            raise unittest.SkipTest(f"ports busy: {busy}")
        cls.engine = tg.EngineState()
        cls.srv = tg.make_engine(cls.engine, tg.P_ENGINE)
        cls.base = f"http://127.0.0.1:{tg.P_GW}"
        cls.admin_base = f"http://127.0.0.1:{P_ADMIN}"
        cls.model = f"main/{tg.LIVE_ID}"

        cls.users_path = cls.tmp / "users.json"
        cls.log_path = cls.tmp / "usage.jsonl"
        cls.key_path = cls.tmp / "admin.token"
        cls.key_path.write_text(ADMIN_TOKEN + "\n")
        cfg_path = cls.tmp / "gateway.toml"
        cfg_path.write_text(f"""
bind = "127.0.0.1"
port = {tg.P_GW}
admin_bind = "127.0.0.1"
admin_port = {P_ADMIN}
admin_token_file = "{cls.key_path}"
users_file = "{cls.users_path}"
usage_log = "{cls.log_path}"
catalog_ttl_s = 0.2
read_timeout_s = 20
app_keys = ["appkey"]

[key_defaults]
{cls.key_defaults}

[[machine]]
name = "main"
auto_switch = false
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:{tg.P_ENGINE}/v1"
""")
        cls.cfg_path = cfg_path
        cls.cfg = gateway.load_config(cfg_path)
        cls.users = gateway.Users(cls.users_path)
        cls.gw = gateway.Gateway(cls.cfg, cls.users,
                                 gateway.UsageLog(cls.log_path, cls.cfg.secrets, echo=False))
        cls.httpd = gateway.make_server(cls.gw, "127.0.0.1", tg.P_GW)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.admin_srv = gateway.make_admin_server(cls.gw, "127.0.0.1", P_ADMIN)
        threading.Thread(target=cls.admin_srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        for srv in (getattr(cls, "admin_srv", None), getattr(cls, "httpd", None), getattr(cls, "srv", None)):
            if srv:
                srv.shutdown()
                srv.server_close()
        shutil.rmtree(getattr(cls, "tmp", "/tmp"), ignore_errors=True)

    def setUp(self):
        self.engine.reset()
        self.log_path.write_text("")

    # -- helpers
    def admin(self, method, path, body=None, token=ADMIN_TOKEN):
        return req(self.admin_base + path, method, body, token)

    def create(self, subject="cust@example.com", label="laptop", token=ADMIN_TOKEN, **extra):
        body = {"subject": subject, "label": label}
        body.update(extra)
        return self.admin("POST", "/admin/keys", body, token)

    def chat(self, key, stream=False):
        body = {"model": self.model, "messages": [{"role": "user", "content": tg.PROMPT_TEXT}],
                "stream": stream}
        return req(self.base + "/v1/chat/completions", "POST", body, key)

    def chat_as(self, key, end_user=None, stream=False):
        """A chat carrying X-Rig-End-User (when there is one to carry)."""
        body = {"model": self.model, "messages": [{"role": "user", "content": tg.PROMPT_TEXT}],
                "stream": stream}
        headers = {"X-Rig-End-User": end_user} if end_user else {}
        return req(self.base + "/v1/chat/completions", "POST", body, key, headers)

    def log_text(self):
        return self.log_path.read_text()

    def lines(self):
        return [json.loads(x) for x in self.log_text().splitlines() if x.strip()]


class AdminApiTests(LiveBase):
    """The admin listener: who may ask for a key, what a key is born with, and
    what comes back."""

    # -- the token
    def test_the_admin_api_needs_its_token(self):
        for token in (None, "not-the-token", ADMIN_TOKEN + "x"):
            self.assertEqual(self.admin("GET", "/admin/keys", token=token)[0], 401)
            self.assertEqual(self.admin("POST", "/admin/keys", {"subject": "a@b.com"}, token)[0], 401)
            self.assertEqual(self.admin("DELETE", "/admin/keys/brg_abc?subject=a@b.com", token=token)[0], 401)
        self.assertEqual(self.admin("GET", "/admin/keys")[0], 200)
        # an unauthenticated caller learns nothing, not even which routes exist
        code, body = self.admin("GET", "/admin/nowhere", token=None)
        self.assertEqual(code, 401)
        self.assertEqual(body["error"]["code"], "invalid_admin_token")
        self.assertEqual(req(self.admin_base + "/admin/nowhere", token=ADMIN_TOKEN)[0], 404)
        # and the public listener has no admin routes at all
        self.assertEqual(req(self.base + "/admin/keys")[0], 404)

    def test_the_admin_token_is_never_echoed(self):
        code, body = self.create("echo@example.com")
        self.assertEqual(code, 201)
        self.assertNotIn(ADMIN_TOKEN, json.dumps(body))
        listed = {k["key_id"]: k for k in self.admin("GET", "/admin/keys")[1]["keys"]}
        self.assertIn(body["key_id"], listed)
        self.assertNotIn("key", listed[body["key_id"]])
        self.assertNotIn(ADMIN_TOKEN, json.dumps(listed))
        self.assertNotIn(ADMIN_TOKEN, self.log_text())

    # -- making a key
    def test_a_key_is_born_with_what_key_defaults_says(self):
        code, body = self.create("born@example.com", "  my laptop  ")
        self.assertEqual(code, 201)
        self.assertTrue(body["key"].startswith("brg_"))
        self.assertEqual(body["key_id"], "brg_" + body["key"][4:10])
        self.assertEqual(body["subject"], "born@example.com")
        self.assertEqual(body["label"], "my laptop")
        self.assertEqual(body["status"], "active")
        self.assertEqual(body["last_used"], 0)
        self.assertGreater(body["created"], 0)
        self.assertFalse(body["restricted"])
        self.assertFalse(body["switch"])
        self.assertEqual(body["regions"], ["CA"])
        self.assertEqual(body["rate_limit_per_min"], 60)
        self.assertEqual(body["daily_token_budget"], 200000)
        self.assertIn("only time", body["warning"])
        # only the hash is stored, and the listing never carries the key
        self.assertIn(gateway.hash_key(body["key"]), self.users_path.read_text())
        self.assertNotIn(body["key"], self.users_path.read_text())
        code, listed = self.admin("GET", "/admin/keys?subject=born@example.com")
        self.assertEqual(code, 200)
        self.assertEqual(listed["keys"], [{k: body[k] for k in listed["keys"][0]}])
        self.assertNotIn("key", listed["keys"][0])
        self.assertNotIn("key_sha256", listed["keys"][0])

    def test_a_key_made_over_http_works_on_the_public_api(self):
        code, body = self.create("works@example.com")
        self.assertEqual(code, 201)
        code, resp = self.chat(body["key"])
        self.assertEqual(code, 200, resp)
        self.assertEqual(resp["model"], self.model)
        lines = [json.loads(x) for x in self.log_text().splitlines() if x.strip()]
        self.assertEqual(lines[-1]["key_id"], body["key_id"])
        self.assertNotIn("works@example.com", self.log_text())
        self.assertNotIn(body["key"], self.log_text())
        # and an operator's key, made the old way, still works beside it
        old = self.users.add("owner", restricted=True)
        self.assertEqual(req(self.base + "/v1/models", token=old)[0], 200)
        self.assertEqual(req(self.base + "/v1/models", token=body["key"])[0], 200)

    def test_a_subject_gets_at_most_max_keys(self):
        self.assertEqual(self.create("two@example.com")[0], 201)
        self.assertEqual(self.create("two@example.com")[0], 201)
        code, body = self.create("two@example.com")
        self.assertEqual(code, 409)
        self.assertEqual(body["error"]["code"], "too_many_keys")
        self.assertNotIn("key", body)
        self.assertEqual(len(self.admin("GET", "/admin/keys?subject=two@example.com")[1]["keys"]), 2)
        self.assertEqual(self.create("other@example.com")[0], 201)   # another subject is free

    def test_a_bad_subject_or_label_is_400(self):
        self.assertEqual(self.create("nobody")[0], 400)
        self.assertEqual(self.create("")[0], 400)
        self.assertEqual(self.create("x@example.com", "a" * 121)[0], 400)
        self.assertEqual(self.admin("GET", "/admin/keys?subject=garbage")[0], 400)
        self.assertEqual(self.admin("GET", "/admin/usage?subject=garbage")[0], 400)
        self.assertEqual(self.admin("GET", "/admin/usage?days=x")[0], 400)
        self.assertEqual(self.admin("GET", "/admin/usage?days=0")[0], 400)
        self.assertEqual(self.admin("GET", "/admin/usage?days=366")[0], 400)

    def test_no_endpoint_sets_or_raises_a_permission_or_a_limit(self):
        """Everything but a subject and a label is refused — so a customer key
        can never be given more than [key_defaults] says over HTTP."""
        for field, value in (("restricted", True), ("switch", True), ("regions", ["*"]),
                             ("rate_limit_per_min", 100000), ("daily_token_budget", 10 ** 9),
                             ("max_keys_per_subject", 50), ("key_sha256", "x"), ("status", "active")):
            code, body = self.create("limits@example.com", **{field: value})
            self.assertEqual(code, 400, field)
            self.assertIn(field, body["error"]["message"])
            self.assertNotIn("key", body)
        self.assertEqual(self.admin("GET", "/admin/keys?subject=limits@example.com")[1]["keys"], [])
        # and the routes that exist take nothing else: no PUT, no PATCH
        self.assertGreaterEqual(self.admin("PUT", "/admin/keys/brg_x", {"switch": True})[0], 400)
        self.assertGreaterEqual(self.admin("PATCH", "/admin/keys/brg_x", {"switch": True})[0], 400)
        # a born key cannot reach a restricted model either
        code, born = self.create("plain@example.com")
        self.assertEqual(code, 201)
        self.assertEqual(req(self.base + "/v1/chat/completions", "POST",
                             {"model": "main/unc", "messages": []}, born["key"])[0], 404)

    # -- revoking
    def test_a_subject_revokes_only_its_own_key(self):
        _code, mine = self.create("mine@example.com")
        _code, theirs = self.create("theirs@example.com")
        code, body = self.admin("DELETE", f"/admin/keys/{mine['key_id']}?subject=theirs@example.com")
        self.assertEqual(code, 403)
        self.assertEqual(body["error"]["code"], "subject_mismatch")
        self.assertEqual(self.chat(mine["key"])[0], 200)          # still working
        self.assertEqual(self.admin("DELETE", f"/admin/keys/{mine['key_id']}")[0], 400)
        self.assertEqual(self.admin("DELETE", f"/admin/keys/{mine['key_id']}?subject=mine@example.com")[0], 200)
        self.assertEqual(self.chat(mine["key"])[0], 401)          # revoked
        self.assertEqual(self.admin("DELETE", f"/admin/keys/{theirs['key_id']}?subject=theirs@example.com")[0], 200)
        self.assertEqual(self.admin("DELETE", "/admin/keys/brg_nosuch?subject=theirs@example.com")[0], 404)
        listing = {k["key_id"]: k["status"] for k in self.admin("GET", "/admin/keys")[1]["keys"]}
        self.assertEqual(listing[mine["key_id"]], "revoked")

    # -- usage
    def line(self, key_id, when, tin, tout, status=200):
        return json.dumps({"key_id": key_id, "time": when, "tokens_in": tin, "tokens_out": tout,
                           "status": status, "model": self.model, "machine": "main", "seq": 1,
                           "prev": "x"}, sort_keys=True)

    def test_usage_is_per_key_per_utc_day(self):
        _c, a = self.create("u1@example.com")
        _c, b = self.create("u2@example.com")
        today = time.strftime("%Y-%m-%dT00:00:00-0000")
        yesterday = time.strftime("%Y-%m-%dT00:00:00-0000", time.gmtime(time.time() - 86400))
        old = time.strftime("%Y-%m-%dT00:00:00-0000", time.gmtime(time.time() - 86400 * 30))
        with open(self.log_path, "a") as f:
            f.write(self.line(a["key_id"], today, 10, 4) + "\n")
            f.write(self.line(a["key_id"], today, 5, 2) + "\n")
            f.write(self.line(a["key_id"], yesterday, 7, 1) + "\n")
            f.write(self.line(a["key_id"], old, 99, 99) + "\n")
            f.write(self.line(b["key_id"], today, 1, 1) + "\n")
            f.write(json.dumps({"user": "owner", "time": today, "tokens_in": 3, "tokens_out": 3}) + "\n")

        code, body = self.admin("GET", "/admin/usage?days=7")
        self.assertEqual(code, 200)
        self.assertEqual(body["days"], 7)
        rows = {k["key_id"]: k for k in body["keys"]}
        self.assertNotIn("owner", rows)                        # an operator's line has no key_id
        days = {d["day"]: d for d in rows[a["key_id"]]["days"]}
        self.assertEqual(len(days), 2)                         # the 30-day-old line is out
        self.assertEqual((days[time.strftime("%Y-%m-%d", time.gmtime())]["requests"],
                          days[time.strftime("%Y-%m-%d", time.gmtime())]["tokens_in"]), (2, 15))
        self.assertEqual(days[time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400))]["tokens_out"], 1)
        self.assertEqual(rows[b["key_id"]]["days"], [{"day": time.strftime("%Y-%m-%d", time.gmtime()),
                                                      "requests": 1, "tokens_in": 1, "tokens_out": 1}])
        self.assertEqual(rows[a["key_id"]]["subject"], "u1@example.com")

        code, one = self.admin("GET", "/admin/usage?days=1&subject=u1@example.com")
        self.assertEqual(code, 200)
        self.assertEqual([k["key_id"] for k in one["keys"]], [a["key_id"]])
        self.assertEqual(len(one["keys"][0]["days"]), 1)
        code, none = self.admin("GET", "/admin/usage?subject=nobody@example.com")
        self.assertEqual(code, 200)
        self.assertEqual(none["keys"], [])

    def test_usage_counts_what_the_key_really_used(self):
        _c, body = self.create("real@example.com")
        self.assertEqual(self.chat(body["key"])[0], 200)
        self.assertEqual(self.chat(body["key"], stream=True)[0], 200)
        code, rep = self.admin("GET", f"/admin/usage?subject=real@example.com")
        row = rep["keys"][0]
        self.assertEqual(row["key_id"], body["key_id"])
        self.assertEqual(sum(d["requests"] for d in row["days"]), 2)
        self.assertEqual(sum(d["tokens_in"] for d in row["days"]), 22)      # 11 per call
        self.assertEqual(sum(d["tokens_out"] for d in row["days"]), 6)      # 2 and 4
        self.assertNotIn("real@example.com", self.log_text())


class AdminOffTests(unittest.TestCase):
    """No admin_port: no listener. No token file: no listener, and the public
    API serves anyway."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="rgw-adminoff-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.cfg_path = Path(self.dir) / "gateway.toml"
        self.base = f"""
port = {tg.P_GW}
users_file = "{self.dir}/users.json"
"""
        self.machine = f"""
[[machine]]
name = "main"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:{tg.P_ENGINE}/v1"
"""

    def serve_admin(self, extra=""):
        # the extra lines go FIRST: a top-level key written after [[machine]]
        # would land inside that table and do nothing at all
        self.cfg_path.write_text(self.base + extra + self.machine)
        cfg = gateway.load_config(self.cfg_path)
        gw = gateway.Gateway(cfg, gateway.Users(cfg.users_file))
        import io
        import contextlib
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            srv = gateway.start_admin(cfg, gw)
        return srv, out.getvalue(), err.getvalue()

    def test_without_admin_port_there_is_no_listener(self):
        srv, out, _ = self.serve_admin()
        self.assertIsNone(srv)
        self.assertIn("admin API off", out)
        with self.assertRaises(urllib.error.URLError):
            urllib.request.urlopen(f"http://127.0.0.1:{P_ADMIN}/admin/keys", timeout=2)

    def test_a_port_without_a_token_file_stays_off(self):
        srv, out, err = self.serve_admin(f'\nadmin_port = {P_ADMIN}\nadmin_token_file = "{self.dir}/nope"\n')
        self.assertIsNone(srv)
        self.assertIn("admin_token_file", err)
        self.assertIn("admin API is off", err)

    def test_an_impossible_port_stays_off(self):
        srv, out, err = self.serve_admin(f"\nadmin_port = 99999\nadmin_token_file = \"{self.dir}/t\"\n")
        self.assertIsNone(srv)
        self.assertIn("1-65535", err)

    def test_the_default_bind_is_loopback(self):
        self.serve_admin()                       # writes the config; nothing listens
        cfg = gateway.load_config(self.cfg_path)
        self.assertEqual(cfg.admin_bind, "127.0.0.1")
        self.assertEqual(cfg.admin_port, 0)          # off until it is said otherwise


def log_line(ident: str, when: float, tin: int, tout: int, status: int = 200, by_key: bool = True) -> str:
    """One usage line, as the gateway writes it: a key_id or a name, a time, and
    the tokens it cost."""
    field = "key_id" if by_key else "user"
    return json.dumps({field: ident, "model": "main/qwen", "machine": "main", "status": status,
                       "tokens_in": tin, "tokens_out": tout,
                       "time": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.gmtime(when))},
                      sort_keys=True)


class QuotaLiveTests(LiveBase):
    """The daily token budget and the per-key rate, over HTTP: checked before a
    request, spent after it — so the request that crosses the budget is served,
    and the next one is the one refused."""

    key_defaults = """
restricted = false
switch = false
regions = ["CA"]
rate_limit_per_min = 0
daily_token_budget = 0
max_keys_per_subject = 2
"""

    def make_key(self, subject, **limits) -> str:
        code, body = self.create(subject)
        self.assertEqual(code, 201)
        if limits:
            self.assertEqual(self.users.set_limits(body["key_id"], **limits), "key")
        return body["key"]

    def lines(self):
        return [json.loads(x) for x in self.log_text().splitlines() if x.strip()]

    def test_a_key_that_has_used_its_day_is_refused_before_it_reaches_a_model(self):
        key = self.make_key("spent@example.com", daily_tokens=15)
        self.assertEqual(self.chat(key)[0], 200)                  # 11 in + 2 out = 13
        self.assertEqual(self.chat(key)[0], 200)                  # 13 < 15: served, and now over
        code, body = self.chat(key)
        self.assertEqual(code, 429)
        self.assertEqual(body["error"]["code"], "person_daily_tokens")
        self.assertEqual(body["error"]["type"], "rate_limit_error")
        self.assertEqual(gateway.parse_log_time(body["error"]["resets_at"]) % 86400, 0)
        self.assertLessEqual(body["error"]["retry_after_s"], 86400)
        self.assertEqual(len(self.engine.seen_bodies), 2)         # the model never saw the third
        self.assertEqual([ln["status"] for ln in self.lines()], [200, 200, 429])
        self.assertEqual(self.lines()[-1]["error"], "person_daily_tokens")

    def test_a_request_that_crosses_the_budget_completes(self):
        """The spend is counted after the call, so a streaming reply that runs
        over the line is passed through whole."""
        key = self.make_key("crossing@example.com", daily_tokens=12)
        code, body = self.chat(key, stream=True)                  # 11 in + 4 out = 15 > 12
        self.assertEqual(code, 200)
        self.assertIn("[DONE]", body)
        self.assertEqual(self.chat(key)[0], 429)                  # ... and the next is refused

    def test_a_key_with_no_budget_is_unlimited(self):
        key = self.make_key("free@example.com")
        self.assertEqual([self.chat(key)[0] for _ in range(5)], [200] * 5)

    def test_the_budget_is_counted_from_the_log_so_a_restart_hands_out_no_fresh_one(self):
        _code, body = self.create("restarted@example.com")
        self.assertEqual(self.users.set_limits(body["key_id"], daily_tokens=20), "key")
        now = time.time()
        with open(self.log_path, "a") as f:                        # what an earlier life spent
            f.write(log_line(body["key_id"], now - 30, 10, 5) + "\n")        # 15 of the 20
            f.write(log_line(body["key_id"], now - 86400, 999, 999) + "\n")  # yesterday: not counted
        self.gw.quota.rebuild()                                    # what a restart does
        self.assertEqual(self.gw.quota.used(body["key_id"]), 15)
        self.assertEqual(self.chat(body["key"])[0], 200)           # 15 + 13 = 28: served, now over
        self.assertEqual(self.chat(body["key"])[0], 429)

    def test_the_per_key_rate_overrides_the_global_one(self):
        strict = self.make_key("strict@example.com", rate=2)
        loose = self.make_key("loose@example.com")
        self.assertEqual([self.chat(strict)[0] for _ in range(2)], [200, 200])
        code, body = self.chat(strict)
        self.assertEqual(code, 429)
        self.assertEqual(body["error"]["code"], "person_rate_limited")   # a key is a person
        self.assertEqual([self.chat(loose)[0] for _ in range(5)], [200] * 5)   # another key, no limit

    def test_an_operator_key_can_have_a_budget_too(self):
        old = self.users.add("operator")
        self.users.set_limits("operator", daily_tokens=13)
        self.assertEqual(req(self.base + "/v1/chat/completions", "POST",
                             {"model": self.model, "messages": []}, old)[0], 200)
        self.assertEqual(req(self.base + "/v1/chat/completions", "POST",
                             {"model": self.model, "messages": []}, old)[0], 429)


class EndUserTests(LiveBase):
    """A4: X-Rig-End-User — honoured for the keys listed in app_keys, and only
    with a valid email: the usage line carries it as end_user, and the admin
    usage endpoint can filter by it."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.appkey = cls.users.add("appkey")             # an operator key, listed by name
        key, view = cls.users.create_key("alice@example.com", "app", cls.cfg.key_defaults)
        cls.cust_key, cls.cust_id = key, view["key_id"]  # a customer key, listed by id
        cls.cfg.app_keys.append(cls.cust_id)

    # -- honoured
    def test_a_listed_customer_key_carries_the_end_user(self):
        code, body = self.chat_as(self.cust_key, "bob@example.com")
        self.assertEqual(code, 200, body)
        line = self.lines()[-1]
        self.assertEqual(line["end_user"], "bob@example.com")
        self.assertEqual(line["key_id"], self.cust_id)

    def test_a_listed_operator_key_carries_it_too(self):
        code, body = self.chat_as(self.appkey, "carol@example.com")
        self.assertEqual(code, 200, body)
        line = self.lines()[-1]
        self.assertEqual(line["end_user"], "carol@example.com")
        self.assertEqual(line["user"], "appkey")

    # -- ignored
    def test_a_key_that_is_not_listed_is_ignored(self):
        code, body = self.create("dave@example.com")
        self.assertEqual(code, 201)
        code, body = self.chat_as(body["key"], "bob@example.com")
        self.assertEqual(code, 200, body)
        self.assertNotIn("end_user", self.lines()[-1])

    def test_a_bad_email_is_ignored_and_the_request_still_works(self):
        code, body = self.chat_as(self.cust_key, "not an email")
        self.assertEqual(code, 200, body)
        self.assertNotIn("end_user", self.lines()[-1])

    def test_no_header_means_no_end_user(self):
        code, body = self.chat(self.cust_key)
        self.assertEqual(code, 200, body)
        self.assertNotIn("end_user", self.lines()[-1])

    # -- the admin endpoint filters by it
    def test_admin_usage_filters_by_end_user(self):
        self.chat_as(self.cust_key, "bob@example.com")       # one for bob
        self.chat_as(self.cust_key, "carol@example.com")     # one for carol
        self.chat(self.cust_key)                             # one unattributed
        code, body = self.admin("GET", "/admin/usage?days=7")
        self.assertEqual(code, 200)
        rows = {r["key_id"]: r for r in body["keys"]}
        self.assertEqual(rows[self.cust_id]["days"][0]["requests"], 3)
        code, body = self.admin("GET", "/admin/usage?days=7&end_user=bob@example.com")
        rows = {r["key_id"]: r for r in body["keys"]}
        self.assertEqual(rows[self.cust_id]["days"][0]["requests"], 1)
        code, body = self.admin("GET", "/admin/usage?days=7&end_user=nobody@example.com")
        rows = {r["key_id"]: r for r in body["keys"]}
        self.assertEqual(rows[self.cust_id]["days"], [])     # no line of theirs in the window

    def test_admin_usage_rejects_a_bad_end_user(self):
        code, body = self.admin("GET", "/admin/usage?end_user=not-an-email")
        self.assertEqual(code, 400)

    # -- and the log still verifies after a mixed run
    def test_the_log_still_verifies_after_a_mixed_run(self):
        self.chat_as(self.cust_key, "bob@example.com")
        self.chat_as(self.appkey, "carol@example.com")
        self.chat(self.cust_key, stream=True)
        self.chat_as(self.cust_key, "not an email")
        ok, problem = gateway.verify_chain(self.log_path)
        self.assertTrue(ok, problem)
        self.assertEqual(len(self.lines()), 4)


class QuotaTests(unittest.TestCase):
    """The counters themselves, with a clock that moves."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="rgw-quota-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.log_path = Path(self.dir) / "usage.jsonl"
        self.now = gateway.utc_day(time.time()) + 43200      # UTC noon, today
        self.clock = [self.now]

    def write(self, *lines):
        self.log_path.write_text("".join(ln + "\n" for ln in lines))

    def quota(self):
        return gateway.Quota(self.log_path, now=lambda: self.clock[0])

    def test_yesterdays_tokens_are_not_counted(self):
        self.write(log_line("brg_aaaa11", self.now - 86400, 500, 500),
                   log_line("brg_aaaa11", self.now, 10, 4))
        q = self.quota()
        self.assertEqual(q.used("brg_aaaa11"), 14)
        self.assertTrue(q.allowed("brg_aaaa11", 20))
        self.assertFalse(q.allowed("brg_aaaa11", 10))

    def test_a_new_utc_day_is_a_new_budget(self):
        self.write(log_line("brg_aaaa11", self.now, 10, 10))
        q = self.quota()
        self.assertFalse(q.allowed("brg_aaaa11", 5))
        self.clock[0] = gateway.utc_day(self.now) + 86400 + 3600     # the next day, an hour in
        self.assertEqual(q.resets_at(), gateway.utc_day(self.clock[0]) + 86400)
        self.assertTrue(q.allowed("brg_aaaa11", 5))
        self.assertEqual(q.used("brg_aaaa11"), 0)

    def test_resets_at_is_the_next_midnight(self):
        q = self.quota()
        self.assertEqual(q.resets_at(), gateway.utc_day(self.now) + 86400)
        self.clock[0] = gateway.utc_day(self.now) + 86400 + 3600   # the next day, an hour in
        self.assertEqual(q.resets_at(), gateway.utc_day(self.clock[0]) + 86400)

    def test_no_budget_means_no_limit(self):
        q = self.quota()
        self.assertTrue(q.allowed("brg_aaaa11", 0))
        self.assertTrue(q.allowed("brg_aaaa11", None))
        self.assertTrue(q.allowed(None, 100))
        q.spend(None, 50)
        self.assertEqual(q.used(None), 0)                    # nothing to count it against

    def test_spend_is_added_and_a_line_without_an_identity_is_ignored(self):
        self.write(log_line("brg_aaaa11", self.now, 3, 4),
                   json.dumps({"model": "m", "time": "not a time", "tokens_in": 9, "tokens_out": 9}),
                   json.dumps({"model": "m", "tokens_in": 9, "tokens_out": 9}))
        q = self.quota()
        self.assertEqual(q.used("brg_aaaa11"), 7)
        q.spend("brg_aaaa11", 5)
        self.assertEqual(q.used("brg_aaaa11"), 12)
        q.spend("brg_bbbb22", -3)                            # never negative
        self.assertEqual(q.used("brg_bbbb22"), 0)

    def test_an_operator_key_is_counted_by_its_name(self):
        self.write(log_line("alice", self.now, 6, 6, by_key=False))
        q = self.quota()
        self.assertEqual(q.used("alice"), 12)
        self.assertFalse(q.allowed("alice", 12))

    def test_a_log_that_is_not_there_counts_as_zero(self):
        q = gateway.Quota(Path(self.dir) / "missing.jsonl", now=lambda: self.clock[0])
        self.assertEqual(q.used("brg_aaaa11"), 0)
        self.assertTrue(q.allowed("brg_aaaa11", 1))


class KeyCliTests(unittest.TestCase):
    """`keys` and `set-limits`: the only way a limit moves."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rgw-keycli-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.users_path = Path(self.tmp) / "users.json"
        self.cfg = Path(self.tmp) / "gateway.toml"
        self.cfg.write_text(f"""
users_file = "{self.users_path}"
usage_log = "{Path(self.tmp) / 'usage.jsonl'}"
[[machine]]
name = "m"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:1/v1"
""")
        self.users = gateway.Users(self.users_path)

    def run_cli(self, *args):
        import contextlib
        import io
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gateway.main(["--config", str(self.cfg), *args])
        return code, out.getvalue(), err.getvalue()

    def test_keys_lists_records_and_never_a_key(self):
        _key, view = self.users.create_key("cust@example.com", "laptop", gateway.KeyDefaults())
        code, out, _ = self.run_cli("keys")
        self.assertEqual(code, 0)
        self.assertIn(view["key_id"], out)
        self.assertIn("cust@example.com", out)
        self.assertIn("laptop", out)
        self.assertIn("status=active", out)
        self.assertIn("last_used=never", out)
        self.assertNotIn(gateway.hash_key(_key), out)
        self.assertNotIn(_key, out)
        self.assertNotIn("key_sha256", out)
        self.assertEqual(self.run_cli("keys", "--subject", "cust@example.com")[1], out)
        self.assertIn("(no customer keys)", self.run_cli("keys", "--subject", "other@example.com")[1])

    def test_keys_shows_a_revoked_key_as_revoked(self):
        _key, view = self.users.create_key("gone@example.com", "", gateway.KeyDefaults())
        self.users.revoke_key(view["key_id"], "gone@example.com")
        self.assertIn("status=revoked", self.run_cli("keys")[1])

    def test_set_limits_moves_a_key_or_an_operators_own(self):
        _key, view = self.users.create_key("cust@example.com", "", gateway.KeyDefaults())
        self.users.add("carol")
        code, _, err = self.run_cli("set-limits", view["key_id"], "--rate", "5",
                                    "--daily-tokens", "1000")
        self.assertEqual(code, 0)
        self.assertIn("customer key", err)
        self.assertIn("rate = 5.0/min", err)
        self.assertIn("daily_tokens = 1000/day", err)
        row = {r["key_id"]: r for r in self.users.list_keys()}[view["key_id"]]
        self.assertEqual((row["rate_limit_per_min"], row["daily_token_budget"]), (5.0, 1000))
        self.assertEqual(self.run_cli("set-limits", "carol", "--daily-tokens", "7")[0], 0)
        self.assertIn("unchanged", self.run_cli("set-limits", "carol", "--rate", "3")[2])

    def test_set_limits_says_what_it_cannot_find(self):
        self.assertEqual(self.run_cli("set-limits", "nobody", "--rate", "1")[0], 1)
        self.assertIn("no such", self.run_cli("set-limits", "nobody", "--rate", "1")[2])
        code, _, err = self.run_cli("set-limits", "someone")
        self.assertEqual(code, 2)
        self.assertIn("--rate", err)


class CountTargetTests(unittest.TestCase):
    """Which counters a chat belongs to, and the limits each is held to — the
    arithmetic behind G2, with no server in the way."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rgw-count-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        cfg_path = self.tmp / "gateway.toml"
        cfg_path.write_text(f"""
port = {tg.P_GW}
users_file = "{self.tmp / 'users.json'}"
usage_log = "{self.tmp / 'usage.jsonl'}"
rate_limit_per_min = 7
[[machine]]
name = "main"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:1/v1"
""")
        self.cfg = gateway.load_config(cfg_path)
        self.users = gateway.Users(self.tmp / "users.json")
        self.log = self.tmp / "usage.jsonl"
        self.gw = gateway.Gateway(self.cfg, self.users,
                                  gateway.UsageLog(self.log, self.cfg.secrets, echo=False))

    def by_name(self, name):
        return self.users.authenticate(f"Bearer {self.users.add(name)}")

    def key_of(self, subject, **limits):
        raw = {"regions": ["CA"], **limits}
        key, view = self.users.create_key(subject, "laptop", gateway.KeyDefaults(raw))
        return key, view["key_id"], self.users.authenticate(f"Bearer {key}")

    # -- one counter for a key, two for an app -----------------------------
    def test_an_operator_chat_is_one_counter_its_own_name(self):
        user = self.by_name("appkey")
        targets = self.gw.count_targets(user)
        self.assertEqual([(t["id"], t["who"], t["rate"], t["budget"]) for t in targets],
                         [("appkey", "key", None, None)])   # no limit of its own ...
        self.assertEqual(self.gw.limiter.effective(targets[0]["rate"]), 7)   # ... so 7
        self.assertEqual(self.gw.count_ids(user), ["appkey"])

    def test_a_customer_chat_is_the_person_behind_the_key(self):
        _key, key_id, user = self.key_of("someone@example.com")
        self.assertEqual([(t["id"], t["who"]) for t in self.gw.count_targets(user)],
                         [("person:someone@example.com", "person")])
        # the spend goes to the key as well, so a line read back counts the same
        self.assertEqual(self.gw.count_ids(user), [key_id, "person:someone@example.com"])

    def test_a_customer_with_a_limit_of_its_own_is_held_to_it(self):
        self.key_of("roomy@example.com", rate_limit_per_min=99, daily_token_budget=5000)
        self.assertEqual(self.gw.person_limits("roomy@example.com"), (99.0, 5000))
        # a person with no key of their own gets [key_defaults], not the global
        self.assertEqual(self.gw.person_limits("nobody@example.com"), (60.0, 200000))

    def test_a_person_is_held_to_the_tightest_of_their_keys(self):
        """One person, one set of terms: 200k is not had by reaching for another
        key, and a key left unlimited means the person is unlimited."""
        self.key_of("several@example.com", rate_limit_per_min=30, daily_token_budget=50000)
        self.key_of("several@example.com", rate_limit_per_min=0, daily_token_budget=200000)
        self.assertEqual(self.gw.person_limits("several@example.com"), (0, 50000))
        self.key_of("capped@example.com", rate_limit_per_min=30, daily_token_budget=50000)
        self.key_of("capped@example.com", rate_limit_per_min=10, daily_token_budget=90000)
        self.assertEqual(self.gw.person_limits("capped@example.com"), (10, 50000))

    def test_one_daily_limit_per_account_whatever_keys_it_has(self):
        for value in (10_000_000, 0):
            self.gw.cfg.account_daily_tokens = value
            self.key_of(f"keys{value}@example.com", rate_limit_per_min=30, daily_token_budget=50000)
            self.key_of(f"keys{value}@example.com", rate_limit_per_min=30, daily_token_budget=0)
            self.assertEqual(self.gw.person_limits(f"keys{value}@example.com"), (30, value))
            self.assertEqual(self.gw.person_limits("nokey@example.com"), (60.0, value))

    def test_an_account_chatting_through_an_app_needs_no_key(self):
        """Two apps, no key of its own: one total, and the limit is the account's."""
        self.gw.cfg.account_daily_tokens = 1000
        for app in ("appkey", "ownerkey"):
            user = dict(self.by_name(app), end_user="bob@example.com")
            target = self.gw.count_targets(user)[1]
            self.assertEqual((target["id"], target["budget"], target["day_code"]),
                             ("person:bob@example.com", 1000, "person_daily_tokens"))
            for ident in self.gw.count_ids(user):
                self.gw.quota.spend(ident, 500)
        self.assertFalse(self.gw.quota.allowed("person:bob@example.com", 1000))
        self.assertTrue(self.gw.quota.allowed("person:ann@example.com", 1000))

    def test_the_account_limit_is_read_from_the_config(self):
        path = self.tmp / "gateway.toml"
        text = path.read_text()
        self.assertIsNone(self.cfg.account_daily_tokens)
        path.write_text("account_daily_tokens = 10000000\n" + text)
        self.assertEqual(gateway.load_config(path).account_daily_tokens, 10_000_000)
        for bad in ("-1", "true", '"10M"', "1.5"):
            path.write_text(f"account_daily_tokens = {bad}\n" + text)
            with self.assertRaises(ValueError):
                gateway.load_config(path)

    def test_an_app_chat_is_two_counters_the_app_and_the_person(self):
        user = dict(self.by_name("appkey"), end_user="bob@example.com")
        self.assertEqual([(t["id"], t["who"], t["rate_code"], t["day_code"])
                          for t in self.gw.count_targets(user)],
                         [("appkey", "app", "app_rate_limited", "app_daily_tokens"),
                          ("person:bob@example.com", "person",
                           "person_rate_limited", "person_daily_tokens")])
        self.assertEqual(self.gw.count_ids(user), ["appkey", "person:bob@example.com"])

    def test_a_key_that_is_not_listed_carries_no_end_user(self):
        """_end_user sets one only for a key in app_keys, so this is what a
        chat by anyone else looks like."""
        _key, _id, user = self.key_of("bob@example.com")
        self.assertEqual([t["who"] for t in self.gw.count_targets(user)], ["person"])

    def test_the_counters_are_read_back_from_the_log_the_same_way(self):
        """A chat by an app spends to the app and to the person; a rebuild from
        that line must land on the same numbers, or the budget would move."""
        key, key_id, user = self.key_of("readback@example.com")
        app_user = dict(self.by_name("appkey"), end_user="bob@example.com")
        self.gw.log(app_user, None, 200, {"prompt_tokens": 11, "completion_tokens": 2}, 0.0)
        log = gateway.Quota(self.log, attrib=self.gw.count_from_line)
        self.assertEqual(log.used("appkey"), 13)
        self.assertEqual(log.used("person:bob@example.com"), 13)
        self.gw.log(user, None, 200, {"prompt_tokens": 11, "completion_tokens": 2}, 0.0)
        read_back = gateway.Quota(self.log, attrib=self.gw.count_from_line)
        self.assertEqual(read_back.used(key_id), 13)
        self.assertEqual(read_back.used("person:readback@example.com"), 13)


class PersonLimitsLiveTests(LiveBase):
    """G2/G3 over HTTP: one window and one daily total per person, the app's
    own ceiling on top of it, and a refusal that says which one was reached.
    Every mock chat costs 13 (11 in, 2 out); [key_defaults] is 2 a minute and
    30 tokens a day, which is what a person with no key of their own gets."""

    key_defaults = """
restricted = false
switch = false
regions = ["CA"]
rate_limit_per_min = 2
daily_token_budget = 30
max_keys_per_subject = 2
"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.appkey = cls.users.add("appkey")     # the one key app_keys lists

    def setUp(self):
        super().setUp()
        # The gateway outlives the test: a window and a spent budget from one
        # test must not decide the next. The log is empty again, so rebuilding
        # the counters is the same as starting over.
        self.gw.limiter = gateway.RateLimiter(0)
        self.gw.quota.rebuild()

    def app(self, rate=0, daily=0):
        """The app's own ceiling for this test. 0 is off, so what is left to
        stop it is the person's."""
        self.assertEqual(self.users.set_limits("appkey", rate=rate, daily_tokens=daily), "user")

    def roomy(self, subject, **limits):
        """A key whose person-level window is wide, so the daily or the rate
        under test is the one that stops the chat."""
        _code, view = self.create(subject)
        raw = {"rate": 100, "daily_tokens": 100000, **limits}
        self.assertEqual(self.users.set_limits(view["key_id"], **raw), "key")
        return view["key"], view["key_id"]

    # -- the person's window spans everything they do -----------------------
    def test_two_keys_of_one_person_share_their_daily_total(self):
        ka, _id_a = self.roomy("twin@example.com", daily_tokens=30)
        _code, view = self.create("twin@example.com")
        self.assertEqual(self.users.set_limits(view["key_id"], rate=100, daily_tokens=30), "key")
        kb = view["key"]
        # the chat that crosses the budget is served; the next one is refused
        for _ in range(3):
            self.assertEqual(self.chat(ka)[0], 200)                           # 13, 26, 39
        code, body = self.chat(kb)
        self.assertEqual(code, 429)
        self.assertEqual(body["error"]["code"], "person_daily_tokens")
        self.assertIn("person daily token limit reached (30 tokens)", body["error"]["message"])
        self.assertIn("resets at", body["error"]["message"])
        self.assertEqual(self.lines()[-1]["error_code"], "person_daily_tokens")

    def test_an_apps_chats_are_counted_against_the_person_too(self):
        """carol has no key of her own, so her window is [key_defaults]: two a
        minute, however loosely the app is limited."""
        self.app(rate=100, daily=100000)
        for _ in range(2):
            self.assertEqual(self.chat_as(self.appkey, "carol@example.com")[0], 200)
        code, body = self.chat_as(self.appkey, "carol@example.com")
        self.assertEqual(code, 429)
        self.assertEqual(body["error"]["code"], "person_rate_limited")
        self.assertIn("person rate limit reached (2 per minute)", body["error"]["message"])

    def test_the_apps_own_window_is_what_stops_the_app(self):
        """dave carries a key with a window of his own, so it is the app's
        three a minute that stops the app — not dave's, and not the person's."""
        self.app(rate=3, daily=100000)
        _key, _id = self.roomy("dave@example.com")
        for _ in range(3):
            self.assertEqual(self.chat_as(self.appkey, "dave@example.com")[0], 200)
        code, body = self.chat_as(self.appkey, "dave@example.com")
        self.assertEqual(code, 429)
        self.assertEqual(body["error"]["code"], "app_rate_limited")
        self.assertIn("app rate limit reached (3 per minute)", body["error"]["message"])

    def test_a_person_over_their_tokens_reaches_no_app_either(self):
        """The app's ceiling and the person's are both spent: once the person
        is out, no app can carry them past it."""
        self.app(rate=100, daily=100000)
        key, _id = self.roomy("poor@example.com", daily_tokens=13)
        self.assertEqual(self.chat(key)[0], 200)                       # 13 of 13
        code, body = self.chat_as(self.appkey, "poor@example.com")
        self.assertEqual(code, 429)
        self.assertEqual(body["error"]["code"], "person_daily_tokens")

    # -- and what is not counted --------------------------------------------
    def test_listings_and_switches_cost_the_person_nothing(self):
        """G1 again, from the person's side: a listing costs nothing, so it is
        the chats alone that spend the budget — two of 25 and the third is out."""
        key, _id = self.roomy("watcher@example.com", daily_tokens=25)
        self.assertEqual(req(f"{self.base}/v1/models", token=key)[0], 200)
        self.assertEqual(req(f"{self.base}/catalog", token=key)[0], 200)
        self.assertEqual(req(f"{self.base}/v1/models", token=key)[0], 200)
        self.assertEqual(self.chat(key)[0], 200)                       # 13 of 25
        self.assertEqual(self.chat(key)[0], 200)                       # 26: crossed it
        self.assertEqual(self.chat(key)[0], 429)                       # the budget is out


class UsageBySubjectTests(LiveBase):
    """G4: /admin/usage says, per person, how much of what they spent came from
    the apps that carried them and how much from their own keys."""

    @staticmethod
    def midnight(days_ago=0):
        """The gateway buckets by UTC day, so a line has to be written in UTC
        or the test decides for itself which day "today" is."""
        return time.strftime("%Y-%m-%dT00:00:00-0000", time.gmtime(time.time() - days_ago * 86400))

    def line(self, key_id, when, tin, tout=0, end_user=None, user=None):
        obj = {"key_id": key_id, "time": when, "tokens_in": tin, "tokens_out": tout,
               "status": 200, "model": self.model, "machine": "main"}
        if end_user:
            obj["end_user"] = end_user
        if user:
            obj.pop("key_id")
            obj["user"] = user
        return json.dumps(obj, sort_keys=True)

    def write(self, *lines):
        with open(self.log_path, "a") as f:
            for ln in lines:
                f.write(ln + "\n")

    def subject(self, name="one@example.com", **limits):
        _code, view = self.create(name)
        if limits:
            self.assertEqual(self.users.set_limits(view["key_id"], **limits), "key")
        return view["key"], view["key_id"]

    def days_of(self, who, **query):
        q = "&".join(f"{k}={v}" for k, v in query.items())
        code, body = self.admin("GET", f"/admin/usage?{q}" if q else "/admin/usage")
        self.assertEqual(code, 200)
        return [d for d in body["subjects"] if d["subject"] == who][0]

    def test_apps_and_own_keys_are_split_and_add_up(self):
        today = self.midnight()
        _a_key, a_id = self.subject("split@example.com", daily_tokens=1000)
        _b_key, b_id = self.subject("split@example.com")
        self.write(
            self.line(a_id, today, 60, 5),                                     # their own key
            self.line(b_id, today, 10, 0, end_user="split@example.com"),       # an app, 1
            self.line(a_id, today, 3, 0, end_user="split@example.com"),        # an app, 2
            self.line(None, today, 1, 1, user="owner"),                        # not theirs
        )
        row = self.days_of("split@example.com")
        day = row["days"][0]
        self.assertEqual(day["total"], 78)
        self.assertEqual(day["own_keys"], {"requests": 1, "tokens": 65})
        self.assertEqual(day["apps"], {"requests": 2, "tokens": 13})
        self.assertEqual(row["remaining_today"], 1000 - 78)
        self.assertEqual(sorted(row["keys"]), sorted([a_id, b_id]))

    def test_a_person_with_no_key_is_listed_once_they_have_spent(self):
        today = self.midnight()
        self.write(self.line(None, today, 4, 0, end_user="carrier@example.com"))
        row = self.days_of("carrier@example.com")
        self.assertEqual(row["keys"], [])
        self.assertEqual(row["days"][0]["total"], 4)
        self.assertEqual(row["remaining_today"], 200000 - 4)   # [key_defaults] as it stands
        code, body = self.admin("GET", "/admin/usage")
        self.assertNotIn("nobody@example.com", [d["subject"] for d in body["subjects"]])

    def test_a_subject_query_narrows_to_one_person(self):
        today = self.midnight()
        _a, a_id = self.subject("asked@example.com")
        _b, b_id = self.subject("other@example.com")
        self.write(self.line(a_id, today, 7), self.line(b_id, today, 9))
        code, body = self.admin("GET", "/admin/usage?subject=asked@example.com")
        self.assertEqual(code, 200)
        self.assertEqual([d["subject"] for d in body["subjects"]], ["asked@example.com"])
        self.assertEqual(body["subjects"][0]["days"][0]["total"], 7)

    def test_an_end_user_query_counts_that_persons_app_chats_only(self):
        today = self.midnight()
        _a, a_id = self.subject("filter@example.com")
        self.write(self.line(a_id, today, 5),
                   self.line(a_id, today, 6, end_user="filter@example.com"),
                   self.line(a_id, today, 7, end_user="elsewhere@example.com"))
        row = self.days_of("filter@example.com", end_user="filter@example.com")
        self.assertEqual(row["days"][0]["total"], 6)
        self.assertEqual(row["days"][0]["apps"], {"requests": 1, "tokens": 6})

    def test_the_old_window_is_out(self):
        today, old = self.midnight(), self.midnight(30)
        _a, a_id = self.subject("window@example.com")
        self.write(self.line(a_id, today, 2), self.line(a_id, old, 40))
        row = self.days_of("window@example.com")
        self.assertEqual([d["day"] for d in row["days"]],
                         [time.strftime("%Y-%m-%d", time.gmtime())])   # UTC, as the gateway counts
        self.assertEqual(row["days"][0]["total"], 2)


if __name__ == "__main__":
    unittest.main()
