#!/usr/bin/env python3
"""A streamed chat that the engine refuses: the client gets the engine's status and
message, not a 200 with nothing in it. A mock engine, ephemeral ports."""
import json
import shutil
import sys
import tempfile
import threading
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
from test_maintenance import _json, serve  # noqa: E402

# as Strata answered on 2026-12-29, and its other wording
TOO_LONG = ("request exceeds the context window: prompt (1100022 tokens) leaves no room to answer in the "
            "context (1048576); requests are never truncated")
NO_ROOM = ("request exceeds the context window: the prompt (1040000 tokens) leaves 8568 of the "
           "1048576-token context, fewer than the 16384 an answer needs")
ENGINE_KEY = "engine-key-not-real-s1"


class Engine(BaseHTTPRequestHandler):
    """Answers a chat with .status, .headers and .body; without a status, with a stream."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        _json(self, 200, {"object": "list", "data": [{"id": "m"}]})

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        s = self.server
        stream = (b'data: {"choices": [{"index": 0, "delta": {"content": "ok"}}]}\n\n'
                  b'data: {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 1}}\n\n'
                  b"data: [DONE]\n\n")
        raw = s.body if s.status else stream
        self.send_response(s.status or 200)
        self.send_header("Content-Type", "application/json" if s.status else "text/event-stream")
        for name, value in s.extra.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="rgw-stream-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.engine = serve(Engine, status=None, body=b"", extra={})
        (self.dir / "engine.key").write_text(ENGINE_KEY + "\n")
        cfg_path = self.dir / "gateway.toml"
        cfg_path.write_text(f'''
users_file = "{self.dir / 'users.json'}"
usage_log = "{self.dir / 'usage.jsonl'}"
[[machine]]
name = "main"
display_name = "CA-1"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:{self.engine.server_address[1]}/v1"
  key_file = "{self.dir / 'engine.key'}"
''')
        cfg = gateway.load_config(cfg_path)
        users = gateway.Users(self.dir / "users.json")
        self.key = users.add("owner")
        gw = gateway.Gateway(cfg, users, gateway.UsageLog(self.dir / "usage.jsonl", cfg.secrets,
                                                          echo=False))
        self.srv = gateway.make_server(gw, "127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        for s in (self.engine, self.srv):
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)

    def refuse(self, status, body, **extra):
        self.engine.status, self.engine.extra = status, extra
        self.engine.body = body if isinstance(body, bytes) else json.dumps(body).encode()

    def chat(self, stream=True):
        r = urllib.request.Request(
            f"http://127.0.0.1:{self.srv.server_address[1]}/v1/chat/completions",
            json.dumps({"model": "CA-1/m", "stream": stream, "messages": [
                {"role": "user", "content": "x"}]}).encode(),
            {"Content-Type": "application/json", "Authorization": f"Bearer {self.key}"})
        try:
            with urllib.request.urlopen(r, timeout=30) as got:
                return got.status, got.read(), got.headers
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())["error"], e.headers

    def last_line(self):
        return json.loads((self.dir / "usage.jsonl").read_text().splitlines()[-1])


class StreamErrorTests(Base):
    def test_a_prompt_that_is_too_long_is_the_engines_400(self):
        for message in (TOO_LONG, NO_ROOM):         # whole: a client reads the numbers in it
            self.refuse(400, {"error": {"type": "invalid_request_error", "message": message}})
            status, error, headers = self.chat()
            self.assertEqual((status, error), (400, {
                "message": message, "type": "invalid_request_error", "code": "upstream_error"}))
            self.assertEqual(headers["Content-Type"], "application/json")
            self.assertEqual(headers["X-Rig-Machine"], "CA-1")

    def test_the_fields_of_llama_cpp_come_along_and_no_others(self):
        self.refuse(400, {"error": {"code": 400, "type": "exceed_context_size_error", "message": "m",
                                    "n_prompt_tokens": 9000, "n_ctx": 8192, "path": "/models/x"}})
        self.assertEqual(self.chat()[:2], (400, {
            "code": 400, "type": "exceed_context_size_error", "message": "m",
            "n_prompt_tokens": 9000, "n_ctx": 8192}))

    def test_every_error_status_is_passed_on(self):
        for status in (400, 404, 409, 422, 429, 500, 503):
            self.refuse(status, {"error": {"message": f"no {status}"}})
            self.assertEqual((self.chat()[0], self.chat()[1]["message"]), (status, f"no {status}"))

    def test_when_to_try_again_is_passed_on(self):
        self.refuse(503, {"error": {"message": "starting"}}, **{"Retry-After": "7"})
        self.assertEqual(self.chat()[2]["Retry-After"], "7")
        self.refuse(503, {"error": {"message": "starting"}}, **{"Retry-After": "soon"})
        self.assertIsNone(self.chat()[2]["Retry-After"])

    def test_an_error_in_another_shape(self):
        plain = {"type": "upstream_error", "code": "upstream_error"}
        for body, message in ((b"", None), (b"<html>no</html>", None), ([1], None), ({}, None),
                              ({"error": {"message": ""}}, None), ({"error": {"message": ["x"]}}, None),
                              ({"error": "a sentence"}, "a sentence"),
                              ({"object": "error", "message": "bare"}, "bare")):
            self.refuse(500, body)
            self.assertEqual(self.chat()[:2], (500, {
                **plain, "message": message or "upstream HTTP 500"}), body)

    def test_a_redirect_is_a_502(self):
        self.refuse(307, b"", Location="http://127.0.0.1:1/")
        status, error, headers = self.chat()
        self.assertEqual((status, error["message"]), (502, "upstream HTTP 307"))
        self.assertIsNone(headers["Location"])

    def test_an_engine_that_refuses_the_gateways_key_is_a_502(self):
        """The client's own key is good: a 401 would send its owner to look for a new one."""
        for status in (401, 403):
            self.refuse(status, {"error": {"message": f"Invalid API Key {ENGINE_KEY}", "code": "bad"}},
                        **{"Retry-After": "7", "WWW-Authenticate": "Bearer"})
            for stream in (True, False):
                got, error, headers = self.chat(stream)
                self.assertEqual((got, error), (502, {
                    "message": "the gateway's credentials for this engine were refused",
                    "type": "upstream_error", "code": "upstream_auth"}), (status, stream))
                self.assertIsNone(headers["WWW-Authenticate"])
                self.assertIsNone(headers["Retry-After"])
                line = self.last_line()             # who runs the gateway sees which it was
                self.assertEqual((line["status"], line["error_code"], line["error"]),
                                 (status, "upstream_auth", f"upstream HTTP {status}"))

    def test_other_statuses_of_a_chat_that_is_not_streamed_stay(self):
        for status in (400, 404, 429, 500, 503):
            self.refuse(status, {"error": {"message": "m"}})
            got, error, _ = self.chat(stream=False)
            self.assertEqual((got, error["code"]), (status, "upstream_error"))

    def test_the_clients_own_bad_key_is_still_a_401(self):
        self.key = "not-a-key"
        for stream in (True, False):
            self.assertEqual(self.chat(stream)[0], 401)

    def test_the_engines_key_is_not_passed_on(self):
        self.refuse(400, {"error": {"message": f"wrong: {ENGINE_KEY}", "param": ENGINE_KEY}})
        _, error, _ = self.chat()
        self.assertNotIn(ENGINE_KEY, json.dumps(error))
        self.assertIn("wrong", error["message"])

    def test_the_log_has_the_status_and_not_the_sentence(self):
        self.refuse(400, {"error": {"message": "cannot read: a private sentence"}})
        self.chat()
        line = self.last_line()
        self.assertEqual((line["status"], line["error_code"], line["error"], line["tokens_in"]),
                         (400, "upstream_error", "upstream HTTP 400", 0))
        self.assertNotIn("private", (self.dir / "usage.jsonl").read_text())

    def test_a_stream_is_passed_on_as_before(self):
        status, raw, headers = self.chat()
        self.assertEqual((status, headers["Content-Type"]), (200, "text/event-stream"))
        self.assertTrue(raw.endswith(b"data: [DONE]\n\n") and b'"ok"' in raw)
        self.assertEqual((self.last_line()["tokens_in"], self.last_line()["status"]), (3, 200))


# made up here, in the shape of real ones
B62 = "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6"
KEYS = {
    "bearer": "Bearer " + B62, "bearer, short": "Bearer abc.def", "header": "Authorization: Bearer " + B62,
    "token": "token " + B62, "token=": "token=abc", "token after a word": "my-token abc",
    "token after a number": "1-token " + B62, "short token after a number": "1-token Ab3xYz",
    "api key": "api_key=zzzzzzzzzz", "openai": "sk-" + B62, "openai project": "sk-proj-a1_B2-" + B62,
    "letters and digits": B62, "hex": "9f8e7d6c" * 5, "quoted": f'"{B62}"', "in a url": f"/v1?k={B62}&x=1"}
SECRETS = ("abc", "zzzzzzzzzz", "Ab3xYz", "9f8e7d6c", B62)


class ScrubberTests(Base):
    """That letting a size in tokens through lets no key through."""

    def logged(self, message):
        """`message` as the usage log has it, by the way every line goes."""
        gw = self.srv.RequestHandlerClass.gateway
        gw.log({"name": "owner"}, None, 502, None, 1.0, message)
        return self.last_line()["error"]

    def test_what_looks_like_a_key_is_blanked_in_the_log(self):
        users = gateway.Users(self.dir / "others.json")
        own = {"own": users.add("somebody"),
               "customer": users.create_key("a@example.com", "l", gateway.KeyDefaults())[0]}
        self.assertTrue(own["own"].startswith("rgw_") and own["customer"].startswith("brg_"))
        for name, key in {**KEYS, **own}.items():
            for text in (key, f"engine said {key} was wrong", f"{NO_ROOM}; {key}", f"{key}\n{key}"):
                said = self.logged(text)
                self.assertIn("***", said, name)
                for secret in (*SECRETS, *own.values(), *(k[4:] for k in own.values())):
                    self.assertNotIn(secret, said, name)

    def test_and_in_what_the_client_gets(self):
        for name, key in KEYS.items():
            self.refuse(400, {"error": {"message": f"engine said {key} was wrong"}})
            message = self.chat()[1]["message"]
            for secret in SECRETS:
                self.assertNotIn(secret, message, name)

    def test_a_size_in_tokens_reaches_the_client_whole(self):
        self.assertIn("1048576-token context,", NO_ROOM)
        for message in (NO_ROOM, TOO_LONG):
            self.refuse(400, {"error": {"message": message}})
            self.assertEqual(self.chat()[1]["message"], message)
            self.assertEqual(self.logged(message), message)

    def test_what_is_no_key_stays(self):
        for text in ("CA-1/qwen4-35b-a3b-restricted-ud-q4_k_xl is not running", "key_id brg_a1B2c3",
                     "9" * 40, "x" * 40, "upstream HTTP 400"):
            self.assertEqual(gateway.scrub(text), text)


if __name__ == "__main__":
    unittest.main()
