#!/usr/bin/env python3
"""Tests for rig-gateway.

Two kinds, both on 127.0.0.1 and nothing real:

  unit    config parsing, the users file (a key is stored as its sha256 and
          printed once), the rate limiter, secret scrubbing
  live    the gateway over HTTP, in front of
            * four mock rig-switches — the real rig_switch.py, from a
              checkout beside this one or in RIG_SWITCH_DIR, started with
              --mock (without it these tests are skipped):
              8603 "main", 8604 "held" (min_hold_s = 600), 8605 "warm",
              8606 "second"
            * two mock engines speaking /v1/models and
              /v1/chat/completions, streaming and not: 8607 (main/held/warm),
              8608 (second)
            * the gateway itself on 8609

Covers, per the task: 401 on a bad key; restricted hidden without permission;
streaming passthrough; the model id rewritten to the engine's live id;
auto-switch; already_running served at once; a starting engine waited for;
a family using the member that runs; hold -> 409; the rate limit; no chat
content in the usage log; no secret in a response or a log line.

Each machine has one job, so a test that switches something cannot disturb
another: main is only ever read, second is switched, held only for the hold,
warm only for "still loading".

Run:  /usr/bin/python3.12 -m unittest discover -s tests -v
"""
import json
import os
import tempfile
import shutil
import socket
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import gateway  # noqa: E402

RIG_SWITCH = Path(os.environ.get("RIG_SWITCH_DIR") or HERE.parent.parent / "rig-switch")
RIG_SWITCH_SCRIPT = RIG_SWITCH / "rig_switch.py"
needs_rig_switch = unittest.skipUnless(
    RIG_SWITCH_SCRIPT.is_file() and '"restricted"' in RIG_SWITCH_SCRIPT.read_text(),
    f"no rig-switch at {RIG_SWITCH}, or one from before its catalogue had the field restricted")

P_MAIN, P_HELD, P_WARM, P_TEX = 8603, 8604, 8605, 8606
P_ENGINE, P_ENGINE_TEX = 8607, 8608
P_GW = 8609

# The id an engine reports for itself. It is not the catalogue id, so the
# gateway has to rewrite every request it forwards.
LIVE_ID = "qwen4-restricted-v6.Q4_K_M.gguf"
PROMPT_TEXT = "the-secret-prompt-marker-9137"
REPLY_TEXT = "the-engine-reply-marker-5521"

TOKENS = {p: None for p in (P_MAIN, P_HELD, P_WARM, P_TEX)}


def port_free(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) != 0


def call(url: str, body: dict | None = None, token: str | None = None, timeout: float = 60):
    """GET or POST JSON; returns (status, parsed-or-bytes, content-type)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            ctype = r.headers.get("Content-Type", "")
            return r.status, (json.loads(raw) if "json" in ctype else raw), ctype
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw), e.headers.get("Content-Type", "")
        except ValueError:
            return e.code, raw, e.headers.get("Content-Type", "")


# --------------------------------------------------------------------------- mocks

class EngineState:
    """What a mock engine does, changed per test."""

    def __init__(self):
        self.lock = threading.Lock()
        self.ready = True
        self.ready_after = 0.0
        self.delay = 0.0        # seconds the engine thinks before its first byte
        self.n_ctx = 0          # the tokens it started with; 0: it does not answer /props
        self.since = time.monotonic()
        self.seen_models: list[str] = []
        self.seen_bodies: list[dict] = []
        self.auth: list[str | None] = []

    def healthy(self) -> bool:
        with self.lock:
            if not self.ready and time.monotonic() - self.since >= self.ready_after:
                self.ready = True
            return self.ready

    def reset(self):
        with self.lock:
            self.ready, self.ready_after, self.delay = True, 0.0, 0.0
            self.n_ctx = 0
            self.since = time.monotonic()
            self.seen_models.clear()
            self.seen_bodies.clear()
            self.auth.clear()


def make_engine(state: EngineState, port: int) -> ThreadingHTTPServer:
    class Engine(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _json(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.rstrip("/").endswith("/models"):
                if not state.healthy():
                    return self._json(503, {"error": {"message": "the model is still loading"}})
                return self._json(200, {"object": "list", "data": [{"id": LIVE_ID}]})
            if self.path == "/props":       # at the root only: no engine has /v1/props
                # Both real engines answer /props with the tokens they started
                # with under default_generation_settings.n_ctx; an engine with
                # no n_ctx (the mock's 0) does not know the route at all.
                if not state.healthy():
                    return self._json(503, {"error": {"message": "the model is still loading"}})
                with state.lock:
                    n_ctx = state.n_ctx
                if not n_ctx:
                    return self._json(404, {"error": "no route"})
                return self._json(200, {"default_generation_settings": {"n_ctx": n_ctx},
                                        "model_alias": "mock", "is_sleeping": False})
            return self._json(404, {"error": "no route"})

        def do_POST(self):
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n) or b"{}")
            with state.lock:
                state.seen_models.append(body.get("model"))
                state.seen_bodies.append(body)
                state.auth.append(self.headers.get("Authorization"))
            if state.delay:
                time.sleep(state.delay)   # a slow prompt: no byte until it is done
            if not state.healthy():
                return self._json(503, {"error": {"message": "the model is still loading"}})
            if body.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                for tok in ("Hello", " ", REPLY_TEXT):
                    self.wfile.write(b"data: " + json.dumps(
                        {"id": "c1", "object": "chat.completion.chunk", "created": 1,
                         "model": body.get("model"),
                         "choices": [{"index": 0, "delta": {"content": tok}, "finish_reason": None}]}
                    ).encode() + b"\n\n")
                self.wfile.write(b"data: " + json.dumps(
                    {"id": "c1", "object": "chat.completion.chunk", "created": 1,
                     "model": body.get("model"), "choices": [],
                     "usage": {"prompt_tokens": 11, "completion_tokens": 4}}).encode()
                    + b"\n\ndata: [DONE]\n\n")
                self.wfile.flush()
                return
            return self._json(200, {"id": "c1", "object": "chat.completion", "created": 1,
                                    "model": body.get("model"),
                                    "choices": [{"index": 0, "message": {"role": "assistant",
                                                                         "content": REPLY_TEXT},
                                                 "finish_reason": "stop"}],
                                    "usage": {"prompt_tokens": 11, "completion_tokens": 2}})

    class WideEngine(ThreadingHTTPServer):
        request_queue_size = 64   # a burst of clients is queued, not refused

    srv = WideEngine(("127.0.0.1", port), Engine)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def spawn_rig_switch(port: int, config_text: str, tmp: Path) -> subprocess.Popen:
    """Start the real rig-switch in --mock mode on a loopback port."""
    cfg = tmp / f"rig-switch-{port}.toml"
    cfg.write_text(config_text)
    token = f"rig-switch-token-{port}-not-real"
    (tmp / f"rig-switch-{port}.token").write_text(token + "\n")
    log = (tmp / f"rig-switch-{port}.log").open("wb")
    proc = subprocess.Popen([sys.executable, str(RIG_SWITCH_SCRIPT), "--mock", "--port", str(port),
                             "--config", str(cfg), "--token-file", str(tmp / f"rig-switch-{port}.token")],
                            stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    deadline = time.time() + 20
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"rig-switch mock on {port} died (see {log.name})")
        try:
            code, _, _ = call(f"http://127.0.0.1:{port}/api/status", token=token)
            if code == 200:
                TOKENS[port] = token
                return proc
        except Exception:
            time.sleep(0.2)
    proc.terminate()
    raise RuntimeError(f"rig-switch mock on {port} never came up")


# The mock rig-switch starts with the "qwen" unit active and the rest inactive.
MAIN_TOML = """
machine = "main"
min_hold_s = 0

[[models]]
id = "strata"
label = "Strata (mock)"
engine = "strata"
unit = "strata"
port = 8607

# A second strata-engine model on another port: the gateway routes a request
# to the catalogue entry's own port (local_port wins over port), not to the
# machine's default upstream URL. "port" is a decoy control port here.
[[models]]
id = "muse"
label = "Muse (mock)"
engine = "strata"
unit = "muse"
port = 8094
local_port = 8608

# A model whose entry declares its own start_timeout: after its switch job
# says ok, the gateway waits that long for the engine — not the configured
# ready_timeout_s (6 in the test gateway config, so the message shows 4s).
[[models]]
id = "slowy"
label = "Slow loader (mock)"
engine = "strata"
unit = "slowy"
port = 8607
start_timeout = 4

[[models]]
id = "qwen"
label = "Qwen4 (mock)"
engine = "llama.cpp"
unit = "qwen"
port = 8607

[[models]]
id = "unc"
label = "Restricted (mock)"
engine = "llama.cpp"
unit = "qwen-unc"
port = 8607
restricted = true
family = "qwen4-unc-v6"

# Vision. Two families: every member of "qwen4-vl" sees, "mixed" does not, so
# the family is only as good as its weakest member. "qwen" itself carries no
# vision key at all — an older rig-switch entry, which must stay fieldless.
# Their own units, so they stay inactive while "qwen" is the running one: a
# test that switches or counts active models sees only what it expects.
[[models]]
id = "sees"
label = "Vision model A (mock)"
engine = "llama.cpp"
unit = "vision-a"
port = 8607
vision = true
family = "qwen4-vl"

[[models]]
id = "sees-b"
label = "Vision model B (mock)"
engine = "llama.cpp"
unit = "vision-b"
port = 8607
vision = true
family = "qwen4-vl"

# A family whose second member says nothing about vision: the family is
# text-only, so a client offers no upload for it.
[[models]]
id = "mixed-a"
label = "Mixed A (mock)"
engine = "llama.cpp"
unit = "mixed-a-unit"
port = 8607
vision = true
family = "mixed"

[[models]]
id = "mixed-b"
label = "Mixed B (mock)"
engine = "llama.cpp"
unit = "mixed-b-unit"
port = 8607
family = "mixed"

[[models]]
id = "images"
label = "Image servers (mock)"
engine = "llama.cpp"
unit = "images-mock"
port = 8607
is_chat = false
"""

HELD_TOML = MAIN_TOML.replace("min_hold_s = 0", "min_hold_s = 600")


# Three models on one card, one door (8608) and one key: a second machine.
TEX_TOML = """
machine = "second"
bind = "127.0.0.1"
boot_default_changes = false
min_hold_s = 0

[gpus]
all = "00000000:65:00.0"

[[models]]
id = "llama-qwen4"
label = "Qwen4-35B stock"
engine = "llama.cpp"
unit = "llama-qwen4"
gpu = "all"
port = 8608
health_url = "http://127.0.0.1:8608/health"
start_timeout = 300

[[models]]
id = "llama-restricted"
label = "Qwen4 restricted v6"
engine = "llama.cpp"
unit = "llama-restricted"
gpu = "all"
port = 8608
health_url = "http://127.0.0.1:8608/health"
restricted = true
family = "qwen4-unc-v6"
start_timeout = 300

[[models]]
id = "llama-35b"
label = "Another restricted 35B"
engine = "llama.cpp"
unit = "llama-35b"
gpu = "all"
port = 8608
health_url = "http://127.0.0.1:8608/health"
restricted = true
start_timeout = 600
"""


def gateway_config(tmp: Path, users_path: Path, usage_path: Path, key_main: Path,
                   key_tex: Path, rate: int = 0) -> Path:
    p = tmp / "gateway.toml"
    p.write_text(f"""
bind = "127.0.0.1"
port = {P_GW}
users_file = "{users_path}"
usage_log = "{usage_path}"
rate_limit_per_min = {rate}
catalog_ttl_s = 0.2
switch_timeout_s = 120
ready_timeout_s = 6
read_timeout_s = 20

[family_labels]
"qwen4-unc-v6" = "Qwen4 restricted"

[[machine]]
name = "main"
catalog = "http://127.0.0.1:{P_MAIN}"
token_file = "{tmp / f'rig-switch-{P_MAIN}.token'}"
auto_switch = true
display_name = "CA-1"
location_label = "Ontario, Canada"
lat = 50.0
lon = -86.0
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:{P_ENGINE}/v1"
  key_file = "{key_main}"

[[machine]]
name = "held"
catalog = "http://127.0.0.1:{P_HELD}"
token_file = "{tmp / f'rig-switch-{P_HELD}.token'}"
auto_switch = true
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:{P_ENGINE}/v1"

[[machine]]
name = "warm"
catalog = "http://127.0.0.1:{P_WARM}"
token_file = "{tmp / f'rig-switch-{P_WARM}.token'}"
auto_switch = true
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:{P_ENGINE}/v1"

[[machine]]
name = "second"
catalog = "http://127.0.0.1:{P_TEX}"
token_file = "{tmp / f'rig-switch-{P_TEX}.token'}"
auto_switch = true
display_name = "CA-2"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:{P_ENGINE_TEX}/v1"
  key_file = "{key_tex}"
""")
    return p


# --------------------------------------------------------------------------- unit

class ScrubTests(unittest.TestCase):
    def test_bearer_and_key_patterns_go(self):
        s = gateway.Secrets()
        out = s.clean("failed: Authorization: Bearer abcdef123456 and api_key=zzzzzzzzzz")
        self.assertNotIn("abcdef123456", out)
        self.assertNotIn("zzzzzzzzzz", out)
        self.assertIn("Bearer", out)

    def test_a_read_secret_is_never_echoed(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "key"
            p.write_text("super-secret-value-42\n")
            s = gateway.Secrets()
            self.assertEqual(s.get(p), "super-secret-value-42")
            self.assertEqual(s.clean("upstream said: super-secret-value-42"), "upstream said: ***")

    def test_a_missing_key_file_is_not_an_error(self):
        s = gateway.Secrets()
        self.assertIsNone(s.get("/nonexistent/rig-gateway-test/key"))
        self.assertIsNone(s.get(None))


class UsersTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory(prefix="rgw-users-")
        self.addCleanup(self.d.cleanup)
        self.path = Path(self.d.name) / "users.json"
        self.users = gateway.Users(self.path)

    def test_add_stores_only_the_hash_and_authenticates(self):
        key = self.users.add("alice", restricted=True)
        self.assertTrue(key.startswith("rgw_"))
        raw = self.path.read_text()
        self.assertNotIn(key, raw)  # the key itself is never written down
        self.assertIn(gateway.hashlib.sha256(key.encode()).hexdigest(), raw)
        self.assertEqual(self.users.authenticate(f"Bearer {key}")["name"], "alice")
        self.assertTrue(self.users.authenticate(f"Bearer {key}")["restricted"])
        self.assertIsNone(self.users.authenticate("Bearer nope"))
        self.assertIsNone(self.users.authenticate(None))

    def test_another_reader_sees_the_change(self):
        key = self.users.add("bob")
        other = gateway.Users(self.path)
        self.assertEqual(other.authenticate(f"Bearer {key}")["name"], "bob")
        self.assertFalse(other.authenticate(f"Bearer {key}")["switch"])

    def test_revoke(self):
        key = self.users.add("carol")
        self.assertTrue(self.users.revoke("carol"))
        self.assertFalse(self.users.revoke("carol"))
        self.assertIsNone(gateway.Users(self.path).authenticate(f"Bearer {key}"))

    def test_keys_differ_and_bad_names_are_refused(self):
        self.assertNotEqual(self.users.add("x"), self.users.add("y"))
        for bad in ("", "two words", "a/b"):
            with self.assertRaises(ValueError):
                self.users.add(bad)

    def test_describe_shows_flags_and_no_keys(self):
        self.users.add("dave", switch=True)
        rows = self.users.describe()
        self.assertEqual(rows, [{"name": "dave", "restricted": False, "switch": True, "regions": []}])


class ConfigTests(unittest.TestCase):
    def write(self, text):
        d = tempfile.mkdtemp(prefix="rgw-cfg-")
        self.addCleanup(shutil.rmtree, d, True)
        p = Path(d) / "gateway.toml"
        p.write_text(text)
        return p

    def test_defaults_and_machines(self):
        cfg = gateway.load_config(self.write("""
[[machine]]
name = "main"
catalog = "http://127.0.0.1:8093/"
auto_switch = true
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:8090/v1"
"""))
        self.assertEqual(cfg.bind, "127.0.0.1")
        self.assertEqual(cfg.machine("main").catalog_url, "http://127.0.0.1:8093")
        self.assertTrue(cfg.machine("main").auto_switch)
        self.assertIsNone(cfg.machine("nope"))

    def test_upstream_matching_is_id_then_family_then_star(self):
        cfg = gateway.load_config(self.write("""
[[machine]]
name = "m"
  [[machine.upstream]]
  model = "strata"
  url = "http://a/v1"
  [[machine.upstream]]
  model = "qwen4-unc-v6"
  url = "http://b/v1"
  [[machine.upstream]]
  model = "*"
  url = "http://c/v1"
"""))
        m = cfg.machine("m")
        self.assertEqual(m.upstream_for("strata").url, "http://a/v1")
        self.assertEqual(m.upstream_for("qwen4-unc-v6").url, "http://b/v1")
        self.assertEqual(m.upstream_for("anything-else").url, "http://c/v1")

    def test_broken_configs_are_refused(self):
        for text in ("",
                     '[[machine]]\nname = "m"\n',
                     '[[machine]]\nname = "m/x"\n  [[machine.upstream]]\n  model = "*"\n  url = "http://a"\n',
                     '[[machine]]\nname = "any"\n  [[machine.upstream]]\n  model = "*"\n  url = "http://a"\n',
                     '[[machine]]\nname = "m"\n[[machine]]\nname = "m"\n'):
            with self.assertRaises(ValueError, msg=text):
                gateway.load_config(self.write(text))


class DisplayInfoTests(unittest.TestCase):
    """A1: per-machine display_name, location_label, lat/lon — province level,
    optional, validated; absent means the machine name and no location."""

    def write(self, text):
        d = tempfile.mkdtemp(prefix="rgw-disp-")
        self.addCleanup(shutil.rmtree, d, True)
        p = Path(d) / "gateway.toml"
        p.write_text(text)
        return p

    def machine(self, extra=""):
        return gateway.load_config(self.write(
            '[[machine]]\nname = "m"\n' + extra +
            '  [[machine.upstream]]\n  model = "*"\n  url = "http://x/v1"\n')).machine("m")

    def test_absent_display_name_falls_back_to_the_machine_name(self):
        m = self.machine()
        self.assertIsNone(m.display_name)
        self.assertIsNone(m.location_label)
        self.assertIsNone(m.lat)
        self.assertEqual(m.info(), {"display_name": "m"})   # no location at all

    def test_configured_fields_come_back(self):
        m = self.machine('display_name = "CA-1"\nlocation_label = "Ontario, Canada"\n'
                         'lat = 50.0\nlon = -86.0\n')
        self.assertEqual(m.info(), {"display_name": "CA-1", "location_label": "Ontario, Canada",
                                    "lat": 50.0, "lon": -86.0})

    def test_a_label_only_machine_has_no_coordinates(self):
        m = self.machine('display_name = "CA-9"\nlocation_label = "Ontario, Canada"\n')
        self.assertEqual(m.info(), {"display_name": "CA-9", "location_label": "Ontario, Canada"})

    def test_bad_configs_are_refused(self):
        for extra in ('lat = 10\n',                    # lon missing
                      'lon = -5\n',                    # lat missing
                      'lat = "north"\nlon = 1\n',      # not a number
                      'lat = 91\nlon = 1\n',           # out of range
                      'lon = -181\nlat = 1\n',         # out of range
                      'display_name = 5\n'):           # not a string
            with self.assertRaises((ValueError, TypeError), msg=extra):
                self.machine(extra)

    def test_blank_strings_are_absent_not_errors(self):
        m = self.machine('display_name = "  "\nlocation_label = ""\n')
        self.assertEqual(m.info(), {"display_name": "m"})

    def test_display_is_the_name_clients_use(self):
        self.assertEqual(self.machine().display, "m")     # no display_name: the name itself
        self.assertEqual(self.machine('display_name = "CA-2"\n').display, "CA-2")

    def test_duplicate_display_names_are_refused(self):
        # an id carries the display name, so two machines cannot answer under one
        with self.assertRaises(ValueError):
            gateway.load_config(self.write(
                '[[machine]]\nname = "a"\ndisplay_name = "CA-1"\n'
                '  [[machine.upstream]]\n  model = "*"\n  url = "http://x/v1"\n'
                '[[machine]]\nname = "b"\ndisplay_name = "CA-1"\n'
                '  [[machine.upstream]]\n  model = "*"\n  url = "http://y/v1"\n'))


class EntryPortTests(unittest.TestCase):
    """A catalogue entry's own port wins over the machine's default upstream
    URL: the entry says where this model actually answers (local_port, else
    port), and only a usable integer port overrides anything."""

    DEFAULT = "http://127.0.0.1:8607/v1"

    def machine(self, upstream=None):
        return gateway.Machine({"name": "m",
                                "upstream": upstream if upstream is not None
                                else [{"model": "*", "url": self.DEFAULT}]},
                               gateway.Secrets())

    def url_for(self, entry, model="strata", upstream=None):
        up = self.machine(upstream).upstream_for(model, entry)
        self.assertIsNotNone(up)
        return up.url

    def test_local_port_wins_over_port_and_over_the_default_url(self):
        # muse: a control port in the config, the real HTTP port beside it
        self.assertEqual(self.url_for({"id": "muse", "local_port": 8105, "port": 8094}),
                         "http://127.0.0.1:8105/v1")

    def test_port_alone_overrides_the_default(self):
        self.assertEqual(self.url_for({"id": "qwen", "port": 9999}),
                         "http://127.0.0.1:9999/v1")

    def test_an_entry_without_a_port_keeps_the_default_url(self):
        self.assertEqual(self.url_for({"id": "qwen"}), self.DEFAULT)
        self.assertEqual(self.url_for(None), self.DEFAULT)          # no entry at all
        self.assertEqual(self.url_for({}), self.DEFAULT)

    def test_only_a_usable_integer_port_overrides(self):
        for bad in ({"local_port": 0}, {"local_port": -1}, {"local_port": "8105"},
                    {"local_port": True}, {"local_port": None, "port": 0},
                    {"port": None}, {"port": "x"}, {"local_port": [], "port": []}):
            self.assertEqual(self.url_for(bad), self.DEFAULT, bad)

    def test_the_key_and_region_survive_the_override(self):
        m = self.machine([{"model": "strata", "url": self.DEFAULT,
                           "key_file": "/nonexistent/k", "region": "CA"}])
        up = m.upstream_for("strata", {"id": "strata", "local_port": 8105})
        self.assertEqual(up.url, "http://127.0.0.1:8105/v1")
        self.assertEqual(up.key_file, "/nonexistent/k")
        self.assertEqual(up.region, "CA")

    def test_an_exact_id_match_still_beats_the_catch_all(self):
        m = self.machine([{"model": "*", "url": self.DEFAULT},
                          {"model": "strata", "url": "http://127.0.0.1:9/v1"}])
        up = m.upstream_for("strata", {"id": "strata", "local_port": 8105})
        self.assertEqual(up.url, "http://127.0.0.1:8105/v1")   # the entry's port on the exact match

    def test_model_ref_applies_the_entry_port_on_both_paths(self):
        entry = {"id": "muse", "local_port": 8105}
        ref = gateway.ModelRef(self.machine(), "m/muse", entry, "muse", model="muse")
        self.assertEqual(ref.upstream().url, "http://127.0.0.1:8105/v1")
        # no upstream matches the id and there is no catch-all: the fallback
        # takes the machine's first upstream — the entry's port still applies
        narrow = self.machine([{"model": "strata", "url": self.DEFAULT}])
        ref2 = gateway.ModelRef(narrow, "m/other", {"id": "other"}, "other", model="other")
        self.assertIsNone(ref2.upstream())
        ref3 = gateway.ModelRef(narrow, "m/other", {"id": "other", "port": 9999},
                                "other", model="other")
        self.assertEqual(ref3.upstream(fallback=True).url, "http://127.0.0.1:9999/v1")

    def test_entry_start_timeout_reads_only_a_usable_integer(self):
        self.assertEqual(gateway.entry_start_timeout({"start_timeout": 300}), 300)
        self.assertIsNone(gateway.entry_start_timeout({"start_timeout": 0}))
        self.assertIsNone(gateway.entry_start_timeout({"start_timeout": "300"}))
        self.assertIsNone(gateway.entry_start_timeout({"start_timeout": True}))
        self.assertIsNone(gateway.entry_start_timeout({}))
        self.assertIsNone(gateway.entry_start_timeout(None))


class ReadyBudgetTests(unittest.TestCase):
    """After the switch job says ok, the readiness wait uses the catalogue
    entry's own start_timeout when it declares one, else the configured
    ready_timeout_s — and neither failure says "did not finish": a job that
    failed says so, and a model that started but is not answering says
    "started but not ready after Ns (probed <url>)"."""

    def build(self, ready_timeout_s=6.0):
        self.dir = tempfile.mkdtemp(prefix="rgw-ready-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        p = Path(self.dir) / "gateway.toml"
        p.write_text(f'''
ready_timeout_s = {ready_timeout_s}
[[machine]]
name = "m"
auto_switch = true
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:1/v1"
''')
        cfg = gateway.load_config(p)
        return gateway.Gateway(cfg, gateway.Users(Path(self.dir) / "users.json"))

    def ref(self, **entry):
        entry.setdefault("id", "slow")
        entry.setdefault("state", "inactive")
        m = gateway.Machine({"name": "m", "auto_switch": True,
                             "upstream": [{"model": "*", "url": "http://127.0.0.1:1/v1"}]},
                            gateway.Secrets())
        return gateway.ModelRef(m, f"m/{entry['id']}", entry, entry["id"], model=entry["id"])

    def run_job(self, gw, ref, job_ok=True, why="ok", engine_ready=False):
        """ensure_running through a stubbed switch: the job said (job_ok, why),
        and the engine answers (engine_ready) or not. Returns (ok, err, the
        budget the readiness wait was given — None when there was no wait)."""
        seen = []
        gw.do_switch = lambda m, model, force=False: (202, {"job": {"id": "j1"}}, "")
        gw._job_done = lambda m, timeout: (job_ok, why)
        gw._wait_engine = lambda up, timeout: (seen.append(timeout), engine_ready)[1]
        ok, err = gw.ensure_running(ref, {"switch": True})
        return ok, err, (seen[0] if seen else None)

    def test_the_wait_uses_the_entries_own_start_timeout(self):
        gw = self.build(ready_timeout_s=6.0)
        ok, err, budget = self.run_job(gw, self.ref(start_timeout=5))
        self.assertFalse(ok)
        self.assertEqual(budget, 5.0)                      # the entry's, not the config's
        self.assertEqual(err["error"]["code"], "starting_timeout")
        self.assertIn("started but not ready after 5s (probed http://127.0.0.1:1/v1/models)",
                      err["error"]["message"])
        self.assertNotIn("did not finish", err["error"]["message"])

    def test_without_one_it_falls_back_to_the_configured_ready_timeout(self):
        gw = self.build(ready_timeout_s=6.0)
        ok, err, budget = self.run_job(gw, self.ref())
        self.assertFalse(ok)
        self.assertEqual(budget, 6.0)
        self.assertIn("started but not ready after 6s (probed", err["error"]["message"])
        # an unusable start_timeout falls back too
        _ok, _err, budget = self.run_job(gw, self.ref(start_timeout=0))
        self.assertEqual(budget, 6.0)
        _ok, _err, budget = self.run_job(gw, self.ref(start_timeout="300"))
        self.assertEqual(budget, 6.0)

    def test_a_job_that_failed_says_so_and_never_says_did_not_finish(self):
        gw = self.build()
        ok, err, budget = self.run_job(gw, self.ref(start_timeout=5), job_ok=False, why="failed")
        self.assertFalse(ok)
        self.assertIsNone(budget)                          # no readiness wait at all
        self.assertEqual(err["error"]["code"], "switch_failed")
        self.assertIn("failed (job said failed)", err["error"]["message"])
        self.assertNotIn("did not finish", err["error"]["message"])
        _ok, err, _b = self.run_job(gw, self.ref(), job_ok=False, why="timed out")
        self.assertIn("failed (job said timed out)", err["error"]["message"])

    def test_a_ready_engine_answers_at_once(self):
        gw = self.build()
        ok, err, budget = self.run_job(gw, self.ref(start_timeout=5), engine_ready=True)
        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(budget, 5.0)


class RateLimitTests(unittest.TestCase):
    def test_window_is_per_key(self):
        rl = gateway.RateLimiter(3)
        self.assertEqual([rl.check("k")[0] for _ in range(3)], [True, True, True])
        ok, wait = rl.check("k")
        self.assertFalse(ok)
        self.assertGreater(wait, 0)
        self.assertTrue(rl.check("other")[0])

    def test_zero_disables_it(self):
        rl = gateway.RateLimiter(0)
        self.assertTrue(all(rl.check("k")[0] for _ in range(50)))


class CapabilityTests(unittest.TestCase):
    """Vision, straight through the catalogue — no HTTP, no mock rig-switch."""

    class Machine:            # ModelRef reads .name (the usage log) and .display (responses)
        name = "main"
        display = "CA-1"

    def ref(self, entry, **kw):
        return gateway.ModelRef(self.Machine(), "main/x", entry, None, **kw)

    def test_family_vision_needs_every_member(self):
        sees = [{"family": "f", "vision": True}, {"family": "f", "vision": True}]
        self.assertEqual(gateway._family_vision(sees), {"f": True})
        # one member without the key: the family is text-only for everyone
        self.assertEqual(gateway._family_vision(sees + [{"family": "f"}]), {"f": False})
        self.assertEqual(gateway._family_vision([{"id": "no-family", "vision": True}]), {})

    def test_an_entry_without_the_key_reports_nothing(self):
        """An older rig-switch has no vision field at all. The client then falls
        back on its own knowledge; the gateway does not invent a "false"."""
        self.assertNotIn("vision", self.ref({"id": "qwen"}).describe())
        self.assertNotIn("vision", self.ref(None).describe())          # live-only machine
        self.assertIs(self.ref({"id": "qwen"}).vision, False)          # read as false ...
        self.assertTrue(self.ref({"id": "qwen", "vision": True}).vision)

    def test_a_family_ref_carries_the_families_own_vision(self):
        plain = self.ref({"id": "sees", "vision": True}, family="f", family_vision=False)
        self.assertIs(plain.vision, False)          # ... even though the member sees
        self.assertFalse(plain.describe()["vision"])
        both = self.ref({"id": "sees", "vision": True}, family="f", family_vision=True)
        self.assertTrue(both.describe()["vision"])


class PerNodeListingTests(unittest.TestCase):
    """P1: a chat model the machine's rig-switch lists gets its own
    <machine>/<id> whether or not the gateway's config has an engine for it.

    No HTTP: the catalogue is a dict the test hands the machine, and the
    engines are addresses nothing listens on."""

    CATALOG = {"models": [
        {"id": "strata", "label": "Strata", "engine": "llama.cpp", "state": "active", "restricted": False,
         "port": 1},                                    # the one the config names
        {"id": "llama-restricted", "label": "Qwen4 restricted v6", "engine": "llama.cpp",
         "state": "inactive", "port": 1, "restricted": True, "family": "qwen4-unc-v6"},
        {"id": "llama-35b", "label": "Neon", "engine": "llama.cpp", "state": "inactive",
         "port": 1, "restricted": True},
        {"id": "images", "label": "SD", "engine": "llama.cpp", "state": "inactive", "restricted": False,
         "port": 1, "is_chat": False},                  # not a chat model: never listed
    ]}

    def gateway_for(self, upstreams):
        d = tempfile.mkdtemp(prefix="rgw-pernode-")
        self.addCleanup(lambda: shutil.rmtree(d, ignore_errors=True))
        p = Path(d) / "gateway.toml"
        p.write_text('[[machine]]\nname = "bare"\ndisplay_name = "CA-9"\n'
                     'catalog = "http://127.0.0.1:1"\n' +
                     "".join(f'  [[machine.upstream]]\n  model = "{m}"\n  url = "{u}"\n'
                             for m, u in upstreams))
        # the machine's catalogue comes from the test, not from a rig-switch
        cfg = gateway.load_config(p)
        cfg.machines[0].catalog = lambda ttl: dict(self.CATALOG)
        return gateway.Gateway(cfg, gateway.Users(str(Path(d) / "users.json"))), cfg

    def listed(self, gw, user):
        """What /v1/models would list for this key: the ids as they are described."""
        return {m.describe()["id"]: m.describe() for m in gw.models(user)}

    def test_every_chat_entry_is_listed_without_an_engine(self):
        """CA-2/llama-restricted went missing the day the config named only
        llama-qwen4: the listing skipped an id with no upstream, while the
        family entry below it was listed anyway."""
        gw, _ = self.gateway_for([("strata", "http://127.0.0.1:2/v1")])
        owner = {"name": "op", "restricted": True, "switch": True}
        plain = {"name": "guest", "restricted": False, "switch": False}
        got = self.listed(gw, owner)
        self.assertEqual(sorted(got), ["CA-9/llama-35b", "CA-9/llama-restricted",
                                       "CA-9/qwen4-unc-v6", "CA-9/strata"])
        self.assertNotIn("images", json.dumps(sorted(got)))   # is_chat = false stays out
        # a key without the permission still sees only what it may
        self.assertEqual(sorted(self.listed(gw, plain)), ["CA-9/strata"])

    def test_catalog_lists_the_same_ids(self):
        gw, _ = self.gateway_for([("strata", "http://127.0.0.1:2/v1")])
        owner = {"name": "op", "restricted": True, "switch": True}
        cat = gw.catalog(owner)
        self.assertEqual([m["id"] for m in cat["machines"][0]["models"]],
                         ["CA-9/strata", "CA-9/llama-restricted", "CA-9/llama-35b"])
        self.assertEqual(cat["machines"][0]["families"], ["qwen4-unc-v6"])

    def test_an_id_with_no_engine_still_routes_to_its_404(self):
        """Listing it changes no routing: a chat for it is answered by the
        engine check, not by a "unknown model"."""
        gw, _ = self.gateway_for([("strata", "http://127.0.0.1:2/v1")])
        owner = {"name": "op", "restricted": True, "switch": True}
        ref = gw.resolve("CA-9/llama-restricted", owner)
        self.assertIsInstance(ref, gateway.ModelRef)          # resolved, not a (code, body)
        self.assertNotIn("context", ref.describe())           # nothing to ask
        # and the chat route answers with the engine's own 404, never a switch
        status, err, named, _go = gw.prepare(
            {"model": "CA-9/llama-restricted", "messages": [{"role": "user", "content": "hi"}]}, owner)
        self.assertEqual(status, 404)
        self.assertEqual(err["error"]["code"], "model_not_found")
        self.assertEqual(err["error"]["message"], "no engine configured for CA-9/llama-restricted")
        self.assertEqual(named.id, "CA-9/llama-restricted")   # the usage line still names it

    def test_props_context_reads_only_a_positive_integer(self):
        self.assertEqual(gateway.props_context({"default_generation_settings": {"n_ctx": 8192}}), 8192)
        self.assertEqual(gateway.props_context({"n_ctx": 4096}), 4096)     # a flat answer
        for bad in (None, {}, {"n_ctx": 0}, {"n_ctx": -1}, {"n_ctx": "8192"}, {"n_ctx": True},
                    {"n_ctx": None}, {"default_generation_settings": {}},
                    {"default_generation_settings": {"n_ctx": 0}}, "props"):
            self.assertIsNone(gateway.props_context(bad), bad)


# --------------------------------------------------------------------------- live

@needs_rig_switch
class GatewayLiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="rgw-live-"))
        busy = [p for p in (P_MAIN, P_HELD, P_WARM, P_TEX, P_ENGINE, P_ENGINE_TEX, P_GW)
                if not port_free(p)]
        if busy:
            shutil.rmtree(cls.tmp, ignore_errors=True)
            raise unittest.SkipTest(f"ports busy: {busy}")
        cls.engine_main = EngineState()
        cls.engine_tex = EngineState()
        cls.srv_main = make_engine(cls.engine_main, P_ENGINE)
        cls.srv_tex = make_engine(cls.engine_tex, P_ENGINE_TEX)
        cls.procs = []
        try:
            for port, text in ((P_MAIN, MAIN_TOML), (P_HELD, HELD_TOML),
                               (P_WARM, MAIN_TOML), (P_TEX, TEX_TOML)):
                cls.procs.append(spawn_rig_switch(port, text, cls.tmp))
        except RuntimeError as e:
            cls.tearDownClass()
            raise unittest.SkipTest(str(e))

        cls.key_main = cls.tmp / "engine-main.key"
        cls.key_tex = cls.tmp / "engine-tex.key"
        cls.key_main.write_text("engine-key-main-not-real\n")
        cls.key_tex.write_text("engine-key-tex-not-real\n")
        cls.usage_path = cls.tmp / "usage.jsonl"
        cls.users = gateway.Users(cls.tmp / "users.json")
        cls.owner = cls.users.add("owner", restricted=True, switch=True)
        cls.plain = cls.users.add("plain")
        cls.noswitch = cls.users.add("noswitch")
        cls.restricted_only = cls.users.add("nokey", restricted=True)  # may see, may not switch
        cfg_path = gateway_config(cls.tmp, cls.tmp / "users.json", cls.usage_path,
                                  cls.key_main, cls.key_tex)
        cls.cfg = gateway.load_config(cfg_path)
        cls.gw = gateway.Gateway(cls.cfg, cls.users, gateway.UsageLog(cls.usage_path, cls.cfg.secrets))
        cls.httpd = gateway.make_server(cls.gw, "127.0.0.1", P_GW)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{P_GW}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        for srv in (getattr(cls, "srv_main", None), getattr(cls, "srv_tex", None)):
            if srv:
                srv.shutdown()
                srv.server_close()
        for p in getattr(cls, "procs", []):
            p.terminate()
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
        shutil.rmtree(getattr(cls, "tmp", "/tmp"), ignore_errors=True)

    def setUp(self):
        self.engine_main.reset()
        self.engine_tex.reset()
        self.usage_path.write_text("")

    # -- helpers
    def chat(self, model, token=None, stream=False, extra=None):
        body = {"model": model, "messages": [{"role": "user", "content": PROMPT_TEXT}], "stream": stream}
        body.update(extra or {})
        return call(f"{self.base}/v1/chat/completions", body, token or self.owner)

    def usage_lines(self):
        return [json.loads(ln) for ln in self.usage_path.read_text().splitlines() if ln.strip()]

    def active_on(self, port: int) -> set:
        code, cat, _ = call(f"http://127.0.0.1:{port}/api/catalog", token=TOKENS[port])
        self.assertEqual(code, 200)
        return {m["id"] for m in cat["models"] if m["state"] == "active"}

    def boot_default_of(self, port: int, unit: str) -> bool:
        code, st, _ = call(f"http://127.0.0.1:{port}/api/status", token=TOKENS[port])
        self.assertEqual(code, 200)
        return st["items"][unit]["at_boot"]

    # -- routing and auth
    def test_catalog_carries_the_display_info(self):
        """A1: /catalog names each machine as the config says; a machine with
        no display info falls back to its name and carries no location."""
        code, body, _ = call(f"{self.base}/catalog", token=self.owner)
        self.assertEqual(code, 200)
        by_name = {m["name"]: m for m in body["machines"]}
        # the machines are named as their clients know them: the display name
        self.assertEqual(set(by_name), {"CA-1", "CA-2", "held", "warm"})
        self.assertEqual(by_name["CA-1"]["display_name"], "CA-1")
        self.assertEqual(by_name["CA-1"]["location_label"], "Ontario, Canada")
        self.assertEqual((by_name["CA-1"]["lat"], by_name["CA-1"]["lon"]), (50.0, -86.0))
        self.assertEqual(by_name["CA-2"]["display_name"], "CA-2")
        self.assertNotIn("location_label", by_name["CA-2"])        # absent: no location
        self.assertNotIn("lat", by_name["CA-2"])
        self.assertEqual(by_name["held"]["display_name"], "held")  # absent: the machine name
        self.assertNotIn("location_label", by_name["held"])
        # and no internal machine name anywhere in the body
        self.assertIsNone(re.search(r"\b(main|second)\b", json.dumps(body)))

    def test_health_needs_no_key(self):
        code, body, _ = call(f"{self.base}/health")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual({m["name"] for m in body["machines"]}, {"main", "held", "warm", "second"})
        self.assertTrue(all(m["reachable"] for m in body["machines"]), body)

    def test_bad_or_missing_key_is_401(self):
        for token in (None, "Bearer wrong", "rgw_not_a_key"):
            code, body, _ = call(f"{self.base}/v1/models", token=token)
            self.assertEqual(code, 401, token)
            self.assertEqual(body["error"]["code"], "invalid_api_key")
        code, _, _ = call(f"{self.base}/v1/chat/completions", {"model": "main/qwen"}, "nope")
        self.assertEqual(code, 401)
        code, _, _ = call(f"{self.base}/catalog", token=self.owner)
        self.assertEqual(code, 200)
        code, _, _ = call(f"{self.base}/nope", token=self.owner)
        self.assertEqual(code, 404)

    def test_models_list_ids_and_families(self):
        code, body, _ = call(f"{self.base}/v1/models", token=self.owner)
        self.assertEqual(code, 200)
        ids = {m["id"] for m in body["data"]}
        self.assertTrue({"CA-1/qwen", "CA-1/unc", "CA-1/strata", "CA-1/qwen4-unc-v6",
                         "CA-2/llama-qwen4"} <= ids, ids)
        # no internal machine name in any listed id
        self.assertIsNone(re.search(r"\b(main|second)/", json.dumps(body)))
        self.assertEqual(body["object"], "list")
        self.assertTrue(all(m["object"] == "model" and m["owned_by"] == "rig-gateway" for m in body["data"]))

    def test_family_labels_are_carried_with_the_id_as_fallback(self):
        """[family_labels]: the configured label reaches both listings; a family
        the table does not name falls back to its id, and a plain model keeps
        the catalogue's label."""
        code, body, _ = call(f"{self.base}/v1/models", token=self.owner)
        self.assertEqual(code, 200)
        by_id = {m["id"]: m for m in body["data"]}
        # the configured family shows its label, not one member's
        self.assertEqual(by_id["CA-1/qwen4-unc-v6"]["label"], "Qwen4 restricted")
        self.assertEqual(by_id["CA-1/qwen4-unc-v6"]["family"], "qwen4-unc-v6")
        self.assertEqual(by_id["any/qwen4-unc-v6"]["label"], "Qwen4 restricted")
        # families the table does not name fall back to their id
        self.assertEqual(by_id["CA-1/qwen4-vl"]["label"], "qwen4-vl")
        self.assertEqual(by_id["CA-1/mixed"]["label"], "mixed")
        # plain models are untouched
        self.assertEqual(by_id["CA-1/strata"]["label"], "Strata (mock)")

        code, body, _ = call(f"{self.base}/catalog", token=self.owner)
        self.assertEqual(code, 200)
        by_name = {m["name"]: m for m in body["machines"]}
        self.assertEqual(by_name["CA-1"]["family_labels"],
                         {"mixed": "mixed", "qwen4-vl": "qwen4-vl",
                          "qwen4-unc-v6": "Qwen4 restricted"})
        self.assertEqual(by_name["CA-2"]["family_labels"], {"qwen4-unc-v6": "Qwen4 restricted"})
        any_fam = next(f for f in body["families"] if f["id"] == "any/qwen4-unc-v6")
        self.assertEqual(any_fam["label"], "Qwen4 restricted")

    def test_vision_is_passed_through_per_model_and_per_family(self):
        """`vision` travels from the rig-switch catalogue to the client, per
        model in /v1/models and /catalog, and per family — a family is only as
        good as its weakest member. An entry with no vision key stays fieldless,
        so an older rig-switch is not read as "no vision"."""
        code, body, _ = call(f"{self.base}/v1/models", token=self.owner)
        by_id = {m["id"]: m for m in body["data"]}
        self.assertIs(by_id["CA-1/sees"]["vision"], True)
        self.assertIs(by_id["CA-1/mixed-a"]["vision"], True)
        self.assertIs(by_id["CA-1/qwen"]["vision"], False)   # rig-switch defaults it
        self.assertIs(by_id["CA-1/qwen4-vl"]["vision"], True)    # every member sees
        self.assertIs(by_id["CA-1/mixed"]["vision"], False)      # one member does not

        code, body, _ = call(f"{self.base}/catalog", token=self.owner)
        main = next(m for m in body["machines"] if m["name"] == "CA-1")
        seen = {m["id"]: m.get("vision") for m in main["models"]}
        self.assertIs(seen["CA-1/sees"], True)
        self.assertIs(seen["CA-1/mixed-a"], True)
        self.assertIs(seen["CA-1/qwen"], False)
        self.assertEqual(main["family_vision"], {"mixed": False, "qwen4-vl": True,
                                                 "qwen4-unc-v6": False})
        tex = next(m for m in body["machines"] if m["name"] == "CA-2")
        self.assertEqual(tex["family_vision"], {"qwen4-unc-v6": False})

    def test_restricted_is_hidden_without_permission(self):
        code, body, _ = call(f"{self.base}/v1/models", token=self.plain)
        ids = {m["id"] for m in body["data"]}
        self.assertIn("CA-1/qwen", ids)
        for hidden in ("CA-1/unc", "CA-1/qwen4-unc-v6", "CA-2/llama-restricted", "CA-2/llama-35b"):
            self.assertNotIn(hidden, ids)
        code, body, _ = self.chat("main/unc", self.plain)
        self.assertEqual(code, 403)
        self.assertEqual(body["error"]["type"], "permission_error")
        self.assertNotIn(PROMPT_TEXT, json.dumps(body))
        code, body, _ = call(f"{self.base}/catalog", token=self.plain)
        main = next(m for m in body["machines"] if m["name"] == "CA-1")
        # everything the catalogue offers except the restricted model and its family
        self.assertEqual({m["id"] for m in main["models"]},
                         {"CA-1/qwen", "CA-1/strata", "CA-1/muse", "CA-1/slowy",
                          "CA-1/sees", "CA-1/sees-b", "CA-1/mixed-a", "CA-1/mixed-b"})
        self.assertEqual(main["families"], ["mixed", "qwen4-vl"])

    # -- the chat path
    # -- any/<family>: members on more than one machine ----------------------

    def chat_raw(self, model: str, token: str | None = None, stream: bool = False):
        """A chat that also returns the response headers (X-Rig-Machine)."""
        body = {"model": model, "messages": [{"role": "user", "content": PROMPT_TEXT}], "stream": stream}
        req = urllib.request.Request(f"{self.base}/v1/chat/completions",
                                     data=json.dumps(body).encode(), method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {token or self.owner}")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read()), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}"), dict(e.headers)

    def test_cross_family_is_listed_with_its_members(self):
        code, body, _ = call(f"{self.base}/v1/models", token=self.owner)
        self.assertEqual(code, 200)
        by_id = {m["id"]: m for m in body["data"]}
        # the family qwen4-unc-v6 lives on main, held, warm and second
        self.assertIn("any/qwen4-unc-v6", by_id)
        fam = by_id["any/qwen4-unc-v6"]
        self.assertEqual({m["id"] for m in fam["members"]},
                         {"CA-1/unc", "held/unc", "warm/unc", "CA-2/llama-restricted"})
        self.assertEqual({m["machine"] for m in fam["members"]},
                         {"CA-1", "held", "warm", "CA-2"})
        self.assertEqual(fam["machines"], ["CA-1", "CA-2", "held", "warm"])
        # the per-machine family ids stay listed as they were — under the display name
        self.assertIn("CA-1/qwen4-unc-v6", by_id)
        self.assertIn("CA-2/qwen4-unc-v6", by_id)
        self.assertIsNone(re.search(r"\b(main|second)/", json.dumps(body)))

    def test_cross_family_is_hidden_without_permission(self):
        code, body, _ = call(f"{self.base}/v1/models", token=self.plain)
        ids = {m["id"] for m in body["data"]}
        self.assertNotIn("any/qwen4-unc-v6", ids)      # every member is restricted
        self.assertNotIn("CA-1/qwen4-unc-v6", ids)

    def props_cache_is_gone(self):
        """An engine's /props is cached as long as its catalogue (one listing
        must not pay for a dead engine twice), so a test that changes what the
        mock engine answers waits the cache out first."""
        time.sleep(self.gw.cfg.catalog_ttl_s + 0.05)

    def test_context_is_the_running_model_s_engine_props(self):
        """P2: a listed model carries the tokens its engine started with, read
        from that engine's /props — and only the running one: the door is
        shared, so an idle model's /props would be another model's number."""
        self.props_cache_is_gone()
        self.engine_main.n_ctx = 32768          # what CA-1's engine started with
        code, body, _ = call(f"{self.base}/v1/models", token=self.owner)
        self.assertEqual(code, 200)
        listed = {m["id"]: m for m in body["data"]}
        # qwen is the unit the mock CA-1 rig-switch starts with, on 8607
        self.assertEqual(listed["CA-1/qwen"]["context"], 32768)
        self.assertEqual(listed["CA-1/qwen"]["state"], "active")
        for idle in ("CA-1/unc", "CA-1/strata", "CA-1/qwen4-unc-v6",
                     "CA-2/llama-qwen4", "CA-2/llama-restricted", "CA-2/llama-35b"):
            self.assertIn(idle, listed)                      # P1: listed anyway
            self.assertNotIn("context", listed[idle])        # P2: nothing invented
        # /catalog says the same
        code, cat, _ = call(f"{self.base}/catalog", token=self.owner)
        machines = {m["name"]: m for m in cat["machines"]}
        ca1 = {m["id"]: m for m in machines["CA-1"]["models"]}
        self.assertEqual(ca1["CA-1/qwen"]["context"], 32768)
        self.assertNotIn("context", ca1["CA-1/unc"])
        self.assertEqual([m["id"] for m in machines["CA-2"]["models"]],
                         ["CA-2/llama-qwen4", "CA-2/llama-restricted", "CA-2/llama-35b"])
        self.assertNotIn("context", {m["id"]: m for m in machines["CA-2"]["models"]}["CA-2/llama-restricted"])

    def test_no_context_without_an_engine_that_answers_props(self):
        """An engine that does not know /props, or is still loading, leaves the
        field out — even for the model that is running."""
        self.props_cache_is_gone()
        code, body, _ = call(f"{self.base}/v1/models", token=self.owner)
        listed = {m["id"]: m for m in body["data"]}
        self.assertNotIn("context", listed["CA-1/qwen"])     # state.n_ctx = 0: 404
        self.engine_main.n_ctx = 8192
        self.engine_main.ready, self.engine_main.ready_after = False, 30
        try:
            code, body, _ = call(f"{self.base}/v1/models", token=self.owner)
            self.assertNotIn("context", {m["id"]: m for m in body["data"]}["CA-1/qwen"])
        finally:
            self.engine_main.ready, self.engine_main.ready_after = True, 0.0

    def test_catalog_families_lists_any_family(self):
        code, body, _ = call(f"{self.base}/catalog", token=self.owner)
        self.assertEqual(code, 200)
        listed = {f["id"]: f for f in body["families"]}
        self.assertIn("any/qwen4-unc-v6", listed)
        self.assertEqual({m["machine"] for m in listed["any/qwen4-unc-v6"]["members"]},
                         {"CA-1", "held", "warm", "CA-2"})
        self.assertIsNone(re.search(r"\b(main|second)\b", json.dumps(body)))

    def test_cross_family_picks_the_running_member_on_another_machine(self):
        # main is the first machine in the config, but second's member runs
        code, body, _ = self.chat("second/qwen4-unc-v6")
        self.assertEqual(code, 200, body)
        code, body, headers = self.chat_raw("any/qwen4-unc-v6")
        self.assertEqual(code, 200, body)
        self.assertEqual(headers.get("X-Rig-Machine"), "CA-2")   # the display name
        self.assertEqual(body["model"], "CA-2/llama-restricted")
        self.assertEqual(self.engine_tex.seen_models[-1], LIVE_ID)
        line = self.usage_lines()[-1]
        # the usage log keeps the internal machine name
        self.assertEqual((line["model"], line["machine"]),
                         ("CA-2/llama-restricted", "second"))

    def test_cross_family_switches_on_the_first_allowed_machine(self):
        # nothing in the family runs now: second goes back to its own model
        code, body, _ = self.chat("second/llama-qwen4")
        self.assertEqual(code, 200, body)
        self.assertNotIn("llama-restricted", self.active_on(P_TEX))
        code, body, headers = self.chat_raw("any/qwen4-unc-v6")
        self.assertEqual(code, 200, body)
        self.assertEqual(headers.get("X-Rig-Machine"), "CA-1")   # first auto_switch machine
        self.assertIn("unc", self.active_on(P_MAIN))
        self.assertEqual(self.usage_lines()[-1]["machine"], "main")
        # put main back the way the other tests found it
        code, body, _ = self.chat("main/qwen")
        self.assertEqual(code, 200, body)
        self.assertEqual(self.active_on(P_MAIN), {"qwen"})

    def test_cross_family_without_a_switchable_machine_is_409(self):
        # a key that may see the family but not switch it: nothing runs, so
        # no member may be picked — and nothing was switched
        code, body, _ = self.chat("second/llama-qwen4")
        self.assertEqual(code, 200, body)
        code, body, _ = self.chat_raw("any/qwen4-unc-v6", token=self.restricted_only)
        self.assertEqual(code, 409)
        self.assertEqual(body["error"]["code"], "model_not_running")
        self.assertEqual(sorted(body["error"]["running"]),
                         ["CA-1/unc", "CA-2/llama-restricted", "held/unc", "warm/unc"])
        self.assertIsNone(re.search(r"\b(main|second)\b", json.dumps(body)))
        self.assertEqual(self.active_on(P_MAIN), {"qwen"})

    def test_cross_family_that_does_not_exist_is_404(self):
        code, body, _ = self.chat_raw("any/nosuchfamily")
        self.assertEqual(code, 404)
        self.assertEqual(body["error"]["code"], "model_not_found")

    # -- the machine's public name ------------------------------------------------

    def test_the_rig_machine_header_is_the_display_name(self):
        # main carries display_name "CA-1": the header names it as clients know it
        code, body, headers = self.chat_raw("CA-1/qwen")
        self.assertEqual(code, 200, body)
        self.assertEqual(headers.get("X-Rig-Machine"), "CA-1")
        # streaming carries the same header
        req = urllib.request.Request(
            f"{self.base}/v1/chat/completions",
            data=json.dumps({"model": "CA-1/qwen", "stream": True,
                             "messages": [{"role": "user", "content": PROMPT_TEXT}]}).encode(),
            method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {self.owner}")
        with urllib.request.urlopen(req, timeout=60) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("X-Rig-Machine"), "CA-1")
            r.read()
        # a machine with no display_name is named by its own name
        code, body, headers = self.chat_raw("warm/qwen")
        self.assertEqual(code, 200, body)
        self.assertEqual(headers.get("X-Rig-Machine"), "warm")

    def test_no_internal_machine_name_in_a_reply_a_409_or_a_403(self):
        leaked = re.compile(r"\b(main|second)\b")
        replies = [self.chat_raw("CA-1/qwen"),                             # 200
                   self.chat_raw("CA-1/unc", self.restricted_only),        # 409 model_not_running
                   self.chat_raw("CA-2/llama-restricted", self.plain)]     # 403 not visible
        self.assertEqual([r[0] for r in replies], [200, 409, 403])
        for code, body, headers in replies:
            text = json.dumps(body) + " " + " ".join(f"{k}: {v}" for k, v in headers.items())
            self.assertIsNone(leaked.search(text), (code, text[:300]))

    def test_an_internal_machine_name_still_resolves(self):
        # compatibility: a saved "second/..." id keeps working — but the
        # answer names the machine under its display name only
        code, body, headers = self.chat_raw("second/llama-qwen4")
        self.assertEqual(code, 200, body)
        self.assertEqual(headers.get("X-Rig-Machine"), "CA-2")
        self.assertEqual(body["model"], "CA-2/llama-qwen4")
        self.assertNotIn("llama-restricted", self.active_on(P_TEX))

    def test_a_starting_family_member_is_preferred_over_switching_another(self):
        # any/<family> prefers the member whose unit runs but whose engine is
        # still loading — it waits, as for a single model — over switching a
        # machine for an inactive member
        code, body, _ = call(f"http://127.0.0.1:{P_TEX}/api/switch",
                             {"to": "llama-restricted", "keep_default": True}, TOKENS[P_TEX])
        self.assertIn(code, (200, 202), body)
        for _ in range(60):   # let that job finish (the mock waits for health)
            st = call(f"http://127.0.0.1:{P_TEX}/api/job", token=TOKENS[P_TEX])[1]
            if (st.get("job") or {}).get("state") in ("ok", "failed"):
                break
            time.sleep(0.5)
        state = None
        for _ in range(20):   # and let the gateway's catalogue see it active
            cat = call(f"{self.base}/catalog", token=self.owner)[1]
            tex = next(m for m in cat["machines"] if m["name"] == "CA-2")
            state = next((x.get("state") for x in tex["models"]
                          if x["id"] == "CA-2/llama-restricted"), None)
            if state == "active":
                break
            time.sleep(0.5)
        self.assertEqual(state, "active")
        # warm the gateway's live-id cache while the engine still answers, then
        # take it down: its engine is still loading, so the family must wait
        # for it, not switch another machine
        call(f"{self.base}/v1/models", token=self.owner)
        self.engine_tex.ready = False
        self.engine_tex.ready_after = 1.5
        self.engine_tex.since = time.monotonic()
        before_main = self.active_on(P_MAIN)
        t0 = time.monotonic()
        code, body, headers = self.chat_raw("any/qwen4-unc-v6")
        self.assertEqual(code, 200, body)
        self.assertGreaterEqual(time.monotonic() - t0, 1.0)   # it waited
        self.assertEqual(headers.get("X-Rig-Machine"), "CA-2")
        self.assertEqual(body["model"], "CA-2/llama-restricted")
        self.assertEqual(self.engine_tex.seen_models[-1], LIVE_ID)
        self.assertEqual(self.active_on(P_MAIN), before_main)  # main was not switched

    def test_non_streaming_chat_rewrites_the_id_and_logs_usage(self):
        code, body, _ = self.chat("main/qwen")
        self.assertEqual(code, 200, body)
        self.assertEqual(body["model"], "CA-1/qwen")  # the gateway id (display name), not the engine's
        self.assertEqual(body["choices"][0]["message"]["content"], REPLY_TEXT)
        self.assertEqual(self.engine_main.seen_models[-1], LIVE_ID)
        lines = self.usage_lines()
        self.assertEqual(len(lines), 1)
        # the usage log keeps the internal machine name; the reply carries the display one
        self.assertEqual((lines[0]["user"], lines[0]["model"], lines[0]["machine"]),
                         ("owner", "CA-1/qwen", "main"))
        self.assertEqual((lines[0]["tokens_in"], lines[0]["tokens_out"], lines[0]["status"]),
                         (11, 2, 200))

    def test_the_engine_key_reaches_the_engine_and_nothing_else(self):
        self.chat("main/qwen")
        self.assertEqual(self.engine_main.auth[-1], "Bearer engine-key-main-not-real")
        text = self.usage_path.read_text() + json.dumps(self.chat("main/qwen")[1])
        for secret in ("engine-key-main-not-real", "engine-key-tex-not-real",
                       TOKENS[P_MAIN], TOKENS[P_TEX], self.owner):
            self.assertNotIn(secret, text)

    def test_streaming_passes_the_sse_through(self):
        code, raw, ctype = self.chat("main/qwen", stream=True)
        self.assertEqual(code, 200)
        self.assertIn("text/event-stream", ctype)
        text = raw.decode()
        self.assertIn(REPLY_TEXT, text)
        self.assertIn("[DONE]", text)
        chunks = [json.loads(ln[5:]) for ln in text.splitlines()
                  if ln.startswith("data: ") and ln[5:].strip() != "[DONE]"]
        self.assertEqual(self.engine_main.seen_bodies[-1]["stream"], True)
        self.assertEqual(chunks[-1]["usage"]["completion_tokens"], 4)
        line = self.usage_lines()[-1]
        self.assertEqual((line["tokens_out"], line["status"]), (4, 200))

    def test_images_are_passed_through_unchanged(self):
        msgs = [{"role": "user", "content": [
            {"type": "text", "text": "what is this"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAB"}}]}]
        code, body, _ = self.chat("main/qwen", extra={"messages": msgs})
        self.assertEqual(code, 200, body)
        sent = self.engine_main.seen_bodies[-1]
        self.assertEqual(sent["messages"][0]["content"][1]["image_url"]["url"], "data:image/png;base64,AAAB")
        self.assertEqual(sent["model"], LIVE_ID)

    def test_unknown_models_are_refused(self):
        self.assertEqual(self.chat("main/nothing-here")[0], 404)
        self.assertEqual(self.chat("nosuchmachine/qwen")[0], 404)
        self.assertEqual(self.chat("just-a-name")[0], 400)
        self.assertEqual(self.chat(None)[0], 400)

    def test_a_request_goes_to_the_catalogue_entrys_own_port(self):
        """muse is a second strata-engine model on the same machine: its entry
        declares local_port 8608 (the mock engine on the other port) while the
        machine's default upstream is 8607. The chat — and the readiness probe
        after the switch — must land on 8608, and only there."""
        code, body, _ = self.chat("CA-1/muse")
        self.assertEqual(code, 200, body)
        self.assertEqual(body["model"], "CA-1/muse")
        self.assertEqual(self.engine_tex.seen_models[-1], LIVE_ID)
        self.assertEqual(self.engine_main.seen_models, [])     # 8607 never saw a chat
        # put the machine back: muse took qwen's card, qwen is the default again
        code, body, _ = self.chat("CA-1/qwen")
        self.assertEqual(code, 200, body)
        self.assertEqual(self.active_on(P_MAIN), {"qwen"})

    def test_the_readiness_wait_uses_the_entries_own_start_timeout(self):
        """slowy's entry declares start_timeout = 4 (the gateway config's
        ready_timeout_s is 6): the switch job says ok, the engine never
        answers, and the gateway gives up after its own budget — saying
        "started but not ready after 4s (probed <url>)", never "did not
        finish"."""
        self.engine_main.ready = False
        self.engine_main.ready_after = 3600
        self.engine_main.since = time.monotonic()
        t0 = time.monotonic()
        code, body, _ = self.chat("CA-1/slowy")
        waited = time.monotonic() - t0
        self.assertEqual(code, 503, body)
        self.assertEqual(body["error"]["code"], "starting_timeout")
        self.assertIn("started but not ready after 4s (probed", body["error"]["message"])
        self.assertNotIn("did not finish", body["error"]["message"])
        self.assertGreaterEqual(waited, 3.5)     # it waited the entry's budget
        self.assertLess(waited, 12)              # … and did not hang on anything else
        # put the machine back
        self.engine_main.ready = True
        self.engine_main.ready_after = 0.0
        self.engine_main.since = time.monotonic()
        code, body, _ = self.chat("CA-1/qwen")
        self.assertEqual(code, 200, body)
        self.assertEqual(self.active_on(P_MAIN), {"qwen"})

    def test_non_chat_models_are_not_listed(self):
        """main/images is flagged is_chat = false: not in /v1/models, not in /catalog."""
        code, body, _ = call(f"{self.base}/v1/models", token=self.owner)
        self.assertEqual(code, 200)
        ids = {m["id"] for m in body["data"]}
        self.assertIn("CA-1/qwen", ids)
        self.assertNotIn("CA-1/images", ids)
        code, body, _ = call(f"{self.base}/catalog", token=self.owner)
        main = next(m for m in body["machines"] if m["name"] == "CA-1")
        listed = {m["id"] for m in main["models"]}
        self.assertIn("CA-1/qwen", listed)
        self.assertNotIn("CA-1/images", listed)

    def test_chatting_with_a_non_chat_model_is_refused(self):
        """400 before any switch: even a user with switch permission cannot chat
        an image server, and nothing reaches the engine. The refusal still
        leaves its usage line — naming the model it was asked about."""
        code, body, _ = self.chat("main/images")
        self.assertEqual(code, 400)
        self.assertEqual(body["error"]["code"], "not_a_chat_model")
        self.assertIn("not a chat model", body["error"]["message"])
        lines = self.usage_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual((lines[0]["status"], lines[0]["error_code"]), (400, "not_a_chat_model"))
        self.assertTrue(lines[0]["model"].endswith("/images"), lines[0]["model"])
        self.assertEqual(lines[0]["machine"], "main")
        self.assertEqual(self.engine_main.seen_models, [])
        self.assertEqual(self.active_on(P_MAIN), {"qwen"})   # no switch was started for it
        code, body, _ = self.chat("main/images", extra={"stream": True})
        self.assertEqual(code, 400)
        self.assertEqual(body["error"]["code"], "not_a_chat_model")
        self.assertEqual(len(self.usage_lines()), 2)   # one line per request, nothing more

    def test_usage_log_has_no_chat_content(self):
        self.usage_path.write_text("")  # start from an empty log
        code, _, _ = self.chat("main/nothing-here")
        self.assertEqual(code, 404)
        lines = self.usage_lines()
        self.assertEqual(len(lines), 1)            # the refusal left its line ...
        self.assertEqual(lines[0]["status"], 404)
        self.assertEqual(lines[0]["model"], None)  # ... but named no model: none resolved
        code, body, _ = self.chat("main/qwen")
        self.assertEqual(code, 200, body)
        text = self.usage_path.read_text()
        self.assertNotIn(PROMPT_TEXT, text)
        self.assertNotIn(REPLY_TEXT, text)
        self.assertNotIn("messages", text)
        lines = self.usage_lines()
        self.assertEqual(len(lines), 2)            # one line per request, nothing more
        self.assertEqual(set(lines[0]) & {"messages", "prompt", "content", "completion"}, set())
        self.assertEqual(lines[1]["status"], 200)

    # -- A3: one usage line per authenticated request
    def test_every_authenticated_request_leaves_one_line(self):
        """Successes, refusals and a plain listing alike — one line each, the
        chain still verifying afterwards. /health, a bad key, an unrouted path
        and a rate-limited request leave none (tested separately)."""
        self.assertEqual(self.chat("main/qwen")[0], 200)               # a success
        self.assertEqual(self.chat("main/nothing-here")[0], 404)     # no model resolved
        stopped = next(m["id"] for m in
                       call(f"http://127.0.0.1:{P_HELD}/api/catalog", token=TOKENS[P_HELD])[1]["models"]
                       if m["state"] != "active" and m.get("is_chat", True))
        self.assertEqual(self.chat(f"held/{stopped}", self.restricted_only)[0], 409)  # resolved, stopped
        self.assertEqual(self.chat_raw("CA-2/llama-restricted", self.plain)[0], 403)  # not this key's
        self.assertEqual(call(f"{self.base}/switch", {"model": "main/strata"}, self.plain)[0], 403)
        self.assertEqual(call(f"{self.base}/v1/models", token=self.plain)[0], 200)
        self.assertEqual(call(f"{self.base}/catalog", token=self.owner)[0], 200)
        lines = self.usage_lines()
        self.assertEqual(len(lines), 7)
        self.assertEqual([ln["status"] for ln in lines], [200, 404, 409, 403, 403, 200, 200])
        for ln in lines:
            self.assertIsInstance(ln["tokens_in"], int)      # zero when no engine was reached
            self.assertIsInstance(ln["tokens_out"], int)
            self.assertIn("duration_ms", ln)
            self.assertTrue(ln.get("user") or ln.get("key_id"))
        self.assertNotIn("error_code", lines[0])                     # the success
        self.assertEqual(lines[1]["error_code"], "model_not_found")
        self.assertEqual(lines[1]["model"], None)                    # none resolved: none named
        self.assertEqual(lines[2]["error_code"], "model_not_running")
        self.assertEqual(lines[2]["model"], f"held/{stopped}")      # the model it was asked about
        self.assertEqual(lines[2]["machine"], "held")
        self.assertEqual(lines[3]["model"], None)                   # not visible: nothing resolved
        self.assertEqual(lines[4]["error_code"], "switch_forbidden")
        self.assertNotIn("error_code", lines[5])                    # the two GETs
        self.assertNotIn("error_code", lines[6])
        self.assertTrue(gateway.verify_chain(self.usage_path)[0])   # the chain still verifies

    def test_a_malformed_or_rate_limited_request_leaves_no_line(self):
        req = urllib.request.Request(f"{self.base}/v1/chat/completions", data=b"{not json",
                                 method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {self.owner}")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(caught.exception.code, 400)                # malformed: no line
        self.assertEqual(call(f"{self.base}/v1/models", token="rgw_not_a_key")[0], 401)
        self.gw.limiter = gateway.RateLimiter(1)
        try:
            self.assertEqual(self.chat("main/qwen")[0], 200)      # a chat spends the slot
            code, body, _ = self.chat("main/qwen")
            self.assertEqual(code, 429)
            self.assertEqual(body["error"]["code"], "rate_limit_exceeded")
            # a listing is never counted, so it still works over the limit
            self.assertEqual(call(f"{self.base}/v1/models", token=self.plain)[0], 200)
        finally:
            self.gw.limiter = gateway.RateLimiter(0)
        lines = self.usage_lines()
        self.assertEqual(len(lines), 2)      # the chat and the GET: the 400, 401 and 429 left nothing
        self.assertEqual([ln["status"] for ln in lines], [200, 200])
        self.assertEqual([(ln["status"], ln["user"]) for ln in lines], [(200, "owner"), (200, "plain")])

    def test_the_switch_endpoint_leaves_a_line_too(self):
        code, body, _ = call(f"{self.base}/switch", {"model": "main/strata"}, self.plain)
        self.assertEqual((code, body["error"]["code"]), (403, "switch_forbidden"))
        code, body, _ = call(f"{self.base}/switch", {"model": "main/nothing-here"}, self.owner)
        self.assertEqual((code, body["error"]["code"]), (404, "model_not_found"))
        code, body, _ = call(f"{self.base}/switch", {"model": "main/qwen"}, self.owner)
        self.assertEqual((code, body["state"]), (200, "already_running"))
        lines = self.usage_lines()
        self.assertEqual(len(lines), 3)
        self.assertEqual([ln["status"] for ln in lines], [403, 404, 200])
        self.assertEqual(lines[0]["error_code"], "switch_forbidden")
        self.assertNotIn("error_code", lines[2])                    # the switch that was asked for
        self.assertEqual(lines[2]["model"], "CA-1/qwen")            # and it named the model

    def test_a_listing_is_logged_but_never_counted(self):
        """G1: only POST /v1/chat/completions spends anything. /v1/models and
        /catalog leave a usage line each and take no rate slot and no tokens."""
        self.gw.limiter = gateway.RateLimiter(1)
        self.gw.quota.spend("owner", 10 ** 9)           # a daily budget long spent
        self.users.set_limits("owner", daily_tokens=1)
        try:
            self.assertEqual(call(f"{self.base}/v1/models", token=self.owner)[0], 200)
            self.assertEqual(call(f"{self.base}/catalog", token=self.owner)[0], 200)
            self.assertEqual(call(f"{self.base}/switch", {"model": "main/qwen"}, self.owner)[0],
                             200)
            self.assertEqual(self.chat("main/qwen")[0], 429)     # the chat is the one counted
        finally:
            self.gw.limiter = gateway.RateLimiter(0)
            self.gw.quota.rebuild()                     # the counters read from the log again
            self.users.set_limits("owner", daily_tokens=0)
        lines = self.usage_lines()
        self.assertEqual([ln["status"] for ln in lines], [200, 200, 200, 429])

    def test_an_engine_that_never_answers_leaves_its_code(self):
        self.cfg.read_timeout_s = 1.0
        self.engine_main.delay = 5.0
        try:
            code, body, _ = self.chat("main/qwen")
            self.assertEqual(code, 502)
            self.assertEqual(body["error"]["type"], "upstream_error")
        finally:
            self.cfg.read_timeout_s = 20
        lines = self.usage_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["error_code"], "upstream_error")
        self.assertEqual((lines[0]["tokens_in"], lines[0]["tokens_out"]), (0, 0))

    def test_a_mixed_run_still_verifies(self):
        """The whole point of the chain: after a run of successes and refusals
        alike, the log still verifies."""
        self.assertEqual(self.chat("main/qwen")[0], 200)
        self.assertEqual(self.chat("main/nothing-here")[0], 404)
        self.assertEqual(self.chat("main/images")[0], 400)
        self.assertEqual(call(f"{self.base}/v1/models", token=self.plain)[0], 200)
        self.assertEqual(call(f"{self.base}/switch", {"model": "main/strata"}, self.plain)[0], 403)
        self.assertEqual(self.chat("main/qwen", stream=True)[0], 200)
        lines = self.usage_lines()
        self.assertEqual(len(lines), 6)                             # one line per request
        self.assertTrue(gateway.verify_chain(self.usage_path)[0])

    def test_unauthenticated_requests_leave_no_line(self):
        self.assertEqual(call(f"{self.base}/health")[0], 200)
        self.assertEqual(call(f"{self.base}/v1/models", token="rgw_not_a_key")[0], 401)
        self.assertEqual(call(f"{self.base}/catalog", token=self.owner)[0], 200)  # one line
        self.assertEqual(len(self.usage_lines()), 1)

    # -- switching
    def test_a_stopped_model_is_switched_and_served(self):
        before = self.active_on(P_TEX)
        self.assertNotIn("llama-35b", before)
        code, body, _ = self.chat("second/llama-35b")
        self.assertEqual(code, 200, body)
        self.assertEqual(self.active_on(P_TEX), {"llama-35b"})
        # keep_default: the boot default did not move
        self.assertFalse(self.boot_default_of(P_TEX, "llama-35b"))

    def test_without_switch_permission_a_stopped_model_is_409(self):
        # a model that is not running right now, which this user may see
        cat = call(f"http://127.0.0.1:{P_HELD}/api/catalog", token=TOKENS[P_HELD])[1]
        stopped = next(m["id"] for m in cat["models"]
                       if m["state"] != "active" and m.get("restricted") and m.get("is_chat", True))
        running = self.active_on(P_HELD)
        code, body, _ = self.chat(f"held/{stopped}", self.restricted_only)
        self.assertEqual(code, 409, body)
        self.assertEqual(body["error"]["code"], "model_not_running")
        self.assertIsInstance(body["error"]["running"], list)
        self.assertEqual(self.active_on(P_HELD), running)  # and nothing was switched

    def test_already_running_is_served_at_once(self):
        # main/qwen is the one unit the mock starts active: no switch happens
        self.assertEqual(self.active_on(P_MAIN), {"qwen"})
        code, body, _ = self.chat("main/qwen", self.noswitch)
        self.assertEqual(code, 200, body)
        self.assertEqual(self.active_on(P_MAIN), {"qwen"})

    def test_a_starting_engine_is_waited_for(self):
        self.engine_main.ready = False
        self.engine_main.ready_after = 1.5
        self.engine_main.since = time.monotonic()
        t0 = time.monotonic()
        code, body, _ = self.chat("warm/qwen")  # warm/qwen is active, its engine is loading
        self.assertEqual(code, 200, body)
        self.assertGreaterEqual(time.monotonic() - t0, 1.0)

    def test_a_starting_engine_that_never_arrives_is_503(self):
        self.engine_main.ready = False
        self.engine_main.ready_after = 3600
        self.engine_main.since = time.monotonic()
        self.cfg.ready_timeout_s = 1.0
        try:
            code, body, _ = self.chat("warm/qwen")
            self.assertEqual(code, 503, body)
            self.assertEqual(body["error"]["code"], "starting_timeout")
        finally:
            self.cfg.ready_timeout_s = 6

    def test_a_family_uses_the_member_that_runs(self):
        code, body, _ = self.chat("second/qwen4-unc-v6")  # none active yet
        self.assertEqual(code, 200, body)
        self.assertEqual(body["model"], "CA-2/llama-restricted")  # the family resolved to one
        self.assertIn("llama-restricted", self.active_on(P_TEX))
        # a family the caller may not see is a 403, not a switch
        code, body, _ = self.chat("second/qwen4-unc-v6", self.plain)
        self.assertEqual(code, 403)

    def test_a_hold_becomes_a_409(self):
        # switch once by hand so the machine is held, then ask the gateway
        code, body, _ = call(f"http://127.0.0.1:{P_HELD}/api/switch",
                             {"to": "strata", "keep_default": True}, TOKENS[P_HELD])
        self.assertIn(code, (200, 202), body)
        for _ in range(60):  # let that job finish: a job in flight is refused too
            st = call(f"http://127.0.0.1:{P_HELD}/api/job", token=TOKENS[P_HELD])[1]
            if (st.get("job") or {}).get("state") in ("ok", "failed"):
                break
            time.sleep(0.5)
        code, body, _ = self.chat("held/unc", self.owner)
        self.assertEqual(code, 409, body)
        self.assertEqual(body["error"]["code"], "switch_hold")
        self.assertIn("until", body["error"])
        self.assertNotIn(PROMPT_TEXT, json.dumps(body))

    def test_switch_endpoint_permissions(self):
        code, body, _ = call(f"{self.base}/switch", {"model": "main/strata"}, self.plain)
        self.assertEqual((code, body["error"]["code"]), (403, "switch_forbidden"))
        code, body, _ = call(f"{self.base}/switch", {"model": "main/qwen"}, self.noswitch)
        self.assertEqual((code, body["error"]["code"]), (403, "switch_forbidden"))
        # main/qwen is already running: 200 already_running, and nothing moved
        code, body, _ = call(f"{self.base}/switch", {"model": "main/qwen"}, self.owner)
        self.assertEqual(code, 200, body)
        self.assertEqual(body["state"], "already_running")
        self.assertEqual(self.active_on(P_MAIN), {"qwen"})

    def test_an_engine_that_thinks_is_not_cut_off(self):
        """A slow first byte is not a dead engine: the connect timeout (5 s) is
        separate from read_timeout_s, so the reply still arrives."""
        self.engine_main.delay = 6.0            # longer than the 5 s connect timeout allows
        self.assertGreater(self.cfg.read_timeout_s, self.engine_main.delay)
        t0 = time.monotonic()
        code, body, _ = self.chat("main/qwen")
        self.assertEqual(code, 200, body)
        self.assertEqual(body["choices"][0]["message"]["content"], REPLY_TEXT)
        self.assertGreaterEqual(time.monotonic() - t0, 5.5)
        self.assertEqual(self.usage_lines()[-1]["status"], 200)

    def test_a_stream_that_thinks_is_not_cut_off(self):
        self.engine_main.delay = 6.0
        code, raw, ctype = self.chat("main/qwen", stream=True)
        self.assertEqual(code, 200)
        self.assertIn(REPLY_TEXT, raw.decode())
        self.assertIn("[DONE]", raw.decode())

    def test_read_timeout_still_applies(self):
        """The wait is bounded — by read_timeout_s, not by the connect timeout."""
        self.cfg.read_timeout_s = 1.0
        self.engine_main.delay = 5.0
        try:
            code, body, _ = self.chat("main/qwen")
            self.assertIn(code, (502, 504), body)
            self.assertEqual(body["error"]["type"], "upstream_error")
            self.assertIn("read_timeout_s", body["error"]["message"])
            self.assertEqual(self.usage_lines()[-1]["status"], 0)
        finally:
            self.cfg.read_timeout_s = 20

    def test_no_port_is_refused(self):
        """serve() must not start without a usable port."""
        import contextlib
        import io
        cfg = self.tmp / "no-port.toml"
        cfg.write_text(Path(self.cfg.path).read_text().replace(f"port = {P_GW}\n", ""))
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = gateway.main(["--config", str(cfg), "serve"])
        self.assertEqual(code, 2)
        self.assertIn("port", err.getvalue())

    def test_rate_limit(self):
        """A chat spends a window slot; a listing never does, so it still
        answers while the chats are refused."""
        self.gw.limiter = gateway.RateLimiter(4)
        try:
            codes = [self.chat("main/qwen")[0] for _ in range(4)]
            self.assertEqual(codes, [200] * 4)
            code, body, _ = self.chat("main/qwen")
            self.assertEqual(code, 429)
            self.assertEqual(body["error"]["code"], "rate_limit_exceeded")
            self.assertEqual(call(f"{self.base}/v1/models", token=self.owner)[0], 200)
            self.assertEqual(call(f"{self.base}/catalog", token=self.owner)[0], 200)
        finally:
            self.gw.limiter = gateway.RateLimiter(0)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="rgw-cli-")
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Path(self.tmp.name) / "gateway.toml"
        self.users = Path(self.tmp.name) / "users.json"
        self.cfg.write_text(f'''
users_file = "{self.users}"
[[machine]]
name = "m"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:1/v1"
''')

    def run_cli(self, *args):
        import contextlib
        import io
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gateway.main(["--config", str(self.cfg), *args])
        return code, out.getvalue(), err.getvalue()

    def test_adduser_prints_the_key_once(self):
        code, out, err = self.run_cli("adduser", "alice", "--restricted")
        self.assertEqual(code, 0)
        key = out.strip()
        self.assertTrue(key.startswith("rgw_"))
        self.assertNotIn(key, self.users.read_text())     # only the hash is stored
        self.assertIn("only time", err)
        code, out, _ = self.run_cli("users")
        self.assertIn("alice", out)
        self.assertNotIn(key, out)                        # and never listed again

    def test_revoke_and_users(self):
        self.run_cli("adduser", "bob")
        self.assertEqual(self.run_cli("revoke", "bob")[0], 0)
        self.assertEqual(self.run_cli("revoke", "bob")[0], 1)   # gone: not found
        self.assertEqual(self.run_cli("users")[1].strip(), "")

    def test_a_key_works_against_the_users_file(self):
        key = self.run_cli("adduser", "carol", "--switch")[1].strip()
        users = gateway.Users(self.users)
        self.assertEqual(users.authenticate(f"Bearer {key}")["name"], "carol")
        self.assertTrue(users.authenticate(f"Bearer {key}")["switch"])


class DeployExampleTests(unittest.TestCase):
    """The shipped example must parse, use the documented paths and hold no secret."""

    def setUp(self):
        self.path = HERE.parent / "deploy" / "gateway.toml.example"
        self.text = self.path.read_text()

    def test_parses_with_the_documented_shape(self):
        cfg = gateway.load_config(self.path)
        self.assertEqual(cfg.bind, "127.0.0.1")
        self.assertEqual(cfg.port, 8110)
        self.assertEqual(cfg.machine_names, ["main", "second"])
        self.assertEqual(cfg.machine("main").catalog_url, "http://127.0.0.1:8093")
        self.assertEqual(cfg.machine("second").catalog_url, "http://192.0.2.20:8093")
        self.assertFalse(cfg.machine("second").auto_switch)
        self.assertTrue(cfg.machine("main").auto_switch)
        for m in cfg.machines:
            for up in m.upstreams:
                if up.key_file:
                    self.assertTrue(up.key_file.startswith("/etc/rig-gateway/secrets/"), up.key_file)
            if m.token_file:
                self.assertTrue(m.token_file.startswith("/etc/rig-gateway/secrets/"), m.token_file)

    def test_holds_no_secret(self):
        import re
        self.assertNotIn("rgw_", self.text)                     # no gateway key
        self.assertIsNone(re.search(r"\b[0-9a-f]{32,}\b", self.text))   # no token, no hash
        self.assertIn("secrets/", self.text)

    def test_the_shipped_example_names_its_machines(self):
        """main is "CA-1", second is "CA-2", both "Ontario, Canada" at
        the province's centre — a label, never an address."""
        cfg = gateway.load_config(HERE.parent / "deploy" / "gateway.toml.example")
        for name, want in (("main", "CA-1"), ("second", "CA-2")):
            m = cfg.machine(name)
            self.assertEqual(m.display_name, want)
            self.assertEqual(m.location_label, "Ontario, Canada")
            self.assertEqual((m.lat, m.lon), (50.0, -86.0))

    def test_the_admin_api_is_off_and_the_defaults_are_the_documented_ones(self):
        cfg = gateway.load_config(self.path)
        self.assertEqual(cfg.admin_port, 0)             # no port: no second listener
        self.assertEqual(cfg.admin_bind, "127.0.0.1")   # and loopback when there is one
        self.assertIsNone(cfg.admin_token_file)
        d = cfg.key_defaults
        self.assertFalse(d.restricted)
        self.assertFalse(d.switch)
        self.assertEqual(d.regions, ["CA"])
        self.assertEqual(d.rate_limit_per_min, 60)
        self.assertEqual(d.daily_token_budget, 200000)
        self.assertEqual(d.max_keys_per_subject, 2)
        for line in ("# admin_port", "# admin_token_file", "[key_defaults]"):
            self.assertIn(line, self.text)              # documented, if not enabled


if __name__ == "__main__":
    unittest.main()
