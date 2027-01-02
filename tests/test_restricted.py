#!/usr/bin/env python3
"""Who may use a restricted model did not change when the flag, the permission and the field got that name.

BEFORE is what the code before the rename (e3b061a) said for the models of the two rigs in deploy/main-rig/gateway.toml,
with the flags of their rig-switch catalogues, and for the [key_defaults] of that file and of the example. OLD is the word
that was used, put together here so that it is nowhere in the tree.

Run:  python3 -m unittest discover -s tests -v
"""
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import gateway  # noqa: E402
import test_gw_fixes as live  # noqa: E402  (a gateway over HTTP, two machines and their engines)

OLD = "un" + "censored"
CONFIGS = [p for p in (ROOT / "deploy/main-rig/gateway.toml", ROOT / "deploy/gateway.toml.example") if p.exists()]
# machine, id then, id now, flag, family, may a key without the permission use it
BEFORE = [("CA-1", "strata", "strata", False, None, True),
          ("CA-1", "qwen", "qwen", False, None, True),
          ("CA-1", "unc", "unc", True, None, False),
          ("CA-2", "llama-qwen4", "llama-qwen4", False, None, True),
          ("CA-2", f"llama-{OLD}", "llama-restricted", True, "qwen4-unc-v6", False),
          ("CA-2", "llama-35b", "llama-35b", True, None, False)]
DEFAULTS = {"restricted": False, "switch": False, "regions": ["CA"], "rate_limit_per_min": 60.0,
            "daily_token_budget": 200000, "max_keys_per_subject": 2}


def catalogue(machine, field="restricted", then=False):
    return {"models": [{"id": old if then else new, "label": "A label", "engine": "llama.cpp", "state": "active", "is_chat": True,
                        "port": 1, field: flag, **({"family": family} if family else {})}
                       for m, old, new, flag, family, _ in BEFORE if m == machine]}


class Deployed(unittest.TestCase):
    """The gateway of a deploy config, with the catalogues given and no engine asked."""

    def gateway(self, path, **how):
        cfg = gateway.load_config(path)
        cfg.usage_log = None        # the config's own paths are the live service's
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg.maintenance_file = str(Path(tmp.name) / "maintenance.json")
        self.users = gateway.Users(Path(tmp.name) / "users.json")
        for m in cfg.machines:
            m.catalog = lambda ttl, cat=catalogue(m.display, **how): cat
            m.live_models = lambda up, ttl: None
            m.props = lambda up, ttl: None
        return gateway.Gateway(cfg, self.users, gateway.UsageLog(None, cfg.secrets, echo=False), gateway.Quota(None))

    def keys(self, gw):
        """One of each kind, as authenticate() gives them: (without the permission, with it)."""
        customer, _ = self.users.create_key("a@example.com", "", gw.cfg.key_defaults)
        made = [customer, self.users.add("plain"), self.users.add("switcher", switch=True)]
        allowed = [self.users.add("owner", restricted=True)]
        return tuple([self.users.authenticate(f"Bearer {k}") for k in some] for some in (made, allowed))

    def test_the_deploy_configs_give_what_they_gave(self):
        self.assertTrue(CONFIGS)
        for path in CONFIGS:
            with self.subTest(path.name):
                self.assertEqual(gateway.load_config(path).key_defaults.as_dict(), DEFAULTS)

    def test_the_same_models_for_the_same_keys(self):
        for path in CONFIGS:
            gw = self.gateway(path)
            without, allowed = self.keys(gw)
            for user in without + allowed:
                may = {f"{m}/{now}" for m, _, now, _, _, free in BEFORE if free or user in allowed}
                families = {"CA-2/qwen4-unc-v6"} if user in allowed else set()
                with self.subTest(path.name, user=user["name"] or "customer"):
                    self.assertEqual({r.id for r in gw.models(user)}, may | families)
                    listed = gw.catalog(user)["machines"]
                    self.assertEqual({x["id"] for m in listed for x in m["models"]}, may)
                    self.assertEqual({x["id"]: x["restricted"] for m in listed for x in m["models"]},
                                     {f"{m}/{now}": flag for m, _, now, flag, _, _ in BEFORE if f"{m}/{now}" in may})
                    for m, _, now, *_ in BEFORE:
                        got = gw.resolve(f"{m}/{now}", user)
                        if f"{m}/{now}" in may:
                            self.assertIsInstance(got, gateway.ModelRef)
                        else:
                            self.assertEqual((got[0], got[1]["error"]["code"]), (403, "restricted_forbidden"))

    def test_a_rig_switch_with_the_old_field_opens_nothing(self):
        """It cannot be told which of its models are flagged: all count as restricted."""
        for path in CONFIGS:
            gw = self.gateway(path, field=OLD, then=True)
            without, allowed = self.keys(gw)
            for user in without:
                self.assertEqual(gw.models(user), [])
                self.assertEqual(gw.resolve("CA-2/llama-35b", user)[0], 403)
            self.assertIn("CA-2/llama-35b", {r.id for r in gw.models(allowed[0])})

    def test_a_machine_that_has_no_rig_switch_is_as_before(self):
        machine = gateway.Machine({"name": "other", "upstream": [{"url": "http://127.0.0.1:9/v1"}]}, gateway.Secrets())
        self.assertFalse(gateway.ModelRef(machine, "other/x", None, "x").restricted)


class Broken(BaseHTTPRequestHandler):
    """A rig-switch that answers, with .status and .body; with .wait, only when that is set."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.server.wait:
            self.server.wait.wait(20)
        with contextlib.suppress(OSError):
            self.send_response(self.server.status)
            self.send_header("Content-Length", str(len(self.server.body)))
            self.end_headers()
            self.wfile.write(self.server.body)


class CatalogueUnavailable(live.LiveShape):
    """While the catalogue of a machine cannot be read, nobody can say which of its models are restricted: all are."""

    def setUp(self):
        super().setUp()
        self.cfg.catalog_ttl_s = 60         # what comes back is seen by the next request, not when this has passed
        self.plain = self.users.add("plain", switch=True)
        self.main = self.cfg.machines[0]
        self.address = self.main.catalog_url

    def broken(self, status=200, body=b"", wait=None):
        srv = live.serve(Broken, status=status, body=body, wait=wait)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        if wait:
            self.addCleanup(wait.set)
        self.point(f"http://127.0.0.1:{srv.server_address[1]}")

    def point(self, url):
        """The same rig-switch in another condition; what it said before is too old to go by."""
        self.main.catalog_url, self.main._catalog_cache = url, None

    def chat(self, key, model="CA-1/strata", path="/v1/chat/completions"):
        code, body, _ = live.req(f"{self.base}{path}", "POST", {"model": model, "content": "x", "messages": []}, token=key)
        return code, body

    def listed(self, key):
        return {m["id"] for m in live.req(f"{self.base}/v1/models", token=key)[1]["data"]}

    def last_line(self):
        return json.loads((self.dir / "usage.jsonl").read_text().splitlines()[-1])

    def closed(self):
        engine = len(self.strata.hits)
        for path in ("/v1/chat/completions", "/v1/tokenize", "/switch"):
            code, body = self.chat(self.plain, path=path)
            self.assertEqual(code, 503, f"{path} was answered")
            self.assertEqual((code, body["error"]["code"], body["error"]["message"]),
                             (503, "catalogue_unavailable", "catalogue of CA-1 unavailable"), path)
            line = self.last_line()
            self.assertEqual([line.get(k) for k in ("user", "machine", "model", "status", "error_code", "error")],
                             ["plain", "main", "CA-1/strata", 503, "catalogue_unavailable", "catalogue of CA-1 unavailable"])
        self.assertEqual(len(self.strata.hits), engine)             # its engine was not asked anything
        self.assertEqual({i for i in self.listed(self.plain) if i.startswith("CA-1/")}, set())
        self.assertIn("CA-2/llama-qwen4", self.listed(self.plain))  # the other machine is as it was
        self.assertEqual(self.chat(self.plain, "CA-2/llama-qwen4")[0], 200)
        # with the permission
        self.assertEqual(self.chat(self.key)[0], 200)
        self.assertEqual((self.last_line()["user"], self.last_line()["status"]), ("owner", 200))
        self.assertIn("CA-1/strata", self.listed(self.key))

    def opens_again(self):
        """The rig-switch is well again at the address it is at now: the very next request has the normal rules."""
        self.main.catalog_url = self.address
        self.assertEqual(self.chat(self.plain)[0], 200)
        self.assertIn("CA-1/strata", self.listed(self.plain))
        self.rs1.models[0]["restricted"] = True
        self.main._catalog_cache = None
        code, body = self.chat(self.plain)
        self.assertEqual((code, body["error"]["code"]), (403, "restricted_forbidden"))

    def test_with_its_catalogue_it_is_open(self):
        self.assertEqual(self.chat(self.plain)[0], 200)

    def test_down(self):
        self.point("http://127.0.0.1:9")
        self.closed()
        self.opens_again()

    def test_timing_out(self):
        self.broken(wait=threading.Event())
        with mock.patch.object(gateway, "SMALL_CALL_TIMEOUT_S", 0.3):
            self.closed()
            self.opens_again()

    def test_garbage_and_errors(self):
        for status, body in ((200, b"<html>"), (200, b"[]"), (200, b"null"), (200, b"{}"), (200, b'{"models": "x"}'),
                             (200, b'{"models": []}'), (200, b'{"models": [1, {"label": "no id"}]}'),
                             (500, b'{"error": "x"}'), (401, b'{"error": "x"}')):
            with self.subTest(status=status, body=body):
                self.broken(status, body)
                self.closed()
        self.opens_again()

    def test_a_listing_is_normal_again_at_once(self):
        self.point("http://127.0.0.1:9")
        self.assertNotIn("CA-1/strata", self.listed(self.plain))
        self.main.catalog_url = self.address
        self.assertIn("CA-1/strata", self.listed(self.plain))

    def test_a_listing_does_not_wait_each_time_for_one_that_hangs(self):
        self.broken(wait=threading.Event())
        with mock.patch.object(gateway, "SMALL_CALL_TIMEOUT_S", 1.5):
            self.listed(self.plain)
            t0 = time.monotonic()
            self.listed(self.plain)
            self.assertLess(time.monotonic() - t0, 1)

    def test_a_family_of_a_machine_that_cannot_be_asked(self):
        self.assertEqual(self.chat(self.plain, "any/qwen4")[0], 200)
        self.point("http://127.0.0.1:9")
        code, body = self.chat(self.plain, "any/qwen4")
        self.assertEqual((code, body["error"]["message"]), (503, "catalogue of CA-1 unavailable"))


class OldNames(unittest.TestCase):
    """Nothing starts with an old name: ignored, it would change what a key may do."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.users, self.cfg = Path(tmp.name) / "users.json", Path(tmp.name) / "gateway.toml"
        self.config()

    def config(self, defaults=""):
        # port 0 is refused after the users file is read: what gets past the checks still does not listen
        self.cfg.write_text(f'users_file = "{self.users}"\n[key_defaults]\n{defaults}\n[[machine]]\nname = "m"\n'
                            '[[machine.upstream]]\nurl = "http://127.0.0.1:9/v1"\n')

    def main(self, *args):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            try:
                code = gateway.main(["--config", str(self.cfg), *args])
            except SystemExit as e:             # argparse
                code = e.code
        return code, err.getvalue()

    def test_in_key_defaults(self):
        for name in (OLD, f"allow_{OLD}"):
            for value in ("true", "false"):
                self.config(f"{name} = {value}")
                code, err = self.main("serve")
                self.assertEqual(code, 2)
                self.assertIn(f"unknown key_defaults settings: {name} ", err)

    def test_in_the_users_file(self):
        record = {"key_sha256": gateway.hash_key("k"), "switch": False, "regions": [], "created": 1, OLD: True}
        for part in ("users", "keys"):
            self.users.write_text(json.dumps({part: {"one": record}}))
            before = self.users.read_bytes()
            for args in (("serve",), ("adduser", "two"), ("users",)):
                code, err = self.main(*args)
                self.assertEqual(code, 2)
                self.assertIn(f"unknown settings in {self.users}: {OLD} ", err)
            self.assertEqual(self.users.read_bytes(), before)

    def test_renamed_it_starts_and_the_key_has_its_permission(self):
        self.users.write_text(json.dumps({"users": {"one": {"key_sha256": gateway.hash_key("k"), OLD: True}}}).replace(OLD, "restricted"))
        self.config("restricted = false")
        code, err = self.main("serve")
        self.assertIn("no usable port", err)        # past both checks
        self.assertTrue(gateway.Users(self.users).authenticate("Bearer k")["restricted"])

    def test_every_record_the_gateway_writes_is_known(self):
        users = gateway.Users(self.users)
        users.add("one", restricted=True, switch=True, regions=["CA"])
        _, view = users.create_key("a@example.com", "laptop", gateway.KeyDefaults())
        users.set_limits("one", rate=1, daily_tokens=2)
        users.set_limits(view["key_id"], rate=1, daily_tokens=2)
        users.touch(view["key_id"])
        users.revoke_key(view["key_id"])
        gateway.Users(self.users).check()

    def test_on_the_command_line(self):
        code, err = self.main("adduser", "one", f"--{OLD}")
        self.assertEqual(code, 2)
        self.assertIn(f"unrecognized arguments: --{OLD}", err)
        self.assertFalse(self.users.exists())


class TheWord(unittest.TestCase):
    WORD = "un" + "censor"

    def hits(self, root):
        def git(*args):
            return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
        found = git("grep", "-i", "-n", self.WORD)
        self.assertIn(found.returncode, (0, 1), found.stderr)       # 1: nothing found
        return found.stdout.splitlines() + [f for f in git("ls-files").stdout.splitlines() if self.WORD in f.lower()]

    @unittest.skipUnless((ROOT / ".git").exists(), "not a git checkout")
    def test_it_is_in_no_tracked_file(self):
        self.assertEqual(self.hits(ROOT), [])

    def test_it_would_be_found(self):
        for name, text in (("a.toml", f"allow_{OLD} = 1\n"), ("b.md", f"{OLD.upper()}\n"), (f"{OLD}.txt", "x\n")):
            with tempfile.TemporaryDirectory() as d:
                (Path(d) / name).write_text(text)
                subprocess.run(["git", "-C", d, "init", "-q"], check=True)
                subprocess.run(["git", "-C", d, "add", "."], check=True)
                self.assertEqual(len(self.hits(d)), 1)


if __name__ == "__main__":
    unittest.main()
