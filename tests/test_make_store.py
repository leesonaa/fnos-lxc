import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import make_store  # noqa: E402


class StripTests(unittest.TestCase):
    def test_block_and_store_line(self):
        src = "a\n#@full-begin\nb\n#@full-end\n    #@store c = 1\nd\n"
        self.assertEqual(make_store.strip_text(src), "a\n    c = 1\nd\n")

    def test_js_and_html_comment_syntax(self):
        src = "x\n<!--@full-begin-->\n<p>f</p>\n<!--@full-end-->\n  //@store y()\n"
        self.assertEqual(make_store.strip_text(src), "x\n  y()\n")

    def test_unbalanced_markers_fail(self):
        for bad in ("#@full-begin\nx\n", "x\n#@full-end\n", "#@full-begin\n#@full-begin\n#@full-end\n"):
            with self.assertRaises(SystemExit):
                make_store.strip_text(bad)

    def test_real_tree_builds_clean(self):
        with tempfile.TemporaryDirectory() as t:
            dst = Path(t) / "store"
            make_store.build(ROOT, dst)
            main = (dst / "app/server/main.py").read_text(encoding="utf-8")
            compile(main, "main.py", "exec")
            self.assertFalse((dst / "app/server/updater.py").exists())
            self.assertFalse((dst / "app/server/hostterm.rc").exists())
            self.assertNotIn("HOST_TERM", main)
            self.assertNotIn("/api/update", main)
            self.assertNotIn("upd-card", (dst / "app/ui/index.html").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
