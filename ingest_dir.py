#!/usr/bin/env python3
"""ingest_dir - 混合格式语料目录的转换编排器。

只做调度，不做转换：

    .pdf        -> 整批调用 pdf2md 的 batch_convert.py（产物落在 PDF 旁）
    .html/.htm  -> 逐个调用 html-md-toolkit 的 html_to_md.py（产物落在 HTML 旁）
    .md         -> 只登记，不动

转换器负责内容，note-vault-pipeline 的 migrate.py 负责落位、frontmatter 与附件。
本工具刻意不生成 frontmatter、不搬文件、不改链接——那三件事重复做一定会打架；
转换器自带的元数据（html2md 的 title/author/source）原样保留，migrate 会把它们
转成正文的「> 来源 / > 作者」再重写四字段头。

产物（都在 <SRC> 下）：
    .ingest/ingest.jsonl    逐件台账（幂等依据：sha256 + 工具指纹 + 产物）
    .ingest/pdf2md.jsonl    pdf2md 自己的逐件日志（gate/chars/backend）
    plan.draft.json         给 migrate.py 的计划草稿（topic 留「待分类」待人工）

用法：
    python ingest_dir.py <SRC> --pdf2md <pdf2md 目录> --html2md <html-md-toolkit 目录>
    python ingest_dir.py <SRC> --check --pdf2md ... --html2md ...
    python ingest_dir.py <SRC> --pdf2md ... --force

退出码：0 全部就绪；1 有失败/门禁不过/需人工；2 参数或路径问题。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

# 通用噪声目录：版本库、编辑器、依赖、缓存，默认不当语料
SKIP_DIRS = {
    ".git", ".obsidian", ".trash", ".ingest", ".venv", "venv", "__pycache__",
    "node_modules", "site-packages",
}
# 知识库自身的附件区：默认跳过，避免把图片桶里的源文件当新语料；
# 需要时用 --include-dir 重新纳入，预检也会把命中的目录列出来。
VAULT_SKIP_DIRS = {"99-assets", "07-附件", "assets"}
DEFAULT_SKIP_DIRS = SKIP_DIRS | VAULT_SKIP_DIRS

KIND_BY_SUFFIX = {
    ".pdf": "pdf",
    ".html": "html",
    ".htm": "html",
    ".md": "md",
    ".markdown": "md",
}

PICTURE_PAGE_MARK = "picture_page_info_list"
MIN_CHARS = 100
PENDING_TOPIC = "待分类"


@dataclass
class Item:
    kind: str
    path: Path
    rel: str
    target: Path
    _sha: Optional[str] = None
    _sha_done: bool = False

    @property
    def sha256(self) -> Optional[str]:
        # None = 读不出来：不能和另一个失败文件互相「去重」，也不能命中台账
        if not self._sha_done:
            self._sha = sha256_file(self.path)
            self._sha_done = True
        return self._sha


@dataclass
class Result:
    item: Item
    status: str  # ok / skipped / gate-fail / failed / manual
    reason: str = ""
    gate: str = ""
    chars: int = 0
    sec: float = 0.0


# --- 基础工具 ---

def _relax_output_encoding() -> None:
    """管道/重定向统一 UTF-8，终端保留原编码只做替换，避免中文路径打断整批。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is None:
                continue
            if not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
            else:
                stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def sha256_file(path: Path) -> Optional[str]:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(262144)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def visible_chars(path: Path) -> int:
    """正文可见字符数：跳过 frontmatter，去掉所有空白，口径对齐 pdf2md 的 100 字符门禁。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            text = text[end + 4:]
    return len(re.sub(r"\s+", "", text))


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(str(tmp), str(path))


def _decode(data: bytes) -> str:
    for encoding in ("utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def run_cmd(cmd: list, cwd: Optional[Path] = None,
            timeout: Optional[float] = None) -> tuple:
    """返回 (returncode, stdout, stderr)；起不来时 returncode=None；超时杀掉子进程记 124。"""
    try:
        proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout)
    except OSError as exc:
        return None, "", str(exc)
    except subprocess.TimeoutExpired:
        return 124, "", "转换器超时（%d 秒），进程已终止" % int(timeout)
    return proc.returncode, _decode(proc.stdout), _decode(proc.stderr)


def _tail(text: str, lines: int = 3, limit: int = 200) -> str:
    rows = [row.strip() for row in (text or "").splitlines() if row.strip()]
    return " | ".join(rows[-lines:])[:limit]


# --- 发现与预检 ---

def discover(src: Path, recursive: bool = True, skip=None) -> list:
    skip = DEFAULT_SKIP_DIRS if skip is None else skip
    items = []
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = sorted(
            name for name in dirnames
            if name.lower() not in skip and not name.startswith(".")
        )
        if not recursive:
            dirnames[:] = []
        for name in sorted(filenames):
            if name.startswith("~$") or name.startswith("."):
                continue
            kind = KIND_BY_SUFFIX.get(Path(name).suffix.lower())
            if not kind:
                continue
            path = Path(dirpath) / name
            items.append(Item(kind, path, path.relative_to(src).as_posix(),
                              path.with_suffix(".md")))

    # 转换产物会和源文件并排存在（a.pdf -> a.md）：那个 md 是产物，不是新语料。
    # 不排掉的话，第二次运行会把它当成独立笔记，还会和 a.pdf 撞同一个目标。
    produced = {os.path.normcase(str(item.target.resolve()))
                for item in items if item.kind in {"pdf", "html"}}
    return [item for item in items
            if not (item.kind == "md"
                    and os.path.normcase(str(item.path.resolve())) in produced)]


def find_skipped_dirs(src: Path, skip) -> list:
    """预检用：列出被默认规则挡掉的附件区目录（只报知识库附件类，不报 .git 这类噪声）。"""
    hits = []
    for dirpath, dirnames, _ in os.walk(src):
        keep = []
        for name in dirnames:
            lowered = name.lower()
            if lowered in skip:
                if lowered in VAULT_SKIP_DIRS:
                    hits.append((Path(dirpath) / name).relative_to(src).as_posix())
                continue
            if not name.startswith("."):
                keep.append(name)
        dirnames[:] = keep
    return hits


def find_entry(root: Path, name: str) -> Optional[Path]:
    """在工具目录里找入口脚本，兼容 html-md-toolkit 的中文 `脚本/` 布局。"""
    for sub in ("", "脚本", "scripts", "bin", "src", "tools"):
        candidate = root / sub / name if sub else root / name
        if candidate.is_file():
            return candidate
    return None


def tool_root(entry: Path) -> Path:
    if entry.parent.name in {"脚本", "scripts", "bin", "src", "tools"}:
        return entry.parent.parent
    return entry.parent


def tool_stamp(entry: Path) -> str:
    """工具指纹：工具目录内所有源码的 sha256，用来判断「转换器换过没有」。

    不读 mtime——git checkout 改 mtime 不会让台账失效，只有代码真的变了才重跑。
    """
    digest = hashlib.sha256()
    root = tool_root(entry)
    try:
        paths = sorted(root.rglob("*.py"))
    except OSError:
        return "unknown"
    for path in paths:
        if {"tests", "test", "__pycache__", ".git",
                ".venv", "venv", "site-packages"} & set(path.parts):
            continue
        if path.name.startswith("test_"):
            continue
        try:
            digest.update(path.relative_to(root).as_posix().encode("utf-8"))
            digest.update(path.read_bytes())
        except OSError:
            continue
    return digest.hexdigest()[:16]


def python_ok(exe: str) -> bool:
    if os.sep in exe or "/" in exe:
        return Path(exe).is_file()
    return shutil.which(exe) is not None


def find_collisions(items: list) -> list:
    """同一目录里 a.pdf 与 a.html 会撞同一个 a.md；Windows 下大小写也算撞。

    只有会真正产出文件的 pdf/html 条目参与判定：md 条目只登记不写盘，
    a.md 与 a.markdown 并存不构成任何覆盖，不该把整批拦死。
    """
    groups = {}
    for item in items:
        if item.kind == "md":
            continue
        key = os.path.normcase(str(item.target.resolve()))
        groups.setdefault(key, []).append(item)
    return [group for group in groups.values() if len(group) > 1]


def is_picture_page(path: Path) -> bool:
    """图片型公众号文章正文是 JS 注入的长图，静态转换拿不到，得走分支 B 人工转录。"""
    try:
        with path.open("rb") as fh:
            head = fh.read(524288)
    except OSError:
        return False
    return PICTURE_PAGE_MARK.encode("ascii") in head


# --- 台账 ---

def ledger_path(src: Path, override: Optional[Path]) -> Path:
    return override if override else src / ".ingest" / "ingest.jsonl"


def load_ledger(path: Path) -> dict:
    latest = {}
    if not path.exists():
        return latest
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return latest
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        rel = row.get("src")
        if rel:
            latest[rel] = row
    return latest


def append_ledger(path: Path, rows: list) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def ledger_row(item: Item, result: Result, stamp: str) -> dict:
    return {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "src": item.rel,
        "kind": item.kind,
        "sha256": item.sha256,
        "tool": stamp,
        "status": result.status,
        "out": item.target.name if item.target.exists() else "",
        "chars": result.chars,
        "sec": round(result.sec, 2),
        "reason": result.reason,
    }


def can_reuse(record: dict, item: Item, stamp: str) -> Optional[str]:
    """台账命中返回状态（ok / gate-fail），否则 None 表示要重跑。"""
    if not record or record.get("tool") != stamp:
        return None
    if item.sha256 is None or record.get("sha256") != item.sha256:
        return None
    status = record.get("status")
    if status == "ok" and item.target.exists():
        return "ok"
    if status == "gate-fail":
        return "gate-fail"
    return None


# --- 转换 ---

def parse_jsonl_since(path: Path, offset: int) -> list:
    rows = []
    if not path.exists():
        return rows
    try:
        with path.open("rb") as fh:
            fh.seek(offset)
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    rows.append(json.loads(raw.decode("utf-8", errors="replace")))
                except ValueError:
                    continue
    except OSError:
        return rows
    return rows


def convert_pdf_batch(pending: list, ctx: dict) -> list:
    """PDF 整批一次跑：页级 OCR 引擎启动要 2–3 秒，逐件调会把批次拖成小时级。"""
    log_path = ctx["pdf_log"]
    before = log_path.stat().st_size if log_path.exists() else 0
    log_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = [ctx["pdf_python"], str(ctx["pdf_entry"]), str(ctx["src"]),
           "--backend", ctx["backend"], "--log", str(log_path)]
    if ctx["force"]:
        cmd.append("--force")
    started = time.time()
    timeout = ctx["convert_timeout"]
    # 整批一次的调用没法按单件计超时，给每件一个预算，整体取 len(pending) 倍
    batch_timeout = timeout * max(1, len(pending)) if timeout > 0 else None
    rc, out, err = run_cmd(cmd, ctx["pdf_entry"].parent, timeout=batch_timeout)
    rows = parse_jsonl_since(log_path, before)
    if rc is None:
        # 子进程根本没起来：不能把「已有产物」当成成功收养，否则坏工具会被静默掩盖
        return [Result(item, "failed", "无法启动 pdf2md：%s" % err,
                       sec=time.time() - started) for item in pending]
    if rc != 0 and not rows:
        return [Result(item, "failed", _tail(err or out) or "pdf2md 退出码 %s" % rc,
                       sec=time.time() - started) for item in pending]
    by_pdf = {}
    for row in rows:
        pdf = row.get("pdf")
        if pdf:
            path = Path(pdf)
            if not path.is_absolute():
                # 相对路径按源目录解析：子进程的 cwd 是转换器的目录，
                # 用 abspath 会按本进程的 cwd 解错，导致整批误报「未产出」
                path = ctx["src"] / path
            by_pdf[os.path.normcase(str(path))] = row

    results = []
    for item in pending:
        row = by_pdf.get(os.path.normcase(str(item.path)))
        if row is None:
            chars = visible_chars(item.target) if item.target.exists() else 0
            if chars >= MIN_CHARS:
                # 已有产物且过长度门禁：收养为 ok，否则每次运行都要整批再调一遍 pdf2md
                results.append(Result(item, "ok", "已有产物（未重转，按长度门禁收养）",
                                      chars=chars, sec=time.time() - started))
            else:
                results.append(Result(item, "failed",
                                      _tail(err or out) or "转换器未产出",
                                      sec=time.time() - started))
            continue
        gate = row.get("gate") or {}
        state = gate.get("state") or ""
        chars = int(row.get("chars") or 0)
        if not row.get("ok"):
            results.append(Result(item, "failed",
                                  str(row.get("err") or gate.get("reason") or "转换失败")[:200],
                                  gate=state, chars=chars, sec=time.time() - started))
        elif state and state != "pass":
            results.append(Result(item, "gate-fail",
                                  str(gate.get("reason") or "")[:200],
                                  gate=state, chars=chars, sec=time.time() - started))
        else:
            results.append(Result(item, "ok", "", gate=state, chars=chars,
                                  sec=time.time() - started))
    return results


def convert_html_one(item: Item, ctx: dict) -> Result:
    if is_picture_page(item.path):
        return Result(item, "manual", "图片型图文消息：需走 wechat_picture_page.py + 逐张读图转录")

    target = item.target
    if target.exists() and not ctx["force"] and item.rel not in ctx["known"]:
        # 同名 md 可能是手写笔记：没有台账记录就不覆盖，避免把非产物当产物重写
        return Result(item, "manual",
                      "同名 md 已存在但台账无记录，未覆盖；确认是转换产物后加 --force")
    cmd = [ctx["html_python"], str(ctx["html_entry"]), str(item.path),
           "--verify", "--check-images"]
    if ctx["force"] or target.exists():
        cmd.append("--overwrite")
    started = time.time()
    timeout = ctx["convert_timeout"]
    rc, out, err = run_cmd(cmd, ctx["html_entry"].parent,
                           timeout=timeout if timeout > 0 else None)
    sec = time.time() - started

    if rc is None:
        return Result(item, "failed", "无法启动转换器：%s" % err, sec=sec)
    if rc != 0:
        return Result(item, "failed", _tail(err or out) or "退出码 %s" % rc, sec=sec)
    if not target.exists():
        return Result(item, "failed", "未生成 md", sec=sec)
    chars = visible_chars(target)
    if chars < MIN_CHARS:
        return Result(item, "failed", "正文过短（%d 字符）" % chars, chars=chars, sec=sec)
    return Result(item, "ok", "", chars=chars, sec=sec)


# --- 计划草稿 ---

def build_plan(src: Path, results: list, stamp_pdf: str, stamp_html: str) -> dict:
    items = []
    skip = []
    attention = []
    seen = {}

    for result in results:
        item = result.item
        if result.status in {"ok", "skipped"}:
            sha = item.sha256
            if sha is not None:
                first = seen.get(sha)
                if first is not None:
                    skip.append({"path": item.rel,
                                 "reason": "与 %s 内容相同（sha256 前 12 位 %s）"
                                           % (first.rel, sha[:12])})
                    continue
                seen[sha] = item
            items.append({"path": item.rel, "kind": "clipping",
                          "topic": PENDING_TOPIC, "title": item.path.stem})
            continue
        skip.append({"path": item.rel, "reason": result.reason or result.status})
        attention.append({"path": item.rel, "status": result.status,
                          "reason": result.reason})

    return {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": str(src),
        "tools": {"pdf2md": stamp_pdf, "html2md": stamp_html},
        "items": items,
        "skip": skip,
        "attention": attention,
    }


# --- 主流程 ---

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ingest_dir",
        description="混合格式语料目录的转换编排：pdf -> pdf2md，html -> html2md，"
                    "然后发一份 plan 草稿给 note-vault-pipeline。",
    )
    parser.add_argument("src", type=Path, help="语料根目录（会递归扫描）")
    parser.add_argument("--pdf2md", type=Path, default=None,
                        help="pdf2md 仓库目录（含 batch_convert.py）；有 PDF 时必填")
    parser.add_argument("--html2md", type=Path, default=None,
                        help="html-md-toolkit 目录（含 html_to_md.py）；有 HTML 时必填")
    parser.add_argument("--pdf-python", default=None,
                        help="跑 pdf2md 的解释器；默认当前解释器，可用 py -0p 查到 3.11 的路径")
    parser.add_argument("--html-python", default=None,
                        help="跑 html2md 的解释器；默认当前解释器")
    parser.add_argument("--backend", choices=("auto", "builtin", "structured", "paddle"),
                        default="auto", help="pdf2md 的抽取后端，默认 auto")
    parser.add_argument("--convert-timeout", type=float, default=300.0,
                        help="单次 html 转换的最长秒数，超时杀掉进程记失败；PDF 整批"
                             "按 待转件数×该值 放宽；0 表示不限。默认 300")
    parser.add_argument("--check", action="store_true",
                        help="只读预检：格式分布、工具可用性、同名冲突、待人工件，零写盘")
    parser.add_argument("--force", action="store_true",
                        help="忽略台账与已有产物，全部重转")
    parser.add_argument("--log", type=Path, default=None,
                        help="台账路径；默认 <SRC>/.ingest/ingest.jsonl")
    parser.add_argument("--plan-out", type=Path, default=None,
                        help="计划草稿路径；默认 <SRC>/plan.draft.json（已存在时写 .new.json / .new2.json）")
    parser.add_argument("--no-recursive", dest="recursive", action="store_false",
                        help="只处理根目录这一层")
    parser.add_argument("--include-dir", dest="include_dir", action="append",
                        default=[], metavar="NAME",
                        help="把默认跳过的目录名（如 assets、07-附件）重新纳入扫描，可重复")
    parser.add_argument("-v", "--verbose", action="store_true", help="逐件打印结果")
    parser.add_argument("-q", "--quiet", action="store_true", help="只打印汇总")
    parser.set_defaults(recursive=True)
    return parser


def _resolve_tools(args, has_pdf: bool, has_html: bool, parser) -> tuple:
    pdf = html = None
    if has_pdf:
        if not args.pdf2md:
            parser.error("目录里有 PDF，必须用 --pdf2md 指定 pdf2md 仓库目录")
        if not args.pdf2md.is_dir():
            parser.error("--pdf2md 不是目录：%s" % args.pdf2md)
        pdf = find_entry(args.pdf2md, "batch_convert.py")
        if pdf is None:
            parser.error("在 %s 里没找到 batch_convert.py" % args.pdf2md)
    if has_html:
        if not args.html2md:
            parser.error("目录里有 HTML，必须用 --html2md 指定 html-md-toolkit 目录")
        if not args.html2md.is_dir():
            parser.error("--html2md 不是目录：%s" % args.html2md)
        html = find_entry(args.html2md, "html_to_md.py")
        if html is None:
            parser.error("在 %s 里没找到 html_to_md.py（兼容 脚本/ scripts/ 布局）"
                         % args.html2md)
    return pdf, html


def _next_plan_path(base: Path, force: bool) -> Path:
    """不覆盖已有的计划草稿：存在就退到 .new.json / .new2.json …，不冲掉人工填的 topic。"""
    if force or not base.exists():
        return base
    candidate = base.with_name(base.stem + ".new" + base.suffix)
    index = 2
    while candidate.exists():
        candidate = base.with_name("%s.new%d%s" % (base.stem, index, base.suffix))
        index += 1
    return candidate


def main(argv: Optional[list] = None) -> int:
    _relax_output_encoding()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.convert_timeout < 0:
        parser.error("--convert-timeout 必须大于等于 0（0 表示不限）")

    src: Path = args.src
    if not src.exists() or not src.is_dir():
        print("目录不存在或不是目录：%s" % src, file=sys.stderr)
        return 2
    src = src.resolve()

    skip = DEFAULT_SKIP_DIRS - {name.strip().lower() for name in args.include_dir}
    items = discover(src, args.recursive, skip)
    if not items:
        print("没找到 pdf/html/md：%s" % src, file=sys.stderr)
        return 2

    pdf_items = [item for item in items if item.kind == "pdf"]
    html_items = [item for item in items if item.kind == "html"]
    md_items = [item for item in items if item.kind == "md"]

    pdf_entry, html_entry = _resolve_tools(args, bool(pdf_items), bool(html_items), parser)
    pdf_python = args.pdf_python or sys.executable
    html_python = args.html_python or sys.executable

    for label, exe, needed in (("pdf2md", pdf_python, bool(pdf_items)),
                               ("html2md", html_python, bool(html_items))):
        if needed and not python_ok(exe):
            print("%s 的解释器不可用：%s" % (label, exe), file=sys.stderr)
            return 2

    collisions = find_collisions(items)
    if collisions:
        print("同名产物冲突（会互相覆盖，先改名或分目录）：", file=sys.stderr)
        for group in collisions:
            print("  %s -> %s" % (" + ".join(item.rel for item in group),
                                  group[0].target.name), file=sys.stderr)
        return 2

    stamp_pdf = tool_stamp(pdf_entry) if pdf_entry else ""
    stamp_html = tool_stamp(html_entry) if html_entry else ""
    ledger = ledger_path(src, args.log)
    records = load_ledger(ledger)

    # 台账命中：ok 直接跳过；gate-fail 保持原判，不重跑（除非 --force 或工具/内容变了）
    reuse = {}
    reuse_reason = {}
    if not args.force:
        for item in pdf_items + html_items:
            record = records.get(item.rel)
            state = can_reuse(record, item, stamp_pdf if item.kind == "pdf" else stamp_html)
            if state:
                reuse[item.rel] = state
                reuse_reason[item.rel] = (record or {}).get("reason", "")

    pending_pdf = [item for item in pdf_items if item.rel not in reuse]
    pending_html = [item for item in html_items if item.rel not in reuse]

    if args.check:
        return _check_report(src, items, pending_pdf, pending_html, reuse,
                             ledger, stamp_pdf, stamp_html, skip, records)

    started = time.time()
    results = []
    ctx = {"src": src, "pdf_entry": pdf_entry, "html_entry": html_entry,
           "pdf_python": pdf_python, "html_python": html_python,
           "backend": args.backend, "force": args.force,
           "convert_timeout": args.convert_timeout,
           "known": set(records),
           "pdf_log": src / ".ingest" / "pdf2md.jsonl"}

    if pdf_entry:
        for item in pdf_items:
            state = reuse.get(item.rel)
            if state == "ok":
                results.append(Result(item, "skipped", "台账命中",
                                      chars=visible_chars(item.target)))
            elif state == "gate-fail":
                results.append(Result(item, "gate-fail",
                                      reuse_reason.get(item.rel) or "台账记录：门禁不过"))
        if pending_pdf:
            if not args.quiet:
                print("PDF：%d 件待转换（整批调用 pdf2md）" % len(pending_pdf))
            pdf_results = convert_pdf_batch(pending_pdf, ctx)
            results.extend(pdf_results)

    if html_entry:
        for index, item in enumerate(pending_html, 1):
            if not args.quiet:
                print("HTML %d/%d：%s" % (index, len(pending_html), item.rel))
            results.append(convert_html_one(item, ctx))
        for item in html_items:
            if reuse.get(item.rel) == "ok":
                results.append(Result(item, "skipped", "台账命中",
                                      chars=visible_chars(item.target)))

    for item in md_items:
        results.append(Result(item, "skipped", "已是 Markdown",
                              chars=visible_chars(item.target)))

    for result in results:
        if args.verbose and not args.quiet:
            print("  [%s] %s%s" % (result.status, result.item.rel,
                                   ("（%s）" % result.reason) if result.reason else ""))

    failed = [r for r in results if r.status in {"failed", "gate-fail", "manual"}]
    rows = []
    for result in results:
        if result.status == "manual":
            continue
        stamp = stamp_pdf if result.item.kind == "pdf" else stamp_html
        record = records.get(result.item.rel)
        # 台账命中的复用行不写回：写了等于把 ok 改记成 skipped，
        # 下一轮 can_reuse 看不到 ok 就会重跑，台账自己把自己作废
        if result.item.rel in reuse:
            continue
        # 状态/工具/内容都没变 = 稳态（如 md 登记），不再逐次追加
        if (record is not None and record.get("status") == result.status
                and record.get("tool") == stamp
                and record.get("sha256") == result.item.sha256):
            continue
        rows.append(ledger_row(result.item, result, stamp))
    append_ledger(ledger, rows)

    plan = build_plan(src, results, stamp_pdf, stamp_html)
    plan_path = _next_plan_path(args.plan_out or (src / "plan.draft.json"), args.force)
    _atomic_write_text(plan_path, json.dumps(plan, ensure_ascii=False, indent=2) + "\n")

    _print_summary(results, failed, plan, plan_path, time.time() - started)

    if failed:
        return 1
    return 0


def _check_report(src, items, pending_pdf, pending_html, reuse,
                  ledger, stamp_pdf, stamp_html, skip, records) -> int:
    counts = {"pdf": 0, "html": 0, "md": 0}
    for item in items:
        counts[item.kind] += 1
    print("源目录：%s" % src)
    print("扫描：%d 个文件（pdf %d / html %d / md %d）"
          % (len(items), counts["pdf"], counts["html"], counts["md"]))
    skipped = find_skipped_dirs(src, skip)
    if skipped:
        more = " 等 %d 个" % len(skipped) if len(skipped) > 10 else ""
        print("跳过目录：%s%s（默认不当语料，需要时用 --include-dir 纳入）"
              % ("、".join(skipped[:10]), more))
    print("工具：pdf2md %s%s，html2md %s%s"
          % (stamp_pdf or "未使用", "" if not pending_pdf else "（有 %d 件待转）" % len(pending_pdf),
             stamp_html or "未使用",
             "" if not pending_html else "（有 %d 件待转）" % len(pending_html)))
    manual = [item for item in pending_html if is_picture_page(item.path)]
    if manual:
        print("图片型待人工：%d 件（静态转换拿不到正文）" % len(manual))
        for item in manual:
            print("  - %s" % item.rel)
    unconfirmed = [item for item in pending_html
                   if item.target.exists() and item.rel not in records
                   and item not in manual]
    if unconfirmed:
        print("同名 md 未经台账确认：%d 件（实际运行不会覆盖，确认后加 --force）"
              % len(unconfirmed))
        for item in unconfirmed:
            print("  - %s" % item.rel)
    manual = manual + unconfirmed
    reusable = sum(1 for state in reuse.values() if state == "ok")
    blocked = len(reuse) - reusable
    print("台账命中：%d 件（可跳过 %d / 门禁不过 %d；%s）"
          % (len(reuse), reusable, blocked,
             str(ledger) if ledger.exists() else "无台账"))
    print("预计：pdf 转换 %d / html 转换 %d / 跳过 %d / 登记 md %d"
          % (len(pending_pdf), len(pending_html) - len(manual), reusable, counts["md"]))
    print("（预检模式，未写任何文件）")
    return 1 if (manual or blocked) else 0


def _print_summary(results, failed, plan, plan_path, seconds) -> None:
    def count(status):
        return sum(1 for r in results if r.status == status)

    print("=" * 50)
    print("转换 %d | 跳过 %d | 门禁不过 %d | 失败 %d | 需人工 %d"
          % (count("ok"), count("skipped"), count("gate-fail"),
             count("failed"), count("manual")))
    print("计划草稿：%s（items %d / skip %d / attention %d）"
          % (plan_path, len(plan["items"]), len(plan["skip"]), len(plan["attention"])))
    if failed:
        for result in failed[:20]:
            print("  %s %s：%s" % (result.status, result.item.rel,
                                   result.reason or "见转换器输出"))
        if len(failed) > 20:
            print("  ……另有 %d 件，见 %s" % (len(failed) - 20, plan_path))
    print("耗时 %.1f 秒" % seconds)
    if plan["items"]:
        print("下一步：填 %s 里的 topic，再跑 note-vault-pipeline 的 migrate.py" % plan_path.name)


if __name__ == "__main__":
    sys.exit(main())
