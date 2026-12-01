"""ingest_dir 的离线测试：用桩转换器验证分派、台账、计划草稿与退出码。

不依赖 pdf2md / html-md-toolkit 的真实实现，也不依赖 OCR 与网络。
"""

from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "ingest_dir.py"
sys.path.insert(0, str(SCRIPT.parent))
import ingest_dir  # noqa: E402

PDF_STUB = r'''
import argparse, json, os, sys
p = argparse.ArgumentParser()
p.add_argument("root")
p.add_argument("--force", action="store_true")
p.add_argument("--backend")
p.add_argument("--log")
p.add_argument("--strict", action="store_true")
a = p.parse_args()
counter = os.environ.get("STUB_COUNTER")
if counter:
    open(counter, "a", encoding="utf-8").write("pdf\n")
gate = os.environ.get("STUB_GATE", "pass")
fail_name = os.environ.get("STUB_FAIL_NAME", "")
rows = []
for dirpath, _, files in os.walk(a.root):
    for n in sorted(files):
        if not n.lower().endswith(".pdf"):
            continue
        path = os.path.join(dirpath, n)
        md = os.path.splitext(path)[0] + ".md"
        if os.path.exists(md) and not a.force and not a.strict:
            continue
        if fail_name and fail_name in n:
            rows.append({"pdf": path, "ok": False, "err": "stub: 转换失败"})
            continue
        with open(md, "w", encoding="utf-8") as fh:
            fh.write("# " + n + "\n\n" + "正文内容，用于占位。" * 20 + "\n")
        rows.append({"pdf": path, "ok": True, "md": md, "chars": 180,
                     "gate": {"state": gate, "reason": "stub 门禁", "chars": 180}})
if a.log:
    os.makedirs(os.path.dirname(os.path.abspath(a.log)), exist_ok=True)
    with open(a.log, "a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
sys.exit(0)
'''

HTML_STUB = r'''
import argparse, os, sys
p = argparse.ArgumentParser()
p.add_argument("path")
p.add_argument("--verify", action="store_true")
p.add_argument("--check-images", action="store_true")
p.add_argument("--overwrite", action="store_true")
a = p.parse_args()
counter = os.environ.get("STUB_COUNTER")
if counter:
    open(counter, "a", encoding="utf-8").write("html\n")
text = open(a.path, encoding="utf-8", errors="replace").read()
if "BROKEN" in text:
    print("stub: 解析失败", file=sys.stderr)
    sys.exit(1)
md = os.path.splitext(a.path)[0] + ".md"
if os.path.exists(md) and not a.overwrite:
    print("stub: 已存在 md，需要 --overwrite", file=sys.stderr)
    sys.exit(1)
with open(md, "w", encoding="utf-8") as fh:
    fh.write("# " + os.path.basename(a.path) + "\n\n" + "网页正文。" * 30 + "\n")
print('{"ok": true, "unmatched": 0}')
sys.exit(0)
'''


class IngestDirTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.src = self.root / "src"
        self.src.mkdir()
        self.pdf_dir = self.root / "pdf2md"
        self.pdf_dir.mkdir()
        (self.pdf_dir / "batch_convert.py").write_text(
            textwrap.dedent(PDF_STUB), encoding="utf-8")
        (self.pdf_dir / "fsutil.py").write_text("# helper\n", encoding="utf-8")
        self.html_dir = self.root / "html-md-toolkit"
        (self.html_dir / "脚本").mkdir(parents=True)
        (self.html_dir / "脚本" / "html_to_md.py").write_text(
            textwrap.dedent(HTML_STUB), encoding="utf-8")
        self.counter = self.root / "counter.txt"

        self._env_backup = {}
        os.environ["STUB_COUNTER"] = str(self.counter)

    def tearDown(self) -> None:
        os.environ.pop("STUB_COUNTER", None)
        os.environ.pop("STUB_GATE", None)
        os.environ.pop("STUB_FAIL_NAME", None)
        self.tmp.cleanup()

    # --- 辅助 ---

    def write(self, rel: str, content: str = "") -> Path:
        path = self.src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def run_main(self, *extra: str) -> tuple:
        argv = [str(self.src), "--pdf2md", str(self.pdf_dir),
                "--html2md", str(self.html_dir), *extra]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = ingest_dir.main(argv)
        return code, out.getvalue(), err.getvalue()

    def run_main_no_tools(self, *extra: str) -> tuple:
        argv = [str(self.src), *extra]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = ingest_dir.main(argv)
        return code, out.getvalue(), err.getvalue()

    def plan(self) -> dict:
        return json.loads((self.src / "plan.draft.json").read_text(encoding="utf-8"))

    def calls(self) -> list:
        if not self.counter.exists():
            return []
        return self.counter.read_text(encoding="utf-8").split()

    # --- 发现 ---

    def test_source_parses_with_python38_grammar(self) -> None:
        """README 承诺 Python 3.8+，这里守住语法下限。"""
        for path in (SCRIPT, Path(__file__).resolve()):
            with self.subTest(path=path.name):
                ast.parse(path.read_text(encoding="utf-8"), filename=str(path),
                          feature_version=(3, 8))

    def test_discover_classifies_and_skips_noise_dirs(self) -> None:
        self.write("a.pdf", "x")
        self.write("sub/b.html", "x")
        self.write("sub/c.htm", "x")
        self.write("sub/d.md", "x")
        self.write(".git/e.pdf", "x")
        self.write("assets/f.pdf", "x")
        self.write("07-附件/g.pdf", "x")
        kinds = [(item.kind, item.rel) for item in ingest_dir.discover(self.src)]
        self.assertEqual(kinds, [("pdf", "a.pdf"), ("html", "sub/b.html"),
                                 ("html", "sub/c.htm"), ("md", "sub/d.md")])

    def test_no_recursive_only_top_level(self) -> None:
        self.write("a.pdf", "x")
        self.write("deep/b.pdf", "x")
        items = ingest_dir.discover(self.src, recursive=False)
        self.assertEqual([item.rel for item in items], ["a.pdf"])

    # --- 预检 ---

    def test_check_writes_nothing(self) -> None:
        self.write("a.pdf", "x")
        self.write("b.html", "<p>正文</p>")
        code, out, _ = self.run_main("--check")
        self.assertEqual(code, 0)
        self.assertIn("预检模式，未写任何文件", out)
        self.assertFalse((self.src / "a.md").exists())
        self.assertFalse((self.src / ".ingest").exists())
        self.assertFalse((self.src / "plan.draft.json").exists())
        self.assertEqual(self.calls(), [])

    def test_check_reports_picture_page(self) -> None:
        self.write("p.html", '<script>var picture_page_info_list = [];</script>')
        code, out, _ = self.run_main("--check")
        self.assertEqual(code, 0)
        self.assertIn("图片型待人工：1 件", out)

    # --- 转换 ---

    def test_pdf_batch_converts_and_plans(self) -> None:
        self.write("a.pdf", "first pdf body")
        self.write("sub/b.pdf", "second pdf body")
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertTrue((self.src / "a.md").exists())
        self.assertTrue((self.src / "sub" / "b.md").exists())
        self.assertIn("转换 2", out)
        plan = self.plan()
        self.assertEqual(sorted(item["path"] for item in plan["items"]),
                         ["a.pdf", "sub/b.pdf"])
        self.assertEqual({item["topic"] for item in plan["items"]}, {"待分类"})
        self.assertEqual(plan["attention"], [])
        self.assertTrue((self.src / ".ingest" / "ingest.jsonl").exists())

    def test_html_converts_and_picture_page_is_manual(self) -> None:
        self.write("good.html", "<p>正文内容</p>")
        self.write("pic.html", '<script>picture_page_info_list</script>')
        code, out, _ = self.run_main()
        self.assertEqual(code, 1)
        self.assertTrue((self.src / "good.md").exists())
        plan = self.plan()
        self.assertEqual([item["path"] for item in plan["items"]], ["good.html"])
        self.assertEqual([row["path"] for row in plan["attention"]], ["pic.html"])
        self.assertEqual(plan["attention"][0]["status"], "manual")

    def test_existing_markdown_is_registered_only(self) -> None:
        self.write("note.md", "# 标题\n\n" + "已有正文。" * 30)
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        plan = self.plan()
        self.assertEqual([item["path"] for item in plan["items"]], ["note.md"])
        self.assertEqual(self.calls(), [])

    def test_duplicate_content_goes_to_skip(self) -> None:
        body = "# 同一篇\n\n" + "重复内容。" * 40
        self.write("one.md", body)
        self.write("two.md", body)
        code, _, _ = self.run_main()
        self.assertEqual(code, 0)
        plan = self.plan()
        self.assertEqual(len(plan["items"]), 1)
        self.assertEqual(len(plan["skip"]), 1)
        self.assertIn("内容相同", plan["skip"][0]["reason"])

    # --- 台账 ---

    def test_second_run_reuses_ledger(self) -> None:
        self.write("a.pdf", "x")
        self.assertEqual(self.run_main()[0], 0)
        self.assertEqual(self.calls(), ["pdf"])
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(self.calls(), ["pdf"])  # 没有再调转换器
        self.assertIn("跳过 1", out)

    def test_force_reconverts(self) -> None:
        self.write("a.pdf", "x")
        self.run_main()
        self.run_main("--force")
        self.assertEqual(self.calls(), ["pdf", "pdf"])

    def test_tool_change_invalidates_ledger(self) -> None:
        self.write("a.pdf", "x")
        self.run_main()
        (self.pdf_dir / "fsutil.py").write_text("# changed\n", encoding="utf-8")
        self.run_main()
        self.assertEqual(self.calls(), ["pdf", "pdf"])

    def test_plan_draft_not_overwritten_without_force(self) -> None:
        self.write("a.pdf", "x")
        self.run_main()
        draft = self.src / "plan.draft.json"
        original = draft.read_text(encoding="utf-8")
        draft.write_text(original.replace("待分类", "Java"), encoding="utf-8")
        self.run_main()
        self.assertTrue((self.src / "plan.draft.new.json").exists())
        self.assertIn("Java", draft.read_text(encoding="utf-8"))

    # --- 失败语义 ---

    def test_gate_fail_is_failure_and_persists(self) -> None:
        os.environ["STUB_GATE"] = "review"
        self.write("a.pdf", "x")
        code, _, _ = self.run_main()
        self.assertEqual(code, 1)
        plan = self.plan()
        self.assertEqual(plan["items"], [])
        self.assertEqual(plan["attention"][0]["status"], "gate-fail")
        code, out, _ = self.run_main()
        self.assertEqual(code, 1)
        self.assertEqual(self.calls(), ["pdf"])  # 保持原判，不反复重跑

    def test_html_failure_does_not_stop_others(self) -> None:
        self.write("bad.html", "<p>BROKEN</p>")
        self.write("good.html", "<p>正常</p>")
        code, _, _ = self.run_main()
        self.assertEqual(code, 1)
        self.assertTrue((self.src / "good.md").exists())
        plan = self.plan()
        self.assertEqual([item["path"] for item in plan["items"]], ["good.html"])
        self.assertEqual(plan["attention"][0]["path"], "bad.html")

    def test_pdf_item_failure_recorded(self) -> None:
        os.environ["STUB_FAIL_NAME"] = "bad"
        self.write("bad.pdf", "x")
        self.write("ok.pdf", "x")
        code, _, _ = self.run_main()
        self.assertEqual(code, 1)
        self.assertEqual([item["path"] for item in self.plan()["items"]], ["ok.pdf"])

    # --- 参数与路径 ---

    def test_missing_tool_argument_exits_2(self) -> None:
        self.write("a.pdf", "x")
        with self.assertRaises(SystemExit) as ctx:
            self.run_main_no_tools()
        self.assertEqual(ctx.exception.code, 2)

    def test_collision_exits_2(self) -> None:
        self.write("a.pdf", "x")
        self.write("a.html", "<p>正文</p>")
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("同名产物冲突", err)

    def test_empty_dir_exits_2(self) -> None:
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("没找到", err)

    def test_not_a_directory_exits_2(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = ingest_dir.main([str(self.root / "nope")])
        self.assertEqual(code, 2)

    # --- CLI ---

    def test_cli_subprocess_end_to_end(self) -> None:
        self.write("a.pdf", "x")
        self.write("b.html", "<p>正文</p>")
        env = dict(os.environ)
        env["STUB_COUNTER"] = str(self.counter)
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), str(self.src),
             "--pdf2md", str(self.pdf_dir), "--html2md", str(self.html_dir)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertTrue((self.src / "plan.draft.json").exists())
        self.assertTrue((self.src / "a.md").exists())
        self.assertTrue((self.src / "b.md").exists())


if __name__ == "__main__":
    unittest.main()
