"""Tests for the tamper-evident usage log.

Unit level: a log in a temp directory, written through UsageLog and checked
with verify_chain — editing, deleting, reordering, forged checkpoints and bad
hmacs must all be found, and 100 concurrent writes through one log must keep
the chain intact. Live level: 20 concurrent /v1/chat/completions against a
mock engine on 127.0.0.1:8610 and a gateway on 8609, the log they leave must
verify, and no chat content may be in it.
"""
import contextlib
import io
import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
for p in (str(HERE), str(HERE.parent)):
    if p not in sys.path:
        sys.path.insert(0, p)

import gateway  # noqa: E402
import test_gateway  # noqa: E402  (mock engine, HTTP helpers, ports)

P_ENGINE_LIVE, P_GW_LIVE = 8610, 8609


def read_lines(path):
    return [json.loads(x) for x in Path(path).read_text().splitlines() if x.strip()]


def raw_lines(path):
    return [x.encode() for x in Path(path).read_text().splitlines() if x.strip()]


class ChainTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="rgw-chain-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = Path(self.dir) / "usage.jsonl"
        self.key_path = Path(self.dir) / "usage-log.key"
        self.key_path.write_text("test-checkpoint-key\n")

    def log(self, **kw):
        kw.setdefault("echo", False)
        return gateway.UsageLog(self.path, gateway.Secrets(), **kw)

    def write(self, n, log=None):
        log = log or self.log()
        for i in range(n):
            log.write(user="alice", model=f"main/m{i}", tokens_in=i + 1, tokens_out=2)
        return log

    # -- the chain itself
    def test_first_line_chains_from_genesis(self):
        self.write(1)
        line = read_lines(self.path)[0]
        self.assertEqual(line["seq"], 1)
        self.assertEqual(line["prev"], gateway.hashlib.sha256(gateway.GENESIS).hexdigest())
        ok, problem = gateway.verify_chain(self.path)
        self.assertTrue(ok, problem)

    def test_every_line_chains_from_the_one_before(self):
        self.write(5)
        raws = raw_lines(self.path)
        prev = gateway.hashlib.sha256(gateway.GENESIS).hexdigest()
        for n, raw in enumerate(raws, 1):
            obj = json.loads(raw)
            self.assertEqual(obj["seq"], n)
            self.assertEqual(obj["prev"], prev)
            prev = gateway.hashlib.sha256(raw).hexdigest()
        self.assertTrue(gateway.verify_chain(self.path)[0])

    def test_a_restart_continues_the_chain(self):
        self.write(2)
        again = self.log()               # a new process, same file
        again.write(user="alice", model="main/x", tokens_in=1, tokens_out=1)
        lines = read_lines(self.path)
        self.assertEqual([x["seq"] for x in lines], [1, 2, 3])
        self.assertEqual(lines[2]["prev"], gateway.hashlib.sha256(raw_lines(self.path)[1]).hexdigest())
        self.assertTrue(gateway.verify_chain(self.path)[0])

    def test_a_truncated_file_starts_a_new_chain(self):
        self.write(2)
        self.path.write_text("")
        self.write(1)                    # _resync notices and starts over
        lines = read_lines(self.path)
        self.assertEqual([x["seq"] for x in lines], [1])
        self.assertTrue(gateway.verify_chain(self.path)[0])

    # -- tampering is found, at the right line
    def problem(self, key=None):
        ok, bad = gateway.verify_chain(self.path, key)
        self.assertFalse(ok)
        return bad

    def test_an_edited_line_is_found(self):
        self.write(4)
        raws = raw_lines(self.path)
        edited = json.loads(raws[1])
        edited["tokens_in"] = 999
        raws[1] = json.dumps(edited, sort_keys=True).encode()
        self.path.write_bytes(b"\n".join(raws) + b"\n")
        n, seq, why = self.problem()
        self.assertEqual((n, seq), (3, 3))            # found at the line after the edit
        self.assertIn("prev", why)

    def test_a_deleted_line_is_found(self):
        self.write(4)
        raws = raw_lines(self.path)
        del raws[1]
        self.path.write_bytes(b"\n".join(raws) + b"\n")
        n, seq, why = self.problem()
        self.assertEqual((n, seq), (2, 3))            # the line after the gap: seq jumps 2 -> 3
        self.assertIn("deleted", why)

    def test_reordered_lines_are_found(self):
        self.write(4)
        raws = raw_lines(self.path)
        raws[1], raws[2] = raws[2], raws[1]
        self.path.write_bytes(b"\n".join(raws) + b"\n")
        n, seq, why = self.problem()
        self.assertEqual((n, seq), (2, 3))            # line 2 now carries seq 3
        self.assertIn("deleted, inserted or reordered", why)

    def test_an_inserted_line_is_found(self):
        self.write(4)
        raws = raw_lines(self.path)
        raws.insert(1, json.dumps({"seq": 2, "prev": "0" * 64, "user": "forged"},
                                  sort_keys=True).encode())
        self.path.write_bytes(b"\n".join(raws) + b"\n")
        self.problem()                                  # whatever line it is, it is found

    # -- checkpoints
    def test_checkpoints_are_written_every_n_lines_and_verify(self):
        self.write(4, self.log(checkpoint_every=2, log_key_file=str(self.key_path)))
        kinds = [("checkpoint" in x) for x in read_lines(self.path)]
        self.assertEqual(kinds, [False, False, True, False, False, True])
        cp = read_lines(self.path)[2]
        self.assertEqual(cp["checkpoint"], 2)
        self.assertEqual(cp["hash"], gateway.hashlib.sha256(raw_lines(self.path)[1]).hexdigest())
        self.assertTrue(gateway.verify_chain(self.path, self.key_path.read_text().strip())[0])
        # without the key: the chain and the hashes still verify, the hmac cannot
        self.assertTrue(gateway.verify_chain(self.path)[0])

    def test_a_bad_hmac_is_found(self):
        self.write(4, self.log(checkpoint_every=2, log_key_file=str(self.key_path)))
        n, seq, why = self.problem(key="some-other-key")
        self.assertEqual((n, seq), (3, 2))
        self.assertIn("hmac", why)

    def test_an_edited_checkpoint_is_found(self):
        self.write(4, self.log(checkpoint_every=2, log_key_file=str(self.key_path)))
        raws = raw_lines(self.path)
        cp = json.loads(raws[2])
        cp["hash"] = "f" * 64
        raws[2] = json.dumps(cp, sort_keys=True).encode()
        self.path.write_bytes(b"\n".join(raws) + b"\n")
        n, seq, why = self.problem(key=self.key_path.read_text().strip())
        self.assertEqual((n, seq), (3, 2))
        self.assertIn("hash", why)

    def test_a_deleted_checkpoint_breaks_the_chain(self):
        self.write(4, self.log(checkpoint_every=2, log_key_file=str(self.key_path)))
        raws = raw_lines(self.path)
        del raws[2]
        self.path.write_bytes(b"\n".join(raws) + b"\n")
        self.problem(key=self.key_path.read_text().strip())

    def test_without_a_key_file_there_are_no_checkpoints_and_one_warning(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            log = self.log(checkpoint_every=2, log_key_file=str(Path(self.dir) / "missing.key"))
        self.assertIn("checkpoint", err.getvalue())
        self.write(4, log)
        self.assertEqual([x for x in read_lines(self.path) if "checkpoint" in x], [])
        self.assertTrue(gateway.verify_chain(self.path)[0])

    # -- the clean-shutdown anchor
    def test_clean_shutdown_anchors_the_last_line(self):
        log = self.log(checkpoint_every=2, log_key_file=str(self.key_path))
        self.write(3, log)                      # anchored at 2; seq 3 is not yet
        cps = lambda: [x["checkpoint"] for x in read_lines(self.path) if "checkpoint" in x]
        self.assertEqual(cps(), [2])
        log.close()
        self.assertEqual(cps(), [2, 3])         # the shutdown anchored the last line
        self.assertTrue(gateway.verify_chain(self.path, self.key_path.read_text().strip())[0])
        log.close()                             # and only once
        self.assertEqual(cps(), [2, 3])
        log.write(user="u", model="m", tokens_in=1, tokens_out=1)   # the chain goes on
        self.assertEqual([x["seq"] for x in read_lines(self.path) if "checkpoint" not in x],
                         [1, 2, 3, 4])
        self.assertTrue(gateway.verify_chain(self.path, self.key_path.read_text().strip())[0])

    def test_a_restarted_log_anchors_on_its_shutdown_too(self):
        key = self.key_path.read_text().strip()
        first = self.log(checkpoint_every=100, log_key_file=str(self.key_path))
        self.write(1, first)                    # no checkpoint yet (every 100)
        first.close()
        second = self.log(checkpoint_every=100, log_key_file=str(self.key_path))  # new process
        second.write(user="u", model="m", tokens_in=2, tokens_out=2)
        second.close()
        cps = [x["checkpoint"] for x in read_lines(self.path) if "checkpoint" in x]
        self.assertEqual(cps, [1, 2])
        self.assertTrue(gateway.verify_chain(self.path, key)[0])

    def test_close_does_nothing_without_checkpoints(self):
        log = self.log()                        # checkpoint_every = 0
        self.write(3, log)
        n = len(read_lines(self.path))
        log.close()
        self.assertEqual(len(read_lines(self.path)), n)

    # -- concurrency
    def test_100_concurrent_writes_keep_the_chain(self):
        log = self.log(checkpoint_every=10, log_key_file=str(self.key_path))
        barrier = threading.Barrier(20)

        def worker(n):
            barrier.wait()
            for i in range(5):
                log.write(user=f"u{n}", model="main/m", tokens_in=i)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        lines = read_lines(self.path)
        seqs = [x["seq"] for x in lines if "checkpoint" not in x]
        self.assertEqual(sorted(seqs), list(range(1, 101)))   # every line once, no gaps
        self.assertTrue(gateway.verify_chain(self.path, self.key_path.read_text().strip())[0])

    # -- the CLI
    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gateway.main(["--config", str(Path(self.dir) / "none.toml"), *args])
        return code, out.getvalue(), err.getvalue()

    def test_cli_verify_log(self):
        self.write(4, self.log(checkpoint_every=2, log_key_file=str(self.key_path)))
        key = self.key_path.read_text().strip()
        code, out, _ = self.run_cli("verify-log", str(self.path), "--key-file", str(self.key_path))
        self.assertEqual(code, 0, out)
        self.assertIn("intact", out)
        code, _, err = self.run_cli("verify-log", str(self.path))       # no key: still ok
        self.assertEqual(code, 0, err)
        raws = raw_lines(self.path)
        edited = json.loads(raws[0])
        edited["user"] = "mallory"
        raws[0] = json.dumps(edited, sort_keys=True).encode()
        self.path.write_bytes(b"\n".join(raws) + b"\n")
        code, _, err = self.run_cli("verify-log", str(self.path), "--key-file", str(self.key_path))
        self.assertEqual(code, 1)
        self.assertIn("line 2", err)                                     # the chain breaks after it
        self.assertEqual(self.run_cli("verify-log", str(Path(self.dir) / "nope.log"))[0], 1)


class LiveChainTests(unittest.TestCase):
    """20 concurrent requests through the real HTTP path, on the mock ports."""

    @classmethod
    def setUpClass(cls):
        busy = [p for p in (P_ENGINE_LIVE, P_GW_LIVE) if not test_gateway.port_free(p)]
        if busy:
            raise unittest.SkipTest(f"ports busy: {busy}")
        cls.dir = Path(tempfile.mkdtemp(prefix="rgw-chain-live-"))
        cls.engine = test_gateway.EngineState()
        cls.srv_engine = test_gateway.make_engine(cls.engine, P_ENGINE_LIVE)
        cls.users = gateway.Users(cls.dir / "users.json")
        cls.key = cls.users.add("alice")
        cls.key_path = cls.dir / "usage-log.key"
        cls.key_path.write_text("live-test-key\n")
        cls.usage_path = cls.dir / "usage.jsonl"
        cls.cfg_path = cls.dir / "gateway.toml"
        cls.cfg_path.write_text(f"""
bind = "127.0.0.1"
port = {P_GW_LIVE}
users_file = "{cls.dir / 'users.json'}"
usage_log = "{cls.usage_path}"
checkpoint_every = 5
log_key_file = "{cls.key_path}"
rate_limit_per_min = 0
catalog_ttl_s = 0.2

[[machine]]
name = "live"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:{P_ENGINE_LIVE}/v1"
""")
        cls.cfg = gateway.load_config(cls.cfg_path)
        cls.usage = gateway.UsageLog(cls.usage_path, cls.cfg.secrets, echo=False,
                                     checkpoint_every=cls.cfg.checkpoint_every,
                                     log_key_file=cls.cfg.log_key_file)
        cls.gw = gateway.Gateway(cls.cfg, cls.users, cls.usage)
        cls.httpd = gateway.make_server(cls.gw, "127.0.0.1", P_GW_LIVE)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.srv_engine.shutdown()
        cls.srv_engine.server_close()
        shutil.rmtree(str(cls.dir), ignore_errors=True)

    def test_20_concurrent_requests_leave_a_verifiable_chain(self):
        barrier = threading.Barrier(20)
        results = []

        def worker():
            barrier.wait()
            try:
                results.append(test_gateway.call(
                    f"http://127.0.0.1:{P_GW_LIVE}/v1/chat/completions",
                    {"model": f"live/{test_gateway.LIVE_ID}",
                     "messages": [{"role": "user", "content": test_gateway.PROMPT_TEXT}]},
                    token=self.key))
            except Exception as e:      # surface it as a failed status, not a dead thread
                results.append((f"error: {e!r}", None, None))

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([code for code, _, _ in results], [200] * 20, results[:2])

        lines = read_lines(self.usage_path)
        usage = [x for x in lines if "checkpoint" not in x]
        checkpoints = [x for x in lines if "checkpoint" in x]
        self.assertEqual([x["seq"] for x in usage], list(range(1, 21)))
        self.assertEqual([x["checkpoint"] for x in checkpoints], [5, 10, 15, 20])
        ok, problem = gateway.verify_chain(self.usage_path, self.key_path.read_text().strip())
        self.assertTrue(ok, problem)

        text = self.usage_path.read_text()
        for forbidden in (test_gateway.PROMPT_TEXT, test_gateway.REPLY_TEXT, "messages"):
            self.assertNotIn(forbidden, text)


if __name__ == "__main__":
    unittest.main()