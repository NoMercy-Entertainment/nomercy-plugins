"""One bad source must not hold back the rest of the catalogue (plugins#5).

Two parts:
- build-index.py with one unreachable and one good source writes the good one's new version.
- catalogue.yml, read as GitHub runs it: on push and schedule a failed rebuild still reaches
  Publish, and the run still ends red so the bad source is seen. On a pull request a problem
  fails the run and nothing is published.

Run: python tools/test_catalogue.py   (needs PyYAML for the workflow part)
"""
from __future__ import annotations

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

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("build_index", HERE / "build-index.py")
bi = importlib.util.module_from_spec(spec)
sys.modules["build_index"] = bi
spec.loader.exec_module(bi)

PLUGIN_ID = "01HZX0000000000000000000AB"
SHA = "0" * 64


class BadSourceIsSkipped(unittest.TestCase):
    def test_good_source_still_lands_in_the_index(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        (tmp / "sources.json").write_text(json.dumps({"sources": [
            {"name": "down", "url": "https://down.example.test/index.json"},
            {"name": "good", "url": "https://good.example.test/index.json"},
        ]}), encoding="utf-8")
        (tmp / "index.json").write_text(json.dumps({"plugins": [{
            "id": PLUGIN_ID, "name": "Example", "versions": [
                {"version": "1.0.0", "downloadUrl": "https://good.example.test/1.0.0.zip", "checksum": SHA}]}]}),
            encoding="utf-8")
        good = {"plugins": [{"id": PLUGIN_ID, "name": "Example", "description": "d", "author": "a",
                             "versions": [{"version": "1.1.0", "downloadUrl": "https://good.example.test/1.1.0.zip",
                                           "checksum": SHA}]}]}

        def fetch(url):
            if "down" in url:
                raise urllib.error.URLError("unreachable")
            return good

        bi.SOURCES, bi.INDEX, bi.fetch = tmp / "sources.json", tmp / "index.json", fetch
        argv, sys.argv = sys.argv, ["build-index.py"]
        try:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = bi.main()
        finally:
            sys.argv = argv
        versions = [v["version"] for v in json.loads((tmp / "index.json").read_text())["plugins"][0]["versions"]]
        self.assertEqual(code, 1, "the bad source is still reported")
        self.assertEqual(versions, ["1.1.0", "1.0.0"])


SIG = "A" * 86 + "=="


def signed_plugin(**version_extra):
    version = {"version": "1.0.0", "downloadUrl": "https://good.example.test/1.0.0.zip", "checksum": SHA,
               "signature": SIG, "kid": "key-1", "capabilities": ["network"], **version_extra}
    return {"id": PLUGIN_ID, "name": "Example", "description": "d", "publisherId": "pub-1",
            "tier": "free", "versions": [version]}


class SignedVersions(unittest.TestCase):
    """Index versions carry the marketplace signature the server enforces (plugins#8)."""

    def problems(self, plugin, require=False):
        found: list[str] = []
        bi.check_plugin(plugin, "t", found, require_signatures=require)
        return found

    def test_a_complete_signed_version_is_fit(self):
        self.assertEqual(self.problems(signed_plugin()), [])

    def test_a_signature_without_its_key_id_is_refused(self):
        plugin = signed_plugin()
        del plugin["versions"][0]["kid"]
        self.assertTrue(any("kid" in p for p in self.problems(plugin)))

    def test_a_signature_without_publisher_or_tier_is_refused(self):
        for missing in ("publisherId", "tier"):
            plugin = signed_plugin()
            del plugin[missing]
            self.assertTrue(any(missing in p for p in self.problems(plugin)), missing)

    def test_a_signature_that_is_not_ed25519_sized_base64_is_refused(self):
        self.assertTrue(self.problems(signed_plugin(signature="not a signature")))

    def test_unsigned_is_fit_until_signatures_are_required(self):
        plugin = signed_plugin()
        for field in ("signature", "kid", "capabilities"):
            del plugin["versions"][0][field]
        self.assertEqual(self.problems(plugin), [])
        self.assertTrue(any("signature" in p for p in self.problems(plugin, require=True)))

    def test_a_later_signature_reaches_a_version_already_listed(self):
        index = {"plugins": [{"id": PLUGIN_ID, "name": "Example", "versions": [
            {"version": "1.0.0", "downloadUrl": "https://good.example.test/1.0.0.zip", "checksum": SHA}]}]}
        bi.merge(index, signed_plugin())
        entry = index["plugins"][0]
        self.assertEqual(entry["versions"][0]["signature"], SIG)
        self.assertEqual(entry["versions"][0]["kid"], "key-1")
        self.assertEqual((entry["publisherId"], entry["tier"]), ("pub-1", "free"))

    def test_the_committed_index_meets_the_signing_setting(self):
        root = HERE.parent
        required = json.loads((root / "sources.json").read_text(encoding="utf-8")).get("requireSignatures", False)
        index = json.loads((root / "index.json").read_text(encoding="utf-8"))
        for plugin in index["plugins"]:
            found: list[str] = []
            bi.check_plugin(plugin, "index.json", found, require_signatures=required)
            self.assertEqual(found, [])


class MarketplaceFields(unittest.TestCase):
    """tier is the media server's PluginTier enum (free, paid); the new fields survive a merge."""

    def test_a_tier_the_server_cannot_read_is_refused(self):
        found: list[str] = []
        plugin = signed_plugin()
        plugin["tier"] = "premium"
        self.assertFalse(bi.check_plugin(plugin, "t", found))
        self.assertTrue(any("tier" in p for p in found), found)

    def test_free_and_paid_are_fit(self):
        for tier in ("free", "paid"):
            plugin = signed_plugin()
            plugin["tier"] = tier
            found: list[str] = []
            self.assertTrue(bi.check_plugin(plugin, "t", found), found)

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
