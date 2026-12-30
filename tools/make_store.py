#!/usr/bin/env python3
"""由完整版源码生成「应用中心上架版」目录。

上架版与完整版的差别（审核要求 + 更新走应用中心）：
  1. 不含宿主机 root 终端；
  2. 不含应用内「检查更新 / 在线升级」（更新由应用中心负责）。

源码里用标记圈出完整版专属部分（任意注释语法均可，只认标记文本）：
  @full-begin … @full-end   这两行及中间所有行在上架版里整块删除
  # @store <代码>  /  // @store <代码>   上架版里取消注释，完整版里保持为注释

用法：make_store.py <源码目录> <输出目录>
"""
import re
import shutil
import sys
from pathlib import Path

SKIP_DIRS = {".git", ".github", "dist", "__pycache__", "node_modules", ".pytest_cache"}
REMOVE_FILES = ["app/server/updater.py", "app/server/hostterm.rc", "tests/test_updater.py"]
PROCESS = ("app/server/*.py", "app/ui/index.html", "tests/*.py")
STORE_RE = re.compile(r"^(\s*)(?:#|//)@store (.*)$")
# 输出里不允许残留这些词，残留说明标记漏了（构建直接失败，避免把被拒的功能带进上架包）
FORBIDDEN = ["HOST_TERM", "host_terminal", "host_term_", "hostterm", "宿主终端", "宿主机的 root", "import updater",
             "updater.", "/api/update", "检查更新", "@full-", "ghfast", "gh-proxy"]


def strip_text(text: str, name: str = "") -> str:
    out, skipping = [], 0
    for n, line in enumerate(text.splitlines(keepends=True), 1):
        if "@full-begin" in line:
            if skipping:
                raise SystemExit(f"{name}:{n}: @full-begin 嵌套")
            skipping = n
            continue
        if "@full-end" in line:
            if not skipping:
                raise SystemExit(f"{name}:{n}: 多余的 @full-end")
            skipping = 0
            continue
        if skipping:
            continue
        m = STORE_RE.match(line.rstrip("\n"))
        if m:
            line = f"{m.group(1)}{m.group(2)}\n"
        out.append(line)
    if skipping:
        raise SystemExit(f"{name}:{skipping}: @full-begin 没有配对的 @full-end")
    return "".join(out)


def build(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, ignore=lambda d, names: [n for n in names if n in SKIP_DIRS or n.endswith(".fpk")])
    for rel in REMOVE_FILES:
        f = dst / rel
        if f.exists():
            f.unlink()
    for pat in PROCESS:
        for f in sorted(dst.glob(pat)):
            if f.name == "test_make_store.py":   # 测试里的字符串含标记文本，不是真正的标记
                continue
            f.write_text(strip_text(f.read_text(encoding="utf-8"), str(f.relative_to(dst))), encoding="utf-8")
    bad = []
    for f in sorted(list((dst / "app").rglob("*")) + list((dst / "cmd").rglob("*")) + list((dst / "config").rglob("*"))):
        if not f.is_file() or f.suffix in {".png", ".PNG", ".js", ".woff2"}:
            continue
        try:
            t = f.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        bad += [f"{f.relative_to(dst)}: 残留 {w!r}" for w in FORBIDDEN if w in t]
    if bad:
        raise SystemExit("上架版里仍有完整版专属内容：\n  " + "\n  ".join(bad))


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    build(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
    print(f"store edition written to {sys.argv[2]}")
