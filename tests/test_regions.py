"""rig-gateway: the region allow-list.

Everything here is unit-level: the machines' catalogue and engine calls are
stubbed and every stub records its calls, so a test can assert that a refusal
happened before any switch, catalogue call or engine contact — no HTTP, no
ports, nothing real.

  * "off" (the default) changes nothing: every key sees and reaches everything
    it could before, and the serving region is only recorded in the usage log.
  * "enforce": a key with no regions gets nothing; only models whose serving
    region the key allows are listed in /v1/models and /catalog; a refusal on
    /v1/chat/completions is 403 region_not_allowed and touches no upstream;
    families are answered only by allowed members (403 when none is); an
    engine with no region is never used.
  * the prefix rule: region "CA" allows "CA" and "CA-QC", not the reverse.
  * the CLI: adduser --region (repeatable), set-regions, and the listing.
"""
import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gateway  # noqa: E402

ENFORCED = """
region_policy = "enforce"

[[machine]]
name = "main"
region = "CA"
auto_switch = true
catalog = "http://127.0.0.1:1"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:1/v1"

[[machine]]
name = "eu"
region = "EU"
auto_switch = true
catalog = "http://127.0.0.1:1"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:1/v1"

[[machine]]
name = "naked"
auto_switch = true
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:1/v1"

# two members of one family in different regions, answered by the catch-all
[[machine]]
name = "mix"
auto_switch = true
  [[machine.upstream]]
  model = "m1"
  url = "http://127.0.0.1:1/v1"
  region = "EU"
  [[machine.upstream]]
  model = "m2"
  url = "http://127.0.0.1:1/v1"
  region = "CA"
  [[machine.upstream]]
  model = "m3"
  url = "http://127.0.0.1:1/v1"
  region = "US"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:1/v1"
  region = "CA"

# a family whose every member sits outside the CA region
[[machine]]
name = "split"
auto_switch = true
  [[machine.upstream]]
  model = "a-ca"
  url = "http://127.0.0.1:1/v1"
  region = "CA"
  [[machine.upstream]]
  model = "b-eu"
  url = "http://127.0.0.1:1/v1"
  region = "EU"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:1/v1"
  region = "CA"

# a family whose members live on two machines, both outside CA and EU:
# listed for nobody under enforce, and a 409 (not a 404) when asked for
[[machine]]
name = "us1"
region = "US"
auto_switch = true
catalog = "http://127.0.0.1:1"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:1/v1"
[[machine]]
name = "us2"
region = "US"
auto_switch = true
catalog = "http://127.0.0.1:1"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:1/v1"

# a CA-allowed catch-all, but both family members sit in other regions
[[machine]]
name = "far"
auto_switch = true
  [[machine.upstream]]
  model = "f1"
  url = "http://127.0.0.1:1/v1"
  region = "EU"
  [[machine.upstream]]
  model = "f2"
  url = "http://127.0.0.1:1/v1"
  region = "US"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:1/v1"
  region = "CA"
"""

OFF = ENFORCED.replace('region_policy = "enforce"', 'region_policy = "off"')

CATALOGUES = {
    "main": {"models": [{"id": "qwen", "state": "active", "restricted": False, "engine": "e"},
                        {"id": "unc", "state": "inactive", "engine": "e",
                         "family": "qwen4-unc-v6", "restricted": True}]},
    "eu": {"models": [{"id": "qwen", "state": "active", "restricted": False, "engine": "e"}]},
    "naked": None,          # no catalogue: the engine speaks for itself
    "mix": {"models": [{"id": "m1", "state": "inactive", "restricted": False, "engine": "e", "family": "fam"},
                       {"id": "m2", "state": "inactive", "restricted": False, "engine": "e", "family": "fam"},
                       {"id": "m3", "state": "active", "restricted": False, "engine": "e", "family": "fam"}]},
    "split": {"models": [{"id": "a-ca", "state": "inactive", "restricted": False, "engine": "e", "family": "fam"},
                         {"id": "b-eu", "state": "active", "restricted": False, "engine": "e", "family": "fam"}]},
    "far": {"models": [{"id": "f1", "state": "inactive", "restricted": False, "engine": "e", "family": "ff"},
                       {"id": "f2", "state": "inactive", "restricted": False, "engine": "e", "family": "ff"}]},
    "us1": {"models": [{"id": "u1", "state": "inactive", "restricted": False, "engine": "e", "family": "ufam"}]},
    "us2": {"models": [{"id": "u2", "state": "inactive", "restricted": False, "engine": "e", "family": "ufam"}]},
}


class Contacts:
    """Every upstream call a test makes, counted."""

    def __init__(self):
        self.catalog = 0
        self.live_models = 0
        self.switch = 0
        self.probe = 0


class RegionBase(unittest.TestCase):
    def build(self, text):
        self.dir = tempfile.mkdtemp(prefix="rgw-region-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        cfg_path = Path(self.dir) / "gateway.toml"
        cfg_path.write_text(text)
        self.cfg = gateway.load_config(cfg_path)
        self.users = gateway.Users(Path(self.dir) / "users.json")
        self.contacts = Contacts()
        self.gw = gateway.Gateway(self.cfg, self.users)
        for m in self.cfg.machines:
            cat = CATALOGUES.get(m.name)
            live = ["live-id"]

            def do_catalog(ttl, _m=m, _cat=cat):
                self.contacts.catalog += 1
                return _cat

            def do_live(up, ttl, _live=live):
                self.contacts.live_models += 1
                return _live

            m.catalog = do_catalog
            m.live_models = do_live

        def do_switch(m, model, force=False):
            self.contacts.switch += 1
            return 200, {"state": "already_running"}, ""

        def do_probe(up):
            self.contacts.probe += 1
            return True

        self.gw.do_switch = do_switch
        self.gw._probe = do_probe
        # ca/eu may see the restricted entry and switch (the family members are
        # inactive, so a prepare that passes the region check must reach the engine)
        self.ca = self.users.add("ca", restricted=True, switch=True, regions=["CA"])
        self.eu = self.users.add("eu", restricted=True, switch=True, regions=["EU"])
        self.none = self.users.add("none")

    def user(self, key):
        u = self.users.authenticate(f"Bearer {key}")
        self.assertIsNotNone(u)
        return u

    def ids(self, key):
        return sorted(m.id for m in self.gw.models(self.user(key)))

    def prepare(self, key, model):
        # prepare() now hands back the resolved model too, so a refusal can be
        # logged against the model it named; these tests only care about the
        # status, the error body and the (ref, upstream, payload) triple
        status, err, _ref, prepared = self.gw.prepare({"model": model, "messages": []},
                                                      self.user(key))
        return status, err, prepared


class RegionHelpers(unittest.TestCase):
    def test_prefix_rule(self):
        self.assertTrue(gateway.region_match("CA", "CA"))
        self.assertTrue(gateway.region_match("CA", "CA-QC"))     # a region allows its sub-regions
        self.assertFalse(gateway.region_match("CA-QC", "CA"))    # ... not the other way round
        self.assertFalse(gateway.region_match("CA-QC", "CA-ON"))
        self.assertFalse(gateway.region_allowed(["EU"], None))   # no region: never allowed
        self.assertTrue(gateway.region_allowed(["CA", "EU"], "EU"))

    def test_bad_regions_and_policies_are_refused(self):
        with self.assertRaises(ValueError):
            gateway.check_region("ca-very-long-subdivision")
        with self.assertRaises(ValueError):
            gateway.check_region("12")
        self.assertIsNone(gateway.check_region(None))
        self.assertEqual(gateway.check_region(" CA "), "CA")


class ConfigRegionTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="rgw-region-cfg-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def write(self, text):
        p = Path(self.dir) / "gateway.toml"
        p.write_text(text)
        return gateway.load_config(p)

    def test_defaults_and_overrides(self):
        cfg = self.write('''
[[machine]]
name = "m"
region = "CA"
  [[machine.upstream]]
  model = "a"
  url = "http://x/v1"
  [[machine.upstream]]
  model = "b"
  url = "http://x/v1"
  region = "CA-QC"
''')
        self.assertEqual(cfg.region_policy, "off")        # the default changes nothing
        m = cfg.machine("m")
        self.assertEqual(m.region, "CA")
        self.assertEqual(m.serving_region("a"), "CA")     # the machine's
        self.assertEqual(m.serving_region("b"), "CA-QC")  # the upstream's wins
        self.assertIsNone(m.serving_region("zz"))         # catch-all, no region of its own

    def test_bad_region_policy_refused(self):
        with self.assertRaises(ValueError):
            self.write('region_policy = "sometimes"\n[[machine]]\nname = "m"\n'
                       '  [[machine.upstream]]\n  model = "*"\n  url = "http://x/v1"\n')

    def test_bad_machine_region_refused(self):
        with self.assertRaises(ValueError):
            self.write('[[machine]]\nname = "m"\nregion = "not a region"\n'
                       '  [[machine.upstream]]\n  model = "*"\n  url = "http://x/v1"\n')


class OffTests(RegionBase, unittest.TestCase):
    """region_policy = "off": exactly the behaviour from before."""

    def setUp(self):
        self.build(OFF)

    def test_every_key_sees_and_reaches_everything(self):
        for key in (self.ca, self.eu, self.none):
            self.assertIn("main/qwen", self.ids(key))
            self.assertIn("naked/live-id", self.ids(key))
            self.assertIn("split/fam", self.ids(key))
        # even a key with no regions at all
        status, err, prepared = self.prepare(self.none, "eu/qwen")
        self.assertEqual(status, 200, err)
        self.assertEqual(err, None)
        self.assertEqual(prepared[0].id, "eu/qwen")

    def test_any_family_works_when_regions_are_off(self):
        # regions recorded, never enforced: every family that spans machines
        # is listed, and resolution follows the switch permission alone
        self.assertIn("any/fam", self.ids(self.none))
        self.assertIn("any/ufam", self.ids(self.none))
        status, err, prepared = self.prepare(self.none, "any/ufam")
        self.assertEqual(status, 409, err)      # nothing runs and this key may not switch
        self.assertEqual(err["error"]["code"], "model_not_running")
        self.assertEqual(sorted(err["error"]["running"]), ["us1/u1", "us2/u2"])
        status, err, prepared = self.prepare(self.ca, "any/ufam")
        self.assertEqual(status, 200, err)
        self.assertEqual(prepared[0].model, "u1")

    def test_the_usage_log_records_the_serving_region(self):
        log = Path(self.dir) / "usage.jsonl"
        self.gw.usage = gateway.UsageLog(log, self.cfg.secrets, echo=False)
        status, err, prepared = self.prepare(self.none, "main/qwen")
        self.assertEqual(status, 200, err)
        self.gw.log(self.user(self.none), prepared[0], 200,
                    {"prompt_tokens": 1, "completion_tokens": 1}, 1.0)
        status, err, prepared = self.prepare(self.none, "split/b-eu")
        self.gw.log(self.user(self.none), prepared[0], 200, None, 1.0)
        status, err, prepared = self.prepare(self.none, "naked/live-id")
        self.gw.log(self.user(self.none), prepared[0], 200, None, 1.0)
        lines = [json.loads(x) for x in log.read_text().splitlines()]
        self.assertEqual([x["region"] for x in lines], ["CA", "EU", None])


class EnforceTests(RegionBase, unittest.TestCase):
    def setUp(self):
        self.build(ENFORCED)

    # -- a key with no regions gets nothing
    def test_key_without_regions_gets_nothing_without_asking(self):
        self.assertEqual(self.ids(self.none), [])
        self.assertEqual(self.gw.catalog(self.user(self.none))["machines"], [])
        status, err, prepared = self.prepare(self.none, "main/qwen")
        self.assertEqual((status, prepared), (403, None))
        self.assertEqual(err["error"]["code"], "region_not_allowed")
        self.assertEqual(err["error"]["type"], "permission_error")
        self.assertEqual((self.contacts.catalog, self.contacts.live_models,
                          self.contacts.switch, self.contacts.probe), (0, 0, 0, 0))

    # -- listings only carry allowed regions
    def test_models_lists_only_allowed(self):
        # "fam" spans two machines for both keys, so any/fam is listed too —
        # with only the allowed members behind it
        self.assertEqual(self.ids(self.ca),
                         ["any/fam", "main/qwen", "main/qwen4-unc-v6", "main/unc",
                          "mix/fam", "mix/m2", "split/a-ca", "split/fam"])
        self.assertEqual(self.ids(self.eu),
                         ["any/fam", "eu/qwen", "far/f1", "far/ff", "mix/fam", "mix/m1",
                          "split/b-eu", "split/fam"])

    def test_catalog_lists_only_allowed(self):
        cat = self.gw.catalog(self.user(self.ca))
        by_name = {m["name"]: m for m in cat["machines"]}
        self.assertEqual([m["id"] for m in by_name["main"]["models"]], ["main/qwen", "main/unc"])
        self.assertEqual(by_name["split"]["families"], ["fam"])
        self.assertEqual([m["id"] for m in by_name["mix"]["models"]], ["mix/m2"])
        self.assertEqual(by_name["mix"]["families"], ["fam"])
        self.assertEqual(by_name["eu"]["models"], [])      # not this key's region at all
        self.assertEqual(by_name["naked"]["models"], [])   # an engine with no region: never listed
        self.assertEqual(by_name["far"]["models"], [])     # members all outside: family gone too
        self.assertEqual(by_name["far"]["families"], [])

    def test_refusal_happens_before_any_contact(self):
        for model in ("eu/qwen", "naked/live-id", "mix/m1", "mix/m3"):
            before = dict(catalog=self.contacts.catalog, live=self.contacts.live_models,
                          switch=self.contacts.switch, probe=self.contacts.probe)
            status, err, prepared = self.prepare(self.ca, model)
            self.assertEqual((status, prepared), (403, None), model)
            self.assertEqual(err["error"]["code"], "region_not_allowed", model)
            self.assertEqual((self.contacts.catalog, self.contacts.live_models,
                              self.contacts.switch, self.contacts.probe),
                             (before["catalog"], before["live"], before["switch"], before["probe"]),
                             model)

    # -- families
    def test_a_family_is_answered_by_an_allowed_member(self):
        # b-eu is the member that runs, but it is outside the CA region:
        # the family resolves to m2/a-ca instead, and m3 is never touched
        status, err, prepared = self.prepare(self.ca, "split/fam")
        self.assertEqual(status, 200, err)
        self.assertEqual(prepared[0].model, "a-ca")
        status, err, prepared = self.prepare(self.ca, "mix/fam")
        self.assertEqual(status, 200, err)
        self.assertEqual(prepared[0].model, "m2")       # not the active m3 (US), not m1 (EU)
        status, err, prepared = self.prepare(self.eu, "split/fam")
        self.assertEqual(status, 200, err)
        self.assertEqual(prepared[0].model, "b-eu")

    def test_a_family_without_allowed_members_is_403(self):
        # the catch-all is CA and passes the pre-check, but every member of ff
        # sits outside: the family is refused, and nothing is switched or probed
        before = (self.contacts.live_models, self.contacts.switch, self.contacts.probe)
        status, err, prepared = self.prepare(self.ca, "far/ff")
        self.assertEqual((status, prepared), (403, None))
        self.assertEqual(err["error"]["code"], "region_not_allowed")
        self.assertEqual((self.contacts.live_models, self.contacts.switch, self.contacts.probe),
                         before)

    def test_any_family_is_answered_by_an_allowed_member(self):
        # any/fam spans mix and split; the CA key may use only m2 and a-ca,
        # the EU key only m1 and b-eu — and never the other's members
        status, err, prepared = self.prepare(self.ca, "any/fam")
        self.assertEqual(status, 200, err)
        self.assertIn(prepared[0].model, ("m2", "a-ca"))
        self.assertNotIn(prepared[0].model, ("m1", "m3", "b-eu"))
        status, err, prepared = self.prepare(self.eu, "any/fam")
        self.assertEqual(status, 200, err)
        self.assertIn(prepared[0].model, ("m1", "b-eu"))

    def test_any_family_with_no_allowed_member_is_409(self):
        # ufam lives on two machines, both out of the CA key's regions: the
        # family exists, so this is a 409 — and nothing is switched or probed
        before = (self.contacts.live_models, self.contacts.switch, self.contacts.probe)
        status, err, prepared = self.prepare(self.ca, "any/ufam")
        self.assertEqual((status, prepared), (409, None))
        self.assertEqual(err["error"]["code"], "no_member_allowed")
        self.assertEqual((self.contacts.live_models, self.contacts.switch, self.contacts.probe),
                         before)

    def test_any_family_that_exists_nowhere_is_404(self):
        status, err, prepared = self.prepare(self.ca, "any/nosuchfamily")
        self.assertEqual((status, prepared), (404, None))
        self.assertEqual(err["error"]["code"], "model_not_found")

    def test_any_family_lists_its_members_and_machines(self):
        cat = self.gw.catalog(self.user(self.ca))
        listed = {f["id"]: f for f in cat["families"]}
        self.assertIn("any/fam", listed)
        self.assertEqual({m["id"] for m in listed["any/fam"]["members"]}, {"mix/m2", "split/a-ca"})
        self.assertEqual(listed["any/fam"]["machines"], ["mix", "split"])
        self.assertNotIn("any/ufam", listed)   # no member this key may use

    def test_allowed_member_still_served(self):
        status, err, prepared = self.prepare(self.ca, "main/qwen")
        self.assertEqual(status, 200, err)
        self.assertEqual(prepared[0].id, "main/qwen")

    # -- the prefix rule end to end
    def test_prefix_rule_end_to_end(self):
        self.users.set_regions("ca", ["CA"])
        ca = self.user(self.ca)
        self.assertTrue(gateway.region_allowed(ca["regions"], "CA-QC"))
        self.assertTrue(gateway.region_allowed(ca["regions"], "CA"))
        self.assertFalse(gateway.region_allowed(ca["regions"], "EU"))


class RegionCliTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="rgw-region-cli-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.cfg = Path(self.dir) / "gateway.toml"
        self.cfg.write_text(OFF)
        self.users_path = Path(self.dir) / "users.json"
        text = self.cfg.read_text().replace('region_policy = "off"', "")
        self.cfg.write_text('users_file = "%s"\n' % self.users_path + text)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gateway.main(["--config", str(self.cfg), *args])
        return code, out.getvalue(), err.getvalue()

    def test_adduser_with_region(self):
        code, out, _ = self.run_cli("adduser", "alice", "--region", "CA", "--region", "EU")
        self.assertEqual(code, 0)
        key = out.strip()
        u = gateway.Users(self.users_path).authenticate(f"Bearer {key}")
        self.assertEqual(sorted(u["regions"]), ["CA", "EU"])
        self.assertNotIn(key, self.users_path.read_text())   # still only the hash

    def test_adduser_without_region(self):
        self.assertEqual(self.run_cli("adduser", "plain")[0], 0)
        listed = self.run_cli("users")[1]
        self.assertIn("plain", listed)
        self.assertNotIn("regions=", listed)                  # nothing to show

    def test_set_regions_replaces_and_clears(self):
        _, out, _ = self.run_cli("adduser", "bob", "--region", "CA")
        key = out.strip()
        code, _, err = self.run_cli("set-regions", "bob", "EU", "US")
        self.assertEqual((code, "EU" in err), (0, True))
        u = gateway.Users(self.users_path).authenticate(f"Bearer {key}")
        self.assertEqual(sorted(u["regions"]), ["EU", "US"])   # replaced, not added to
        self.run_cli("set-regions", "bob")                      # no regions: cleared
        u = gateway.Users(self.users_path).authenticate(f"Bearer {key}")
        self.assertEqual(u["regions"], [])
        self.assertEqual(self.run_cli("set-regions", "nobody", "CA")[0], 1)

    def test_bad_region_is_refused(self):
        code, _, err = self.run_cli("adduser", "x", "--region", "ca-very-long")
        self.assertEqual(code, 2)
        self.assertIn("region", err)
        code, _, err = self.run_cli("set-regions", "x", "12")
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()