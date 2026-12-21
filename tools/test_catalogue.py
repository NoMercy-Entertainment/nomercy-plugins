"""One bad source must not hold back the rest of the catalogue (plugins#5).

Two parts:
- build-index.py with one unreachable and one good source writes the good one's new version.
- catalogue.yml, read as GitHub runs it: on push and schedule a failed rebuild still reaches
  Publish, and the run still ends red so the bad source is seen. On a pull request a problem
  fails the run and nothing is published.

Run: python tools/test_catalogue.py   (needs PyYAML for the workflow part)
"""
from __future__ import annotations

import base64
import importlib.util
import io
import json
import pathlib
import re
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("build_index", HERE / "build-index.py")
bi = importlib.util.module_from_spec(spec)
sys.modules["build_index"] = bi
spec.loader.exec_module(bi)

PLUGIN_ID = "01HZX0000000000000000000AB"
SHA = "0" * 64


def new_key() -> tuple[Ed25519PrivateKey, str]:
    secret = Ed25519PrivateKey.generate()
    public = secret.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return secret, base64.b64encode(public).decode()


def sign(secret: Ed25519PrivateKey, content: bytes) -> str:
    return base64.b64encode(secret.sign(content)).decode()


SECRET, PUBLIC = new_key()
KEYS = {"key-1": PUBLIC}
PINNED = [{"kid": "key-1", "public_key": PUBLIC}]
SIGNED_SHA = "a" * 64
OLD_URL = "https://old.example.test"


def unsigned(number: str, checksum: str = SHA) -> dict:
    return {"version": number, "downloadUrl": f"{OLD_URL}/{number}.zip", "checksum": checksum}


def signed_plugin(secret: Ed25519PrivateKey = SECRET, kid: str = "key-1", number: str = "1.0.0", **version_extra):
    version = {"version": number, "downloadUrl": f"https://market.example.test/{number}.zip",
               "checksum": SIGNED_SHA, "kid": kid, "capabilities": ["network"]}
    plugin = {"id": PLUGIN_ID, "name": "Example", "description": "d", "publisherId": "pub-1",
              "tier": "free", "versions": [version]}
    version["signature"] = sign(secret, bi.signed_subject(plugin, version))
    version.update(version_extra)
    return plugin


def endorsed(kid: str, public: str, by_kid: str, by_secret: Ed25519PrivateKey) -> dict:
    key = {"kid": kid, "alg": "Ed25519", "public_key": public, "endorsed_by": by_kid}
    key["endorsement"] = sign(by_secret, bi.endorsed_content(key))
    return key


def revocation_list(secret: Ed25519PrivateKey, entries: list[dict]) -> str:
    issued, listed = "2026-12-21T00:00:00+00:00", json.dumps(entries)
    signature = {"alg": "Ed25519", "kid": "key-1", "value": sign(secret, (issued + listed).encode())}
    return f'{{"issued_at":"{issued}","entries":{listed},"refresh_by":"x","signature":{json.dumps(signature)}}}'


class SignedVersions(unittest.TestCase):
    """A version is listed only when the marketplace signature on it checks out (plugins#8)."""

    def problems(self, plugin):
        found: list[str] = []
        bi.check_plugin(plugin, "t", found, KEYS)
        return found

    def test_a_version_the_marketplace_signed_is_fit(self):
        self.assertEqual(self.problems(signed_plugin()), [])

    def test_a_version_changed_after_signing_is_refused(self):
        for field, value in (("checksum", "b" * 64), ("capabilities", ["network", "library.write"])):
            found = self.problems(signed_plugin(**{field: value}))
            self.assertTrue(any("does not check out" in problem for problem in found), field)
        for field, value in (("tier", "paid"), ("publisherId", "pub-2")):
            plugin = signed_plugin()
            plugin[field] = value
            self.assertTrue(any("does not check out" in problem for problem in self.problems(plugin)), field)

    def test_a_signature_from_a_key_the_catalogue_does_not_trust_is_refused(self):
        stranger, _ = new_key()
        unknown_kid = self.problems(signed_plugin(stranger, "key-9"))
        borrowed_kid = self.problems(signed_plugin(stranger))
        self.assertTrue(any("does not trust" in problem for problem in unknown_kid))
        self.assertTrue(any("does not check out" in problem for problem in borrowed_kid))

    def test_a_signature_without_what_it_covers_is_refused(self):
        for missing in ("kid", "checksum"):
            plugin = signed_plugin()
            del plugin["versions"][0][missing]
            self.assertTrue(any(missing in problem for problem in self.problems(plugin)), missing)
        for missing in ("publisherId", "tier"):
            plugin = signed_plugin()
            del plugin[missing]
            self.assertTrue(any(missing in problem for problem in self.problems(plugin)), missing)

    def test_an_unsigned_version_is_refused(self):
        plugin = signed_plugin()
        for field in ("signature", "kid", "capabilities"):
            del plugin["versions"][0][field]
        self.assertTrue(any("no signature" in problem for problem in self.problems(plugin)))

    def test_a_signed_version_replaces_the_unsigned_one_already_listed(self):
        index = {"plugins": [{"id": PLUGIN_ID, "name": "Example", "versions": [unsigned("1.0.0"), unsigned("0.9.0")]}]}
        bi.merge(index, signed_plugin())
        entry = index["plugins"][0]
        self.assertEqual([version["version"] for version in entry["versions"]], ["1.0.0", "0.9.0"])
        self.assertEqual(entry["versions"][0]["downloadUrl"], "https://market.example.test/1.0.0.zip")
        self.assertEqual(entry["versions"][0]["checksum"], SIGNED_SHA)
        self.assertEqual(entry["versions"][1], unsigned("0.9.0"), "the older unsigned entry stays as it was")
        self.assertEqual((entry["publisherId"], entry["tier"]), ("pub-1", "free"))

    def test_a_signed_version_the_marketplace_stopped_listing_leaves(self):
        index = {"plugins": [signed_plugin(number="1.0.0")]}
        bi.merge(index, signed_plugin(number="1.1.0"))
        self.assertEqual([version["version"] for version in index["plugins"][0]["versions"]], ["1.1.0"])

    def test_every_signed_version_in_the_committed_index_checks_out(self):
        root = HERE.parent
        pinned = json.loads((root / "trusted-keys.json").read_text(encoding="utf-8"))["keys"]
        keys = bi.trusted_keys(pinned, [])
        index = json.loads((root / "index.json").read_text(encoding="utf-8"))
        signed = 0
        for plugin in index["plugins"]:
            for version in plugin["versions"]:
                if not version.get("signature"):
                    continue
                found: list[str] = []
                self.assertTrue(bi.check_version(plugin, version, "index.json", keys, found), found)
                signed += 1
        self.assertGreater(signed, 0, "the committed index carries the marketplace's signed versions")


class TrustedKeys(unittest.TestCase):
    """The catalogue trusts the keys it pins, and a new one only on the word of a trusted one."""

    def test_a_pinned_key_is_trusted_and_its_value_is_never_replaced(self):
        _, other = new_key()
        published = [{"kid": "key-1", "alg": "Ed25519", "public_key": other}]
        self.assertEqual(bi.trusted_keys(PINNED, published), KEYS)

    def test_a_new_key_endorsed_by_a_trusted_key_is_trusted(self):
        _, fresh = new_key()
        keys = bi.trusted_keys(PINNED, [endorsed("key-2", fresh, "key-1", SECRET)])
        self.assertEqual(keys.get("key-2"), fresh)

    def test_a_new_key_nobody_trusted_endorsed_is_ignored(self):
        stranger, _ = new_key()
        _, fresh = new_key()
        published = [{"kid": "key-2", "alg": "Ed25519", "public_key": fresh},
                     endorsed("key-3", fresh, "key-1", stranger), endorsed("key-4", fresh, "key-9", stranger)]
        self.assertEqual(bi.trusted_keys(PINNED, published), KEYS)

    def test_a_revoked_key_is_not_trusted_and_endorses_nothing(self):
        _, fresh = new_key()
        published = [{"kid": "key-1", "alg": "Ed25519", "public_key": PUBLIC, "revoked": True},
                     endorsed("key-2", fresh, "key-1", SECRET)]
        self.assertEqual(bi.trusted_keys(PINNED, published), {})


class Revocations(unittest.TestCase):
    """What the marketplace revoked leaves the catalogue, signed or not (plugins#8)."""

    def after(self, entry):
        index = {"plugins": [{"id": PLUGIN_ID, "name": "Example",
                              "versions": [unsigned("1.1.0", SIGNED_SHA), unsigned("1.0.0")]}]}
        bi.withdraw(index, bi.revoked_entries(revocation_list(SECRET, [entry]), KEYS))
        return [version["version"] for plugin in index["plugins"] for version in plugin["versions"]]

    def test_a_revoked_version_leaves(self):
        self.assertEqual(self.after({"listing_id": PLUGIN_ID, "version": "1.0", "sha256": None}), ["1.1.0"])

    def test_a_revoked_package_leaves_by_its_hash(self):
        self.assertEqual(self.after({"listing_id": PLUGIN_ID, "version": "1.0.0", "sha256": SIGNED_SHA}), ["1.0.0"])

    def test_a_revoked_listing_leaves_whole(self):
        self.assertEqual(self.after({"listing_id": PLUGIN_ID, "version": None, "sha256": None}), [])

    def test_another_listing_is_untouched(self):
        other = {"listing_id": "01HZX0000000000000000000ZZ", "version": None, "sha256": None}
        self.assertEqual(self.after(other), ["1.1.0", "1.0.0"])

    def test_a_list_whose_signature_does_not_check_out_is_refused(self):
        stranger, _ = new_key()
        with self.assertRaises(ValueError):
            bi.revoked_entries(revocation_list(stranger, []), KEYS)
        with self.assertRaises(ValueError):
            bi.revoked_entries(revocation_list(SECRET, []).replace("[]", '[{"listing_id":"x"}]'), KEYS)


class Rebuild(unittest.TestCase):
    """The whole run with the network replaced: what a rebuild writes, and when it writes nothing."""

    def rebuild(self, source, keys_document=None, revocations=None, listed=None):
        tmp = pathlib.Path(tempfile.mkdtemp())
        (tmp / "sources.json").write_text(json.dumps({
            "keys": "https://market.example.test/keys.json",
            "revocations": "https://market.example.test/revocations.json",
            "sources": [{"name": "market", "url": "https://market.example.test/index.json"}]}), encoding="utf-8")
        (tmp / "trusted-keys.json").write_text(json.dumps({"keys": PINNED}), encoding="utf-8")
        (tmp / "index.json").write_text(json.dumps(listed or {"plugins": []}), encoding="utf-8")
        documents = {"index.json": source, "keys.json": keys_document or {"keys": []},
                     "revocations.json": revocations or revocation_list(SECRET, [])}

        def fetch_text(url):
            document = documents[url.rsplit("/", 1)[1]]
            if isinstance(document, Exception):
                raise document
            return document if isinstance(document, str) else json.dumps(document)

        bi.SOURCES, bi.INDEX, bi.TRUSTED = tmp / "sources.json", tmp / "index.json", tmp / "trusted-keys.json"
        bi.fetch_text = fetch_text
        argv, sys.argv = sys.argv, ["build-index.py"]
        try:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = bi.main()
        finally:
            sys.argv = argv
        written = json.loads((tmp / "index.json").read_text(encoding="utf-8"))
        return code, [(version["version"], bool(version.get("signature")))
                      for plugin in written["plugins"] for version in plugin["versions"]]

    def test_the_marketplace_versions_land_signed(self):
        self.assertEqual(self.rebuild({"plugins": [signed_plugin()]}), (0, [("1.0.0", True)]))

    def test_a_bad_version_is_left_out_and_the_good_one_still_lands(self):
        source = signed_plugin()
        source["versions"].append({**signed_plugin(number="1.1.0")["versions"][0], "checksum": "b" * 64})
        self.assertEqual(self.rebuild({"plugins": [source]}), (1, [("1.0.0", True)]))

    def test_a_listing_the_marketplace_no_longer_offers_keeps_only_its_unsigned_versions(self):
        listed = signed_plugin()
        listed["versions"].append(unsigned("0.9.0"))
        self.assertEqual(self.rebuild({"plugins": []}, listed={"plugins": [listed]}), (0, [("0.9.0", False)]))

    def test_a_source_that_cannot_be_read_leaves_the_catalogue_as_it_is(self):
        down = urllib.error.URLError("unreachable")
        self.assertEqual(self.rebuild(down, listed={"plugins": [signed_plugin()]}), (1, [("1.0.0", True)]))

    def test_nothing_is_written_when_the_keys_or_the_revocations_cannot_be_trusted(self):
        down = urllib.error.URLError("unreachable")
        forged = revocation_list(new_key()[0], [])
        for broken in ({"keys_document": down}, {"revocations": down}, {"revocations": forged}):
            result = self.rebuild({"plugins": [signed_plugin(number="1.1.0")]},
                                  listed={"plugins": [signed_plugin()]}, **broken)
            self.assertEqual(result, (1, [("1.0.0", True)]), list(broken))

    def test_a_revoked_version_is_removed_by_the_rebuild(self):
        listed = {"plugins": [{"id": PLUGIN_ID, "name": "Example", "versions": [unsigned("0.9.0")]}]}
        revoked = revocation_list(SECRET, [{"listing_id": PLUGIN_ID, "version": "0.9.0", "sha256": None}])
        result = self.rebuild({"plugins": [signed_plugin()]}, revocations=revoked, listed=listed)
        self.assertEqual(result, (0, [("1.0.0", True)]))


class MarketplaceFields(unittest.TestCase):
    """tier is the media server's PluginTier enum (free, paid); the new fields survive a merge."""

    def test_a_tier_the_server_cannot_read_is_refused(self):
        found: list[str] = []
        plugin = signed_plugin()
        plugin["tier"] = "premium"
        self.assertFalse(bi.check_listing(plugin, "t", found))
        self.assertTrue(any("tier" in p for p in found), found)

    def test_free_and_paid_are_fit(self):
        for tier in ("free", "paid"):
            plugin = signed_plugin()
            plugin["tier"] = tier
            found: list[str] = []
            self.assertTrue(bi.check_listing(plugin, "t", found), found)

    def test_marketplace_fields_reach_a_plugin_already_listed(self):
        index = {"plugins": [signed_plugin()]}
        incoming = signed_plugin()
        incoming.update({"publisherName": "Pub", "price": {"amount": 4.99, "currency": "EUR"},
                         "homepage": "https://example.test", "supportUrl": "https://example.test/help",
                         "screenshots": ["https://example.test/a.png"], "categories": ["Music"],
                         "license": "MIT"})
        bi.merge(index, incoming)
        for field in ("publisherName", "price", "homepage", "supportUrl", "screenshots", "categories", "license"):
            self.assertEqual(index["plugins"][0].get(field), incoming[field], field)


class WorkflowRunsTheValidator(unittest.TestCase):
    def test_the_workflow_runs_the_node_tests_and_the_validator(self):
        import yaml
        wf = yaml.safe_load((HERE.parent / ".github/workflows/catalogue.yml").read_text(encoding="utf-8"))
        text = "\n".join(str(step.get("run", "")) for step in wf["jobs"]["catalogue"]["steps"])
        self.assertIn("validate-index.test.mjs", text)
        self.assertIn("tools/validate-index.mjs", text)

    def test_the_workflow_installs_what_verifies_a_signature(self):
        import yaml
        wf = yaml.safe_load((HERE.parent / ".github/workflows/catalogue.yml").read_text(encoding="utf-8"))
        text = "\n".join(str(step.get("run", "")) for step in wf["jobs"]["catalogue"]["steps"])
        self.assertRegex(text, r"pip install[^\n]*cryptography==\d")


def run_job(event: str, rebuild_exit: int):
    """Which steps run, and how the job ends, for the real catalogue.yml (GitHub's rules)."""
    import yaml
    wf = yaml.safe_load((HERE.parent / ".github/workflows/catalogue.yml").read_text(encoding="utf-8"))
    steps = wf["jobs"]["catalogue"]["steps"]
    outcomes: dict[str, str] = {}
    ran: list[str] = []
    job_failed = False
    for step in steps:
        cond = str(step.get("if", "success()"))
        expr = cond.replace("github.event_name", repr(event)).replace("&&", " and ").replace("||", " or ")
        expr = re.sub(r"steps\.([\w-]+)\.outcome", lambda m: repr(outcomes.get(m.group(1), "")), expr)
        expr = expr.replace("success()", repr(not job_failed)).replace("failure()", repr(job_failed))
        expr = expr.replace("always()", "True").replace("!=", "!= ").replace("!", " not ").replace("not =", "!=")
        if "success()" not in cond and "always()" not in cond and "failure()" not in cond and job_failed:
            run = False
        else:
            run = eval(expr, {}, {})
        if not run:
            continue
        name = step.get("name", step.get("uses", "?"))
        ran.append(name)
        script = step.get("run", "")
        failed = (("build-index.py" in script) and rebuild_exit != 0) or bool(re.search(r"(^|\n)\s*exit 1\s*$", script))
        if step.get("id"):
            outcomes[step["id"]] = "failure" if failed else "success"
        if failed and not step.get("continue-on-error"):
            job_failed = True
    return ran, job_failed


class WorkflowPublishesPastABadSource(unittest.TestCase):
    def test_push_with_a_bad_source_publishes_and_ends_red(self):
        for event in ("push", "schedule"):
            ran, failed = run_job(event, rebuild_exit=1)
            self.assertIn("Publish", ran, event)
            self.assertTrue(failed, f"{event}: the bad source must still turn the run red")

    def test_push_with_clean_sources_publishes_and_ends_green(self):
        ran, failed = run_job("push", rebuild_exit=0)
        self.assertIn("Publish", ran)
        self.assertFalse(failed)

    def test_pull_request_with_a_problem_fails_and_publishes_nothing(self):
        ran, failed = run_job("pull_request", rebuild_exit=1)
        self.assertNotIn("Publish", ran)
        self.assertTrue(failed)


if __name__ == "__main__":
    unittest.main()
