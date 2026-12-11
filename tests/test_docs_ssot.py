"""Regression tests for the read-only documentation SSOT quality gate."""
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch

gate = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/check_docs_ssot.py"))


class SSOTGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root/"docs/releases").mkdir(parents=True)
        self.mapping = {
            "schema_version":1,
            "entries":[
                {"path":"docs/INDEX.md","kind":"index","domain":"Navigation","authority":[]},
                {"path":"docs/A.md","kind":"contract","domain":"Policy","authority":[]},
                {"path":"docs/B.md","kind":"guide","domain":"Usage","authority":["docs/A.md"]},
            ],
            "patterns":[], "facts":[], "private_roles":{},
        }
        self.write("docs/A.md","# Policy\n\n## Scope\n")
        self.write("docs/B.md","# Guide\n\n[Policy](A.md#scope)\n")
        self.write("pyproject.toml",'[project]\nversion="1.0.0"\n')
        self.write("src/forex_ai/__init__.py",'__version__ = "1.0.0"\n')
        self.write("dashboard/ui/package.json",'{"version":"1.0.0"}')
        self.write("dashboard/ui/package-lock.json",'{"version":"1.0.0"}')
        self.write("release_manifest.json",'{"version":"v1.0.0"}')
        self.write("owner_manifest.json",'{"release_tag":"v1.0.0","backend_release":"v1.0.0","monitor_release":"v1.0.0"}')
        for p in ("CI_CD","UPDATE_RUNBOOK","VERSION_CONTROL"):
            self.write("docs/"+p+".md","# "+p+"\n")
        self.docs=["docs/INDEX.md","docs/A.md","docs/B.md"]
        self.refresh()

    def write(self,path,content):
        p=self.root/path
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_text(content,encoding="utf-8")

    def refresh(self):
        self.write("docs/SSOT_MAP.json",json.dumps(self.mapping))
        self.write("docs/INDEX.md",gate["render_index"](self.mapping))

    def errors(self):
        with patch("subprocess.check_output",return_value=("\0".join(self.docs)+"\0").encode()):
            return gate["check"](self.root)[0]

    def test_valid(self):
        self.assertEqual(self.errors(),[])

    def test_unclassified(self):
        self.write("docs/C.MD","# New policy")
        self.docs.append("docs/C.MD")
        self.assertTrue(any("unclassified document" in e for e in self.errors()))

    def test_duplicate_canonical_domain(self):
        self.mapping["entries"][2].update(kind="contract",domain="Policy",authority=[])
        self.refresh()
        self.assertIn("duplicate canonical domain",self.errors())

    def test_missing_direct_authority(self):
        self.write("docs/B.md","# Guide\nA.md mentioned without a link")
        self.assertTrue(any("missing canonical reference" in e for e in self.errors()))

    def test_bad_heading_and_link(self):
        self.write("docs/B.md","# Guide\n[Policy](A.md#bad)\n[Missing](gone.md)")
        errors=self.errors()
        self.assertTrue(any("unknown heading" in e for e in errors))
        self.assertTrue(any("missing or out-of-root link" in e for e in errors))

    def test_index_drift(self):
        self.write("docs/INDEX.md","# stale index")
        self.assertIn("INDEX generated table differs from SSOT_MAP.json",self.errors())

    def test_version_drift(self):
        self.write("owner_manifest.json",'{"release_tag":"v1.0.1","backend_release":"v1.0.0","monitor_release":"v1.0.0"}')
        self.assertIn("version metadata drift",self.errors())

    def test_hardcoded_mutation_tag(self):
        self.write("docs/CI_CD.md","# CI\n```bash\ngit push origin v1.0.0\n```")
        self.assertTrue(any("hardcoded mutation version" in e for e in self.errors()))

    def test_private_duplicate_and_extra(self):
        roles={f"_private/{x}.md":"role" for x in ("DEVELOP_PLAN","TECH_DEBT","AUDIT","HANDOFF","NEXT_SESSION")}
        self.mapping["private_roles"]=roles
        for path in roles:self.write(path,"# control")
        self.write("_private/DEVELOP_PLAN.md","| WP0.1 | item |\n| WP0.1 | duplicate |\n")
        self.write("_private/TECH_DEBT.md","| F01 | item |\n| F01 | duplicate |\n")
        self.write("_private/extra.md","extra")
        errors=gate["check_private"](self.root,self.mapping)
        self.assertTrue(any("duplicate WP" in e for e in errors))
        self.assertTrue(any("duplicate finding" in e for e in errors))
        self.assertTrue(any("unexpected private entry" in e for e in errors))


if __name__ == "__main__":
    unittest.main()
