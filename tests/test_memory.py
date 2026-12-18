import json, subprocess, sys, tempfile, unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
PY = [sys.executable, str(ROOT / "memory.py")]

def run(*args, expect=0):
    r = subprocess.run(PY + list(args), capture_output=True, text=True)
    assert r.returncode == expect, (args, r.stdout, r.stderr)
    return json.loads(r.stdout) if "--json" in args else r.stdout

class TestMemory(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        run("init", self.d, "--json")
    def test_init_idempotent_no_overwrite(self):
        out = run("init", self.d, "--json")
        self.assertEqual(out["created"], []); self.assertTrue(out["skipped_existing"])
        for f in ["MEMORY.md", "scenes/财务.md", "方法账本.md", "AGENTS-memory.md", ".memory.json"]:
            self.assertTrue((Path(self.d) / f).exists(), f)
    def test_add_search_route(self):
        run("add", self.d, "--scene", "财务", "--text", "云订阅续费到2027年1月", "--json")
        hits = run("search", self.d, "续费", "--json")["hits"]
        self.assertTrue(any("2027" in h["text"] for h in hits))
        self.assertEqual(run("route", self.d, "帮我查预算续费", "--json")["scenes"][0]["scene"], "财务")
    def test_correction_becomes_rule(self):
        run("add", self.d, "--scene", "产品", "--kind", "纠正", "--rule", "--text", "发版前先跑全量测试", "--json")
        self.assertIn("发版前先跑全量测试", (Path(self.d) / "MEMORY.md").read_text(encoding="utf-8"))
    def test_secret_refused_and_check_redacts(self):
        fake = "sk-" + "a" * 24
        out = run("add", self.d, "--scene", "产品", "--text", f"key {fake}", "--json", expect=1)
        self.assertFalse(out["ok"])
        (Path(self.d) / "scenes/产品.md").write_text(f"误入 {fake}\n", encoding="utf-8")
        chk = run("check", self.d, "--json", expect=1)
        self.assertEqual(len(chk["secrets"]), 1); self.assertNotIn(fake, json.dumps(chk))
    def test_unknown_scene_json_error(self):
        out = run("add", self.d, "--scene", "不存在", "--text", "x", "--json", expect=1)
        self.assertFalse(out["ok"])
    def test_stats(self):
        self.assertGreater(run("stats", self.d, "--json")["files"], 3)

if __name__ == "__main__":
    unittest.main()
