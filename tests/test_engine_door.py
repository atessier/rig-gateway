#!/usr/bin/env python3
"""Which door of an engine is asked, and for how long.

A model may have a keyed door (`port`: a proxy that answers 401 without a key) and the
engine's own `local_port`. An older rig-switch serves the entry without `local_port`; the
gateway once fell back to the keyed door then, probed it for the whole budget and answered
503 "is starting" while the engine answered all along. The door is the upstream configured
for the model's id, and a "starting" answer waits the model's own ready budget. A switch is
still asked for when the catalogue says that the unit is down: models share a port, so an
engine that answers says nothing about whether THIS model runs.

Hand-written fakes on ephemeral 127.0.0.1 ports; the gateway is called through
Gateway.prepare()/call_engine(), as the /v1/chat/completions handler does.
"""
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
for p in (str(HERE), str(HERE.parent)):
    if p not in sys.path:
        sys.path.insert(0, p)

import gateway  # noqa: E402


def _json(self, code, obj):
    body = json.dumps(obj).encode()
    self.send_response(code)
    self.send_header("Content-Type", "application/json")
    self.send_header("Content-Length", str(len(body)))
    self.end_headers()
    self.wfile.write(body)


def serve(handler_cls):
    """A fake HTTP server on a free loopback port; .hits records requests."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    srv.hits = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class CatalogHandler(BaseHTTPRequestHandler):
    """The rig-switch: GET /api/catalog, POST /api/switch."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.server.hits.append(("catalog", self.path))
        _json(self, 200, {"machine": "main", "models": [self.server.entry]})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(n)
        self.server.hits.append(("switch", self.server.switch_state))
        _json(self, 200, {"kind": "noop", "state": self.server.switch_state,
                           "model": "strata", "unit": "strata", "detail": "ok"})


class CaddyHandler(BaseHTTPRequestHandler):
    """The entry's "port": the Caddy door — 401 without a key, 200 with one."""

    def log_message(self, *a):
        pass

    def _door(self):
        self.server.hits.append(("caddy", self.path,
                                 bool(self.headers.get("Authorization"))))
        if self.headers.get("Authorization"):
            _json(self, 200, {"ok": True})
        else:
            _json(self, 401, {"error": {"message": "Configuration: a valid API key is required"}})

    do_GET = _door
    do_POST = _door


class StrataHandler(BaseHTTPRequestHandler):
    """Strata on the entry's "local_port" (8096 live): 200 on /v1/models."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.server.hits.append(("strata", self.path))
        _json(self, 200, {"object": "list", "data": [{"id": "strata-model"}]})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(n)
        self.server.hits.append(("strata-chat", self.path))
        _json(self, 200, {"id": "c1", "object": "chat.completion", "created": 1,
                          "model": "strata",
                          "choices": [{"index": 0,
                                       "message": {"role": "assistant",
                                                   "content": "the-engine-reply"},
                                       "finish_reason": "stop"}],
                          "usage": {"id": "c1", "object": "chat.completion",
                                     "created": 1}})


class EngineDoorTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp(prefix="rgw-d1-"))
        self.addCleanup(shutil.rmtree, self.dir, True)

        self.caddy = serve(CaddyHandler)
        self.strata = serve(StrataHandler)
        self.catalog = serve(CatalogHandler)
        for s in (self.caddy, self.strata, self.catalog):
            self.addCleanup(s.shutdown)
        p_caddy = self.caddy.server_address[1]
        p_strata = self.strata.server_address[1]

        # The live entry, ports remapped — served WITHOUT "local_port" and
        # "start_timeout", the shape the older (live) rig-switch produced.
        self.catalog.entry = {
            "id": "strata", "label": "Strata (mock)", "engine": "strata",
            "unit": "strata", "port": p_caddy, "state": "active", "restricted": False,
            "is_chat": True,
            "health_url": f"http://127.0.0.1:{p_caddy}/v1/models",
            "key_file": str(self.dir / "strata-api-key"),
        }
        self.catalog.switch_state = "already_running"

        # The live gateway.toml, machine main: the strata engine's URL and a
        # catch-all. Small timeouts so the test stays fast (the usual
        # ready_timeout_s is 120 — deploy/gateway.toml.example).
        cfg_path = self.dir / "gateway.toml"
        cfg_path.write_text(f'''
bind = "127.0.0.1"
catalog_ttl_s = 0.1
switch_timeout_s = 3
ready_timeout_s = 2
read_timeout_s = 10

[[machine]]
name = "main"
display_name = "CA-1"
catalog = "http://127.0.0.1:{self.catalog.server_address[1]}"
auto_switch = true
  [[machine.upstream]]
  model = "strata"
  url = "http://127.0.0.1:{p_strata}/v1"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:{p_strata}/v1"
''')
        self.users = gateway.Users(self.dir / "users.json")
        self.key = self.users.add("owner", switch=True)
        self.user = self.users.authenticate(f"Bearer {self.key}")
        self.gw = gateway.Gateway(gateway.load_config(cfg_path), self.users)

    def _chat(self):
        """What the /v1/chat/completions handler does: prepare, then call."""
        status, err, ref, prepared = self.gw.prepare(
            {"model": "CA-1/strata", "messages": [{"role": "user", "content": "hi"}]},
            self.user)
        if status != 200:
            return status, err, None
        ref, up, payload = prepared
        st, resp, cerr = self.gw.call_engine(up, payload)
        return st, (None if st == 200 else (cerr or f"upstream HTTP {st}")), ref

    def test_a_chat_to_a_model_whose_engine_answers_is_served(self):
        """Strata answers 200 on the entry's
        local_port; the chat must be served. The current gateway probes the
        entry's "port" — the Caddy door, 401 without a key — and once the
        budget is spent answers 503 "is starting and has not answered within
        Ns" (the state-active branch of ensure_running)."""
        status, err, ref = self._chat()
        self.assertEqual(status, 200, f"status={status} err={err}")
        # served without any switch request
        self.assertEqual([h for h in self.catalog.hits if h[0] == "switch"], [])

    def test_a_stale_catalogue_and_a_starting_rig_switch_still_serve(self):
        """The other half of the live ambiguity: the catalogue the gateway
        cached says "inactive" (the unit came up after the cache), so a
        switch IS requested — the engine door is shared, an engine that
        answers never skips it — and rig-switch answers {"state": "starting"}
        (its health probe at the Caddy door fails, rig_switch.py:850-853).
        The gateway waits the model's ready budget, not the switch timeout;
        the engine answers and the chat is served, not a 503. (The pre-fix2
        WIP asserted no switch request here: the early probe that skipped it
        is what the fix removes.)"""
        self.catalog.entry["state"] = "inactive"
        self.catalog.switch_state = "starting"
        status, err, ref = self._chat()
        self.assertEqual(status, 200, f"status={status} err={err}")
        self.assertEqual([h for h in self.catalog.hits if h[0] == "switch"],
                         [("switch", "starting")])


class RefusingEngineHandler(BaseHTTPRequestHandler):
    """An engine that never answers 200 — a model's own door while its unit
    is still loading."""

    def log_message(self, *a):
        pass

    def _refuse(self):
        self.server.hits.append(("refused", self.path))
        _json(self, 503, {"error": {"message": "the engine is still loading"}})

    do_GET = _refuse
    do_POST = _refuse


class Fix2EngineDoorTests(unittest.TestCase):
    """E4, resolution: the engine door for a model whose id has a configured
    upstream is that upstream as it stands — the entry's port is the
    rig-switch page's door and is never applied to it — while the entry's
    local_port is applied to the matched upstream."""

    def machine(self, upstreams):
        return gateway.Machine({"name": "main", "upstream": upstreams},
                               gateway.Secrets())

    def test_strata_entry_local_port_lands_on_the_configured_door(self):
        # strata live: entry port 8094 (the Caddy door), local_port 8096,
        # an upstream configured for the id at 8096
        m = self.machine([{"model": "*", "url": "http://127.0.0.1:8090/v1"},
                          {"model": "strata", "url": "http://127.0.0.1:8096/v1"}])
        up = m.engine_upstream("strata", {"id": "strata", "port": 8094,
                                          "local_port": 8096})
        self.assertIsNotNone(up)
        self.assertEqual(up.url, "http://127.0.0.1:8096/v1")

    def test_muse_configured_door_stands(self):
        # muse live: entry port 8105, an upstream configured for the id at
        # 8105 — the configured door is used as it stands
        m = self.machine([{"model": "*", "url": "http://127.0.0.1:8090/v1"},
                          {"model": "muse", "url": "http://127.0.0.1:8105/v1"}])
        up = m.engine_upstream("muse", {"id": "muse", "port": 8105})
        self.assertIsNotNone(up)
        self.assertEqual(up.url, "http://127.0.0.1:8105/v1")

    def test_entry_port_moves_the_catch_all_door(self):
        # nemochonk-like: no upstream configured for the id, the catch-all
        # sits on 8090 with a key_file, the entry's own port is 8106 — the
        # catch-all moves to the entry's port, key and all
        m = self.machine([{"model": "*", "url": "http://127.0.0.1:8090/v1",
                           "key_file": "/nonexistent/strata-api-key"}])
        up = m.engine_upstream("nemochonk", {"id": "nemochonk", "port": 8106})
        self.assertIsNotNone(up)
        self.assertEqual(up.url, "http://127.0.0.1:8106/v1")
        self.assertEqual(up.key_file, "/nonexistent/strata-api-key")


class Fix2SharedDoorSwitchTests(unittest.TestCase):
    """E4, flow: the engine door is shared — qwen and qwen-unc both answer on
    8090 — so an engine that answers never skips the switch: the catalogue's
    state decides. And a "starting" answer waits the model's own budget (the
    entry's start_timeout), not the switch timeout, and the 503 names the
    door that was probed."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="rgw-fix2-"))
        self.shared = serve(StrataHandler)            # the shared door — answers
        self.refusing = serve(RefusingEngineHandler)  # a door still loading
        self.catalog = serve(CatalogHandler)
        for s in (self.shared, self.refusing, self.catalog):
            self.addCleanup(s.shutdown)
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.users = gateway.Users(self.dir / "users.json")
        key = self.users.add("owner", switch=True)
        self.user = self.users.authenticate(f"Bearer {key}")

    def rig(self, model_port, start_timeout=None, name="gateway.toml"):
        """Machine main with a catch-all on the shared door; the unc entry's
        own door is `model_port` and the catalogue says the unit is down."""
        self.catalog.entry = {
            "id": "unc", "engine": "llama.cpp", "unit": "qwen-unc",
            "port": model_port, "state": "inactive", "restricted": False, "is_chat": True,
        }
        if start_timeout is not None:
            self.catalog.entry["start_timeout"] = start_timeout
        cfg_path = self.dir / name
        cfg_path.write_text(f'''
bind = "127.0.0.1"
catalog_ttl = 0.1
ready_timeout_s = 30
switch_timeout_s = 30
read_timeout_s = 20

[[machine]]
name = "main"
display_name = "CA-1"
catalog = "http://127.0.0.1:{self.catalog.server_address[1]}"
auto_switch = true
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:{self.shared.server_address[1]}/v1"
''')
        return gateway.Gateway(gateway.load_config(cfg_path), self.users)

    def test_a_stopped_model_switches_even_though_the_shared_door_answers(self):
        # the catalogue says the unit is down and the shared door answers:
        # the switch must still be requested (E1 removed the early probe),
        # and rig-switch's "already_running" then serves the chat
        self.catalog.switch_state = "already_running"
        gw = self.rig(self.shared.server_address[1])
        status, err, ref, prepared = gw.prepare(
            {"model": "CA-1/unc", "messages": [{"role": "user", "content": "hi"}]},
            self.user)
        self.assertEqual(status, 200, f"status={status} err={err}")
        self.assertIn(("switch", "already_running"), self.catalog.hits)
        _, up, payload = prepared
        st, _resp, cerr = gw.call_engine(up, payload)
        self.assertEqual(st, 200, f"call_engine: {cerr}")

    def test_a_starting_answer_waits_the_models_own_budget(self):
        # rig-switch says "starting" and the model's own door refuses: the
        # wait must use the entry's start_timeout (1s), not the 30s switch
        # timeout — and the 503 must name the door that was probed
        self.catalog.switch_state = "starting"
        gw = self.rig(self.refusing.server_address[1], start_timeout=1,
                      name="gateway-starting.toml")
        started = time.monotonic()
        status, err, _ref, _prepared = gw.prepare(
            {"model": "CA-1/unc", "messages": [{"role": "user", "content": "hi"}]},
            self.user)
        waited = time.monotonic() - started
        self.assertEqual(status, 503, f"status={status} err={err}")
        self.assertEqual(err["error"]["code"], "starting_timeout")
        self.assertIn("within 1s", err["error"]["message"])
        self.assertIn(f"(probed http://127.0.0.1:{self.refusing.server_address[1]}/v1/models)",
                      err["error"]["message"])
        self.assertGreaterEqual(waited, 0.9)   # the budget was really waited
        self.assertLess(waited, 15)            # not the 30s switch timeout


if __name__ == "__main__":
    import unittest
    unittest.main(verbosity=2)