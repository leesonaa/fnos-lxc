#!/usr/bin/env python3
"""fnOS LXC Manager — native LXC manager, step-by-step setup."""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import os
import pty
import re
import secrets
import select
import shutil
import signal
import socket
import socketserver
import struct
import subprocess
import termios
import threading
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import customfs
import guestnet
import lxcconf
#@full-begin
import updater
#@full-end
import oplog
import rootstore

# ---------------------------------------------------------------------------
# Paths & config
# ---------------------------------------------------------------------------

DATA_DIR = Path(os.environ.get("TRIM_PKGVAR", "/tmp/fnos-lxc-data"))
CONFIG_FILE = DATA_DIR / "config.json"
STATIC_DIR = Path(__file__).resolve().parent.parent / "ui"
SYS_NET = Path(os.environ.get("FNLXC_SYS_NET", "/sys/class/net"))
_CONF_LOCK = threading.Lock()
GATEWAY_PREFIX = "/app/fnos-lxc"
CSRF_HEADER = ("X-Requested-With", "fnos-lxc")
#@full-begin
HOST_TERM = "_host"                      # 宿主终端的保留名；容器名必须以字母数字开头，不会与之冲突
HOST_IDLE_CHOICES = (1800, 3600, 43200)
#@full-end
_TERM_TOKENS: dict = {}
_TERM_LOCK = threading.Lock()


def issue_term_token(name: str) -> str:
    """一次性、30 秒有效，把 WebSocket 绑定到已通过认证的 POST 请求（防跨站 WebSocket 劫持）。"""
    tok = secrets.token_urlsafe(24)
    now = time.monotonic()
    with _TERM_LOCK:
        for k in [k for k, v in _TERM_TOKENS.items() if v[1] < now]:
            del _TERM_TOKENS[k]
        _TERM_TOKENS[tok] = (name, now + 30)
    return tok


def consume_term_token(tok: str, name: str) -> bool:
    with _TERM_LOCK:
        item = _TERM_TOKENS.pop(tok, None)
    return bool(item) and item[0] == name and item[1] >= time.monotonic()
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")

DEFAULT_CONFIG = {
    "initialized": False,
    "lxcpath": "",
    "bridge": "",
    "timeout": 15,
    "autostart_delay": 5,
    "service_enabled": True,
    "image_mirror": "official",
    #@full-begin
    "host_terminal": False,      # 宿主终端（root shell），默认关闭
    "host_term_idle": 3600,      # 宿主终端：页面断开后会话保留多少秒
    #@full-end
}


def load_config() -> dict:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if CONFIG_FILE.exists():
        try:
            return {**DEFAULT_CONFIG, **json.loads(CONFIG_FILE.read_text())}
        except Exception:
            pass
    return dict(DEFAULT_CONFIG)


def save_config(cfg: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False))


# ---------------------------------------------------------------------------
# Shell helpers
# ---------------------------------------------------------------------------

def run(cmd, timeout=120, input_text=None, env=None):
    """Run a command. *cmd* must be a list of arguments (shell=False always)."""
    if isinstance(cmd, str):
        raise TypeError("run() only accepts a list of arguments, not a shell string")
    try:
        r = subprocess.run(
            cmd,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            input=input_text,
            env=env,
        )
        return {
            "ok": r.returncode == 0,
            "code": r.returncode,
            "stdout": (r.stdout or "").strip(),
            "stderr": (r.stderr or "").strip(),
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": -1, "stdout": "", "stderr": "timeout"}
    except Exception as e:
        return {"ok": False, "code": -1, "stdout": "", "stderr": str(e)}


def which(bin_name: str) -> bool:
    return shutil.which(bin_name) is not None


def _clamp_int(v, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(float(v))))
    except (TypeError, ValueError, OverflowError):
        return default


def _atomic_write(p: Path, text: str) -> None:
    """先写临时文件再 rename，避免写到一半断电/崩溃留下残缺的 config。"""
    tmp = p.with_name(p.name + ".fnos-tmp")
    tmp.write_text(text)
    try:
        os.chmod(tmp, p.stat().st_mode & 0o777)
    except OSError:
        pass
    os.replace(tmp, p)


# ---------------------------------------------------------------------------
# Setup / init steps
# ---------------------------------------------------------------------------

def detect_bridges() -> list:
    """列出可用网桥：OVS 桥 + Linux 桥，*-ovs 排最前；每次调用实时探测。"""
    found = []
    if which("ovs-vsctl"):
        r = run(["ovs-vsctl", "list-br"], timeout=10)
        if r["ok"]:
            found += [x.strip() for x in r["stdout"].splitlines() if x.strip()]
    try:
        for p in sorted(SYS_NET.iterdir()):
            n = p.name
            if (p / "bridge").exists() or n.endswith("-ovs"):
                found.append(n)
    except OSError:
        pass
    skip = re.compile(r"^(docker0|virbr\d+|veth.*|br-[0-9a-f]{12}|ovs-system)$")
    seen, out = set(), []
    for n in found:
        if n in seen or skip.match(n):
            continue
        seen.add(n)
        out.append(n)
    out.sort(key=lambda n: (not n.endswith("-ovs"), n))
    return out


def detect_data_volumes() -> list:
    """Suggest storage under /vol*."""
    vols = []
    for p in sorted(Path("/").glob("vol*")):
        if p.is_dir():
            vols.append(str(p))
    # common user data
    for v in list(vols):
        for sub in Path(v).glob("*/"):
            if sub.is_dir() and sub.name.isdigit():
                vols.append(str(sub))
    return vols[:20] or ["/vol1"]


def start_install_job() -> dict:
    """apt 安装可能超过网关/浏览器超时：放后台线程，前端轮询 /api/job/<id>。"""
    with _JOBS_LOCK:
        for j in _JOBS.values():
            if j.get("kind") == "install" and j["status"] == "running":
                return {"ok": True, "job": j["id"]}
        jid = f"{int(time.time() * 1000)}"
        job = {"id": jid, "kind": "install", "name": "lxc", "status": "running", "progress": 5,
               "stage": "安装 LXC 软件包（可能需要几分钟）", "log": [], "elapsed": 0, "error": "", "result": None,
               "packages": [], "done": [], "current": ""}
        _JOBS[jid] = job

    def work():
        t0 = time.time()
        try:
            res = step_install_packages(job)
        except Exception as e:  # noqa: BLE001
            res = {"ok": False, "step": "exception", "detail": {"stderr": str(e)}, "has_lxc": False}
        err = ""
        if not res.get("ok"):
            d = res.get("detail") or {}
            err = f"{res.get('step', '')}: {(d.get('stderr') or d.get('stdout') or '').splitlines()[-1:] or ['失败']}"[:300]
        _job_set(job, status="done" if res.get("ok") else "error", progress=100, result=res, error=err,
                 elapsed=int(time.time() - t0))
        oplog.log("setup.install_packages", ok=bool(res.get("ok")), detail=err or "ok")

    threading.Thread(target=work, daemon=True).start()
    return {"ok": True, "job": jid}


_APT_PKGS = ["lxc", "lxc-templates", "lxcfs", "bridge-utils", "debootstrap", "uidmap"]


def parse_apt_line(line: str) -> dict:
    """解析 apt 输出（含 APT::Status-Fd 的 dlstatus/pmstatus 行）。返回 kind: dl|pm|setup|unpack|log。"""
    line = line.rstrip("\n")
    if line.startswith(("dlstatus:", "pmstatus:")):
        parts = line.split(":", 3)
        try:
            pct = float(parts[2])
        except (IndexError, ValueError):
            return {"kind": "log", "text": line}
        return {"kind": "dl" if parts[0] == "dlstatus" else "pm", "pkg": parts[1], "pct": max(0.0, min(100.0, pct)),
                "msg": parts[3] if len(parts) > 3 else ""}
    m = re.match(r"^Setting up (\S+?)(?::\w+)? \(", line)
    if m:
        return {"kind": "setup", "pkg": m.group(1), "text": line}
    m = re.match(r"^Unpacking (\S+?)(?::\w+)? \(", line)
    if m:
        return {"kind": "unpack", "pkg": m.group(1), "text": line}
    return {"kind": "log", "text": line}


def _apt_stream(cmd: list, job: dict, lo: float, hi: float, timeout: int, env: dict) -> dict:
    """运行 apt 并把进度、当前软件包实时写进 job；下载占区间前 35%，安装占后 65%。"""
    mid = lo + (hi - lo) * 0.35
    t0 = time.time()
    log: list = []
    try:
        p = subprocess.Popen(cmd, shell=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env, bufsize=1)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "code": -1, "stdout": "", "stderr": str(e)}
    timer = threading.Timer(timeout, p.kill)
    timer.start()
    try:
        for raw in p.stdout:
            ev = parse_apt_line(raw)
            kind = ev["kind"]
            upd: dict = {"elapsed": int(time.time() - t0)}
            if kind == "dl":
                upd.update(progress=int(lo + (mid - lo) * ev["pct"] / 100), stage=f"下载软件包… {int(ev['pct'])}%")
            elif kind == "pm":
                upd.update(progress=int(mid + (hi - mid) * ev["pct"] / 100), current=ev["pkg"],
                           stage=f"{ev['msg'] or '安装中'}")
            elif kind == "unpack":
                upd.update(current=ev["pkg"], stage=f"正在解包 {ev['pkg']}")
            elif kind == "setup":
                with _JOBS_LOCK:
                    done = job.setdefault("done", [])
                    if ev["pkg"] not in done:
                        done.append(ev["pkg"])
                upd.update(current=ev["pkg"], stage=f"正在配置 {ev['pkg']}")
            if kind in ("unpack", "setup", "log") and ev.get("text", "").strip():
                log.append(ev["text"])
                upd["log"] = log[-200:]
            _job_set(job, **upd)
        p.wait()
    finally:
        timer.cancel()
    text = "\n".join(log)
    return {"ok": p.returncode == 0, "code": p.returncode, "stdout": text[-6000:], "stderr": ""}


def _apt_plan(pkgs: list, env: dict) -> list:
    """用模拟安装（-s）预先算出这次会装哪些包，供界面展示。"""
    r = run(["apt-get", "-s", "install", "-y", *pkgs], timeout=60, env=env)
    names = []
    for ln in (r.get("stdout") or "").splitlines():
        m = re.match(r"^Inst (\S+)", ln)
        if m and m.group(1) not in names:
            names.append(m.group(1))
    return names


def step_install_packages(job: dict | None = None) -> dict:
    """apt install native lxc stack."""
    if which("lxc-ls") and which("lxc-create"):
        return {"ok": True, "step": "packages", "detail": {"stdout": "already installed"}, "has_lxc": True}
    pkgs = _APT_PKGS
    job = job if job is not None else {}
    # noninteractive; keep existing conf if we already wrote default.conf
    apt_env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    _job_set(job, stage="更新软件源（apt-get update）", progress=5)
    r = _apt_stream(["apt-get", "update", "-qq"], job, 5, 14, 180, apt_env)
    if not r["ok"]:
        return {"ok": False, "step": "apt-update", "detail": r, "has_lxc": False}
    plan = _apt_plan(pkgs, apt_env)
    _job_set(job, packages=plan or list(pkgs), done=[], stage="准备安装…", progress=15)
    r2 = _apt_stream(
        [
            "apt-get", "install", "-y", "-o", "APT::Status-Fd=1",
            "-o", "Dpkg::Options::=--force-confdef",
            "-o", "Dpkg::Options::=--force-confold",
            *pkgs,
        ],
        job, 15, 98, 600, apt_env,
    )
    ok = which("lxc-ls") and which("lxc-create")
    if not r2["ok"] and not ok:
        return {"ok": False, "step": "apt-install", "detail": r2, "has_lxc": False}
    return {"ok": ok, "step": "packages", "detail": r2, "has_lxc": ok}


_SYSTEM_DIRS = ("/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot", "/proc", "/sys", "/dev", "/run", "/root")


NO_SHARE_DIR_MSG = (
    "{vol} 这个存储空间里还没有用户目录（{path} 的上一级不存在）。飞牛只有在存储空间里创建过共享文件夹后才会生成"
    "该目录，直接创建会因权限报错。请先在飞牛「文件管理」里，在该存储空间下随便新建一个文件夹，再回来选择此路径。")


def check_lxcpath(lxcpath: str) -> tuple[str, str, str]:
    """返回 (规范化路径, 错误, 警告)。"""
    p = str(lxcpath or "").strip().rstrip("/")
    if not p.startswith("/") or p.count("/") < 2:
        return "", "请填写数据卷下的绝对路径，例如 /vol1/1000/lxc", ""
    if any(ord(c) < 32 or c == "\x7f" for c in p):
        return "", "路径含非法字符", ""
    p = os.path.normpath(p)
    if any(p == d or p.startswith(d + "/") for d in _SYSTEM_DIRS):
        return "", "不能把容器放在系统目录下，请选择数据卷（/vol1 等）", ""
    warn = ""
    if not re.match(r"^/vol\d+(/|$)", p):
        warn = "所选路径不在飞牛数据卷（/volN）下，容器会占用该路径所在磁盘的空间"
    return p, "", warn


def check_volume_user_dir(p: str) -> str:
    """/volN/<uid>/… 形式的路径：用户目录必须已存在（飞牛在存储空间创建过共享文件夹后才会生成）。返回错误，空串表示通过。"""
    m = re.match(r"^(/vol\d+)/(\d+)(/|$)", p)
    if not m or os.path.isdir(f"{m.group(1)}/{m.group(2)}"):
        return ""
    if not os.path.isdir(m.group(1)):
        return f"存储空间 {m.group(1)} 不存在，请确认路径"
    return NO_SHARE_DIR_MSG.format(vol=m.group(1), path=p)


def step_configure_storage(lxcpath: str) -> dict:
    lxcpath, err, warn0 = check_lxcpath(lxcpath)
    if not err:
        err = check_volume_user_dir(lxcpath)
    if err:
        return {"ok": False, "error": err}
    cache = Path(lxcpath) / "cache"
    try:
        cache.mkdir(parents=True, exist_ok=True)
        if not os.access(lxcpath, os.W_OK):
            return {"ok": False, "error": "所选路径不可写"}
    except OSError as e:
        if re.match(r"^/vol\d+(/|$)", lxcpath):
            return {"ok": False, "error": f"无法创建目录（{e.strerror}）。若这是一个还没有任何共享文件夹的存储空间，"
                                          "请先在飞牛「文件管理」里在该存储空间下新建一个文件夹，再重试。"}
        return {"ok": False, "error": f"无法创建目录: {e}"}
    warn = warn0
    # /var/lib/lxc、/var/cache/lxc 仅在为空/不存在/已是软链时指向用户路径；
    # 真正生效的是 /etc/lxc/lxc.conf 里的 lxc.lxcpath
    for link, target in (("/var/lib/lxc", lxcpath), ("/var/cache/lxc", str(cache))):
        lp = Path(link)
        lp.parent.mkdir(parents=True, exist_ok=True)
        if lp.is_symlink() or not lp.exists():
            run(["ln", "-sfn", target, link])
        elif lp.is_dir() and not any(lp.iterdir()):
            lp.rmdir()
            run(["ln", "-sfn", target, link])
        elif link == "/var/lib/lxc":
            warn = (warn + "；" if warn else "") + "/var/lib/lxc 下已有内容，未迁移；新容器将创建在所选路径"
    return {"ok": True, "lxcpath": lxcpath, "warning": warn}


def step_write_lxc_conf(lxcpath: str, bridge: str, timeout: int = 15) -> dict:
    Path("/etc/lxc").mkdir(parents=True, exist_ok=True)
    lxc_conf = f"""# managed by fnos-lxc
lxc.lxcpath = {lxcpath}
"""
    default_conf = f"""# managed by fnos-lxc — default network
lxc.net.0.type = veth
lxc.net.0.flags = up
lxc.net.0.link = {bridge}
lxc.net.0.name = eth0
lxc.apparmor.profile = generated
lxc.apparmor.allow_nesting = 1
"""
    # 覆盖前先备份宿主机原有配置（只在首次、且原文件不是本程序写的时候备份），卸载时可还原
    orig = DATA_DIR / "orig"
    backed = []
    for name, text in (("lxc.conf", lxc_conf), ("default.conf", default_conf)):
        dst = Path("/etc/lxc") / name
        try:
            old = dst.read_text()
        except OSError:
            old = None
        if old is not None and "managed by fnos-lxc" not in old and not (orig / name).exists():
            orig.mkdir(parents=True, exist_ok=True)
            (orig / name).write_text(old)
            backed.append(name)
        if dst.exists():
            _atomic_write(dst, text)
        else:
            dst.write_text(text)
    # also keep a copy in data dir
    (DATA_DIR / "lxc.conf").write_text(lxc_conf)
    (DATA_DIR / "default.conf").write_text(default_conf)
    return {"ok": True, "backed_up": backed}


def finalize_init(lxcpath: str, bridge: str, timeout: int = 15) -> dict:
    r1 = step_configure_storage(lxcpath)
    if not r1["ok"]:
        return r1
    r2 = step_write_lxc_conf(r1["lxcpath"], bridge, timeout)
    if not r2["ok"]:
        return r2
    if r2.get("backed_up"):
        r1["warning"] = (r1.get("warning", "") + "；" if r1.get("warning") else "") + \
            f"已备份原有 LXC 配置（{', '.join(r2['backed_up'])}）到 {DATA_DIR / 'orig'}，卸载时可还原"
    cfg = load_config()
    cfg.update(
        {
            "initialized": True,
            "lxcpath": r1["lxcpath"],
            "bridge": bridge,
            "timeout": timeout,
            "service_enabled": True,
        }
    )
    save_config(cfg)
    oplog.log("setup.finalize", ok=True, detail=f"lxcpath={cfg.get('lxcpath')} bridge={cfg.get('bridge')}")
    return {"ok": True, "config": cfg, "warning": r1.get("warning", "")}


# ---------------------------------------------------------------------------
# LXC operations
# ---------------------------------------------------------------------------

def lxc_base() -> Path:
    return Path(load_config().get("lxcpath") or "/var/lib/lxc")


def clean_name(name: str) -> str:
    name = (name or "").strip()
    return name if _NAME_RE.match(name) else ""


def term_name(name: str) -> str:
    """终端目标：容器名。"""
    name = (name or "").strip()
    #@full-begin
    if name == HOST_TERM:
        return HOST_TERM
    #@full-end
    return clean_name(name)


#@full-begin
def host_term_enabled() -> bool:
    return bool(load_config().get("host_terminal"))


def host_term_idle() -> int:
    v = load_config().get("host_term_idle")
    return v if v in HOST_IDLE_CHOICES else 3600
#@full-end


def ct_config_path(name: str) -> Path | None:
    for base in (lxc_base(), Path("/var/lib/lxc")):
        p = base / name / "config"
        if p.exists():
            return p
    return None


def detect_distro(name: str) -> tuple[str, str]:
    p = ct_config_path(name)
    distro, release = "", ""
    if p:
        try:
            text = p.read_text(errors="ignore")
            distro, release = lxcconf.parse_distro(text)
            if distro == "linux":  # 旧版本在未识别时写入的占位值
                distro = ""
            if not distro and rootstore.parse_rootfs(text)[0] == "dir":
                # 只读 dir 存储（loop 镜像不在列表刷新时挂载）；按 rootfs 根解析符号链接
                info = customfs.read_os_release(rootstore.parse_rootfs(text)[1])
                distro = customfs.distro_from_os_release(info)
                release = release or info.get("VERSION_ID", "")
        except OSError:
            pass
    if not distro:
        distro = customfs.guess_distro(name)
    return distro or "linux", release


def container_ips(name: str) -> tuple[list, list]:
    r = run(["lxc-info", "-n", name, "-iH"], timeout=10)
    v4, v6 = [], []
    for ip in (r["stdout"].split() if r["ok"] else []):
        if ":" in ip:
            if not ip.lower().startswith("fe80") and ip != "::1":
                v6.append(ip)
        elif not ip.startswith("127."):
            v4.append(ip)
    return v4, v6


CGROUP_ROOT = Path(os.environ.get("FNLXC_CGROUP", "/sys/fs/cgroup"))
_CPU_PREV: dict = {}
_NET_PREV: dict = {}
_CPU_LOCK = threading.Lock()


def _read_int(p: Path):
    try:
        v = p.read_text().strip()
        return None if v == "max" else int(v)
    except (OSError, ValueError):
        return None


def _host_mem_total() -> int:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    return 0


def _cgroup_dir(pid: int, name: str) -> Path | None:
    """容器 init 的 cgroup v2 目录（取到 lxc.payload.* 这一级）。"""
    cands = []
    try:
        for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
            if line.startswith("0::"):
                parts = [x for x in line[3:].split("/") if x]
                for i, part in enumerate(parts):
                    if part.startswith("lxc.payload"):
                        cands.append("/".join(parts[: i + 1]))
                        break
    except OSError:
        pass
    cands.append(f"lxc.payload.{name}")
    for c in cands:
        d = CGROUP_ROOT / c
        if (d / "cpu.stat").exists():
            return d
    return None


def _net_bytes(pid: int):
    rx = tx = 0
    try:
        for line in Path(f"/proc/{pid}/net/dev").read_text().splitlines()[2:]:
            iface, _, rest = line.partition(":")
            if iface.strip() == "lo":
                continue
            f = rest.split()
            rx += int(f[0])
            tx += int(f[8])
    except (OSError, ValueError, IndexError):
        return None, None
    return rx, tx


def _uptime_s(pid: int):
    try:
        st = Path(f"/proc/{pid}/stat").read_text()
        start = int(st.rsplit(")", 1)[1].split()[19]) / os.sysconf("SC_CLK_TCK")
        up = float(Path("/proc/uptime").read_text().split()[0])
        return max(0, int(up - start))
    except (OSError, ValueError, IndexError):
        return None


def _cpuset_count(value: str) -> int:
    count = 0
    try:
        for item in value.split(","):
            a, sep, b = item.partition("-")
            count += int(b) - int(a) + 1 if sep else 1
    except ValueError:
        return 0
    return count


def _mem_used(d: Path) -> tuple:
    """真实占用 = memory.current − 页缓存(memory.stat 的 file)。
    memory.current 含可回收的页缓存（即 free 里的 buff/cache），直接显示会比容器里 free 的 used 高很多；
    扣掉后与容器内 `free` 的 used 一致。读不到 memory.stat 时退回 memory.current。返回 (占用, 缓存)。"""
    cur = _read_int(d / "memory.current")
    if cur is None:
        return None, None
    try:
        for line in (d / "memory.stat").read_text().splitlines():
            if line.startswith("file "):
                cache = int(line.split()[1])
                return max(cur - cache, 0), cache
    except (OSError, ValueError, IndexError):
        pass
    return cur, None


def container_stats(name: str, pid: int, mem_limit_mb: int = 0, cpu_limit_cores: float = 0) -> dict:
    host_cpus = os.cpu_count() or 1
    st = {"pid": pid, "cpus": f"0-{host_cpus - 1}" if host_cpus > 1 else "0", "cpu": None,
          "cpu_limit": cpu_limit_cores or None,
          "mem": None, "mem_cache": None, "mem_max": None, "rx": None, "tx": None, "uptime": _uptime_s(pid)}
    st["rx"], st["tx"] = _net_bytes(pid)
    st["rx_rate"] = st["tx_rate"] = None
    if st["rx"] is not None:
        t = time.monotonic()
        with _CPU_LOCK:
            prev = _NET_PREV.get(name)
            if prev and t - prev[0] < 1.0:
                st["rx_rate"], st["tx_rate"] = prev[3], prev[4]  # 短时间内重复请求，沿用上次速率
            else:
                if prev and t > prev[0] and st["rx"] >= prev[1] and st["tx"] >= prev[2]:
                    st["rx_rate"] = (st["rx"] - prev[1]) / (t - prev[0])
                    st["tx_rate"] = (st["tx"] - prev[2]) / (t - prev[0])
                _NET_PREV[name] = (t, st["rx"], st["tx"], st["rx_rate"], st["tx_rate"])
    d = _cgroup_dir(pid, name)
    if not d:
        return st
    capacity = _cpuset_count(st["cpus"]) or host_cpus
    try:
        cpu_max = (d / "cpu.max").read_text().split()
        if len(cpu_max) >= 2 and cpu_max[0] != "max" and int(cpu_max[1]) > 0:
            st["cpu_limit"] = int(cpu_max[0]) / int(cpu_max[1])
    except (OSError, ValueError):
        pass
    if st["cpu_limit"]:
        capacity = min(capacity, st["cpu_limit"])
    try:
        eff = (d / "cpuset.cpus.effective").read_text().strip()
        if eff:
            st["cpus"] = eff
            capacity = _cpuset_count(eff) or capacity
            if st["cpu_limit"]:
                capacity = min(capacity, st["cpu_limit"])
    except OSError:
        pass
    st["mem"], st["mem_cache"] = _mem_used(d)
    limit = _read_int(d / "memory.max")
    if not limit and mem_limit_mb:
        limit = mem_limit_mb * 1024 * 1024
    st["mem_max"] = limit or _host_mem_total() or None
    try:
        usage = next(int(x.split()[1]) for x in (d / "cpu.stat").read_text().splitlines() if x.startswith("usage_usec"))
    except (OSError, StopIteration, ValueError, IndexError):
        return st
    now = time.monotonic()
    with _CPU_LOCK:
        prev = _CPU_PREV.get(name)
        _CPU_PREV[name] = (now, usage)
    if prev and now > prev[0] and usage >= prev[1]:
        st["cpu"] = round(min(100.0, (usage - prev[1]) / 1e6 / (now - prev[0]) / max(capacity, 0.01) * 100), 1)
    return st


def _lxc_ls_rows() -> list:
    r = run(["lxc-ls", "-f", "-F", "NAME,STATE,AUTOSTART,PID"])
    has_pid = r["ok"]
    if not has_pid:
        r = run(["lxc-ls", "-f", "-F", "NAME,STATE,AUTOSTART"])
        if not r["ok"]:
            return []
    rows = []
    for line in r["stdout"].splitlines()[1:]:
        parts = line.split()
        if len(parts) < 2:
            continue
        pid = parts[3] if has_pid and len(parts) > 3 else ""
        rows.append(
            {
                "name": parts[0],
                "state": parts[1].upper(),
                "autostart": len(parts) > 2 and parts[2] == "1",
                "pid": int(pid) if pid.isdigit() else 0,
            }
        )
    return rows


def list_containers() -> list:
    if not which("lxc-ls"):
        return []
    rows = _lxc_ls_rows()

    def fill(c):
        running = c["state"] in ("RUNNING", "FROZEN")
        c["ipv4"], c["ipv6"] = container_ips(c["name"]) if c["state"] == "RUNNING" else ([], [])
        c["distro"], c["release"] = detect_distro(c["name"])
        p = ct_config_path(c["name"])
        c["rootfs_kind"], c["img_gb"] = "dir", 0
        if p:
            try:
                img = rootstore.image_path(p.read_text(errors="ignore"))
            except OSError:
                img = None
            if img:
                c["rootfs_kind"], c["img_gb"] = "loop", round(rootstore.apparent_bytes(img) / (1 << 30), 1)
        mem_mb = 0
        cpu_cores = 0
        try:
            cs = lxcconf.parse_settings(p.read_text(errors="ignore")) if p else {}
            c["webui"] = cs.get("webui", "")
            c["icon"] = cs.get("icon", "")
            mem_mb = cs.get("memory_mb", 0)
            cpu_cores = cs.get("cpu_cores", 0)
            if p:  # 运行中的容器 lxc-ls 返回的是启动时加载的配置，以磁盘上的 config 为准
                c["autostart"] = bool(cs.get("autostart"))
        except OSError:
            c["webui"] = ""
            c["icon"] = ""
        if running and not c["pid"]:
            r = run(["lxc-info", "-n", c["name"], "-pH"], timeout=10)
            c["pid"] = int(r["stdout"]) if r["ok"] and r["stdout"].isdigit() else 0
        c["stats"] = container_stats(c["name"], c["pid"], mem_mb, cpu_cores) if running and c["pid"] else None
        return c

    with ThreadPoolExecutor(max_workers=8) as ex:
        out = list(ex.map(fill, rows))
    names = {c["name"] for c in out}
    with _CPU_LOCK:
        for k in [k for k in _CPU_PREV if k not in names]:
            del _CPU_PREV[k]
        for k in [k for k in _NET_PREV if k not in names]:
            del _NET_PREV[k]
    return out


def set_autostart(name: str, enabled: bool) -> dict:
    name = clean_name(name)
    p = ct_config_path(name) if name else None
    if not p:
        return {"ok": False, "error": "容器不存在"}
    s = lxcconf.parse_settings(p.read_text(errors="ignore"))
    if not s["bridge"]:
        s["bridge"] = load_config().get("bridge") or "br0"
    s["autostart"] = bool(enabled)
    r = save_container_settings(name, s, check_mounts=False)
    oplog.log("container.autostart", ok=bool(r.get("ok")), name=name, detail="" if r.get("ok") else r.get("error", ""), enabled=bool(enabled))
    return r


def container_state(name: str) -> str:
    r = run(["lxc-info", "-n", name, "-sH"], timeout=10)
    return r["stdout"].strip().upper() if r["ok"] else "UNKNOWN"


def container_action(name: str, action: str, confirm: bool = False) -> dict:
    name = clean_name(name)
    if not name:
        return {"ok": False, "error": "invalid name"}
    if action == "destroy" and not confirm:
        return {"ok": False, "error": "删除容器需要 confirm=true 二次确认"}
    t = str(int(load_config().get("timeout", 15)))
    mapping = {
        "start": ["lxc-start", "-n", name, "-d"],
        "stop": ["lxc-stop", "-n", name, "-t", t],
        "kill": ["lxc-stop", "-n", name, "-k"],
        "freeze": ["lxc-freeze", "-n", name],
        "unfreeze": ["lxc-unfreeze", "-n", name],
        "destroy": ["lxc-destroy", "-n", name, "-f", "-s"],
    }
    if action not in mapping:
        return {"ok": False, "error": "unknown action"}
    if action == "start":
        p = ct_config_path(name)
        if p:
            _sync_guest_net(p, p.read_text(errors="ignore"))
    r = run(mapping[action], timeout=180)
    err = r["stderr"].splitlines()[-1] if r["stderr"] else ""
    ok = r["ok"]
    if ok and action == "destroy":
        cleanup_icons(name, "")
    oplog.log("container." + action, ok=ok, name=name, detail="" if ok else (err or r.get("stderr") or r.get("stdout") or f"exit={r.get('code')}"))
    return {"ok": ok, "error": "" if ok else err, "detail": r}


# ----- 快照 -----

_SNAP_RE = re.compile(r"^snap\d+$")
_SNAP_LINE = re.compile(r"^(snap\d+)\s+\((.*?)\)\s+(\d{4}:\d{2}:\d{2} \d{2}:\d{2}:\d{2})\s*$")


def parse_snapshots(text: str) -> list:
    """解析 `lxc-snapshot -L` 输出：snapN (路径) 2026:11:22 10:00:00"""
    out = []
    for ln in (text or "").splitlines():
        m = _SNAP_LINE.match(ln.strip())
        if m:
            out.append({"name": m.group(1), "path": m.group(2), "time": m.group(3).replace(":", "-", 2)})
    out.sort(key=lambda x: int(x["name"][4:]))
    return out


def _snap_comment(path: str, snap: str) -> str:
    for d in (Path(path) / snap, Path(path) / snap / "snap"):
        try:
            return (d / "comment").read_text(errors="ignore").strip()[:200]
        except OSError:
            continue
    return ""


def list_snapshots(name: str) -> dict:
    name = clean_name(name)
    if not name or not ct_config_path(name):
        return {"ok": False, "error": "容器不存在"}
    r = run(["lxc-snapshot", "-n", name, "-L"], timeout=30)
    if not r["ok"] and "No snapshots" not in r["stderr"]:
        return {"ok": False, "error": r["stderr"].splitlines()[-1] if r["stderr"] else "lxc-snapshot 失败"}
    snaps = parse_snapshots(r["stdout"])
    for sn in snaps:
        sn["comment"] = _snap_comment(sn["path"], sn["name"])
    return {"ok": True, "snapshots": snaps}


def _container_state(name: str) -> str:
    r = run(["lxc-info", "-n", name, "-sH"], timeout=10)
    return r["stdout"].strip().upper() if r["ok"] else ""


def _free_bytes(path: Path) -> int:
    try:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize
    except OSError:
        return 0


def _dir_bytes(path: Path) -> int:
    r = run(["du", "-sb", str(path)], timeout=120)
    try:
        return int(r["stdout"].split()[0])
    except (ValueError, IndexError):
        return 0


def _snap_err(r: dict) -> str:
    """把 lxc 命令的失败原因尽量完整返回给前端（默认经常 stderr 为空）。"""
    parts = []
    code = r.get("code")
    if code not in (None, 0):
        parts.append(f"exit={code}")
    body = (r.get("stderr") or r.get("stdout") or "").strip()
    if body:
        lines = [ln for ln in body.splitlines() if ln.strip()]
        parts.append("\n".join(lines[-6:]) if lines else body)
    return " | ".join(parts) if parts else "失败"


def _snapshot_worker(job: dict, name: str, op: str, snap: str, comment: str, freeze: bool, as_new: str) -> None:
    """dir 后端的 lxc-snapshot 是 copy-clone，不支持运行中容器。
    --allowrunning 只存在于 lxc-copy，lxc-snapshot 不认该参数。
    因此创建/原地回滚时若容器在跑：先停止 → 操作 → 再启动（兼容运行中一键操作）。
    """
    tmp = None
    was_running = False
    stopped_by_us = False
    try:
        if op in ("create", "restore"):
            cp = ct_config_path(name)
            if cp and _fstype(cp.parent) not in ("btrfs", "zfs"):
                _job_set(job, stage="检查磁盘空间", progress=3)
                img = rootstore.image_path(cp.read_text(errors="ignore"))
                need = rootstore.alloc_bytes(img) if img else _dir_bytes(cp.parent / "rootfs")
                free = _free_bytes(cp.parent)
                if need and free and need > free:
                    _job_set(job, status="error", error=f"磁盘空间不足：容器约 {need >> 20} MB，剩余 {free >> 20} MB")
                    return
        if op == "create":
            state = _container_state(name)
            # lxc-snapshot 无法对 RUNNING/FROZEN 做 dir 快照，必须先停
            if state in ("RUNNING", "FROZEN"):
                was_running = True
                _job_set(job, stage="停止容器以创建快照", progress=8)
                if state == "FROZEN":
                    run(["lxc-unfreeze", "-n", name], timeout=30)
                t = str(int(load_config().get("timeout", 15)))
                r_stop = run(["lxc-stop", "-n", name, "-t", t], timeout=max(60, int(t) + 30))
                if not r_stop["ok"]:
                    r_stop = run(["lxc-stop", "-n", name, "-k"], timeout=30)
                st2 = _container_state(name)
                if st2 not in ("STOPPED", ""):
                    _job_set(job, status="error", error=f"无法停止容器（状态 {st2}），dir 存储下必须停止后才能创建快照。{_snap_err(r_stop)}")
                    return
                stopped_by_us = True

            _job_set(job, stage="创建快照", progress=20)
            argv = ["lxc-snapshot", "-n", name]
            if comment:
                import tempfile
                fd, tmp = tempfile.mkstemp(prefix="fnlxc-snap-")
                with os.fdopen(fd, "w") as f:
                    f.write(comment)
                argv += ["-c", tmp]
            r = run(argv, timeout=3600)

            if r["ok"] and stopped_by_us and was_running:
                _job_set(job, stage="重新启动容器", progress=90)
                run(["lxc-start", "-n", name, "-d"], timeout=120)
                stopped_by_us = False

            if r["ok"]:
                _job_set(job, status="done", progress=100, stage="完成")
                oplog.log("snapshot.create", ok=True, name=name, detail=comment or "")
            else:
                msg = _snap_err(r)
                if was_running:
                    msg = f"快照失败。详情: {msg}"
                _job_set(job, status="error", error=msg[:500])
                oplog.log("snapshot.create", ok=False, name=name, detail=msg[:500])
            return

        elif op == "restore":
            # 原地回滚需要容器停止；克隆为新容器不要求停原容器
            if not as_new:
                state = _container_state(name)
                if state in ("RUNNING", "FROZEN"):
                    was_running = True
                    _job_set(job, stage="停止容器以回滚", progress=8)
                    if state == "FROZEN":
                        run(["lxc-unfreeze", "-n", name], timeout=30)
                    t = str(int(load_config().get("timeout", 15)))
                    r_stop = run(["lxc-stop", "-n", name, "-t", t], timeout=max(60, int(t) + 30))
                    if not r_stop["ok"]:
                        r_stop = run(["lxc-stop", "-n", name, "-k"], timeout=30)
                    st2 = _container_state(name)
                    if st2 not in ("STOPPED", ""):
                        _job_set(job, status="error", error=f"无法停止容器（状态 {st2}），回滚前必须停止。{_snap_err(r_stop)}")
                        return
                    stopped_by_us = True
            _job_set(job, stage="回滚快照" if not as_new else "从快照克隆", progress=20)
            argv = ["lxc-snapshot", "-n", name, "-r", snap] + (["-N", as_new] if as_new else [])
            r = run(argv, timeout=3600)
            if r["ok"] and stopped_by_us and was_running and not as_new:
                _job_set(job, stage="重新启动容器", progress=90)
                run(["lxc-start", "-n", name, "-d"], timeout=120)
                stopped_by_us = False
        else:  # delete
            _job_set(job, stage="删除快照", progress=10)
            r = run(["lxc-snapshot", "-n", name, "-d", snap], timeout=600)
        if r["ok"]:
            _job_set(job, status="done", progress=100, stage="完成")
            if op == "restore":
                oplog.log("snapshot.restore" if not as_new else "snapshot.clone", ok=True, name=name, snap=snap, as_new=as_new or "")
            elif op == "delete":
                oplog.log("snapshot.delete", ok=True, name=name, snap=snap)
        else:
            err = _snap_err(r)[:500]
            _job_set(job, status="error", error=err)
            if op == "restore":
                oplog.log("snapshot.restore" if not as_new else "snapshot.clone", ok=False, name=name, snap=snap, detail=err, as_new=as_new or "")
            elif op == "delete":
                oplog.log("snapshot.delete", ok=False, name=name, snap=snap, detail=err)
    finally:
        if stopped_by_us and was_running:
            run(["lxc-start", "-n", name, "-d"], timeout=120)
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass



def snapshot_op(name: str, body: dict) -> dict:
    name = clean_name(name)
    if not name or not ct_config_path(name):
        return {"ok": False, "error": "容器不存在"}
    op = body.get("op")
    snap = str(body.get("snap") or "")
    comment = str(body.get("comment") or "").strip()[:200]
    comment = "".join(c for c in comment if c.isprintable())
    as_new = ""
    if op not in ("create", "restore", "delete"):
        return {"ok": False, "error": "unknown op"}
    if op in ("restore", "delete"):
        if not _SNAP_RE.match(snap):
            return {"ok": False, "error": "快照名无效"}
        if not body.get("confirm"):
            return {"ok": False, "error": "该操作需要 confirm=true 二次确认"}
    if op == "restore":
        as_new = clean_name(str(body.get("as_new") or "")) if body.get("as_new") else ""
        if body.get("as_new") and not as_new:
            return {"ok": False, "error": "新容器名称无效"}
        if as_new and ct_config_path(as_new):
            return {"ok": False, "error": "新容器名称已存在"}
        # 原地回滚若容器在跑，由 worker 内自动停止→回滚→再启动
    with _JOBS_LOCK:
        if any(j["name"] == name and j["status"] == "running" for j in _JOBS.values()):
            return {"ok": False, "error": "该容器正有任务在执行"}
        jid = f"{int(time.time() * 1000)}"
        job = {"id": jid, "name": name, "status": "running", "progress": 1, "stage": "开始",
               "log": [], "elapsed": 0, "downloaded": 0, "total": 0, "error": ""}
        _JOBS[jid] = job
    threading.Thread(
        target=_snapshot_worker,
        args=(job, name, op, snap, comment, bool(body.get("freeze", True)), as_new),
        daemon=True,
    ).start()
    return {"ok": True, "job": jid}


def _fstype(path: Path) -> str:
    r = run(["stat", "-f", "-c", "%T", str(path)], timeout=5)
    return r["stdout"].strip() if r["ok"] else ""


def host_arch() -> str:
    a = run(["dpkg", "--print-architecture"]).get("stdout", "")
    if a:
        return a
    return {"x86_64": "amd64", "aarch64": "arm64"}.get(run(["uname", "-m"]).get("stdout", ""), "amd64")


# ----- 创建容器（后台任务 + 进度） -----

# 镜像站目录结构与官方一致（/meta/1.0/index-system、/images/...）
IMAGE_MIRRORS = {
    "official": ("官方 images.linuxcontainers.org", "https://images.linuxcontainers.org"),
    "tuna": ("清华大学 TUNA", "https://mirrors.tuna.tsinghua.edu.cn/lxc-images"),
    "nju": ("南京大学 NJU", "https://mirror.nju.edu.cn/lxc-images"),
    "bfsu": ("北京外国语大学 BFSU", "https://mirrors.bfsu.edu.cn/lxc-images"),
}


def mirror_id(mid: str = "") -> str:
    mid = mid or load_config().get("image_mirror") or "official"
    return mid if mid in IMAGE_MIRRORS else "official"


def image_server(mid: str = "") -> str:
    return IMAGE_MIRRORS[mirror_id(mid)][1]


_JOBS: dict = {}
_JOBS_LOCK = threading.Lock()
_IDX_CACHE: dict = {}

# 下载模板输出的阶段 -> 大致进度
_STAGES = [
    ("Setting up the GPG keyring", 3, "准备密钥环"),
    ("Downloading the image index", 6, "下载镜像索引"),
    ("Downloading the rootfs", 10, "下载根文件系统"),
    ("Downloading the metadata", 76, "下载元数据"),
    ("image cache is now ready", 80, "镜像缓存就绪"),
    ("Unpacking the rootfs", 85, "解包根文件系统"),
    ("You just created", 98, "完成"),
]


def _http(url: str, method="GET", timeout=15):
    import urllib.request
    req = urllib.request.Request(url, method=method, headers={"User-Agent": "fnos-lxc"})
    return urllib.request.urlopen(req, timeout=timeout)


def image_index(mid: str = "") -> list:
    """镜像站的完整镜像索引（按镜像站缓存 1 小时）。"""
    mid = mirror_id(mid)
    now = time.time()
    c = _IDX_CACHE.get(mid)
    if c and c["rows"] and now - c["t"] < 3600:
        return c["rows"]
    rows = []
    try:
        with _http(image_server(mid) + "/meta/1.0/index-system") as r:
            for line in r.read().decode("utf-8", "ignore").splitlines():
                p = line.split(";")
                if len(p) >= 6:
                    rows.append({"distro": p[0], "release": p[1], "arch": p[2], "variant": p[3], "path": p[5]})
    except Exception:
        return c["rows"] if c else []
    _IDX_CACHE[mid] = {"t": now, "rows": rows}
    return rows


def _natkey(s: str):
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", s)]


def list_templates(arch: str = "", mid: str = "") -> dict:
    arch = arch or host_arch()
    mid = mirror_id(mid)
    rows = [r for r in image_index(mid) if r["variant"] == "default" and r["arch"] == arch]
    info = {
        "mirror": mid,
        "mirrors": [{"id": k, "name": v[0]} for k, v in IMAGE_MIRRORS.items()],
        "arch": arch,
    }
    if not rows:
        return {**info, "templates": list_templates_hint(), "online": False}
    rows.sort(key=lambda r: (r["distro"], _natkey(r["release"])))
    return {**info, "templates": [{"distro": r["distro"], "release": r["release"]} for r in rows], "online": True}


def _job_set(job: dict, **kw) -> None:
    with _JOBS_LOCK:
        job.update(kw)


_JOB_CLOSERS: dict = {}   # 任务 id -> 关闭当前下载连接的函数（让阻塞中的 read 立刻返回）


def _kill_group(pid: int, grace: float = 3.0) -> None:
    """先 SIGTERM 整个进程组（给脚本清理的机会），超时再 SIGKILL。"""
    if not pid or pid <= 1:
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        return

    def _later():
        time.sleep(grace)
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
    threading.Thread(target=_later, daemon=True).start()


def run_job(job: dict, cmd: list, timeout: int = 120) -> dict:
    """可被 cancel_job 中断的 run()：子进程放进独立进程组，pid 记录在 job 里。"""
    cancelled = {"ok": False, "code": -15, "stdout": "", "stderr": "已取消"}
    if job.get("cancel"):
        return cancelled
    try:
        p = subprocess.Popen(cmd, shell=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             start_new_session=True)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "code": -1, "stdout": "", "stderr": str(e)}
    _job_set(job, pid=p.pid)
    if job.get("cancel"):
        _kill_group(p.pid, 1.0)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(p.pid, 0.5)
        p.communicate()
        return {"ok": False, "code": -1, "stdout": "", "stderr": "timeout"}
    finally:
        _job_set(job, pid=0)
    if job.get("cancel"):
        return cancelled
    return {"ok": p.returncode == 0, "code": p.returncode, "stdout": (out or "").strip(), "stderr": (err or "").strip()}


def cancel_job(jid: str) -> dict:
    with _JOBS_LOCK:
        job = _JOBS.get(jid)
        if not job:
            return {"ok": False, "error": "任务不存在"}
        if job["status"] != "running":
            return {"ok": False, "error": "任务已结束"}
        job["cancel"] = True
        job["stage_before_cancel"] = job.get("stage", "")
        job["stage"] = "正在取消…"
        pid, closer = job.get("pid") or 0, _JOB_CLOSERS.get(jid)
    _kill_group(pid)
    if closer:
        try:
            closer()
        except Exception:  # noqa: BLE001
            pass
    oplog.log("container.create.cancel", ok=True, name=job["name"])
    return {"ok": True}


def _remove_container_dir(cdir: Path) -> None:
    """彻底删除半成品容器目录：先卸载其中可能残留的挂载/loop 设备，再删；遇到不可变属性时清除后重试。"""
    if not cdir.exists():
        return
    prefix = str(cdir)
    try:
        mounts = [ln.split()[1] for ln in Path("/proc/mounts").read_text().splitlines() if len(ln.split()) > 1]
    except OSError:
        mounts = []
    for mp in sorted((m for m in mounts if m == prefix or m.startswith(prefix + "/")), key=len, reverse=True):
        run(["umount", "-l", mp], timeout=30)
    if which("losetup"):
        for img in cdir.glob("*.img"):
            r = run(["losetup", "-j", str(img)], timeout=10)
            for ln in (r.get("stdout") or "").splitlines():
                dev = ln.split(":", 1)[0]
                if dev.startswith("/dev/loop"):
                    run(["losetup", "-d", dev], timeout=10)
    shutil.rmtree(cdir, ignore_errors=True)
    if cdir.exists():
        run(["chattr", "-R", "-i", str(cdir)], timeout=600)
        shutil.rmtree(cdir, ignore_errors=True)


def _find_rootfs_download(distro: str, release: str, arch: str):
    """下载模板的缓存目录层级固定：<cache>/download/<distro>/<release>/<arch>/default/<build>/rootfs.*
    只做定深度的 glob，绝不递归遍历容器目录。"""
    import glob
    best = None
    for base in ("/var/cache/lxc", str(lxc_base() / "cache")):
        for f in glob.glob(f"{base}/download/{distro}/{release}/{arch}/default/*/rootfs.*"):
            try:
                if best is None or os.path.getmtime(f) > os.path.getmtime(best):
                    best = f
            except OSError:
                pass
        if best:
            break
    return best


def _create_worker(job: dict, name: str, distro: str, release: str, arch: str, autostart: bool, mid: str,
                   storage: str = "dir", size_gb: int = 0) -> None:
    t0 = time.time()
    argv = ["lxc-create", "-n", name, "-t", "download"]
    if storage == "loop":
        argv += ["-B", "loop", "--fssize", f"{size_gb}G", "--fstype", "ext4"]
    argv += ["--", "-d", distro, "-r", release, "-a", arch]
    if mid != "official":
        argv += ["--server", image_server(mid).split("://", 1)[-1]]
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                                start_new_session=True)
        _job_set(job, pid=proc.pid)
        if job.get("cancel"):
            _kill_group(proc.pid, 1.0)
    except OSError as e:
        _job_set(job, status="error", error=f"无法执行 lxc-create：{e}")
        oplog.log("container.create", ok=False, name=name, detail=str(e), distro=distro, release=release)
        return

    def reader():
        for line in proc.stdout:
            line = line.rstrip()
            if not line:
                continue
            with _JOBS_LOCK:
                job["log"] = (job["log"] + [line])[-30:]
                for key, pct, label in _STAGES:
                    if key in line:
                        job["progress"], job["stage"] = max(job["progress"], pct), label

    th = threading.Thread(target=reader, daemon=True)
    th.start()
    total = None
    asked = False
    while proc.poll() is None:
        time.sleep(1)
        job["elapsed"] = int(time.time() - t0)
        if job["stage"] == "下载根文件系统":
            if not asked:
                asked = True
                for r in image_index(mid):
                    if (r["distro"], r["release"], r["arch"], r["variant"]) == (distro, release, arch, "default"):
                        try:
                            with _http(image_server(mid) + r["path"] + "rootfs.tar.xz", "HEAD") as h:
                                total = int(h.headers.get("Content-Length") or 0) or None
                        except Exception:
                            total = None
                        break
            f = _find_rootfs_download(distro, release, arch)
            if f:
                try:
                    done = os.path.getsize(f)
                    _job_set(job, downloaded=done, total=total or 0)
                    if total:
                        _job_set(job, progress=max(job["progress"], 10 + min(65, int(done * 65 / total))))
                except OSError:
                    pass
    th.join(timeout=3)
    _job_set(job, pid=0)
    if job.get("cancel"):
        # 取消：清理半成品容器目录和还没下完的 rootfs 缓存文件
        _remove_container_dir(lxc_base() / name)
        if job.get("stage_before_cancel") == "下载根文件系统":
            f = _find_rootfs_download(distro, release, arch)
            if f:
                try:
                    os.unlink(f)
                except OSError:
                    pass
        _job_set(job, status="cancelled", stage="已取消", error="已取消")
        oplog.log("container.create", ok=False, name=name, detail="用户取消", distro=distro, release=release)
        return
    if proc.returncode != 0:
        tail = job["log"][-1] if job["log"] else ""
        _job_set(job, status="error", error="lxc-create 失败：" + tail)
        oplog.log("container.create", ok=False, name=name, detail="lxc-create 失败：" + tail, distro=distro, release=release)
        return

    p = ct_config_path(name)
    if p:
        text = p.read_text()
        s = lxcconf.parse_settings(text)
        s["autostart"] = bool(autostart)
        s["bridge"] = s["bridge"] or load_config().get("bridge") or "br0"
        _atomic_write(p, lxcconf.apply_settings(text, s))
    _job_set(job, status="done", progress=100, stage="完成")
    oplog.log("container.create", ok=True, name=name, distro=distro, release=release, arch=arch)


def create_container(body: dict) -> dict:
    name = clean_name(body.get("name", ""))
    distro = re.sub(r"[^a-z0-9]", "", str(body.get("distro", "alpine")).lower())
    release = re.sub(r"[^A-Za-z0-9._-]", "", str(body.get("release", "3.21")))
    arch = re.sub(r"[^a-z0-9_]", "", str(body.get("arch") or host_arch()))
    if not name:
        return {"ok": False, "error": "名称无效（字母/数字/. _ -，以字母或数字开头）"}
    if ct_config_path(name):
        return {"ok": False, "error": "容器已存在"}
    storage, size_gb, err = _parse_storage(body)
    if err:
        return {"ok": False, "error": err}
    if storage == "dir" and distro == "nixos":
        return {"ok": False, "error": NIXOS_DIR_MSG}
    mid = mirror_id(str(body.get("mirror") or ""))
    if mid != load_config().get("image_mirror"):
        cfg = load_config()
        cfg["image_mirror"] = mid
        save_config(cfg)
    with _JOBS_LOCK:
        if any(j["name"] == name and j["status"] == "running" for j in _JOBS.values()):
            return {"ok": False, "error": "该名称正在创建中"}
        jid = f"{int(time.time() * 1000)}"
        job = {"id": jid, "name": name, "status": "running", "progress": 1, "stage": "开始创建",
               "log": [], "elapsed": 0, "downloaded": 0, "total": 0, "error": ""}
        _JOBS[jid] = job
        for k in [k for k, j in _JOBS.items() if j["status"] != "running"][:-10]:
            _JOBS.pop(k, None)
    threading.Thread(
        target=_create_worker,
        args=(job, name, distro, release, arch, bool(body.get("autostart")), mid, storage, size_gb),
        daemon=True,
    ).start()
    oplog.log("container.create.start", ok=True, name=name, distro=distro, release=release, arch=arch, mirror=mid)
    return {"ok": True, "job": jid, "name": name}


def get_job(jid: str) -> dict:
    with _JOBS_LOCK:
        j = _JOBS.get(jid)
        return {"ok": True, **j} if j else {"ok": False, "error": "任务不存在"}


# ----- 自定义 rootfs 创建 / 导出 -----

def _custom_fail(job: dict, name: str, msg: str, cdir: Path | None = None) -> None:
    if cdir and cdir.exists():
        _remove_container_dir(cdir)
    if job.get("cancel"):
        _job_set(job, status="cancelled", stage="已取消", error="已取消")
        oplog.log("container.create_custom", ok=False, name=name, detail="用户取消")
        return
    _job_set(job, status="error", error=msg[:500])
    oplog.log("container.create_custom", ok=False, name=name, detail=msg[:500])


def _extract_squash(job: dict, src: str, dst: Path) -> str:
    """返回错误信息，空串表示成功。优先 unsquashfs，没有则 loop 挂载后拷贝。"""
    if which("unsquashfs"):
        r = run_job(job, ["unsquashfs", "-f", "-d", str(dst), src], timeout=7200)
        return "" if r["ok"] else _snap_err(r)
    import tempfile
    mnt = tempfile.mkdtemp(prefix="fnlxc-sq-")
    try:
        r = run(["mount", "-t", "squashfs", "-o", "loop,ro", src, mnt], timeout=60)
        if not r["ok"]:
            return "没有 unsquashfs，且 loop 挂载 squashfs 失败（可 apt install squashfs-tools）：" + _snap_err(r)
        try:
            p1 = subprocess.Popen(["tar", "--numeric-owner", "--xattrs", "-C", mnt, "-cf", "-", "."], stdout=subprocess.PIPE)
            p2 = subprocess.run(["tar", "--numeric-owner", "-C", str(dst), "-xpf", "-"], stdin=p1.stdout,
                                capture_output=True, text=True, timeout=7200)
            p1.stdout.close()
            p1.wait()
            return "" if p2.returncode == 0 and p1.returncode == 0 else (p2.stderr or "拷贝失败")[-300:]
        finally:
            run(["umount", mnt], timeout=60)
    finally:
        shutil.rmtree(mnt, ignore_errors=True)


_DL_LOCKS: dict = {}
_DL_GUARD = threading.Lock()


def _cache_dir() -> Path:
    return lxc_base() / "cache" / "custom"


def _cache_path(url: str) -> Path:
    return _cache_dir() / (hashlib.sha256(url.encode()).hexdigest()[:16] + customfs.ext_of(url))


def _remote_size(url: str) -> int:
    try:
        with _http(url, "HEAD", timeout=20) as h:
            return int(h.headers.get("Content-Length") or 0)
    except Exception:  # noqa: BLE001
        return 0


def _fetch_cached(job: dict, url: str, t0: float) -> tuple[Path | None, str]:
    """返回 (本地文件, 错误)。已缓存且大小与服务器一致（或服务器不可达）时直接复用。"""
    path = _cache_path(url)
    with _DL_GUARD:
        lock = _DL_LOCKS.setdefault(str(path), threading.Lock())
    _job_set(job, stage="检查本地缓存", progress=4)
    with lock:  # 同一地址的多个任务排队：第一个下载，其余直接用缓存
        remote = _remote_size(url)
        if path.is_file() and path.stat().st_size > 0 and (not remote or path.stat().st_size == remote):
            with _JOBS_LOCK:
                job["log"] = (job["log"] + [f"使用本地缓存：{path.name}（{path.stat().st_size >> 20} MB）"])[-30:]
            _job_set(job, progress=50)
            return path, ""
        free = _free_bytes(lxc_base())
        if remote and free and remote > free:
            return None, f"磁盘空间不足：文件 {remote >> 20} MB，剩余 {free >> 20} MB"
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(path.name + ".part")
        _job_set(job, stage="下载 rootfs", progress=5)
        try:
            with _http(url, "GET", timeout=60) as resp, open(part, "wb") as f:
                def _close_conn(r=resp):
                    try:
                        r.fp.raw._sock.shutdown(2)   # 让阻塞中的 read 立刻返回
                    except Exception:  # noqa: BLE001
                        r.close()
                _JOB_CLOSERS[job["id"]] = _close_conn
                total = int(resp.headers.get("Content-Length") or 0)
                _job_set(job, total=total)
                got = 0
                while True:
                    if job.get("cancel"):
                        raise OSError("已取消")
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    _job_set(job, downloaded=got, elapsed=int(time.time() - t0),
                             progress=5 + (min(45, int(got * 45 / total)) if total else 0))
            if total and got != total:
                raise OSError(f"下载不完整（{got}/{total} 字节）")
            os.replace(part, path)
            path.with_name(path.name + ".url").write_text(url + "\n")
        except Exception as e:  # noqa: BLE001
            part.unlink(missing_ok=True)
            return None, ("已取消" if job.get("cancel") else f"下载失败：{e}")
        finally:
            _JOB_CLOSERS.pop(job["id"], None)
    return path, ""


def cache_list() -> dict:
    d = _cache_dir()
    items = []
    if d.is_dir():
        for f in sorted(d.iterdir()):
            if f.suffix in (".part", ".url") or not f.is_file():
                continue
            try:
                url = f.with_name(f.name + ".url").read_text().strip()
            except OSError:
                url = ""
            items.append({"file": f.name, "url": url, "size": f.stat().st_size, "mtime": int(f.stat().st_mtime)})
    return {"ok": True, "items": items, "total": sum(i["size"] for i in items)}


def cache_clear(body: dict) -> dict:
    d = _cache_dir()
    if not d.is_dir():
        return {"ok": True, "removed": 0}
    one = str(body.get("file") or "")
    if one and (os.path.basename(one) != one or one.endswith((".part", ".url"))):
        return {"ok": False, "error": "文件名无效"}
    removed = 0
    for f in list(d.iterdir()):
        if one and f.name != one:
            continue
        if f.suffix == ".part" or f.name.endswith(".url") or not f.is_file():
            continue
        with _DL_GUARD:
            lock = _DL_LOCKS.get(str(f))
        if lock and lock.locked():
            continue  # 正在被下载/校验
        f.unlink(missing_ok=True)
        f.with_name(f.name + ".url").unlink(missing_ok=True)
        removed += 1
    return {"ok": True, "removed": removed}


def _custom_worker(job: dict, name: str, src: str, url: str, distro: str, release: str, arch: str, autostart: bool,
                   storage: str = "dir", size_gb: int = 0) -> None:
    t0 = time.time()
    cdir = lxc_base() / name
    src_hint = url or src
    try:
        # 1) 取得本地文件（URL 走本地缓存：同一地址只下载一次，多个容器共用）
        if url:
            path, err = _fetch_cached(job, url, t0)
            if err:
                return _custom_fail(job, name, err)
            src = str(path)
        if job.get("cancel"):
            return _custom_fail(job, name, "已取消")
        kind = customfs.classify(src)
        size = os.path.getsize(src)
        free = _free_bytes(lxc_base())
        if free and size > free:
            return _custom_fail(job, name, f"磁盘空间不足：文件 {size >> 20} MB，剩余 {free >> 20} MB")
        if storage == "loop":
            msg = rootstore.check_size_vs_free(size_gb, free)
            if msg:
                return _custom_fail(job, name, msg)

        # 2) 预检
        strip = 0
        if kind == "tar":
            _job_set(job, stage="检查压缩包", progress=52)
            if customfs.ext_of(src) == ".tar.zst" and not which("zstd"):
                return _custom_fail(job, name, "缺少 zstd，请先 apt install zstd")
            lst = run_job(job, ["tar", "-tf", src], timeout=1800)
            if not lst["ok"]:
                return _custom_fail(job, name, "无法读取压缩包：" + _snap_err(lst))
            names = [x for x in lst["stdout"].splitlines() if x]
            ok, why = customfs.check_members(names)
            if not ok:
                return _custom_fail(job, name, why)
            strip = customfs.strip_components(names)
        # 3) 解包（dir：直接解到目录；loop：先建 ext4 镜像并挂载，再解进去）
        def populate(rootfs: Path) -> str:
            """解包 + 架构/init 检查；返回错误信息，成功返回 ''。结果通过 nonlocal 带出。"""
            nonlocal distro, release, init_kind
            _job_set(job, stage="解包 rootfs（可能需要几分钟）", progress=55)
            if kind == "tar":
                argv = ["tar", "--numeric-owner", "--xattrs", "-xpf", src, "-C", str(rootfs)]
                if strip:
                    argv.append(f"--strip-components={strip}")
                r = run_job(job, argv, timeout=7200)
                if not r["ok"] and "xattr" in (r["stderr"] or "").lower():
                    r = run_job(job, [a for a in argv if a != "--xattrs"], timeout=7200)
                if not r["ok"]:
                    return "解包失败：" + _snap_err(r)
            else:
                err = _extract_squash(job, src, rootfs)
                if err:
                    return "解包失败：" + err
            # 架构检查（LXC 只能原生运行与宿主机相同架构的容器）
            guest_arch = customfs.elf_arch(rootfs)
            if guest_arch and not customfs.arch_compatible(arch, guest_arch):
                return f"rootfs 是 {guest_arch} 架构，而本机是 {customfs.ARCH_MAP.get(arch, arch)}：LXC 不能运行异构架构的容器"
            init_kind = customfs.init_kind(lambda rel: (rootfs / rel).exists() or (rootfs / rel).is_symlink())
            info = customfs.read_os_release(rootfs)
            if not distro:
                distro = customfs.distro_from_os_release(info) or customfs.guess_distro(src_hint, name)
            if not release:
                release = info.get("VERSION_ID", "")
            return ""

        init_kind = ""
        cdir.mkdir(parents=True)
        if storage == "loop":
            img = cdir / "rootfs.img"
            _job_set(job, stage=f"创建 {size_gb} GB ext4 镜像", progress=53)
            err = rootstore.mkfs_image(img, size_gb, name)
            if err:
                return _custom_fail(job, name, err, cdir)
            try:
                with rootstore.mounted_image(img) as mnt:
                    err = populate(mnt)
            except rootstore.RootfsError as e:
                err = str(e)
            if err:
                return _custom_fail(job, name, err, cdir)
            rootfs_spec = f"loop:{img}"
        else:
            rootfs = cdir / "rootfs"
            rootfs.mkdir()
            err = populate(rootfs)
            if not err and distro == "nixos":  # 名称/地址里没有提示、解包后才发现是 NixOS
                err = NIXOS_DIR_MSG
            if err:
                _custom_fail(job, name, err, cdir)
                if err == NIXOS_DIR_MSG:  # NixOS 的 /var/empty 带不可变属性，先清除才删得掉
                    run(["chattr", "-R", "-i", str(cdir)], timeout=600)
                    shutil.rmtree(cdir, ignore_errors=True)
                return
            rootfs_spec = f"dir:{rootfs}"
        # 4) 写配置
        _job_set(job, stage="生成容器配置", progress=92)
        if not init_kind:
            with _JOBS_LOCK:
                job["log"] = (job["log"] + ["警告：rootfs 里没有找到 init（/sbin/init 等），容器可能无法启动。Docker 导出的镜像通常不适用。"])[-30:]
        inc = Path("/usr/share/lxc/config")
        include = next((str(inc / f) for f in (f"{distro}.common.conf", "common.conf") if (inc / f).exists()), str(inc / "common.conf"))
        try:
            default_conf = Path("/etc/lxc/default.conf").read_text()
        except OSError:
            default_conf = ""
        text = customfs.build_config(name, rootfs_spec, distro, release, arch or host_arch(), default_conf, include,
                                     "/init" if init_kind == "init" else "")
        s = lxcconf.parse_settings(text)
        s["autostart"] = bool(autostart)
        s["bridge"] = s["bridge"] or load_config().get("bridge") or "br0"
        _atomic_write(cdir / "config", lxcconf.apply_settings(text, s))
        _job_set(job, status="done", progress=100, stage="完成")
        oplog.log("container.create_custom", ok=True, name=name, distro=distro, detail=Path(src).name, storage=storage)
    except Exception as e:  # noqa: BLE001
        _custom_fail(job, name, f"{type(e).__name__}: {e}", cdir)


def _new_job(name: str) -> tuple[dict | None, str]:
    with _JOBS_LOCK:
        if any(j["name"] == name and j["status"] == "running" for j in _JOBS.values()):
            return None, "该名称正有任务在执行"
        jid = f"{int(time.time() * 1000)}"
        job = {"id": jid, "name": name, "status": "running", "progress": 1, "stage": "开始",
               "log": [], "elapsed": 0, "downloaded": 0, "total": 0, "error": ""}
        _JOBS[jid] = job
        for k in [k for k, j in _JOBS.items() if j["status"] != "running"][:-10]:
            _JOBS.pop(k, None)
    return job, ""


NIXOS_DIR_MSG = "NixOS 不支持目录存储（fnOS 的 Btrfs trimacl 不遵循 umask，Nix 构建会被拒绝，且 rootfs 含不可变属性文件，目录难以删除），请选择 ext4 镜像"


def _parse_storage(body: dict) -> tuple[str, int, str]:
    """前端传入的 storage=dir|loop 与 size_gb；返回 (storage, size_gb, 错误)。"""
    storage = "loop" if str(body.get("storage") or "dir") == "loop" else "dir"
    if storage == "dir":
        return "dir", 0, ""
    if not (which("mkfs.ext4") and which("losetup")):
        return "", 0, "宿主机缺少 mkfs.ext4 / losetup（apt install e2fsprogs mount）"
    size_gb, err = rootstore.valid_size_gb(body.get("size_gb"))
    if err:
        return "", 0, err
    err = rootstore.check_size_vs_free(size_gb, _free_bytes(lxc_base()))
    return "loop", size_gb, err


def create_custom_container(body: dict) -> dict:
    name = clean_name(body.get("name", ""))
    if not name:
        return {"ok": False, "error": "名称无效（字母/数字/. _ -，以字母或数字开头）"}
    if ct_config_path(name) or (lxc_base() / name).exists():
        return {"ok": False, "error": "容器已存在"}
    src, url = "", ""
    if str(body.get("url") or "").strip():
        url, err = customfs.check_url(body.get("url"))
    else:
        src, err = customfs.check_source_path(body.get("path"))
        if not err and not os.path.isfile(src):
            err = "文件不存在或不是普通文件"
    if err:
        return {"ok": False, "error": err}
    distro = re.sub(r"[^a-z0-9]", "", str(body.get("distro") or "").lower())
    release = re.sub(r"[^A-Za-z0-9._-]", "", str(body.get("release") or ""))
    arch = host_arch()  # LXC 只能原生运行本机架构，忽略前端传入的架构
    storage, size_gb, err = _parse_storage(body)
    if err:
        return {"ok": False, "error": err}
    if storage == "dir" and customfs.guess_distro(distro, url or src, name) == "nixos":
        return {"ok": False, "error": NIXOS_DIR_MSG}
    job, err = _new_job(name)
    if not job:
        return {"ok": False, "error": err}
    threading.Thread(target=_custom_worker,
                     args=(job, name, src, url, distro, release, arch, bool(body.get("autostart")), storage, size_gb),
                     daemon=True).start()
    oplog.log("container.create_custom.start", ok=True, name=name, detail=url or src)
    return {"ok": True, "job": job["id"], "name": name}


def _export_worker(job: dict, name: str, dest: Path) -> None:
    cp = ct_config_path(name)
    try:
        dest.mkdir(parents=True, exist_ok=True)
        out = dest / f"{name}-{time.strftime('%Y%m%d-%H%M%S')}.tar.gz"
        try:
            with rootstore.access(cp, rw=False) as rootfs:
                if not rootfs:
                    _job_set(job, status="error", error="找不到可用的 rootfs（不支持该存储类型）")
                    return
                _job_set(job, stage="打包 rootfs（可能需要几分钟）", progress=10)
                r = run(["tar", "--numeric-owner", "--xattrs", "-czpf", str(out), "-C", str(rootfs), "."], timeout=7200)
                if not r["ok"] and "xattr" in (r["stderr"] or "").lower():
                    r = run(["tar", "--numeric-owner", "-czpf", str(out), "-C", str(rootfs), "."], timeout=7200)
        except rootstore.RootfsError as e:
            _job_set(job, status="error", error=str(e))
            return
        if r["ok"] or r["code"] == 1:  # tar 退出码 1 = 文件在读取时有变化，仍然可用
            with _JOBS_LOCK:
                job["log"] = [str(out)]
            _job_set(job, status="done", progress=100, stage="完成：" + str(out))
            oplog.log("container.export", ok=True, name=name, detail=str(out))
        else:
            out.unlink(missing_ok=True)
            _job_set(job, status="error", error="打包失败：" + _snap_err(r))
            oplog.log("container.export", ok=False, name=name, detail=_snap_err(r)[:300])
    except Exception as e:  # noqa: BLE001
        _job_set(job, status="error", error=f"{type(e).__name__}: {e}")


def export_container(name: str, body: dict) -> dict:
    name = clean_name(name)
    cp = ct_config_path(name) if name else None
    if not cp:
        return {"ok": False, "error": "容器不存在"}
    if _container_state(name) not in ("STOPPED", ""):
        return {"ok": False, "error": "导出前请先停止容器（保证文件一致）"}
    d = str(body.get("dest") or "").strip()
    if d:
        d, err, _ = check_lxcpath(d)
        if err:
            return {"ok": False, "error": err}
        dest = Path(d)
    else:
        dest = lxc_base() / "exports"
    job, err = _new_job(name)
    if not job:
        return {"ok": False, "error": err}
    threading.Thread(target=_export_worker, args=(job, name, dest), daemon=True).start()
    return {"ok": True, "job": job["id"], "dest": str(dest)}


# ----- ext4 镜像：信息 / 扩容 -----

def storage_info() -> dict:
    base = lxc_base()
    free = _free_bytes(base)
    return {"ok": True, "path": str(base), "fstype": _fstype(base), "free": free,
            "can_loop": bool(which("mkfs.ext4") and which("losetup"))}


def _resize_worker(job: dict, name: str, img: Path, new_gb: int) -> None:
    _job_set(job, stage="扩容镜像（truncate → e2fsck → resize2fs）", progress=20)
    err = rootstore.resize_image(img, new_gb)
    if err:
        _job_set(job, status="error", error=err)
        oplog.log("container.resize", ok=False, name=name, detail=err)
    else:
        _job_set(job, status="done", progress=100, stage="完成")
        oplog.log("container.resize", ok=True, name=name, detail=f"{new_gb}GB")


def resize_container(name: str, body: dict) -> dict:
    name = clean_name(name)
    cp = ct_config_path(name) if name else None
    if not cp:
        return {"ok": False, "error": "容器不存在"}
    img = rootstore.image_path(cp.read_text(errors="ignore"))
    if not img or not img.is_file():
        return {"ok": False, "error": "该容器不是 ext4 镜像存储"}
    if _container_state(name) not in ("STOPPED", ""):
        return {"ok": False, "error": "扩容前请先停止容器"}
    if rootstore.is_attached(img):
        return {"ok": False, "error": "镜像正被占用（容器运行中或已被挂载），请先停止容器并卸载"}
    new_gb, err = rootstore.valid_size_gb(body.get("size_gb"))
    if err:
        return {"ok": False, "error": err}
    cur = rootstore.apparent_bytes(img)
    if new_gb * (1 << 30) <= cur:
        return {"ok": False, "error": f"只支持扩容：新大小需大于当前的 {cur >> 30} GB"}
    # 超卖检查：新增的上限不能超过磁盘剩余空间
    err = rootstore.check_size_vs_free(new_gb, _free_bytes(img.parent), already=cur)
    if err:
        return {"ok": False, "error": err}
    job, err = _new_job(name)
    if not job:
        return {"ok": False, "error": err}
    threading.Thread(target=_resize_worker, args=(job, name, img, new_gb), daemon=True).start()
    return {"ok": True, "job": job["id"]}


# ----- 自定义图标 -----

ICON_EXTS = {"png": b"\x89PNG\r\n\x1a\n", "jpg": b"\xff\xd8\xff", "webp": b"RIFF", "gif": b"GIF8"}
ICON_TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif", "svg": "image/svg+xml"}
ICON_MAX = 300 * 1024


def _icon_dir() -> Path:
    return DATA_DIR / "icons"


def _sniff_icon_ext(data: bytes) -> str:
    """按文件头判断图片类型，不信任 URL 扩展名；认不出返回空串。"""
    for ext, magic in ICON_EXTS.items():
        if data.startswith(magic) and (ext != "webp" or data[8:12] == b"WEBP"):
            return ext
    if b"<svg" in data[:4096].lower():
        return "svg"
    return ""


def _icon_host_ok(url: str) -> str:
    """拒绝回环/链路本地/未指定地址（局域网图床仍然允许）；返回错误文本，空串表示通过。"""
    import ipaddress
    import socket
    from urllib.parse import urlsplit

    sp = urlsplit(url)
    if sp.scheme not in ("http", "https") or not sp.hostname:
        return "URL 必须是 http(s):// 开头的地址"
    try:
        infos = socket.getaddrinfo(sp.hostname, sp.port or (443 if sp.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except OSError:
        return "无法解析该地址的主机名"
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            return "不允许使用本机或链路本地地址"
    return ""


def _download_icon(url: str) -> tuple:
    import urllib.request

    err = _icon_host_ok(url)
    if err:
        return None, err

    class _Redir(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if _icon_host_ok(newurl):
                raise urllib.error.HTTPError(newurl, code, "重定向目标不允许", headers, fp)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = urllib.request.build_opener(_Redir)
    req = urllib.request.Request(url, headers={"User-Agent": "fnos-lxc"})
    try:
        with opener.open(req, timeout=15) as r:
            data = r.read(ICON_MAX + 1)
    except Exception as e:  # noqa: BLE001
        return None, f"下载失败：{str(e)[:120]}"
    if len(data) > ICON_MAX:
        return None, f"图片不能超过 {ICON_MAX // 1024} KB"
    return data, ""


def save_container_icon(name: str, body: dict) -> dict:
    name = clean_name(name)
    if not name or not ct_config_path(name):
        return {"ok": False, "error": "容器不存在"}
    url = str(body.get("url") or "").strip()
    if url:
        data, err = _download_icon(url)
        if err:
            return {"ok": False, "error": err}
        ext = _sniff_icon_ext(data)
        if not data or not ext:
            return {"ok": False, "error": "该地址不是 png / jpg / webp / gif / svg 图片"}
    else:
        ext = str(body.get("ext") or "").lower().lstrip(".")
        ext = "jpg" if ext == "jpeg" else ext
        if ext not in ICON_TYPES:
            return {"ok": False, "error": "仅支持 png / jpg / webp / gif / svg"}
        try:
            data = base64.b64decode(str(body.get("data") or ""), validate=True)
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "图片数据无效"}
        if not data or len(data) > ICON_MAX:
            return {"ok": False, "error": f"图片不能超过 {ICON_MAX // 1024} KB"}
        if ext == "svg":
            head = data[:2048].lstrip().lower()
            if b"<svg" not in data[:4096].lower() and not head.startswith(b"<?xml"):
                return {"ok": False, "error": "不是有效的 SVG"}
        elif not data.startswith(ICON_EXTS[ext]) or (ext == "webp" and data[8:12] != b"WEBP"):
            return {"ok": False, "error": "文件内容与扩展名不符"}
    d = _icon_dir()
    d.mkdir(parents=True, exist_ok=True)
    fn = f"{name}-{secrets.token_hex(4)}.{ext}"
    (d / fn).write_bytes(data)
    return {"ok": True, "icon": f"custom:{fn}"}


def _icon_files_of(name: str) -> list:
    d = _icon_dir()
    if not d.is_dir():
        return []
    pat = re.compile(rf"^{re.escape(name)}-[0-9a-f]{{8}}\.(png|jpg|webp|gif|svg)$")
    return [f for f in d.iterdir() if pat.match(f.name)]


def cleanup_icons(name: str, keep: str = "") -> None:
    """删除该容器不再使用的自定义图标文件（keep 为当前生效的 custom:<文件名>）。"""
    keep_fn = keep[len("custom:"):] if keep.startswith("custom:") else ""
    for f in _icon_files_of(name):
        if f.name != keep_fn:
            f.unlink(missing_ok=True)


def read_icon(fn: str):
    """返回 (数据, content-type)，文件名不合法或不存在返回 None。"""
    if not re.match(r"^[A-Za-z0-9._-]{1,120}\.(png|jpg|webp|gif|svg)$", fn) or ".." in fn:
        return None
    f = _icon_dir() / fn
    if not f.is_file():
        return None
    return f.read_bytes(), ICON_TYPES[fn.rsplit(".", 1)[1]]


# ----- 容器配置（表单 / 原始） -----

def _prepare_host_devices(s: dict) -> None:
    """TUN / FUSE 需要宿主机有对应设备节点。"""
    if s.get("tun"):
        run(["modprobe", "tun"], timeout=10)
        Path("/dev/net").mkdir(parents=True, exist_ok=True)
        if not Path("/dev/net/tun").exists():
            run(["mknod", "/dev/net/tun", "c", "10", "200"], timeout=5)
            run(["chmod", "666", "/dev/net/tun"], timeout=5)
    if s.get("fuse"):
        run(["modprobe", "fuse"], timeout=10)


def get_container_settings(name: str) -> dict:
    name = clean_name(name)
    p = ct_config_path(name) if name else None
    if not p:
        return {"ok": False, "error": "容器不存在"}
    text = p.read_text(errors="ignore")
    s = lxcconf.parse_settings(text)
    cfg = load_config()
    if not s["bridge"]:
        s["bridge"] = cfg.get("bridge") or ""
    distro, release = detect_distro(name)
    return {
        "ok": True,
        "name": name,
        "state": container_state(name),
        "distro": distro,
        "release": release,
        "settings": s,
        "bridges": detect_bridges(),
    }


def save_container_settings(name: str, raw: dict, check_mounts: bool = True) -> dict:
    name = clean_name(name)
    p = ct_config_path(name) if name else None
    if not p:
        return {"ok": False, "error": "容器不存在"}
    s, err = lxcconf.validate(raw)
    if err:
        oplog.log("container.settings", ok=False, name=name, detail=err)
        return {"ok": False, "error": err}
    for m in s["mounts"] if check_mounts else []:
        if "optional" in m.get("options", []):
            continue
        if not Path(m["host"]).exists():
            return {"ok": False, "error": f"宿主机路径不存在：{m['host']}"}
    with _CONF_LOCK:
        text = p.read_text(errors="ignore")
        new = lxcconf.apply_settings(text, s, bind_is_file=lambda x: Path(x).is_file())
        (p.parent / "config.fnos-bak").write_text(text)
        _atomic_write(p, new)
    _sync_guest_net(p, new)
    cleanup_icons(name, s.get("icon", ""))
    _prepare_host_devices(s)
    out = {"ok": True, "needs_restart": container_state(name) in ("RUNNING", "FROZEN")}
    if s.get("docker"):
        out["warning"] = (
            "已开启 Docker/嵌套容器支持：AppArmor 已关闭、设备与 capability 全部放开，"
            "容器隔离性显著降低，仅在确实需要时使用。"
        )
    oplog.log("container.settings", ok=True, name=name)
    return out


def _sync_guest_net(p: Path, conf_text: str) -> None:
    """IPv4 静态时关闭容器内 eth0 的 DHCP，避免出现额外的自动分配地址。"""
    s = lxcconf.parse_settings(conf_text)
    name = p.parent.name
    pid = 0
    if rootstore.parse_rootfs(conf_text)[0] == "loop":
        with _JOBS_LOCK:  # 快照/扩容/导出等任务正在读写镜像时，不去挂载它
            if any(j["name"] == name and j["status"] == "running" for j in _JOBS.values()):
                oplog.log("container.guestnet", ok=False, name=name, detail="有任务正在使用镜像，已跳过容器内网络同步")
                return
    if container_state(name) in ("RUNNING", "FROZEN"):
        r = run(["lxc-info", "-n", name, "-pH"], timeout=10)
        pid = int(r["stdout"]) if r["ok"] and r["stdout"].strip().isdigit() else 0
        if not pid and rootstore.parse_rootfs(conf_text)[0] == "loop":
            return  # 运行中但取不到 PID：loop 镜像不能再挂载一次
    try:
        with rootstore.access(p, pid=pid) as root:
            if root is not None:
                guestnet.sync_guest_network(p, s["ipv4_mode"] == "static", s["ipv4_gateway"], root=root)
    except (OSError, rootstore.RootfsError) as e:
        oplog.log("container.guestnet", ok=False, name=name, detail=str(e)[:300])


def get_container_raw(name: str) -> dict:
    name = clean_name(name)
    p = ct_config_path(name) if name else None
    if not p:
        return {"ok": False, "error": "容器不存在"}
    return {"ok": True, "config": p.read_text(errors="ignore")}


def save_container_raw(name: str, text: str) -> dict:
    name = clean_name(name)
    p = ct_config_path(name) if name else None
    if not p:
        return {"ok": False, "error": "容器不存在"}
    text = text.replace("\r\n", "\n")
    if "\0" in text or len(text) > 256 * 1024:
        return {"ok": False, "error": "配置内容无效或过大"}
    if not any(k == "lxc.rootfs.path" and v for k, v in lxcconf.kv_effective(text)):
        oplog.log("container.raw_config", ok=False, name=name, detail="缺少 lxc.rootfs.path")
        return {"ok": False, "error": "配置中缺少有效的 lxc.rootfs.path（注释行不算），已拒绝保存"}
    with _CONF_LOCK:
        (p.parent / "config.fnos-bak").write_text(p.read_text(errors="ignore"))
        _atomic_write(p, text.rstrip("\n") + "\n")
    _sync_guest_net(p, p.read_text(errors="ignore"))
    return {"ok": True, "needs_restart": container_state(name) in ("RUNNING", "FROZEN")}


#@full-begin
# ----- 检查更新 / 在线升级 -----

def _update_state_path() -> Path:
    return DATA_DIR / "update.json"


def update_settings() -> dict:
    return updater.validate_settings(load_config().get("update") or {})[0]


def _public_latest(st: dict) -> dict | None:
    lt = st.get("latest")
    if not lt:
        return None
    a = updater.choose_asset(lt.get("assets") or [])
    return {"version": lt["version"], "tag": lt["tag"], "name": lt["name"], "notes": lt["notes"],
            "html_url": lt["html_url"], "published_at": lt["published_at"],
            "asset": {"name": a["name"], "size": a["size"]} if a else None}


def update_status() -> dict:
    """只读本地缓存，不访问网络（页面打开/轮询用）。"""
    st = updater.load_state(_update_state_path())
    cur = updater.current_version()
    lt = _public_latest(st)
    with _JOBS_LOCK:
        running = next((j["id"] for j in _JOBS.values() if j.get("kind") == "update" and j["status"] == "running"), "")
    inst = st.get("install") or {}
    return {"ok": True, "current": cur, "latest": lt,
            "available": bool(lt and updater.is_newer(lt["version"], cur)),
            "can_install": bool(updater.installer_cmd()),
            "last_check": st.get("last_check", 0), "last_error": st.get("last_error", ""),
            "cooldown": bool(st.get("cooldown")), "settings": update_settings(), "installing": running,
            "install": ({"target": inst.get("target", ""), "from": inst.get("from", ""), "at": inst.get("at", 0),
                         "done": bool(inst.get("target") and not updater.is_newer(inst["target"], cur)),
                         "log": updater.log_tail(DATA_DIR / "update" / "install.log")} if inst else None)}


def update_check() -> dict:
    st = updater.check(update_settings(), updater.load_state(_update_state_path()), force=True)
    updater.save_state(_update_state_path(), st)
    oplog.log("update.check", ok=not st.get("last_error"), detail=st.get("last_error") or (st.get("latest") or {}).get("tag", ""))
    return update_status()


def update_save_settings(body: dict) -> dict:
    s, err = updater.validate_settings(body if isinstance(body, dict) else {})
    if err:
        return {"ok": False, "error": err}
    cfg = load_config()
    cfg["update"] = s
    save_config(cfg)
    return update_status()


def _update_worker(job: dict, reinstall: bool) -> None:
    try:
        s = update_settings()
        sp = _update_state_path()
        _job_set(job, stage="获取版本信息", progress=3)
        st = updater.check(s, updater.load_state(sp), force=True)
        updater.save_state(sp, st)
        lt = st.get("latest")
        if not lt:
            return _job_set(job, status="error", error=st.get("last_error") or "无法获取版本信息")
        cur = updater.current_version()
        if not reinstall and not updater.is_newer(lt["version"], cur):
            return _job_set(job, status="error", error="当前已是最新版本")
        asset = updater.choose_asset(lt["assets"])
        if not asset:
            return _job_set(job, status="error", error="该版本没有可安装的 .fpk 附件")
        ddir = DATA_DIR / "update"
        for old in ddir.glob("*.fpk*"):
            old.unlink(missing_ok=True)

        def prog(got, total, label):
            _job_set(job, downloaded=got, total=total, stage=f"下载 {asset['name']}（{label}）",
                     progress=5 + (min(85, int(got * 85 / total)) if total else 0))

        path, err = updater.download(asset, s, ddir, prog, lambda: bool(job.get("cancel")))
        if job.get("cancel"):
            return _job_set(job, status="cancelled", stage="已取消", error="已取消")
        if err:
            return _job_set(job, status="error", error=err)
        _job_set(job, stage="下载完成，交给飞牛应用中心安装…", progress=93)
        err = updater.launch_install(path, ddir / "install.log", updater.volume_index(Path(__file__), DATA_DIR))
        if err:
            return _job_set(job, status="error", error=err)
        st = updater.load_state(sp)
        st["install"] = {"target": lt["version"], "from": cur, "at": time.time()}
        updater.save_state(sp, st)
        oplog.log("update.install", ok=True, detail=f"{cur} -> {lt['version']}")
        _job_set(job, status="done", progress=100, stage="安装已启动，应用即将重启")
    except Exception as e:  # noqa: BLE001
        _job_set(job, status="error", error=f"{type(e).__name__}: {e}")


def update_install(body: dict) -> dict:
    with _JOBS_LOCK:
        for j in _JOBS.values():
            if j.get("kind") == "update" and j["status"] == "running":
                return {"ok": True, "job": j["id"]}
        jid = f"{int(time.time() * 1000)}"
        job = {"id": jid, "kind": "update", "name": "update", "status": "running", "progress": 1, "stage": "开始",
               "log": [], "elapsed": 0, "downloaded": 0, "total": 0, "error": ""}
        _JOBS[jid] = job
    threading.Thread(target=_update_worker, args=(job, bool(body.get("reinstall"))), daemon=True).start()
    return {"ok": True, "job": jid}


def _update_scheduler() -> None:
    """按用户设置的频率检查更新；有最短间隔和随机偏移，不会频繁访问 GitHub。"""
    time.sleep(45 + updater.jitter(str(DATA_DIR)))
    while True:
        try:
            s = update_settings()
            st = updater.load_state(_update_state_path())
            if updater.due(s, float(st.get("last_check") or 0)):
                updater.save_state(_update_state_path(), updater.check(s, st, force=False))
        except Exception:  # noqa: BLE001
            pass
        time.sleep(60)
#@full-end


# ----- 网页终端（PTY + WebSocket） -----

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_send(wfile, lock, opcode: int, payload: bytes) -> None:
    n = len(payload)
    if n < 126:
        head = struct.pack("!BB", 0x80 | opcode, n)
    elif n < 65536:
        head = struct.pack("!BBH", 0x80 | opcode, 126, n)
    else:
        head = struct.pack("!BBQ", 0x80 | opcode, 127, n)
    with lock:
        wfile.write(head + payload)
        wfile.flush()


WS_MAX_MESSAGE = 1024 * 1024  # 单条消息（含分片累计）上限
WS_IDLE_TIMEOUT = 90  # 秒；服务端每 30 秒发 ping，浏览器会自动回 pong


def _read_exact(rfile, n: int) -> bytes:
    buf = rfile.read(n)
    if buf is None or len(buf) < n:
        raise EOFError
    return buf


def _ws_recv(rfile):
    """返回 (opcode, payload)；连接断开/协议错误返回 (8, b"")。支持分片，强制客户端掩码。"""
    data, op0 = bytearray(), 0
    try:
        while True:
            b1, b2 = _read_exact(rfile, 2)
            fin, rsv, op = b1 & 0x80, b1 & 0x70, b1 & 0x0F
            n = b2 & 0x7F
            if rsv or not (b2 & 0x80):  # RSV 位必须为 0；客户端帧必须带掩码（RFC 6455 §5.1）
                return 8, b""
            if n == 126:
                n = struct.unpack("!H", _read_exact(rfile, 2))[0]
            elif n == 127:
                n = struct.unpack("!Q", _read_exact(rfile, 8))[0]
            mask = _read_exact(rfile, 4)
            if op >= 8 and (n > 125 or not fin):  # 控制帧不能分片、载荷 ≤125
                return 8, b""
            if n > WS_MAX_MESSAGE or len(data) + n > WS_MAX_MESSAGE:
                return 8, b""
            buf = _read_exact(rfile, n) if n else b""
            if n:
                # 用大整数异或代替逐字节循环
                key = (mask * (n // 4 + 1))[:n]
                buf = (int.from_bytes(buf, "big") ^ int.from_bytes(key, "big")).to_bytes(n, "big")
            if op in (8, 9, 10):
                return op, buf
            if op != 0:
                op0 = op
            data += buf
            if fin:
                return op0, bytes(data)
    except (EOFError, struct.error, OSError):
        return 8, b""


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except OSError:
        pass


_SHELL = 'cd /root 2>/dev/null; command -v bash >/dev/null 2>&1 && exec bash -l; exec sh -l'


_ENV = [
    "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME=/root", "TERM=xterm-256color", "LANG=C.UTF-8",
]


def _terminal_argv(name: str) -> list:
    """优先用 nsenter 进入容器命名空间（不依赖 lxc-attach 自带的 PTY 转发），失败时回退 lxc-attach。"""
    pid = run(["lxc-info", "-n", name, "-pH"]).get("stdout", "").strip()
    if pid.isdigit() and int(pid) > 1 and which("nsenter"):
        argv = ["nsenter", "-t", pid, "-m", "-u", "-i", "-n", "-p", "-C"]
        try:
            if os.readlink(f"/proc/{pid}/ns/user") != os.readlink("/proc/self/ns/user"):
                argv.append("-U")
        except OSError:
            pass
        return argv + ["-r", "--", "/usr/bin/env", "-i", *_ENV, "/bin/sh", "-c", _SHELL]
    argv = ["lxc-attach", "-n", name, "--clear-env"]
    for e in _ENV:
        argv += ["-v", e]
    return argv + ["--", "/bin/sh", "-c", _SHELL]


#@full-begin
def _host_term_argv() -> list:
    """宿主机 root shell：干净环境 + 自带 rc（先加载 /etc/profile，再补颜色/别名/提示符），不读 ~/.bashrc。"""
    rc = Path(__file__).resolve().parent / "hostterm.rc"
    env = [*_ENV, "COLORTERM=truecolor", "USER=root", "LOGNAME=root", "SHELL=/bin/bash"]
    sh = shutil.which("bash")
    if sh and rc.is_file():
        return ["/usr/bin/env", "-i", *env, sh, "--noprofile", "--rcfile", str(rc), "-i"]
    return ["/usr/bin/env", "-i", *env, shutil.which("sh") or "/bin/sh", "-i"]
#@full-end


_TERM_SLOTS = threading.BoundedSemaphore(8)  # 同时最多 8 个终端会话
TERM_BUF_MAX = 256 * 1024          # 断线期间保留的输出，重连时回放
TERM_DETACH_TTL = 12 * 3600        # 没有任何页面连着时，会话最多保留 12 小时
_TERMS: dict = {}                  # sid -> TermSession
_TERMS_LOCK = threading.Lock()


class _WsClient:
    def __init__(self, wfile, conn):
        self.wfile, self.conn, self.lock = wfile, conn, threading.Lock()

    def send(self, op: int, payload: bytes) -> None:
        _ws_send(self.wfile, self.lock, op, payload)

    def kick(self, graceful: bool = False) -> None:
        """graceful：只关发送方向（FIN），已发出的数据先送达；否则双向关闭以唤醒阻塞的读线程。"""
        try:
            self.conn.shutdown(1 if graceful else 2)
        except OSError:
            pass


class TermSession:
    """PTY 会话：与 WebSocket 连接解耦。页面断线/刷新/网关超时只会让会话进入“无人连接”状态，
    其中的任务继续跑，重新连上后回放最近输出并继续接管；只有用户关闭终端、shell 退出或超时才会结束。"""

    def __init__(self, name: str, argv: list, cols: int, rows: int, slot: bool = True):
        self.sid = secrets.token_urlsafe(16)
        self.name, self.slot = name, slot
        self.ttl = TERM_DETACH_TTL
        #@full-begin
        if name == HOST_TERM:
            self.ttl = host_term_idle()
        #@full-end
        self.lock = threading.Lock()
        self.buf = bytearray()
        self.client: _WsClient | None = None
        self.detached_at: float | None = time.monotonic()
        self.alive = True
        self._done = False
        master, slave = pty.openpty()
        _set_winsize(master, rows, cols)
        # 用 setsid -c 让 PTY 成为控制终端（shell 才有作业控制、Ctrl+C 才生效）。
        # 不用 preexec_fn：它在多线程服务里可能死锁。没有 setsid 时退化为仅新会话。
        use_setsid = which("setsid")
        if use_setsid:
            argv = ["setsid", "-c"] + argv
        try:
            self.proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave,
                                         start_new_session=not use_setsid, close_fds=True)
        except OSError:
            os.close(master)
            raise
        finally:
            os.close(slave)
        self.master = master
        with _TERMS_LOCK:
            _TERMS[self.sid] = self
        threading.Thread(target=self._reader, daemon=True).start()

    # --- 输出：读 PTY → 缓存 + 推给当前连着的页面 ---
    def _reader(self) -> None:
        last_ping = time.monotonic()
        try:
            while self.alive:
                r, _, _ = select.select([self.master], [], [], 5)
                if r:
                    try:
                        data = os.read(self.master, 65536)
                    except OSError:
                        break
                    if not data:
                        break
                    self._feed(data)
                    continue
                if self.proc.poll() is not None:
                    break
                now = time.monotonic()
                if self.detached_at is not None and now - self.detached_at > self.ttl:
                    break
                if self.client is not None and now - last_ping > 30:
                    last_ping = now
                    self._push(9, b"")
        finally:
            self.finish()

    def _push(self, op: int, payload: bytes) -> None:
        with self.lock:
            c = self.client
            if c is None:
                return
            try:
                c.send(op, payload)
            except OSError:
                self.client, self.detached_at = None, time.monotonic()
                c.kick()

    def _feed(self, data: bytes) -> None:
        with self.lock:
            self.buf += data
            if len(self.buf) > TERM_BUF_MAX:
                del self.buf[: len(self.buf) - TERM_BUF_MAX]
        self._push(2, data)

    # --- 页面接管 / 释放 ---
    def attach(self, client: _WsClient) -> bool:
        with self.lock:
            if not self.alive:
                return False
            old, self.client, self.detached_at = self.client, client, None
            try:
                client.send(1, json.dumps({"type": "hello", "sid": self.sid}).encode())
                for i in range(0, len(self.buf), 32768):
                    client.send(2, bytes(self.buf[i:i + 32768]))
            except OSError:
                self.client, self.detached_at = None, time.monotonic()
                return False
        if old is not None:
            old.kick()
        return True

    def detach(self, client: _WsClient) -> None:
        with self.lock:
            if self.client is client:
                self.client, self.detached_at = None, time.monotonic()

    def write(self, data: bytes) -> None:
        if self.alive:
            try:
                os.write(self.master, data)
            except OSError:
                pass

    def resize(self, rows: int, cols: int) -> None:
        _set_winsize(self.master, rows, cols)

    # --- 结束：杀进程组、释放资源 ---
    def finish(self) -> None:
        with self.lock:
            if self._done:
                return
            self._done = True
            self.alive = False
            c, self.client = self.client, None
        #@full-begin
        if self.name == HOST_TERM:
            oplog.log("terminal.host.close", ok=True, name=HOST_TERM)
        #@full-end
        with _TERMS_LOCK:
            _TERMS.pop(self.sid, None)
        for sig in (signal.SIGHUP, signal.SIGKILL):
            try:
                os.killpg(self.proc.pid, sig)
            except OSError:
                break
            try:
                self.proc.wait(timeout=2)
                break
            except subprocess.TimeoutExpired:
                continue
        try:
            os.close(self.master)
        except OSError:
            pass
        if self.slot:
            try:
                _TERM_SLOTS.release()
            except ValueError:
                pass
        if c is not None:
            try:
                c.send(1, b'{"type":"exit"}')
                c.send(8, struct.pack("!H", 1000))
            except OSError:
                pass
            c.kick(graceful=True)


def terminal_session(handler, name: str, cols: int, rows: int, sid: str = "", slot: bool = True) -> None:
    """已完成 WebSocket 握手后：新建会话，或用 sid 接管已有会话；本函数只处理这一条连接，连接断开不会杀会话。"""
    rfile = handler.rfile
    client = _WsClient(handler.wfile, handler.connection)
    try:
        handler.connection.settimeout(WS_IDLE_TIMEOUT)
    except OSError:
        pass
    sess = None
    if sid:
        with _TERMS_LOCK:
            sess = _TERMS.get(sid)
        if not sess or sess.name != name or not sess.attach(client):
            try:
                client.send(1, b'{"type":"gone"}')
                client.send(8, struct.pack("!H", 1000))
            except OSError:
                pass
            return
        sess.resize(rows, cols)
    else:
        try:
            #@full-begin
            argv = _host_term_argv() if name == HOST_TERM else _terminal_argv(name)
            #@full-end
            #@store argv = _terminal_argv(name)
            sess = TermSession(name, argv, cols, rows, slot=slot)
        except OSError:
            raise                      # 名额由 handle_term 释放
        handler._slot_owned = True
        #@full-begin
        if name == HOST_TERM:
            oplog.log("terminal.host.open", ok=True, name=HOST_TERM)
        #@full-end
        if not sess.attach(client):
            sess.finish()
            return
    try:
        while sess.alive:
            op, payload = _ws_recv(rfile)
            if op == 8:
                break
            if op == 9:
                try:
                    client.send(10, payload)
                except OSError:
                    break
            elif op == 2:
                sess.write(payload)
            elif op == 1:
                try:
                    msg = json.loads(payload.decode("utf-8"))
                    t = msg.get("type")
                    if t == "resize":
                        sess.resize(max(1, min(500, int(msg.get("rows", 24)))), max(1, min(1000, int(msg.get("cols", 80)))))
                    elif t == "close":
                        sess.finish()
                        break
                except (ValueError, TypeError, AttributeError):
                    continue
    except OSError:
        pass
    finally:
        sess.detach(client)   # 只是断开这一条连接，shell 里的任务继续跑


def close_term_session(sid: str, name: str = "") -> bool:
    with _TERMS_LOCK:
        sess = _TERMS.get(sid)
    if not sess or (name and sess.name != name):
        return False
    sess.finish()
    return True


def list_templates_hint() -> list:
    """Common download templates (names follow images.linuxcontainers.org)."""
    return [
        {"distro": "alpine", "release": "3.21", "label": "Alpine 3.21"},
        {"distro": "alpine", "release": "3.20", "label": "Alpine 3.20"},
        {"distro": "debian", "release": "bookworm", "label": "Debian 12 (bookworm)"},
        {"distro": "debian", "release": "bullseye", "label": "Debian 11 (bullseye)"},
        {"distro": "ubuntu", "release": "noble", "label": "Ubuntu 24.04 (noble)"},
        {"distro": "ubuntu", "release": "jammy", "label": "Ubuntu 22.04 (jammy)"},
        {"distro": "fedora", "release": "41", "label": "Fedora 41"},
        {"distro": "fedora", "release": "40", "label": "Fedora 40"},
        {"distro": "rockylinux", "release": "9", "label": "Rocky Linux 9"},
        {"distro": "almalinux", "release": "9", "label": "AlmaLinux 9"},
        {"distro": "archlinux", "release": "current", "label": "Arch Linux"},
        {"distro": "opensuse", "release": "15.6", "label": "openSUSE 15.6"},
        {"distro": "kali", "release": "current", "label": "Kali Linux"},
    ]


# ---------------------------------------------------------------------------
# HTTP API
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    # 统一网关 Unix Socket：飞牛网关已校验登录，并通过 X-Trim-* 头转发用户；仅管理员可用
    gateway = False

    def log_message(self, fmt, *args):
        pass  # quiet

    def _strip_prefix(self, path: str) -> str:
        if path == GATEWAY_PREFIX or path.startswith(GATEWAY_PREFIX + "/"):
            return path[len(GATEWAY_PREFIX):] or "/"
        return path

    def _peer_uid(self):
        try:
            creds = self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            return struct.unpack("3i", creds)[1]
        except (OSError, AttributeError, struct.error):
            return None

    def _gateway_denied(self) -> bool:
        if not self.gateway:
            return False
        # 先验证「谁连进来的」：X-Trim-* 头可以被本机任何能连上 socket 的用户伪造，
        # 只有来自受信任 uid（默认 root，即飞牛网关）的连接才采信这些头。
        uid = self._peer_uid()
        allowed = {0, os.getuid()}
        for x in load_config().get("allowed_uids") or []:
            if isinstance(x, int):
                allowed.add(x)
        if uid not in allowed:
            print(f"[auth] rejected socket peer uid={uid}; add it to allowed_uids in {CONFIG_FILE} if it is the gateway", flush=True)
            oplog.log("auth.reject", ok=False, detail=f"peer uid={uid}")
            msg = f"拒绝访问：连接进程 uid={uid} 不受信任。".encode("utf-8")
            self.send_response(403)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)
            return True
        if self.headers.get("X-Trim-Isadmin", "").lower() == "true":
            return False
        body = "仅飞牛管理员可使用 LXC 管理。".encode("utf-8")
        self.send_response(403)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return True

    def _json(self, code: int, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _same_origin(self) -> bool:
        """拒绝跨站请求（本服务以 root 运行，防止被网页 CSRF）。
        自定义请求头无法被跨站表单/脚本在不经预检的情况下发送，因此必须带上；
        直连端口时再额外比对 Origin 与 Host（经网关时 Host 不可靠，只靠自定义头）。"""
        if self.headers.get(CSRF_HEADER[0]) != CSRF_HEADER[1]:
            return False
        if self.gateway:
            return True
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return urlparse(origin).netloc == (self.headers.get("Host") or "")

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 4 * 1024 * 1024:  # 最大的合法请求是图标上传（base64 后不到 1MB）
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _serve_static(self, path: str):
        if path in ("/", ""):
            path = "/index.html"
        fs = (STATIC_DIR / path.lstrip("/")).resolve()
        if not fs.is_relative_to(STATIC_DIR.resolve()) or not fs.is_file():
            self.send_error(404)
            return
        ctype = "text/html; charset=utf-8"
        if fs.suffix == ".js":
            ctype = "application/javascript"
        elif fs.suffix == ".css":
            ctype = "text/css"
        elif fs.suffix == ".png":
            ctype = "image/png"
        elif fs.suffix == ".svg":
            ctype = "image/svg+xml"
        data = fs.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _guard(self, fn):
        try:
            fn()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            try:
                self._json(500, {"ok": False, "error": f"内部错误：{type(e).__name__}: {e}"})
            except OSError:
                pass

    def do_GET(self):
        self._guard(self._do_GET)

    def do_POST(self):
        self._guard(self._do_POST)

    def _do_GET(self):
        if self._gateway_denied():
            return
        u = urlparse(self.path)
        if u.path == GATEWAY_PREFIX:  # 补上结尾斜杠，页面里的相对地址才能解析到网关路径下
            self.send_response(301)
            self.send_header("Location", GATEWAY_PREFIX.rsplit("/", 1)[1] + "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        path = self._strip_prefix(u.path)

        mt = re.match(r"^/api/container/([^/]+)/term$", path)
        if mt:
            self.handle_term(mt.group(1), parse_qs(u.query))
            return
        if path.startswith("/api/"):
            self.handle_api_get(path, parse_qs(u.query))
            return
        self._serve_static(path)

    def _do_POST(self):
        if self._gateway_denied():
            return
        u = urlparse(self.path)
        path = self._strip_prefix(u.path)
        if not path.startswith("/api/"):
            self.send_error(404)
            return
        if not self._same_origin():
            self._json(403, {"ok": False, "error": "cross-origin request refused"})
            return
        body = self._read_json()
        self.handle_api_post(path, body)

    def handle_term(self, name, qs):
        name = term_name(name)
        key = self.headers.get("Sec-WebSocket-Key")
        if not name or not key or "websocket" not in (self.headers.get("Upgrade") or "").lower():
            self._json(400, {"ok": False, "error": "websocket required"})
            return
        if not consume_term_token((qs.get("token") or [""])[0], name):
            self._json(403, {"ok": False, "error": "invalid or expired token"})
            return
        #@full-begin
        if name == HOST_TERM:
            if not host_term_enabled():
                self._json(403, {"ok": False, "error": "宿主终端未启用"})
                return
        elif container_state(name) != "RUNNING":
        #@full-end
        #@store if container_state(name) != "RUNNING":
            self._json(409, {"ok": False, "error": "容器未运行"})
            return
        sid = (qs.get("sid") or [""])[0]
        slot = not sid
        if slot and not _TERM_SLOTS.acquire(blocking=False):
            self._json(429, {"ok": False, "error": "终端数量已达上限，请先关闭其它终端"})
            return
        self._slot_owned = False   # 会话创建成功后由 TermSession 负责释放名额
        try:
            self._handle_term_ws(name, key, qs, sid, slot)
        except BaseException:
            if slot and not self._slot_owned:
                _TERM_SLOTS.release()
            raise
        else:
            if slot and not self._slot_owned:
                _TERM_SLOTS.release()

    def _handle_term_ws(self, name, key, qs, sid="", slot=True):
        accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.wfile.flush()
        try:
            cols = int(qs.get("cols", ["80"])[0])
            rows = int(qs.get("rows", ["24"])[0])
        except ValueError:
            cols, rows = 80, 24
        self.close_connection = True
        terminal_session(self, name, cols, rows, sid, slot)

    def handle_api_get(self, path, qs):
        cfg = load_config()

        #@full-begin
        if path == "/api/update/status":
            self._json(200, update_status())
            return
        #@full-end

        if path == "/api/logs":
            try:
                n = int((qs.get("limit") or ["200"])[0])
            except ValueError:
                n = 200
            self._json(200, {"ok": True, "logs": oplog.read_tail(n)})
            return

        if path == "/api/status":
            self._json(
                200,
                {
                    "initialized": cfg.get("initialized", False),
                    "has_lxc": which("lxc-ls"),
                    "config": {
                        "lxcpath": cfg.get("lxcpath"),
                        "bridge": cfg.get("bridge"),
                        "timeout": cfg.get("timeout"),
                        #@full-begin
                        "host_terminal": bool(cfg.get("host_terminal")),
                        "host_term_idle": cfg.get("host_term_idle") if cfg.get("host_term_idle") in HOST_IDLE_CHOICES else 3600,
                        #@full-end
                    },
                },
            )
            return

        if path == "/api/setup/info":
            self._json(
                200,
                {
                    "has_lxc": which("lxc-ls"),
                    "bridges": detect_bridges(),
                    "volumes": detect_data_volumes(),
                    "arch": host_arch(),
                },
            )
            return

        if path == "/api/bridges":
            self._json(200, {"bridges": detect_bridges()})
            return

        if path == "/api/containers":
            if not cfg.get("initialized"):
                self._json(200, {"containers": [], "initialized": False})
                return
            self._json(200, {"containers": list_containers(), "initialized": True})
            return

        if path == "/api/templates":
            self._json(200, list_templates(mid=(qs.get("mirror") or [""])[0]))
            return

        m = re.match(r"^/api/job/(\d+)$", path)
        if m:
            self._json(200, get_job(m.group(1)))
            return

        if path == "/api/storage":
            self._json(200, storage_info())
            return

        m = re.match(r"^/api/icon/([^/]+)$", path)
        if m:
            got = read_icon(m.group(1))
            if not got:
                self.send_error(404)
                return
            data, ctype = got
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; sandbox")
            self.send_header("Cache-Control", "private, max-age=300")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/custom-cache":
            self._json(200, cache_list())
            return

        m = re.match(r"^/api/container/([^/]+)/snapshots$", path)
        if m:
            self._json(200, list_snapshots(m.group(1)))
            return

        m = re.match(r"^/api/container/([^/]+)/(settings|config)$", path)
        if m:
            name, what = m.groups()
            self._json(200, get_container_settings(name) if what == "settings" else get_container_raw(name))
            return

        self._json(404, {"error": "not found"})

    def handle_api_post(self, path, body):
        if path == "/api/setup/install-packages":
            self._json(200, start_install_job())
            return

        if path == "/api/setup/finalize":
            lxcpath = body.get("lxcpath") or "/vol1/lxc"
            bridge = body.get("bridge") or "br0"
            if not lxcconf.valid_bridge(bridge):
                self._json(200, {"ok": False, "error": "网桥名称无效"})
                return
            self._json(200, finalize_init(lxcpath, bridge, _clamp_int(body.get("timeout"), 15, 1, 600)))
            return

        if path == "/api/container/create-custom":
            self._json(200, create_custom_container(body))
            return

        if path == "/api/custom-cache/clear":
            self._json(200, cache_clear(body))
            return

        m = re.match(r"^/api/container/([^/]+)/icon$", path)
        if m:
            self._json(200, save_container_icon(m.group(1), body))
            return

        m = re.match(r"^/api/container/([^/]+)/resize$", path)
        if m:
            self._json(200, resize_container(m.group(1), body))
            return

        m = re.match(r"^/api/container/([^/]+)/export$", path)
        if m:
            self._json(200, export_container(m.group(1), body))
            return

        if path == "/api/container/create":
            self._json(200, create_container(body))
            return

        if path == "/api/container/term-token":
            name = term_name(body.get("name", ""))
            if not name:
                self._json(400, {"ok": False, "error": "invalid name"})
                return
            #@full-begin
            if name == HOST_TERM and not host_term_enabled():
                self._json(403, {"ok": False, "error": "宿主终端未启用，请先在设置里开启"})
                return
            #@full-end
            self._json(200, {"ok": True, "token": issue_term_token(name)})
            return

        #@full-begin
        if path == "/api/update/check":
            self._json(200, update_check())
            return

        if path == "/api/update/settings":
            self._json(200, update_save_settings(body))
            return

        if path == "/api/update/install":
            self._json(200, update_install(body))
            return
        #@full-end

        if path == "/api/job/cancel":
            self._json(200, cancel_job(str(body.get("id", ""))))
            return

        if path == "/api/container/term-close":
            ok = close_term_session(str(body.get("sid", "")), term_name(body.get("name", "")))
            self._json(200, {"ok": True, "closed": ok})
            return

        if path == "/api/container/autostart":
            self._json(200, set_autostart(body.get("name", ""), body.get("enabled")))
            return

        m = re.match(r"^/api/container/([^/]+)/snapshot$", path)
        if m:
            self._json(200, snapshot_op(m.group(1), body))
            return

        if path == "/api/container/action":
            self._json(
                200,
                container_action(
                    body.get("name", ""),
                    body.get("action", ""),
                    confirm=bool(body.get("confirm")),
                ),
            )
            return

        m = re.match(r"^/api/container/([^/]+)/(settings|config)$", path)
        if m:
            name, what = m.groups()
            if what == "settings":
                self._json(200, save_container_settings(name, body))
            else:
                self._json(200, save_container_raw(name, str(body.get("config", ""))))
            return

        if path == "/api/logs/clear":
            oplog.clear()
            oplog.log("logs.clear", ok=True)
            self._json(200, {"ok": True})
            return

        if path == "/api/config/save":

            cfg = load_config()
            if "bridge" in body:
                if body["bridge"] and not lxcconf.valid_bridge(body["bridge"]):
                    self._json(200, {"ok": False, "error": "网桥名称无效"})
                    return
                cfg["bridge"] = body["bridge"]
            for k, lo, hi in (("timeout", 1, 600), ("autostart_delay", 0, 600)):
                if k in body:
                    cfg[k] = _clamp_int(body[k], cfg.get(k, 15), lo, hi)
            if "service_enabled" in body:
                cfg["service_enabled"] = bool(body["service_enabled"])
            #@full-begin
            if "host_term_idle" in body:
                try:
                    v = int(body["host_term_idle"])
                except (TypeError, ValueError):
                    v = 0
                if v not in HOST_IDLE_CHOICES:
                    self._json(200, {"ok": False, "error": "宿主终端保留时间无效"})
                    return
                cfg["host_term_idle"] = v
            if "host_terminal" in body:
                en = bool(body["host_terminal"])
                if en != bool(cfg.get("host_terminal")):
                    oplog.log("terminal.host.enable" if en else "terminal.host.disable", ok=True)
                cfg["host_terminal"] = en
                if not en:   # 关闭开关：立即结束所有宿主终端会话
                    with _TERMS_LOCK:
                        live = [t for t in _TERMS.values() if t.name == HOST_TERM]
                    for t in live:   # finish() 要等进程退出，放到后台，别拖慢保存请求
                        threading.Thread(target=t.finish, daemon=True).start()
            #@full-end
            warning = ""
            if "lxcpath" in body:
                cfg["lxcpath"] = body["lxcpath"]
            if cfg.get("lxcpath") and cfg.get("bridge"):
                r = step_configure_storage(cfg["lxcpath"])
                if not r["ok"]:
                    self._json(200, r)
                    return
                cfg["lxcpath"], warning = r["lxcpath"], r.get("warning", "")
                step_write_lxc_conf(cfg["lxcpath"], cfg["bridge"], int(cfg.get("timeout") or 15))
            save_config(cfg)
            self._json(200, {"ok": True, "config": cfg, "warning": warning})
            return

        self._json(404, {"error": "not found"})


def _boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def _autostart_pending() -> list:
    return [c["name"] for c in list_containers() if c["autostart"] and c["state"] != "RUNNING"]


def boot_autostart(wait_total: int = 600) -> None:
    """每次开机只执行一次：等数据卷和网桥就绪后，启动所有 lxc.start.auto=1 的容器。"""
    boot = _boot_id()
    marker = DATA_DIR / "autostart.boot"
    try:
        if boot and marker.read_text().strip() == boot:
            return
    except OSError:
        pass
    waited = 0
    while waited < wait_total:
        cfg = load_config()
        if cfg.get("initialized") and cfg.get("lxcpath") and Path(cfg["lxcpath"]).is_dir():
            bridge = cfg.get("bridge")
            if not bridge or (SYS_NET / bridge).exists():
                break
        threading.Event().wait(5)
        waited += 5
    else:
        print("autostart: lxcpath/bridge not ready, skipped", flush=True)
        return
    if boot:
        try:
            marker.write_text(boot)
        except OSError:
            pass
    if not which("lxc-autostart"):
        return
    for attempt in range(3):
        if not _autostart_pending():
            break
        print(f"autostart: lxc-autostart (attempt {attempt + 1})", flush=True)
        r = run(["lxc-autostart", "-P", lxc_base().as_posix()], timeout=3600)
        if not r["ok"]:
            print(f"autostart: {r['stderr']}", flush=True)
        threading.Event().wait(5)
    left = _autostart_pending()
    if left:
        print(f"autostart: still stopped: {', '.join(left)}", flush=True)


class GatewayHandler(Handler):
    gateway = True


class UnixHTTPServer(ThreadingHTTPServer):
    address_family = socket.AF_UNIX

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)  # 跳过 HTTPServer 对 (host, port) 的解包
        self.server_name = "localhost"
        self.server_port = 0


def make_unix_server(path: str) -> UnixHTTPServer:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    srv = UnixHTTPServer(path, GatewayHandler)
    # 0666 只是让「任何进程都能连上并拿到明确的 403 提示」；真正的准入在 Handler._gateway_denied
    # 里用 SO_PEERCRED 校验对端 uid，不信任客户端自报的 X-Trim-* 头。
    os.chmod(path, 0o666)
    return srv


def main():
    global DATA_DIR, CONFIG_FILE
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=9100)
    parser.add_argument("--data-dir", default=str(DATA_DIR))
    parser.add_argument("--bind", default="127.0.0.1", help="仅调试用的 TCP 模式；该模式没有身份认证，勿绑定到局域网")
    parser.add_argument("--socket", default="", help="统一网关 Unix Socket 路径")
    args = parser.parse_args()
    DATA_DIR = Path(args.data_dir)
    CONFIG_FILE = DATA_DIR / "config.json"
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    oplog.init(DATA_DIR)
    oplog.log("server.start", ok=True, detail=f"data={DATA_DIR}")

    threading.Thread(target=boot_autostart, daemon=True).start()
    #@full-begin
    threading.Thread(target=_update_scheduler, daemon=True).start()
    #@full-end
    # 指定 --socket 时只走飞牛统一网关（由网关校验登录），不再开放任何 TCP 端口
    if args.socket:
        server = make_unix_server(args.socket)
        print(f"fnos-lxc gateway socket {args.socket}, data={DATA_DIR}", flush=True)
    else:
        if args.bind not in ("127.0.0.1", "::1", "localhost"):
            print("WARNING: TCP 模式没有身份认证，绑定到非本机地址会把 root 级容器管理暴露给局域网", flush=True)
        server = ThreadingHTTPServer((args.bind, args.port), Handler)
        print(f"fnos-lxc listening on {args.bind}:{args.port}, data={DATA_DIR}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
