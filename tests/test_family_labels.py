#!/usr/bin/env python3.12
"""Family labels — the [family_labels] config table and what both listings
carry because of it. Unit tests only (the HTTP side is GatewayLiveTests'
test_family_labels_are_carried_with_the_id_as_fallback in test_gateway.py).

    /usr/bin/python3.12 -m unittest tests.test_family_labels -v
"""
import shutil
import tempfile
import unittest
from pathlib import Path

import sys
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import gateway  # noqa: E402

MACHINE = """
[[machine]]
name = "m"
  [[machine.upstream]]
  model = "*"
  url = "http://x/v1"
"""


class Machine:
    """What ModelRef/AnyFamily read off a machine: the usage-log name and the
    display name responses carry."""
    name = "m"
    display = "M-1"


class FamilyLabelConfigTests(unittest.TestCase):
    def load(self, table):
        d = Path(tempfile.mkdtemp(prefix="rgw-famlabels-"))
        self.addCleanup(shutil.rmtree, d, True)
        p = d / "gateway.toml"
        p.write_text((table or "") + MACHINE)
        return gateway.load_config(p)

    def test_no_table_means_no_labels(self):
        cfg = self.load("")
        self.assertEqual(cfg.family_labels, {})
        self.assertIsNone(cfg.family_label("qwen4-unc-v6"))

    def test_a_configured_label_comes_back(self):
        cfg = self.load('\n[family_labels]\n"qwen4-unc-v6" = "Qwen4 uncensored"\n')
        self.assertEqual(cfg.family_label("qwen4-unc-v6"), "Qwen4 uncensored")
        self.assertIsNone(cfg.family_label("some-other-family"))

    def test_a_blank_value_is_dropped_not_stored(self):
        cfg = self.load('\n[family_labels]\n"fam" = "   "\n')
        self.assertEqual(cfg.family_labels, {})

    def test_a_bad_value_is_refused_at_load(self):
        for value in ('5\n', '"' + "x" * 61 + '"\n', '"tab\there"\n', 'true\n'):
            with self.assertRaises((ValueError, TypeError), msg=value):
                self.load(f'\n[family_labels]\n"fam" = {value}')

    def test_a_bad_key_is_refused_at_load(self):
        for key in ('"a/b"', '""', '"  "'):
            with self.assertRaises(ValueError, msg=key):
                self.load(f'\n[family_labels]\n{key} = "x"\n')

    def test_a_table_that_is_not_a_table_is_refused(self):
        d = Path(tempfile.mkdtemp(prefix="rgw-famlabels2-"))
        self.addCleanup(shutil.rmtree, d, True)
        with self.assertRaises(ValueError):
            gateway.Config({"machine": [{"name": "m",
                                          "upstream": [{"model": "*", "url": "http://x"}]}],
                            "family_labels": ["qwen4-unc-v6"]}, d / "gateway.toml")


class FamilyLabelListingTests(unittest.TestCase):
    """What the two describe()s carry: the configured label, else the family
    id — never a member's label, and never nothing."""

    def test_an_any_family_carries_its_label_or_falls_back_to_the_id(self):
        members = [(Machine(), {"id": "unc", "label": "Uncensored (mock)", "state": "active"})]
        labelled = gateway.AnyFamily("qwen4-unc-v6", members, label="Qwen4 uncensored")
        d = labelled.describe()
        self.assertEqual(d["label"], "Qwen4 uncensored")
        self.assertEqual(d["id"], "any/qwen4-unc-v6")
        self.assertEqual(d["family"], "qwen4-unc-v6")
        # the member's own label stays with the member, not the family
        self.assertEqual(d["members"][0]["label"], "Uncensored (mock)")

        plain = gateway.AnyFamily("qwen4-vl", members).describe()
        self.assertEqual(plain["label"], "qwen4-vl")

    def test_a_family_ref_shows_the_family_not_a_member(self):
        entry = {"id": "unc", "label": "Uncensored (mock)", "state": "inactive"}
        ref = gateway.ModelRef(Machine(), "M-1/qwen4-unc-v6", entry, None,
                               family="qwen4-unc-v6", model="qwen4-unc-v6",
                               family_label="Qwen4 uncensored")
        self.assertEqual(ref.describe()["label"], "Qwen4 uncensored")

        # unlabelled: the family id, even though the member entry has a label
        ref2 = gateway.ModelRef(Machine(), "M-1/qwen4-vl",
                                {"id": "sees", "label": "Vision model A (mock)"}, None,
                                family="qwen4-vl", model="qwen4-vl")
        self.assertEqual(ref2.describe()["label"], "qwen4-vl")

        # a plain model ref is untouched: the catalogue's label, else its id
        ref3 = gateway.ModelRef(Machine(), "M-1/strata",
                                {"id": "strata", "label": "Strata (mock)"}, None)
        self.assertEqual(ref3.describe()["label"], "Strata (mock)")
        ref4 = gateway.ModelRef(Machine(), "M-1/strata", {"id": "strata"}, None)
        self.assertEqual(ref4.describe()["label"], "strata")


if __name__ == "__main__":
    unittest.main()