"""网络工具箱 v4.5

两个功能：
  1. 内网穿透：本地 HTTP 目录服务 + cloudflared 快速隧道（trycloudflare.com）
  2. P2P 虚拟局域网：EasyTier 公共中继组网（wintun 虚拟网卡）

v3 相对 v2 的改动：
  · 穿透链接加「访问口令」前缀：没有口令直接 404，防止链接外泄后被随意浏览
  · 启动穿透前二次确认，并把要暴露的目录/文件数写清楚
  · P2P 默认密码不再写死 123456，改为随机强密码，可一键复制房间信息
  · 房间名 / 虚拟 IP / 中继地址都做校验
  · P2P 走公共中继时给出提示（流量经过第三方），可自填中继
  · 不再从工作线程直接调 Tk：统一走 UI 队列
  · 子进程统一管理：启动失败能恢复按钮，退出时 terminate → wait → kill
  · cloudflared 失败时把错误输出写进日志，不再只是「一直连接中」
  · URL 改为可选中 + 一键复制 / 打开（原来是个 Label，压根复制不了）
  · 日志最多保留 1500 行，长时间挂着也不吃内存
  · 三色状态灯（本地服务 / 穿透 / P2P），窗口随屏幕自适应
"""

import os
import re
import sys
import random
import json
import html
import base64
import socket
import time
import ctypes
import queue
import secrets
import string
import functools
import threading
import subprocess
import http.server
import socketserver
import customtkinter as ctk
from concurrent.futures import ThreadPoolExecutor
from tkinter import filedialog, messagebox
from urllib.parse import urlsplit
import urllib.parse

APP_NAME = "网络工具箱"
APP_VERSION = "4.5"
DEFAULT_RELAY = "tcp://public.easytier.cn:11010"
COMMUNITY_RELAY = "tcp://225284.xyz:11010"
RELAY_PRESETS = [
    ("官方节点（public.easytier.cn）", DEFAULT_RELAY),
    ("社区节点（225284.xyz）", COMMUNITY_RELAY),
]
LOG_MAX_LINES = 1500
LOG_TRIM_LINES = 500

ctk.set_appearance_mode("System")
ctk.set_default_color_theme("blue")


# ================= 通用工具 =================
def app_dir():
    """exe 所在目录（打包后是 exe 旁边，源码运行时是脚本目录）"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def find_bin(filename):
    """依次找：内置 bin → exe 同目录 → exe 同目录/bin → 当前目录"""
    candidates = []
    if hasattr(sys, "_MEIPASS"):
        candidates.append(os.path.join(sys._MEIPASS, "bin", filename))
    base = app_dir()
    candidates += [
        os.path.join(base, "bin", filename),
        os.path.join(base, filename),
        os.path.join(os.getcwd(), filename),
        os.path.join(os.getcwd(), "bin", filename),
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def get_startupinfo():
    if sys.platform == "win32":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = subprocess.SW_HIDE
        return si
    return None


def find_easytier_processes(exclude_pid=None):
    """列出正在跑的 easytier-core.exe 进程（中文路径下 exe 名也匹配得到）"""
    try:
        res = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH", "/FI", "IMAGENAME eq easytier-core.exe"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="mbcs", errors="ignore",
            timeout=8, startupinfo=get_startupinfo())
    except (OSError, subprocess.SubprocessError):
        return []
    pids = []
    for line in (res.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith('"'):
            continue
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[1])
        except ValueError:
            continue
        if pid != exclude_pid:
            pids.append(pid)
    return pids


def kill_process(pid):
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=8, startupinfo=get_startupinfo())
        return True
    except (OSError, subprocess.SubprocessError):
        return False


# ---------------- 子进程兜底：本程序退出时一起收掉 ----------------
_kill_job = None


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _ensure_kill_job():
    """建一个 kill-on-close 的 Job 对象：本进程一退，里面的子进程全被杀"""
    global _kill_job
    if _kill_job is not None:
        return _kill_job
    try:
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                ctypes.c_void_p, wintypes.DWORD]
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x2000   # KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info),
                                           ctypes.sizeof(info)):
            return None
        _kill_job = job
        return job
    except Exception:
        return None


def assign_to_kill_job(proc):
    """把子进程塞进 job；失败就算了，不影响正常功能"""
    job = _ensure_kill_job()
    if not job:
        return False
    try:
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        return bool(k32.AssignProcessToJobObject(job, wintypes.HANDLE(int(proc._handle))))
    except Exception:
        return False


def is_port_conflict(text):
    """EasyTier 起不来是因为端口被占"""
    t = (text or "").lower()
    return ("10048" in t) or ("failed to listen on tcp://" in t) or ("只允许使用一次" in t)


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def probe_easytier_major(path):
    """读 EasyTier 大版本号：2.x 用长参数，1.x 用 -n/-p/-s 短参数

    EasyTier 2.x 把命令行整个换了一轮：
      --network-name / --network-secret / --peers
    而 1.x 是 -n / -p / -s。传错了就是 "unexpected argument"。
    """
    try:
        proc = subprocess.run([path, "--version"], capture_output=True, text=True,
                              timeout=8, encoding="utf-8", errors="ignore",
                              startupinfo=get_startupinfo())
        text = (proc.stdout or "") + (proc.stderr or "")
        m = re.search(r"easytier-core\s+v?(\d+)\.", text)
        if m:
            return int(m.group(1))
    except Exception:
        pass
    return None


# 从 EasyTier 输出里挑「本机虚拟 IP」，别把中继/对端的地址当成自己的。
# 2.6.4 实际日志：
#   tun device ready dev="et_6_ajnx"
#   dhcp ip changed old=None new=Some(10.126.126.1/24)
# 而对端连接那行里也有一个 IP（local_addr=192.168.1.10），必须排除。
IP_NOISE = ("peer", "remote_addr", "local_addr", "resolved_remote_addr", "tunnel_info", "listener")
IP_PATTERNS = (
    r"new=Some\((\d{1,3}(?:\.\d{1,3}){3})/",          # dhcp 分配结果
    r"virtual ip[^0-9]{0,16}(\d{1,3}(?:\.\d{1,3}){3})",
    r"\bipv4\b[^0-9]{0,12}(\d{1,3}(?:\.\d{1,3}){3})",  # 配置回显 ipv4 = "10.126.0.9"
)


def extract_virtual_ip(line, vip=""):
    """从一行 EasyTier 日志里解析本机虚拟 IP；解析不到返回 None"""
    if not line:
        return None
    low = line.lower()
    if any(n in low for n in IP_NOISE):
        return None
    for pat in IP_PATTERNS:
        m = re.search(pat, line)
        if m:
            return m.group(1)
    if "tun device ready" in low and vip:
        return vip
    return None


def split_relays(text):
    """拆分地址；顺手补全协议和默认端口（host -> tcp://host:11010）"""
    out = []
    for part in re.split(r"[,\s;，；]+", (text or "").strip()):
        part = normalize_relay(part)
        if part and part not in out:
            out.append(part)
    return out


RELAY_URI_RE = re.compile(r"^([a-zA-Z0-9]+)://(\[[0-9a-fA-F:]+\]|[^:/\[\]]+):(\d{1,5})$")


def normalize_relay(uri):
    """把用户随手写的地址补全：host -> tcp://host:11010，host:port -> tcp://host:port"""
    s = (uri or "").strip()
    if not s:
        return ""
    if "://" not in s:
        s = "tcp://" + s
    scheme, rest = s.split("://", 1)
    rest = rest.strip()
    if rest.startswith("["):
        if "]:" not in rest:
            rest = rest + ":11010"
    elif ":" not in rest:
        rest = rest + ":11010"
    return scheme + "://" + rest


def parse_relay_uri(uri):
    """tcp://host:11010 / tcp://[2408:...]:11010 -> (host, port)，认不出返回 None"""
    m = RELAY_URI_RE.match((uri or "").strip())
    if not m:
        return None
    return m.group(2).strip("[]"), int(m.group(3))


def free_port():
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


# ---------------- IPv6 直连辅助 ----------------
def list_global_ipv6():
    """列出本机公网 IPv6，返回 [(地址, 是否临时, 前缀长度)]，稳定的排前面"""
    ps = ("Get-NetIPAddress -AddressFamily IPv6 -ErrorAction SilentlyContinue | "
          "Where-Object { $_.IPAddress -notlike 'fe80*' -and $_.IPAddress -ne '::1' "
          "-and $_.AddressState -eq 'Preferred' } | "
          "Select-Object IPAddress,PrefixLength,SuffixOrigin | ConvertTo-Json -Compress")
    try:
        res = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, encoding="utf-8", errors="ignore",
                             timeout=12, startupinfo=get_startupinfo())
        raw = (res.stdout or "").strip()
        if not raw:
            return []
        data = json.loads(raw)
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    rows = []
    for item in data:
        addr = str(item.get("IPAddress") or "").strip()
        if not addr:
            continue
        origin = str(item.get("SuffixOrigin") or "")
        prefix = int(item.get("PrefixLength") or 64)
        # SuffixOrigin=Random（且 /128）通常是隐私扩展的临时地址，会变
        temporary = (origin.lower() == "random") or prefix == 128
        rows.append((addr, temporary, prefix))
    rows.sort(key=lambda r: r[1])          # 稳定的排前面
    return rows


def has_firewall_rule(name):
    try:
        res = subprocess.run(["netsh", "advfirewall", "firewall", "show", "rule",
                              "name=%s" % name],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, encoding="mbcs", errors="ignore",
                             timeout=10, startupinfo=get_startupinfo())
        return "No rules match" not in (res.stdout or "") and res.returncode == 0
    except Exception:
        return False


def add_firewall_rules(port=11010):
    """放行入站 TCP/UDP（IPv6 直连必须；不改的话外面连不进来）"""
    results = []
    for proto, name in (("TCP", "EasyTier %d TCP" % port), ("UDP", "EasyTier %d UDP" % port)):
        if has_firewall_rule(name):
            results.append((name, True, "已存在"))
            continue
        try:
            res = subprocess.run(
                ["netsh", "advfirewall", "firewall", "add", "rule",
                 "name=%s" % name, "dir=in", "action=allow",
                 "protocol=%s" % proto, "localport=%d" % port],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="mbcs", errors="ignore",
                timeout=15, startupinfo=get_startupinfo())
            ok = res.returncode == 0
            results.append((name, ok, (res.stdout or "").strip()[:60]))
        except Exception as e:
            results.append((name, False, str(e)))
    return results


def deep_test_relay(uri, seconds=9):
    """真正跑一次 EasyTier 握手：TCP 通不代表能用，握手成功才算

    用 --no-tun 起一个临时实例，只连这一个中继，看它在 N 秒内有没有
    "new peer connection added"。会占用本机 11010 监听，所以必须先断开当前连接。
    """
    core = find_bin("easytier-core.exe")
    if not core:
        return False, "找不到 easytier-core.exe"
    cmd = [core, "--no-tun",
           "--network-name", "deep_probe_%d" % random.randint(1000, 9999),
           "--network-secret", random_secret(12),
           "-p", uri,
           "--rpc-portal", "127.0.0.1:%d" % free_port()]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, encoding="utf-8", errors="ignore",
                             timeout=seconds, startupinfo=get_startupinfo())
        out = res.stdout or ""
    except subprocess.TimeoutExpired as e:
        out = e.stdout or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "ignore")
    except OSError as e:
        return False, "启动失败：%s" % e

    low = (out or "").lower()
    if "new peer connection added" in low or "new peer added" in low:
        return True, "握手成功（%d 秒内连上）" % seconds
    if "failed to listen" in low:
        return False, "本机端口被占用，先断开当前连接再测"
    if "connect to peer error" in low:
        return False, "握手失败（TCP 可能通，但协议层连不上）"
    return False, "%d 秒内没有建立对端连接" % seconds


def probe_relay_latency(uri, timeout=3.0):
    """探活一个中继并测 TCP 握手耗时，返回 (ok, ms, 说明)"""
    parsed = parse_relay_uri(uri)
    if not parsed:
        return False, None, "格式不对，应该像 tcp://host:11010 或 tcp://[IPv6]:11010"
    host, port = parsed
    t0 = time.time()
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return False, None, "域名解析失败（%s 没有 A/AAAA 记录，节点可能已下线）" % host
    except Exception as e:
        return False, None, "解析失败：%s" % e
    ip = infos[0][4][0]
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            ms = (time.time() - t0) * 1000
            return True, ms, "TCP 可达（%s，%.0f ms，未验证握手）" % (ip, ms)
    except Exception as e:
        return False, None, "端口连不上（%s，%s）" % (ip, type(e).__name__)


def probe_relays(uris, timeout=3.0, workers=8):
    """并发测所有中继，按延迟升序返回 [(uri, ok, ms, 说明)]，连不上的排后面"""
    uris = list(dict.fromkeys([u for u in (uris or []) if u]))
    if not uris:
        return []
    with ThreadPoolExecutor(max_workers=min(workers, len(uris))) as ex:
        rows = list(ex.map(lambda u: (u,) + probe_relay_latency(u, timeout), uris))
    good = sorted([r for r in rows if r[1]], key=lambda r: r[2] or 99999)
    bad = [r for r in rows if not r[1]]
    return good + bad


def human_size(n):
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%.0f %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024
    return "%.1f GB" % n


# ---------------- 上次的房间 ----------------
CONFIG_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "CyberBox")
CONFIG_PATH = os.path.join(CONFIG_DIR, "last_room.json")
RELAY_STORE = os.path.join(CONFIG_DIR, "relays.json")


def load_my_relays():
    """用户自己维护的中继列表（一行一个，存在 APPDATA 里）"""
    try:
        with open(RELAY_STORE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [str(x).strip() for x in data if str(x).strip()]
    except (OSError, ValueError):
        pass
    return []


def save_my_relays(uris):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        clean = list(dict.fromkeys([u.strip() for u in uris if u and u.strip()]))
        with open(RELAY_STORE, "w", encoding="utf-8") as f:
            json.dump(clean, f, ensure_ascii=False, indent=2)
        return clean
    except OSError:
        return None


def load_last_room():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("room") and data.get("secret"):
            return data
    except (OSError, ValueError):
        pass
    return None


def save_last_room(room, secret, relays, vip=""):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump({"room": room, "secret": secret,
                       "relays": list(relays or []), "vip": vip or ""},
                      f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def check_relay(uri, timeout=3.0):
    """TCP 探活一个中继地址，返回 (ok, 说明)"""
    parsed = parse_relay_uri(uri)
    if not parsed:
        return False, "格式不对，应该像 tcp://host:11010 或 tcp://[IPv6]:11010"
    host, port = parsed
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return False, "域名解析失败（%s 没有 A/AAAA 记录，节点可能已下线）" % host
    except Exception as e:
        return False, "解析失败：%s" % e
    ip = infos[0][4][0]
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True, "可连通（%s）" % ip
    except Exception as e:
        return False, "端口连不上（%s，%s）" % (ip, type(e).__name__)


def build_et_command(path, room, secret, relays, vip="", major=None):
    """按版本拼 EasyTier 启动参数；relays 可以是字符串或列表"""
    if isinstance(relays, str):
        relays = [relays]
    relays = [r for r in relays if r]
    if major is not None and major < 2:
        cmd = [path, "-n", room, "-p", secret]
        for r in relays:
            cmd += ["-s", r]
        cmd += ["-i", vip] if vip else ["-d"]
    else:
        cmd = [path, "--network-name", room, "--network-secret", secret]
        if relays:
            cmd += ["--peers"] + relays
        cmd += ["--ipv4", vip] if vip else ["--dhcp"]
    return cmd


def random_secret(n=12):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(n))


def random_token(n=10):
    return "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(n))


def dir_stats(path):
    """返回 (文件数, 总字节)"""
    count = 0
    total = 0
    try:
        for name in os.listdir(path):
            full = os.path.join(path, name)
            if os.path.isfile(full):
                count += 1
                try:
                    total += os.path.getsize(full)
                except OSError:
                    pass
    except OSError:
        pass
    return count, total


# ================= 联机大厅 =================
# 只认局域网的游戏/服务端口（扫到就说明那个 IP 上开了对应的东西）
GAME_PORTS = [
    (25565, "Minecraft"),
    (7777, "泰拉瑞亚"),
    (10999, "饥荒联机"),
    (24642, "星露谷物语"),
    (27015, "CS / 起源引擎"),
    (3389, "远程桌面"),
    (445, "文件共享"),
    (8000, "本工具分享"),
]

SHARE_PREFIX = "ET1:"
ET_CLI_ARGS = ("--rpc-portal", "127.0.0.1:15888")


def build_share_code(room, secret, relays, vip=""):
    """房间信息 -> 一串能扫码/粘贴的分享码"""
    payload = {"v": 1, "n": room, "s": secret, "r": list(relays or []), "i": vip or ""}
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return SHARE_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def parse_share_code(text):
    """分享码 -> dict(room/secret/relays/vip)；认不出来返回 None"""
    t = (text or "").strip()
    if not t:
        return None
    if t.upper().startswith(SHARE_PREFIX):
        t = t[len(SHARE_PREFIX):]
    t = re.sub(r"\s+", "", t)
    if not t:
        return None
    try:
        raw = base64.urlsafe_b64decode(t + "=" * (-len(t) % 4))
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    room = str(data.get("n") or "").strip()
    secret = str(data.get("s") or "").strip()
    if not room or not secret:
        return None
    relays = data.get("r") or []
    if isinstance(relays, str):
        relays = [relays]
    return {
        "room": room,
        "secret": secret,
        "relays": [str(x).strip() for x in relays if str(x).strip()],
        "vip": str(data.get("i") or "").strip(),
    }


def _table_rows(text):
    """解析 easytier-cli 那种 markdown 表格 -> [dict]（跳过表头和分隔行）"""
    header = None
    rows = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if header is None:
            header = cells
            continue
        if all(set(c) <= set("-: ") for c in cells):     # |----|-----|
            continue
        rows.append(dict(zip(header, cells)))
    return rows


def parse_peer_table(text):
    """peer list -> 队友列表（不含自己），带延迟/丢包/直连还是中继"""
    out = []
    for r in _table_rows(text):
        cost = (r.get("cost") or "").strip()
        if cost.lower() == "local":
            continue
        out.append({
            "host": r.get("hostname", "?") or "?",
            "ip": (r.get("ipv4", "") or "").strip(),
            "lat": (r.get("lat(ms)", "") or "-").strip(),
            "loss": (r.get("loss", "") or "-").strip(),
            "tunnel": (r.get("tunnel", "") or "-").strip(),
            "cost": cost or "-",
        })
    return out


def parse_virtual_ip(text):
    """node 输出里取 Virtual IP"""
    m = re.search(r"\|\s*Virtual IP\s*\|\s*([0-9]{1,3}(?:\.[0-9]{1,3}){3})", text or "")
    return m.group(1) if m else ""


def cost_label(cost):
    """EasyTier 的 cost 字段 -> 人话"""
    c = (cost or "").lower()
    if c == "p2p":
        return "直连"
    if "relay" in c:
        return "中继"
    if c == "local":
        return "本机"
    return cost or "-"


def subnet_hosts(ip, limit=254):
    """10.126.126.1 -> 同网段其它主机（/24，去掉自己）"""
    parts = (ip or "").split(".")
    if len(parts) != 4:
        return []
    base = ".".join(parts[:3])
    return [f"{base}.{i}" for i in range(1, limit + 1) if f"{base}.{i}" != ip]


def scan_services(hosts, ports=None, timeout=0.25, workers=96):
    """对 hosts×ports 做 TCP 探测，返回 [(ip, port, 名称)]（按 IP 排好序）"""
    ports = ports or GAME_PORTS
    tasks = [(h, p, name) for h in hosts for p, name in ports]
    found = []

    def probe(item):
        host, port, name = item
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            if sock.connect_ex((host, port)) == 0:
                return (host, port, name)
        except OSError:
            pass
        finally:
            try:
                sock.close()
            except OSError:
                pass
        return None

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for r in ex.map(probe, tasks):
            if r:
                found.append(r)
    found.sort(key=lambda x: ([int(n) for n in x[0].split(".")], x[1]))
    return found


def run_et_cli(*args, timeout=8):
    """调 easytier-cli 拿房间信息；没有 cli / RPC 不通时返回 None"""
    cli = find_bin("easytier-cli.exe")
    if not cli:
        return None
    try:
        res = subprocess.run([cli, *ET_CLI_ARGS, *args],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, encoding="utf-8", errors="ignore",
                             timeout=timeout, startupinfo=get_startupinfo())
        return res.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return None


def make_qr_image(text, box=8, border=2):
    """生成二维码（PIL Image）"""
    import qrcode
    qr = qrcode.QRCode(version=None, box_size=box, border=border)
    qr.add_data(text)
    qr.make(fit=True)
    return qr.make_image(fill_color="black", back_color="white").convert("RGB")


# ------------------ cloudflared 失败归类 ------------------
CF_FAIL_RATE = "rate"
CF_FAIL_DENIED = "denied"
CF_FAIL_TIMEOUT = "timeout"
CF_FAIL_NET = "net"


def classify_cf_failure(text):
    """把 cloudflared 的输出归类，返回 rate/denied/timeout/net 或 None

    失败时 cloudflared 退出得很快，日志里只有几行，靠关键字识别就够了。
    """
    t = (text or "").lower()
    if "429" in t or "provisioning failed" in t or "failed to request quick tunnel" in t:
        return CF_FAIL_RATE
    if "403" in t or "unauthorized" in t or "forbidden" in t:
        return CF_FAIL_DENIED
    if "context deadline exceeded" in t or "timeout" in t or "timed out" in t:
        return CF_FAIL_TIMEOUT
    if ("network is unreachable" in t or "dial tcp" in t
            or "no such host" in t or "connection refused" in t):
        return CF_FAIL_NET
    return None


def cf_failure_advice(kind):
    """失败原因 -> (标题, [给人看的建议])；识别不出来时返回 (None, [])"""
    if kind == CF_FAIL_RATE:
        return ("Cloudflare 限流了（HTTP 429）", [
            "免费快速隧道（trycloudflare）对同一个出口 IP 有频率限制，短时间内建太多次会直接 429。",
            "校园网 / 运营商 NAT 是很多人共用一个公网 IP，更容易踩这条限制。",
            "1）等 5–10 分钟，限流窗口过去再点一次，一般第二次就通了。",
            "2）换条网络试（手机热点是另一个出口 IP）。",
            "3）不想等：直接用 P2P 直连 —— 不走 Cloudflare，也就没有这个限制。",
        ])
    if kind == CF_FAIL_DENIED:
        return ("Cloudflare 拒绝了这次请求（403 / 未授权）", [
            "这个出口 IP 可能被 Cloudflare 标记了，或者出网被中间设备拦了。",
            "换个网络再试；长时间不恢复就只能改用 P2P 直连。",
        ])
    if kind == CF_FAIL_TIMEOUT:
        return ("等 trycloudflare.com 回应超时", [
            "到 Cloudflare 这条出网不通（DNS 污染或被拦）。",
            "网络正常的话，几秒内就会返回隧道地址，不会卡住。",
            "实在不通就用 P2P 直连。",
        ])
    if kind == CF_FAIL_NET:
        return ("网络到不了 Cloudflare", [
            "看下面原始输出里的地址：dial tcp / no such host 多半是 DNS 或出网问题。",
            "换网络，或者改用 P2P 直连。",
        ])
    return (None, [])


def set_clipboard(text):
    """写 Windows 剪贴板（不依赖额外包）"""
    try:
        from ctypes import wintypes
        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        k32.GlobalAlloc.restype = ctypes.c_void_p
        k32.GlobalLock.argtypes = [ctypes.c_void_p]
        k32.GlobalLock.restype = ctypes.c_void_p
        k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        k32.GlobalFree.argtypes = [ctypes.c_void_p]
        u32.OpenClipboard.argtypes = [wintypes.HWND]
        u32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
        u32.SetClipboardData.restype = ctypes.c_void_p
        data = str(text)
        buf = ctypes.create_unicode_buffer(data)
        size = (len(data) + 1) * ctypes.sizeof(ctypes.c_wchar)
        if not u32.OpenClipboard(None):
            return False
        try:
            u32.EmptyClipboard()
            h = k32.GlobalAlloc(GMEM_MOVEABLE, size)
            if not h:
                return False
            p = k32.GlobalLock(h)
            if not p:
                k32.GlobalFree(h)
                return False
            ctypes.memmove(p, buf, size)
            k32.GlobalUnlock(h)
            if not u32.SetClipboardData(CF_UNICODETEXT, h):
                k32.GlobalFree(h)
                return False
            return True
        finally:
            u32.CloseClipboard()
    except Exception:
        return False


# ================= 带访问口令的静态文件服务 =================
class SecureShareHandler(http.server.SimpleHTTPRequestHandler):
    """所有请求必须带 /<token>/ 前缀，否则 404；避免链接外泄后被随便翻目录"""

    server_version = "Share/1.0"
    sys_version = ""

    def __init__(self, *args, token="", **kwargs):
        self.token = token or ""
        super().__init__(*args, **kwargs)

    def _strip_token(self):
        if not self.token:
            return True
        prefix = "/" + self.token
        parts = urlsplit(self.path)
        path = parts.path
        if path == prefix or path == prefix + "/":
            self.path = "/"
            return True
        if path.startswith(prefix + "/"):
            self.path = path[len(prefix):]
            if parts.query:
                self.path += "?" + parts.query
            return True
        return False

    def _deny(self):
        self.send_error(404, "Not Found")

    def do_GET(self):
        if not self._strip_token():
            return self._deny()
        return super().do_GET()

    def do_HEAD(self):
        if not self._strip_token():
            return self._deny()
        return super().do_HEAD()

    def do_POST(self):
        self._deny()

    def log_message(self, fmt, *args):
        pass


class ThreadingTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64


TRANSFER_INDEX = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>局域网快传</title>
<style>
 body{font-family:system-ui,"Microsoft YaHei",sans-serif;background:#111;color:#eee;
      margin:0;padding:22px;line-height:1.6}
 h1{font-size:20px;margin:0 0 4px}
 p.tip{color:#888;margin:0 0 18px;font-size:13px}
 ul{list-style:none;padding:0;margin:0}
 li{background:#1e1e1e;border-radius:10px;padding:12px 16px;margin-bottom:8px;
    display:flex;justify-content:space-between;align-items:center;gap:12px}
 a{color:#6cb6ff;text-decoration:none;word-break:break-all}
 a:hover{text-decoration:underline}
 .s{color:#888;font-size:13px;white-space:nowrap}
</style></head><body>
<h1>局域网快传</h1>
<p class="tip">同一个房间（或同一局域网）里，点文件名直接下载。</p>
<ul>%s</ul>
</body></html>"""


class TransferHandler(http.server.BaseHTTPRequestHandler):
    """局域网快传：只服务本次选中的文件，路径里带随机 token，猜不到就 404"""

    server_version = "CyberBoxTransfer"

    def __init__(self, *args, mapping=None, token="", log=None, **kwargs):
        self.mapping = mapping if mapping is not None else {}
        self.token = token or ""
        self.log_fn = log or (lambda m: None)
        super().__init__(*args, **kwargs)

    def log_message(self, fmt, *args):     # 别把每个请求都写到 stderr
        pass

    # ---------- 内部 ----------
    def _plain(self, code, text):
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _not_found(self):
        self._plain(404, "404 —— 链接不对，或者快传已经关掉了")

    def _index(self):
        rows = []
        for name, path in sorted(self.mapping.items()):
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            rows.append('<li><a href="f/%s">%s</a><span class="s">%s</span></li>'
                        % (urllib.parse.quote(name), html.escape(name), human_size(size)))
        body = (TRANSFER_INDEX % ("".join(rows) or "<li>（没有文件）</li>")).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_file(self, path, name):
        try:
            size = os.path.getsize(path)
            fp = open(path, "rb")
        except OSError:
            return self._not_found()
        with fp:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''%s" % urllib.parse.quote(name))
            self.end_headers()
            if self.command == "HEAD":
                return
            sent = 0
            try:
                while True:
                    chunk = fp.read(256 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    sent += len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
        self.log_fn("[↑] %s 下载了 %s（%s）"
                    % (self.client_address[0], name, human_size(sent)))

    # ---------- 路由 ----------
    def _dispatch(self):
        path = urllib.parse.urlsplit(self.path).path
        prefix = "/" + self.token
        if not self.token or not path.startswith(prefix):
            return self._not_found()
        rest = path[len(prefix):].strip("/")
        if not rest:
            return self._index()
        if rest.startswith("f/"):
            name = urllib.parse.unquote(rest[2:])
            target = self.mapping.get(name)
            if target and os.path.isfile(target):
                return self._send_file(target, name)
        return self._not_found()

    def do_GET(self):
        self._dispatch()

    def do_HEAD(self):
        self._dispatch()


class App(ctk.CTk):
    def __init__(self):
        super().__init__()

        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        win_w, win_h = min(900, sw - 40), min(720, sh - 90)
        self.title("%s v%s" % (APP_NAME, APP_VERSION))
        self.geometry("%dx%d" % (win_w, win_h))
        self.minsize(min(820, win_w), min(600, win_h))

        self.cf_proc = None
        self.et_proc = None
        self.httpd = None
        self.http_token = ""
        self._busy_cf = False
        self._tunnel_reported = False
        self._cf_fail = None
        self._et_started_at = 0.0
        self._et_ready = False
        self._et_vip = ""
        self._user_stopped = False
        self._reconnect_tries = 0
        self._reconnect_job = None

        # 局域网快传
        self.transfer_files = []
        self.transfer_server = None
        self.transfer_token = ""
        self.transfer_url = ""

        self.log_queue = queue.Queue()
        self.ui_queue = queue.Queue()

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._drain)
        self.log(f"系统就绪。管理员权限：{'是' if is_admin() else '否'}")
        if not is_admin():
            self.log("[⚠️] 当前不是管理员：EasyTier 建虚拟网卡可能需要管理员权限，"
                     "P2P 连不上时请右键「以管理员身份运行」。")

    # ================= UI =================
    def _build_ui(self):
        head = ctk.CTkFrame(self, fg_color="transparent")
        head.pack(fill="x", padx=20, pady=(12, 2))
        ctk.CTkLabel(head, text="🌐 " + APP_NAME, font=ctk.CTkFont(size=23, weight="bold")).pack(side="left")
        self.badge_admin = ctk.CTkLabel(head, text="", corner_radius=10, padx=10, height=24,
                                        font=ctk.CTkFont(size=11))
        self.badge_admin.pack(side="right")
        if is_admin():
            self.badge_admin.configure(text="管理员", fg_color="#1F5F3F", text_color="#C9F7D9")
        else:
            self.badge_admin.configure(text="非管理员", fg_color="#6B4A11", text_color="#FFE0A3")

        self.tabview = ctk.CTkTabview(self)
        self.tabview.add("内网穿透 (Web)")
        self.tabview.add("P2P 虚拟局域网 (联机)")
        self.tabview.add("联机大厅")
        self.tabview.add("局域网快传")

        self._build_tab_share()
        self._build_tab_p2p()
        self._build_tab_lobby()
        self._build_tab_transfer()

        self.log_box = ctk.CTkTextbox(self, height=128, font=("Consolas", 12),
                                      text_color="#00FF00", fg_color="#1E1E1E")

        status = ctk.CTkFrame(self, fg_color="transparent")
        self.lbl_st_server = ctk.CTkLabel(status, text="● 本地服务：停止", text_color="gray",
                                          font=ctk.CTkFont(size=12))
        self.lbl_st_server.pack(side="left")
        self.lbl_st_cf = ctk.CTkLabel(status, text="● 穿透：未开启", text_color="gray",
                                      font=ctk.CTkFont(size=12))
        self.lbl_st_cf.pack(side="left", padx=(18, 0))
        self.lbl_st_p2p = ctk.CTkLabel(status, text="● P2P：未连接", text_color="gray",
                                       font=ctk.CTkFont(size=12))
        self.lbl_st_p2p.pack(side="left", padx=(18, 0))

        # 底部两块先按 bottom 摆好，剩下的高度全给 tabview；
        # 否则标签页内容一多，状态栏就会被挤出窗口（之前局域网快传页就是这样）
        status.pack(side="bottom", fill="x", padx=20, pady=(0, 10))
        self.log_box.pack(side="bottom", padx=16, pady=(0, 4), fill="both", expand=False)
        self.tabview.pack(side="top", padx=16, pady=(6, 4), fill="both", expand=True)

    # ---------- Tab 1 ----------
    def _build_tab_share(self):
        tab = self.tabview.tab("内网穿透 (Web)")

        frame_dir = ctk.CTkFrame(tab)
        frame_dir.pack(fill="x", padx=10, pady=(10, 6))
        ctk.CTkLabel(frame_dir, text="🌍 共享目录:").pack(side="left", padx=5)
        self.entry_dir = ctk.CTkEntry(frame_dir, width=380, state="readonly")
        default_dir = os.path.join(os.path.expanduser("~"), "Desktop", "PublicShare")
        try:
            os.makedirs(default_dir, exist_ok=True)
        except OSError:
            default_dir = os.path.join(os.path.expanduser("~"), "PublicShare")
            os.makedirs(default_dir, exist_ok=True)
        self.entry_dir.configure(state="normal")
        self.entry_dir.insert(0, default_dir)
        self.entry_dir.configure(state="readonly")
        self.entry_dir.pack(side="left", padx=5)
        ctk.CTkButton(frame_dir, text="📁 选择", width=80, command=self.select_dir).pack(side="left", padx=5)

        self.lbl_dir_info = ctk.CTkLabel(tab, text="", text_color="gray", font=ctk.CTkFont(size=11))
        self.lbl_dir_info.pack(anchor="w", padx=18)
        self._refresh_dir_info()

        frame_ctrl = ctk.CTkFrame(tab)
        frame_ctrl.pack(fill="x", padx=10, pady=8)
        ctk.CTkLabel(frame_ctrl, text="本地端口:").pack(side="left", padx=5)
        self.entry_port = ctk.CTkEntry(frame_ctrl, width=80)
        self.entry_port.insert(0, "8000")
        self.entry_port.pack(side="left", padx=5)

        self.btn_server = ctk.CTkButton(frame_ctrl, text="📦 启动本地服务", width=130,
                                        fg_color="#555555", command=self.toggle_local_server)
        self.btn_server.pack(side="left", padx=(10, 6))
        self.btn_cf = ctk.CTkButton(frame_ctrl, text="🚀 开启穿透", width=130,
                                    font=ctk.CTkFont(weight="bold"), command=self.toggle_cf)
        self.btn_cf.pack(side="left", padx=6)

        frame_url = ctk.CTkFrame(tab)
        frame_url.pack(fill="x", padx=10, pady=(4, 6))
        self.entry_url = ctk.CTkEntry(frame_url, width=430, placeholder_text="穿透成功后这里出现公网链接")
        self.entry_url.pack(side="left", padx=5)
        self.btn_copy_url = ctk.CTkButton(frame_url, text="📋 复制", width=70,
                                          command=self.copy_url)
        self.btn_copy_url.pack(side="left", padx=(4, 4))
        self.btn_open_url = ctk.CTkButton(frame_url, text="🔗 打开", width=70, fg_color="#555555",
                                          command=self.open_url)
        self.btn_open_url.pack(side="left", padx=2)

        tip = ctk.CTkLabel(
            tab, anchor="w", justify="left", text_color="gray", font=ctk.CTkFont(size=11),
            text="· 链接形如 https://xxx.trycloudflare.com/<访问口令>/，口令随每次穿透随机生成，没有口令一律 404。\n"
                 "· 别把带口令的链接发到公开群；cloudflared 每次重启链接都会变。\n"
                 "· 穿透期间本机 HTTP 服务只监听 127.0.0.1，外部只能经 Cloudflare 进来。")
        tip.pack(fill="x", padx=18, pady=(2, 8))

    # ---------- Tab 2 ----------
    def _build_tab_p2p(self):
        tab = self.tabview.tab("P2P 虚拟局域网 (联机)")
        last = load_last_room()

        ctk.CTkLabel(tab, text="基于 EasyTier 引擎 · 类似 ZeroTier 的 P2P 联机方案",
                     text_color="gray").pack(pady=(8, 10))

        frame = ctk.CTkFrame(tab)
        frame.pack(fill="x", padx=16, pady=4)

        ctk.CTkLabel(frame, text="房间名称:").grid(row=0, column=0, padx=10, pady=8, sticky="e")
        self.entry_room = ctk.CTkEntry(frame, width=220, placeholder_text="英文/数字，比如 mc_server")
        self.entry_room.grid(row=0, column=1, padx=10, pady=8, sticky="w")
        if last:
            self.entry_room.insert(0, last.get("room", ""))

        ctk.CTkLabel(frame, text="房间密码:").grid(row=1, column=0, padx=10, pady=8, sticky="e")
        pwd_row = ctk.CTkFrame(frame, fg_color="transparent")
        pwd_row.grid(row=1, column=1, padx=10, pady=8, sticky="w")
        self.entry_pwd = ctk.CTkEntry(pwd_row, width=160, show="*")
        self.entry_pwd.insert(0, last.get("secret") if last else random_secret(12))
        self.entry_pwd.pack(side="left")
        ctk.CTkButton(pwd_row, text="🎲", width=34, fg_color="#555555",
                      command=self.regen_pwd).pack(side="left", padx=(6, 6))
        ctk.CTkButton(pwd_row, text="📋 复制房间信息", width=130, fg_color="#555555",
                      command=self.copy_room_info).pack(side="left")
        ctk.CTkButton(pwd_row, text="导入房间", width=100, fg_color="#555555",
                      command=self.import_room).pack(side="left", padx=(6, 0))

        ctk.CTkLabel(frame, text="虚拟 IP (选填):").grid(row=2, column=0, padx=10, pady=8, sticky="e")
        self.entry_ip = ctk.CTkEntry(frame, width=220, placeholder_text="留空自动分配（DHCP），如 10.126.0.5")
        self.entry_ip.grid(row=2, column=1, padx=10, pady=8, sticky="w")
        if last and last.get("vip"):
            self.entry_ip.insert(0, last["vip"])

        ctk.CTkLabel(frame, text="中继服务器:").grid(row=3, column=0, padx=10, pady=8, sticky="e")
        relay_row = ctk.CTkFrame(frame, fg_color="transparent")
        relay_row.grid(row=3, column=1, padx=10, pady=8, sticky="w")
        self.entry_relay = ctk.CTkEntry(relay_row, width=320)
        relay_default = DEFAULT_RELAY
        if last and last.get("relays"):
            relay_default = ";".join(last["relays"])
        self.entry_relay.insert(0, relay_default)
        self.entry_relay.pack(side="left")
        self.relay_menu = ctk.CTkOptionMenu(
            relay_row, width=170, values=[name for name, _ in RELAY_PRESETS],
            command=self._on_relay_preset)
        self.relay_menu.set("选预设…")
        self.relay_menu.pack(side="left", padx=(8, 0))
        ctk.CTkButton(relay_row, text="管理", width=64, fg_color="#555555",
                      command=self.open_relay_manager).pack(side="left", padx=(6, 0))
        ctk.CTkButton(relay_row, text="IPv6", width=64, fg_color="#555555",
                      command=self.open_ipv6_helper).pack(side="left", padx=(6, 0))

        self.btn_p2p = ctk.CTkButton(tab, text="🔗 一键加入虚拟局域网", height=40, width=260,
                                     font=ctk.CTkFont(size=15, weight="bold"), command=self.toggle_p2p)
        self.btn_p2p.pack(pady=14)

        self.lbl_p2p_ip = ctk.CTkLabel(tab, text="", text_color="#00FF00", font=("Consolas", 14))
        self.lbl_p2p_ip.pack()

        ctk.CTkLabel(
            tab, anchor="w", justify="left", text_color="gray", font=ctk.CTkFont(size=11),
            text="· 你和朋友填相同的房间名 + 密码即可组网；房间名只允许字母/数字/下划线/短横线。\n"
                 "· 中继会自动测速，挑最快的那个；公共/社区中继是第三方服务，"
                 "连接元数据会经过它，数据由 EasyTier 加密。\n"
                 "· 密码请用随机生成的那串，别用 123456 —— 公共中继上猜房间名+弱密码是能蹭进别人局域网的。"
        ).pack(fill="x", padx=18, pady=(6, 8))

        if last:
            self.log("[i] 已填入上次的房间「%s」，直接点加入即可（想换就改）" % last.get("room"))

    # ---------- Tab 3: 联机大厅 ----------
    def _build_tab_lobby(self):
        tab = self.tabview.tab("联机大厅")

        top = ctk.CTkFrame(tab, fg_color="transparent")
        top.pack(fill="x", padx=12, pady=(10, 4))
        self.lbl_lobby = ctk.CTkLabel(top, text="● 房间：未连接", font=ctk.CTkFont(size=13))
        self.lbl_lobby.pack(side="left")
        ctk.CTkButton(top, text="刷新", width=72, fg_color="#555555",
                      command=self.refresh_lobby).pack(side="right")
        ctk.CTkButton(top, text="房间二维码", width=108, fg_color="#555555",
                      command=self.show_qr).pack(side="right", padx=(0, 8))

        self.txt_peers = ctk.CTkTextbox(tab, height=132, font=("Consolas", 11),
                                        fg_color="#1E1E1E", text_color="#D6E4FF")
        self.txt_peers.pack(fill="x", padx=12, pady=(0, 6))
        self.txt_peers.insert("end", "加入房间后点「刷新」，这里显示成员和线路质量。\n")
        self.txt_peers.configure(state="disabled")

        ctl = ctk.CTkFrame(tab, fg_color="transparent")
        ctl.pack(fill="x", padx=12, pady=(0, 4))
        self.btn_scan = ctk.CTkButton(ctl, text="扫描房间里的服务", width=170,
                                      command=self.scan_lobby)
        self.btn_scan.pack(side="left")
        self.lbl_scan = ctk.CTkLabel(ctl, text="", text_color="gray",
                                     font=ctk.CTkFont(size=12))
        self.lbl_scan.pack(side="left", padx=10)

        self.scan_frame = ctk.CTkScrollableFrame(tab, fg_color="transparent")
        self.scan_frame.pack(fill="both", expand=True, padx=12, pady=(0, 8))

    # ---------- Tab 4: 局域网快传 ----------
    def _build_tab_transfer(self):
        tab = self.tabview.tab("局域网快传")

        ctl = ctk.CTkFrame(tab, fg_color="transparent")
        ctl.pack(side="top", fill="x", padx=12, pady=(10, 4))
        ctk.CTkButton(ctl, text="选择文件", width=100,
                      command=self.add_transfer_files).pack(side="left")
        ctk.CTkButton(ctl, text="清空", width=64, fg_color="#555555",
                      command=self.clear_transfer_files).pack(side="left", padx=6)
        ctk.CTkLabel(ctl, text="端口:").pack(side="left", padx=(14, 4))
        self.entry_tport = ctk.CTkEntry(ctl, width=70)
        self.entry_tport.insert(0, "8100")
        self.entry_tport.pack(side="left")
        self.btn_transfer = ctk.CTkButton(ctl, text="开始快传", width=110,
                                          command=self.toggle_transfer)
        self.btn_transfer.pack(side="left", padx=12)

        # 先摆底部的两块，剩下的高度留给文件列表（否则底部状态栏会被挤出窗口）
        tips = ctk.CTkLabel(
            tab, anchor="w", justify="left", text_color="gray", font=ctk.CTkFont(size=11),
            text="· 只发你选中的文件；链接里带一次性口令，猜不到路径一律 404。\n"
                 "· 走虚拟局域网，不经过公网、不吃 Cloudflare 限流；对方不用装本工具。\n"
                 "· 还没加入房间时链接是 127.0.0.1，只有本机能打开。")
        tips.pack(side="bottom", fill="x", padx=16, pady=(2, 8))

        row = ctk.CTkFrame(tab, fg_color="transparent")
        row.pack(side="bottom", fill="x", padx=12, pady=(0, 6))
        self.entry_turl = ctk.CTkEntry(row, placeholder_text="开始后这里出现分享链接")
        self.entry_turl.pack(side="left", fill="x", expand=True)
        ctk.CTkButton(row, text="复制", width=64,
                      command=lambda: self._copy_text(self.entry_turl.get().strip())
                      ).pack(side="left", padx=4)
        ctk.CTkButton(row, text="二维码", width=74, fg_color="#555555",
                      command=self.show_transfer_qr).pack(side="left")

        self.transfer_frame = ctk.CTkScrollableFrame(tab)
        self.transfer_frame.pack(fill="both", expand=True, padx=12, pady=(2, 6))
        ctk.CTkLabel(self.transfer_frame, text_color="gray", justify="left",
                     text="还没选文件。\n选好后点「开始快传」，把链接或二维码发给对方，"
                          "对方用浏览器打开就能下载。").pack(anchor="w", pady=6)

    # ================= 线程 → UI =================
    def log(self, msg):
        self.log_queue.put(str(msg))

    def post(self, fn):
        self.ui_queue.put(fn)

    def _drain(self):
        while not self.ui_queue.empty():
            try:
                self.ui_queue.get_nowait()()
            except Exception:
                pass
        while not self.log_queue.empty():
            try:
                msg = self.log_queue.get_nowait()
            except Exception:
                break
            self.log_box.insert("end", msg + "\n")
            self.log_box.see("end")
        try:
            lines = int(self.log_box.index("end-1c").split(".")[0])
        except Exception:
            lines = 0
        if lines > LOG_MAX_LINES:
            self.log_box.delete("1.0", "%d.0" % (LOG_TRIM_LINES + 1))
        self.after(100, self._drain)

    def _set_status(self, which, text, color):
        lbl = {"server": self.lbl_st_server, "cf": self.lbl_st_cf, "p2p": self.lbl_st_p2p}[which]
        lbl.configure(text=text, text_color=color)

    # ================= Tab1: 本地服务 =================
    def _refresh_dir_info(self):
        path = self.entry_dir.get()
        count, total = dir_stats(path)
        self.lbl_dir_info.configure(
            text="该目录下 %d 个文件、%.1f MB —— 穿透后这些文件都能通过公网链接访问"
                 % (count, total / 1024 / 1024))

    def select_dir(self):
        folder = filedialog.askdirectory(title="选择要暴露的文件夹")
        if folder:
            self.entry_dir.configure(state="normal")
            self.entry_dir.delete(0, "end")
            self.entry_dir.insert(0, folder)
            self.entry_dir.configure(state="readonly")
            self._refresh_dir_info()
            self.log(f"[*] 共享目录已更改为: {folder}")

    def toggle_local_server(self):
        if self.httpd is None:
            try:
                port = int(self.entry_port.get().strip())
            except ValueError:
                return messagebox.showwarning("错误", "端口必须是 1~65535 的整数！")
            if not (1 <= port <= 65535):
                return messagebox.showwarning("错误", "端口必须是 1~65535 的整数！")

            directory = self.entry_dir.get()
            if not os.path.isdir(directory):
                return messagebox.showwarning("错误", "共享目录不存在")

            self.http_token = random_token(10)
            try:
                handler = functools.partial(SecureShareHandler, directory=directory,
                                            token=self.http_token)
                self.httpd = ThreadingTCPServer(("127.0.0.1", port), handler)
            except OSError as e:
                self.httpd = None
                self.log(f"[❌] 端口 {port} 启动失败: {e}（是否被占用？）")
                return messagebox.showerror("错误", f"端口 {port} 启动失败：{e}")

            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
            self.btn_server.configure(text="🛑 停止服务", fg_color="#8B0000")
            self._set_status("server", "● 本地服务：运行中 (127.0.0.1:%d)" % port, "#7FE08A")
            self.log(f"[✅] 本地服务启动 | 端口 {port} | 访问口令 {self.http_token}")
        else:
            self._stop_server()
            self.log("[*] 本地服务已停止。")

    def _stop_server(self):
        if self.httpd is not None:
            try:
                self.httpd.shutdown()
                self.httpd.server_close()
            except Exception:
                pass
            self.httpd = None
        self.btn_server.configure(text="📦 启动本地服务", fg_color="#555555")
        self._set_status("server", "● 本地服务：停止", "gray")

    # ================= Tab1: cloudflared =================
    def toggle_cf(self):
        if self._busy_cf:
            return
        if self.cf_proc is not None:
            return self.stop_cf()

        if self.httpd is None:
            return messagebox.showwarning("提示", "请先启动本地服务！")

        directory = self.entry_dir.get()
        count, total = dir_stats(directory)
        if not messagebox.askyesno(
                "确认要暴露到公网？",
                "即将把下面这个目录通过 Cloudflare 临时隧道发布到公网：\n\n"
                f"{directory}\n\n"
                f"包含 {count} 个文件（{total / 1024 / 1024:.1f} MB）。\n\n"
                "链接带随机访问口令，但拿到完整链接的人可以浏览/下载这些文件。\n"
                "确认继续吗？"):
            return

        cf_path = find_bin("cloudflared.exe")
        if not cf_path:
            return messagebox.showerror(
                "错误", "找不到 cloudflared.exe！\n请把它放到 bin 目录（或 exe 同目录）。")

        port = self.entry_port.get().strip()
        cmd = [cf_path, "--no-autoupdate", "tunnel", "--url", "http://127.0.0.1:%s" % port]
        self._busy_cf = True
        self._tunnel_reported = False
        self._cf_fail = None
        self.btn_cf.configure(text="⏳ 连接中...", state="disabled")
        self._set_status("cf", "● 穿透：连接中...", "#FFD166")
        self.log("[*] 正在启动 cloudflared 快速隧道...")

        proc = self._spawn(cmd, self._read_cf_output, assign="cf_proc")
        if proc is None:
            self._busy_cf = False
            self.btn_cf.configure(text="🚀 开启穿透", state="normal")
            self._set_status("cf", "● 穿透：未开启", "gray")
            return

    def _spawn(self, cmd, reader, assign=None):
        """启动子进程 + 读取线程；失败返回 None（并恢复 UI）"""
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, encoding="utf-8", errors="ignore",
                startupinfo=get_startupinfo())
        except Exception as e:
            self.log(f"[❌] 启动失败: {e}")
            return None
        # 先登记进程，再起读取线程，避免「URL 已经出来了但 self.xxx_proc 还是 None」的竞态
        if assign:
            setattr(self, assign, proc)
        assign_to_kill_job(proc)      # 本程序退出时连带收掉，别留孤儿占着 11010
        threading.Thread(target=reader, args=(proc,), daemon=True).start()
        return proc

    def _read_cf_output(self, proc):
        tail = []
        try:
            for line in proc.stdout:
                line = line.rstrip("\n")
                if line:
                    tail.append(line)
                    if len(tail) > 20:
                        del tail[0]
                if self.cf_proc is proc and self._cf_fail is None:
                    kind = classify_cf_failure(line)
                    if kind:
                        self._cf_fail = kind
                match = re.search(r"https://[a-zA-Z0-9.-]+\.trycloudflare\.com", line or "")
                if match and self.cf_proc is proc and not self._tunnel_reported:
                    # cloudflared 会在多行里重复打印同一个 URL，只认第一次
                    self._tunnel_reported = True
                    url = match.group(0) + "/" + self.http_token + "/"
                    self.post(lambda u=url: self._on_tunnel_ready(u))
        finally:
            proc.wait()
            if self.cf_proc is proc:
                self.cf_proc = None
                err = "\n".join(tail[-6:])
                self.post(lambda e=err: self._on_tunnel_closed(e))

    def _on_tunnel_ready(self, url):
        if self.cf_proc is None:
            return
        if self.entry_url.get() == url:
            return
        self._busy_cf = False
        self.entry_url.delete(0, "end")
        self.entry_url.insert(0, url)
        self.btn_cf.configure(text="🛑 断开穿透", state="normal", fg_color="#8B0000")
        self._set_status("cf", "● 穿透：已开启", "#7FE08A")
        self.log(f"[🎉] 穿透成功: {url}")

    def _on_tunnel_closed(self, err):
        self._busy_cf = False
        self.btn_cf.configure(text="🚀 开启穿透", state="normal", fg_color=["#3B8ED0", "#1F6AA5"])
        self._set_status("cf", "● 穿透：未开启", "gray")
        if self.entry_url.get():
            self.log("[*] 隧道已断开。")
        else:
            title, tips = cf_failure_advice(self._cf_fail)
            if title:
                self.log(f"[❌] {title}")
                for t in tips:
                    self.log("    " + t)
                self.log("[*] cloudflared 原始输出（供排查）：")
            else:
                self.log("[❌] 隧道没能建立，cloudflared 输出如下：")
            for line in (err or "").splitlines():
                self.log("    " + line)

    def stop_cf(self, wait=False):
        proc = self.cf_proc
        self.cf_proc = None
        if proc is not None:
            self._terminate(proc, wait)
        self._busy_cf = False
        self.btn_cf.configure(text="🚀 开启穿透", state="normal", fg_color=["#3B8ED0", "#1F6AA5"])
        self.entry_url.delete(0, "end")
        self._set_status("cf", "● 穿透：未开启", "gray")
        self.log("[*] 正在断开穿透...")

    def copy_url(self):
        url = self.entry_url.get().strip()
        if not url:
            return messagebox.showinfo("提示", "还没有可复制的链接")
        if set_clipboard(url):
            self.log("[📋] 链接已复制到剪贴板")

    def open_url(self):
        url = self.entry_url.get().strip()
        if not url:
            return messagebox.showinfo("提示", "还没有可打开的链接")
        import webbrowser
        webbrowser.open(url)

    # ================= Tab2: EasyTier =================
    def regen_pwd(self):
        self.entry_pwd.delete(0, "end")
        self.entry_pwd.insert(0, random_secret(12))

    def open_ipv6_helper(self):
        """列出公网 IPv6、复制直连地址、放行入站防火墙"""
        win = ctk.CTkToplevel(self)
        win.title("IPv6 直连助手")
        win.geometry("660x430")
        win.transient(self)
        win.after(120, win.grab_set)

        ctk.CTkLabel(win, text="双方都有公网 IPv6 时，可以不经过中继直接互连",
                     font=ctk.CTkFont(size=13, weight="bold")).pack(pady=(12, 2))
        ctk.CTkLabel(win, text="把你的地址发给对方、填进「中继服务器」；对方也这样填你的地址。",
                     text_color="gray", font=ctk.CTkFont(size=11)).pack(pady=(0, 8))

        box = ctk.CTkTextbox(win, height=110, font=("Consolas", 11))
        box.pack(fill="x", padx=16, pady=4)
        box.insert("end", "正在查询本机 IPv6…")
        box.configure(state="disabled")

        state = {"rows": []}

        def render(rows):
            box.configure(state="normal")
            box.delete("1.0", "end")
            if not rows:
                box.insert("end", "没查到公网 IPv6。\n"
                                  "可能原因：宽带没下发 / 路由器没开 IPv6 / 只有临时地址。")
            else:
                for addr, temp, prefix in rows:
                    box.insert("end", "%s /%d%s\n" % (
                        addr, prefix,
                        "   <- 临时地址，会变，不适合给别人" if temp else "   <- 稳定，推荐"))
            box.configure(state="disabled")

        def refresh():
            def worker():
                rows = list_global_ipv6()
                state["rows"] = rows
                self.post(lambda: render(rows))
            threading.Thread(target=worker, daemon=True).start()

        def copy_addr():
            rows = [r for r in state["rows"] if not r[1]] or state["rows"]
            if not rows:
                return messagebox.showinfo("提示", "没查到可用的 IPv6 地址")
            uri = "tcp://[%s]:11010" % rows[0][0]
            if set_clipboard(uri):
                self.log("[📋] 已复制直连地址：%s" % uri)
                messagebox.showinfo("已复制", "把这个发给对方，让他填进「中继服务器」：\n\n" + uri)

        def open_firewall():
            def worker():
                results = add_firewall_rules(11010)
                lines = ["%s %s — %s" % ("✅" if ok else "❌", name, info)
                         for name, ok, info in results]
                self.post(lambda: self.log("[*] 防火墙：\n    " + "\n    ".join(lines)))
                self.post(lambda: messagebox.showinfo(
                    "防火墙", "\n".join(lines) + "\n\n仍然连不通的话，检查路由器的 IPv6 防火墙。"))
            threading.Thread(target=worker, daemon=True).start()

        row = ctk.CTkFrame(win, fg_color="transparent")
        row.pack(pady=8)
        ctk.CTkButton(row, text="刷新", width=80, fg_color="#555555",
                      command=refresh).pack(side="left", padx=6)
        ctk.CTkButton(row, text="复制稳定地址", width=120, command=copy_addr).pack(side="left", padx=6)
        ctk.CTkButton(row, text="放行防火墙 11010", width=140, fg_color="#8B5A00",
                      command=open_firewall).pack(side="left", padx=6)
        ctk.CTkButton(row, text="关闭", width=80, fg_color="#555555",
                      command=win.destroy).pack(side="left", padx=6)

        ctk.CTkLabel(win, text="注意：\n"
                               "· 标「临时」的是 Windows 隐私地址，会定期变，别给别人\n"
                               "· Windows 防火墙默认拦入站，点「放行防火墙」才会放行 11010\n"
                               "· 很多光猫/路由器的 IPv6 防火墙默认也拦入站，需要单独放行（或关闭）\n"
                               "· 前缀（/64 前面那段）在重播号后可能变，变了要重新发地址",
                     text_color="gray", font=ctk.CTkFont(size=11),
                     justify="left", wraplength=620, anchor="w").pack(fill="x", padx=18, pady=(0, 10))

        refresh()

    def open_relay_manager(self):
        """添加 / 删除 / 批量测速自己的中继，存到 %APPDATA%\\CyberBox\\relays.json"""
        win = ctk.CTkToplevel(self)
        win.title("中继管理")
        win.geometry("640x470")
        win.transient(self)
        win.after(120, win.grab_set)

        ctk.CTkLabel(win, text="一行一个中继地址，支持 IPv6 写法：tcp://[2408:xxxx::1]:11010",
                     text_color="gray", font=ctk.CTkFont(size=11)).pack(pady=(12, 4))

        box = ctk.CTkTextbox(win, height=180, font=("Consolas", 12))
        box.pack(fill="x", padx=16, pady=6)
        saved = load_my_relays()
        box.insert("end", "\n".join(saved or [DEFAULT_RELAY, COMMUNITY_RELAY]))

        lbl = ctk.CTkLabel(win, text="", justify="left", anchor="w",
                           font=("Consolas", 11), wraplength=590)
        lbl.pack(fill="x", padx=16, pady=(0, 4))

        row = ctk.CTkFrame(win, fg_color="transparent")
        row.pack(pady=6)

        def do_save():
            uris = split_relays(box.get("1.0", "end"))
            result = save_my_relays(uris)
            if result is None:
                return messagebox.showerror("保存失败", "写入失败：%s" % RELAY_STORE)
            self.log("[*] 已保存 %d 个中继到 %s" % (len(result), RELAY_STORE))
            win.destroy()

        def do_save_and_test():
            uris = split_relays(box.get("1.0", "end"))
            result = save_my_relays(uris)
            if result is None:
                return messagebox.showerror("保存失败", "写入失败：%s" % RELAY_STORE)
            self.log("[*] 已保存 %d 个中继，开始测速…" % len(result))
            lbl.configure(text="测速中…")

            def worker():
                rows = probe_relays(result, timeout=3.0)
                lines = ["%s %-36s %s" % ("✅" if ok else "❌", uri, msg)
                         for uri, ok, _ms, msg in rows]
                text = "\n".join(lines)
                self.post(lambda: lbl.configure(text=text))
                self.post(lambda: self.log("[*] 测速结果：\n    " + "\n    ".join(lines)))

            threading.Thread(target=worker, daemon=True).start()

        ctk.CTkButton(row, text="保存", width=90, command=do_save).pack(side="left", padx=6)
        ctk.CTkButton(row, text="保存并测速", width=120,
                      command=do_save_and_test).pack(side="left", padx=6)
        ctk.CTkButton(row, text="深度测试", width=100, fg_color="#8B5A00",
                      command=lambda: do_deep_test()).pack(side="left", padx=6)
        ctk.CTkButton(row, text="关闭", width=80, fg_color="#555555",
                      command=win.destroy).pack(side="left", padx=6)

        def do_deep_test():
            """逐个真跑一遍 EasyTier 握手：TCP 通不代表能用"""
            if self.et_proc is not None:
                return messagebox.showwarning(
                    "先断开", "深度测试要占用本机 11010 端口，\n请先退出当前的虚拟局域网再测。")
            uris = split_relays(box.get("1.0", "end"))
            if not uris:
                return messagebox.showinfo("提示", "先填几个中继地址")
            lbl.configure(text="深度测试中（每个约 9 秒）…")
            self.log("[*] 深度测试 %d 个中继（每个约 9 秒，会真跑一次握手）…" % len(uris))

            def worker():
                lines = []
                for uri in uris:
                    ok, msg = deep_test_relay(uri, seconds=9)
                    line = "%s %-36s %s" % ("✅" if ok else "❌", uri, msg)
                    lines.append(line)
                    self.post(lambda t="\n".join(lines): lbl.configure(text=t))
                self.post(lambda: self.log("[*] 深度测试结果：\n    " + "\n    ".join(lines)))

            threading.Thread(target=worker, daemon=True).start()

        ctk.CTkLabel(win, text="提示：这里只是「书签」，能不能连取决于节点是否在线；"
                               "「测速」只验证 TCP 能否连上，「深度测试」才真正试握手"
                               "（TCP 通但握手失败很常见）。",
                     text_color="gray", font=ctk.CTkFont(size=11),
                     wraplength=590).pack(pady=(4, 10))

    def _on_relay_preset(self, name):
        for label, uri in RELAY_PRESETS:
            if label == name:
                self.entry_relay.delete(0, "end")
                self.entry_relay.insert(0, uri)
                if "社区" in label:
                    self.log("[!] 社区节点是第三方公益服：连接元数据会经过它，介意请自建中继。")
                return

    def copy_room_info(self):
        room = self.entry_room.get().strip()
        pwd = self.entry_pwd.get().strip()
        if not room:
            return messagebox.showinfo("提示", "先填房间名")
        text = f"房间名：{room}\n密码：{pwd}\n中继：{self.entry_relay.get().strip()}"
        if set_clipboard(text):
            self.log("[📋] 房间信息已复制，发给朋友即可")

    # ---------- 联机大厅 ----------
    def _current_vip(self):
        return (self._et_vip or "").strip() or self.entry_ip.get().strip()

    def _copy_text(self, text):
        if set_clipboard(text):
            self.log(f"[📋] 已复制: {text}")

    def _set_peers_text(self, text):
        self.txt_peers.configure(state="normal")
        self.txt_peers.delete("1.0", "end")
        self.txt_peers.insert("end", text)
        self.txt_peers.configure(state="disabled")

    def refresh_lobby(self):
        if self.et_proc is None:
            self.lbl_lobby.configure(text="● 房间：未连接", text_color="gray")
            self._set_peers_text("还没加入房间。\n"
                                 "去「P2P 虚拟局域网」标签页点「一键加入虚拟局域网」，再回来刷新。")
            return
        self.lbl_lobby.configure(text="● 正在读取房间信息…", text_color="#FFD166")
        threading.Thread(target=self._refresh_lobby_worker, daemon=True).start()

    def _refresh_lobby_worker(self):
        peers = run_et_cli("peer", "list")
        node = run_et_cli("node")
        self.post(lambda: self._render_lobby(peers, node))

    def _render_lobby(self, peer_out, node_out):
        if peer_out is None:
            self.lbl_lobby.configure(text="● 房间：读不到节点信息", text_color="#FF6B6B")
            self._set_peers_text(
                "读不到 easytier-cli.exe 的输出。\n\n"
                "常见原因：\n"
                "  · 房间还没连上（先看上一个标签页是否显示已就绪）\n"
                "  · bin 目录里缺 easytier-cli.exe\n"
                "  · 本机 15888 端口被别的程序占了")
            return

        my_ip = parse_virtual_ip(node_out or "")
        rows = parse_peer_table(peer_out)
        members = [r for r in rows if r["ip"]]
        relays = [r for r in rows if not r["ip"]]
        total = len(members) + 1                      # 加上自己

        self.lbl_lobby.configure(
            text="● 房间：%d 人（含你）" % total
                 + ("  ·  中继/公共节点 %d 个" % len(relays) if relays else ""),
            text_color="#7FE08A")

        head = "  %-16s %-5s %-5s %-10s %-6s %s" % ("虚拟 IP", "线路", "协议", "延迟", "丢包", "主机")
        lines = [head, "  " + "-" * 62]
        lines.append("  %-16s %-5s %-5s %-10s %-6s %s"
                     % (my_ip or "?", "本机", "-", "-", "-", "（你）"))
        for m in members:
            lines.append("  %-16s %-5s %-5s %-10s %-6s %s"
                         % (m["ip"], cost_label(m["cost"]), m["tunnel"],
                            m["lat"], m["loss"], m["host"][:26]))
        if relays:
            lines.append("")
            for r in relays:
                lines.append("  中继：%s（%s）" % (r["host"][:34], r["cost"]))
        if not members:
            lines.append("")
            lines.append("  现在房间里只有你 —— 点右边「房间二维码」发给朋友。")
        self._set_peers_text("\n".join(lines))

    def scan_lobby(self):
        if self.et_proc is None:
            return messagebox.showinfo("提示", "先加入房间，再扫房间里开了什么服务")
        self.btn_scan.configure(state="disabled", text="扫描中…")
        self.lbl_scan.configure(text="正在探测常见端口（约 5 秒）…", text_color="#FFD166")
        threading.Thread(target=self._scan_worker, daemon=True).start()

    def _scan_worker(self):
        node = run_et_cli("node")
        my_ip = parse_virtual_ip(node or "") or self._et_vip
        if not my_ip:
            self.post(lambda: self._scan_done([], "没读到本机虚拟 IP，先确认房间已就绪"))
            return
        self.log("[*] 开始扫描 %s.0/24 的常见服务端口…" % ".".join(my_ip.split(".")[:3]))
        found = scan_services(subnet_hosts(my_ip))
        self.post(lambda: self._scan_done(found, None))

    def _scan_done(self, found, err):
        self.btn_scan.configure(state="normal", text="扫描房间里的服务")
        if err:
            self.lbl_scan.configure(text=err, text_color="#FF6B6B")
            return
        for w in self.scan_frame.winfo_children():
            w.destroy()
        if not found:
            self.lbl_scan.configure(text="没发现开放的服务", text_color="gray")
            ctk.CTkLabel(self.scan_frame,
                         text="房间里没人开服（或者被防火墙拦了）。\n"
                              "让别人先开游戏 / 服务，再点一次。",
                         text_color="gray", justify="left").pack(anchor="w", pady=8)
            return
        self.lbl_scan.configure(text="发现 %d 个服务" % len(found), text_color="#7FE08A")
        self.log("[+] 扫到 " + ", ".join("%s:%d" % (ip, port) for ip, port, _ in found))
        for ip, port, name in found:
            row = ctk.CTkFrame(self.scan_frame, fg_color="#2B2B2B", corner_radius=8)
            row.pack(fill="x", pady=2, padx=2)
            ctk.CTkLabel(row, text=name, width=130, anchor="w",
                         font=ctk.CTkFont(size=12, weight="bold")).pack(side="left", padx=(10, 0))
            ctk.CTkLabel(row, text="%s:%d" % (ip, port), width=180, anchor="w",
                         font=("Consolas", 12)).pack(side="left")
            addr = "%s:%d" % (ip, port)
            ctk.CTkButton(row, text="复制", width=56, height=24, fg_color="#555555",
                          command=lambda s=addr: self._copy_text(s)).pack(side="right", padx=8)

    # ---------- 局域网快传 ----------
    def add_transfer_files(self):
        paths = filedialog.askopenfilenames(title="选择要快传的文件（可多选）")
        for p in paths:
            if p and p not in self.transfer_files:
                self.transfer_files.append(p)
        if paths:
            self._render_transfer_files()
            self.log("[+] 已选 %d 个文件，共 %d 个待传" % (len(paths), len(self.transfer_files)))

    def clear_transfer_files(self):
        if self.transfer_server is not None:
            self._stop_transfer()
        self.transfer_files = []
        self._render_transfer_files()

    def _remove_transfer_file(self, path):
        if path in self.transfer_files:
            self.transfer_files.remove(path)
        self._render_transfer_files()

    def _render_transfer_files(self):
        for w in self.transfer_frame.winfo_children():
            w.destroy()
        if not self.transfer_files:
            ctk.CTkLabel(self.transfer_frame, text_color="gray",
                         text="还没选文件。选好后点「开始快传」，把链接或二维码发给对方，\n"
                              "对方用浏览器打开就能下载。").pack(anchor="w", pady=6)
            return
        for p in list(self.transfer_files):
            row = ctk.CTkFrame(self.transfer_frame, fg_color="transparent")
            row.pack(fill="x", pady=1)
            try:
                size = human_size(os.path.getsize(p))
            except OSError:
                size = "文件不见了"
            ctk.CTkLabel(row, text=os.path.basename(p)[:40], anchor="w",
                         font=ctk.CTkFont(size=12)).pack(side="left")
            ctk.CTkLabel(row, text=size, width=80, anchor="e", text_color="gray",
                         font=ctk.CTkFont(size=11)).pack(side="left", padx=8)
            ctk.CTkButton(row, text="×", width=26, height=22, fg_color="#555555",
                          command=lambda q=p: self._remove_transfer_file(q)
                          ).pack(side="right")

    def toggle_transfer(self):
        if self.transfer_server is not None:
            return self._stop_transfer()
        self._start_transfer()

    def _start_transfer(self):
        if not self.transfer_files:
            return messagebox.showinfo("提示", "先点「选择文件」选几个要传的文件")
        port_s = self.entry_tport.get().strip()
        if not port_s.isdigit() or not (1 <= int(port_s) <= 65535):
            return messagebox.showwarning("提示", "端口填写不对，应该在 1-65535 之间")
        port = int(port_s)

        mapping = {}
        for p in self.transfer_files:
            mapping[os.path.basename(p)] = p
        if not mapping:
            return messagebox.showinfo("提示", "没有可传的文件")

        self.transfer_token = random_token(10)
        handler = functools.partial(TransferHandler, mapping=mapping,
                                    token=self.transfer_token, log=self.log)
        try:
            server = ThreadingTCPServer(("0.0.0.0", port), handler)
        except OSError as e:
            return messagebox.showerror(
                "启动失败", "端口 %d 起不来：%s\n\n换个端口，或者看看是不是上次的快传没关。" % (port, e))

        self.transfer_server = server
        threading.Thread(target=server.serve_forever, daemon=True).start()

        host = self._et_vip or "127.0.0.1"
        self.transfer_url = "http://%s:%d/%s/" % (host, port, self.transfer_token)
        self.entry_turl.delete(0, "end")
        self.entry_turl.insert(0, self.transfer_url)
        self.btn_transfer.configure(text="停止快传", fg_color="#8B0000")
        self.log("[*] 快传已开启：%s（%d 个文件）" % (self.transfer_url, len(mapping)))
        if not self._et_vip:
            self.log("[!] 还没加入房间，链接里的 127.0.0.1 只有本机能打开")

    def _stop_transfer(self):
        server = self.transfer_server
        self.transfer_server = None
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
            self.log("[*] 快传已停止")
        self.transfer_url = ""
        self.entry_turl.delete(0, "end")
        self.btn_transfer.configure(text="开始快传", fg_color=["#3B8ED0", "#1F6AA5"])

    def show_transfer_qr(self):
        url = self.entry_turl.get().strip()
        if not url:
            return messagebox.showinfo("提示", "先点「开始快传」")
        self._qr_dialog("快传二维码", url, "对方扫码/输入这个地址，浏览器里直接下载")

    # ---------- 二维码弹窗（房间 / 快传 共用） ----------
    def _qr_dialog(self, title, text, hint):
        win = ctk.CTkToplevel(self)
        win.title(title)
        win.geometry("400x560")
        win.transient(self)
        win.after(120, win.grab_set)

        try:
            img = make_qr_image(text, box=7)
            cimg = ctk.CTkImage(light_image=img, dark_image=img, size=(280, 280))
            lbl = ctk.CTkLabel(win, image=cimg, text="")
            lbl._qr_ref = cimg          # 别让 GC 把图回收了
            lbl.pack(pady=(16, 4))
        except Exception as e:
            ctk.CTkLabel(win, text="二维码生成失败：%s" % e,
                         text_color="#FF6B6B").pack(pady=20)

        ctk.CTkLabel(win, text=hint, text_color="gray",
                     font=ctk.CTkFont(size=11)).pack()
        box = ctk.CTkTextbox(win, height=92, font=("Consolas", 10))
        box.pack(fill="x", padx=16, pady=8)
        box.insert("end", text)
        row = ctk.CTkFrame(win, fg_color="transparent")
        row.pack(pady=4)
        ctk.CTkButton(row, text="复制", width=90,
                      command=lambda: self._copy_text(text)).pack(side="left", padx=6)
        ctk.CTkButton(row, text="关闭", width=80, fg_color="#555555",
                      command=win.destroy).pack(side="left", padx=6)
        return win

    def show_qr(self):
        room = self.entry_room.get().strip()
        pwd = self.entry_pwd.get().strip()
        if not room or not pwd:
            return messagebox.showinfo("提示", "先填房间名和密码")
        code = build_share_code(room, pwd, split_relays(self.entry_relay.get()),
                                self._current_vip())
        return self._qr_dialog("房间二维码", code,
                               "朋友点「导入房间」粘贴这串，或直接扫码")

    def import_room(self):
        try:
            text = self.clipboard_get()
        except Exception:
            text = ""
        data = parse_share_code(text)
        if not data:
            return messagebox.showwarning(
                "导入失败",
                "剪贴板里没有有效的房间分享码。\n\n"
                "让对方点「房间二维码」→「复制分享码」，你复制后再点这里。")
        self.entry_room.delete(0, "end")
        self.entry_room.insert(0, data["room"])
        self.entry_pwd.delete(0, "end")
        self.entry_pwd.insert(0, data["secret"])
        if data["relays"]:
            self.entry_relay.delete(0, "end")
            self.entry_relay.insert(0, ";".join(data["relays"]))
        if data["vip"]:
            self.entry_ip.delete(0, "end")
            self.entry_ip.insert(0, data["vip"])
        self.log("[+] 已导入房间「%s」，直接点加入即可" % data["room"])

    def toggle_p2p(self):
        if self.et_proc is not None:
            return self.stop_p2p()

        self._user_stopped = False
        self._cancel_reconnect()

        room = self.entry_room.get().strip()
        pwd = self.entry_pwd.get().strip()
        vip = self.entry_ip.get().strip()
        relays = split_relays(self.entry_relay.get())

        if not room or not pwd:
            return messagebox.showwarning("提示", "房间名和密码不能为空！")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", room):
            return messagebox.showwarning("提示", "房间名只能用字母/数字/下划线/短横线，最多 64 字符")
        if len(pwd) < 8:
            if not messagebox.askyesno("密码太短", "房间密码短于 8 位，公共中继上有被猜中的风险。\n仍要继续吗？"):
                return
        if vip and not re.fullmatch(r"(\d{1,3}\.){3}\d{1,3}", vip):
            return messagebox.showwarning("提示", "虚拟 IP 格式不对，应该像 10.126.0.5；留空则自动分配")
        if vip and any(int(x) > 255 for x in vip.split(".")):
            return messagebox.showwarning("提示", "虚拟 IP 每段不能超过 255")
        if not relays:
            return messagebox.showwarning("提示", "中继地址不能为空")
        for r in relays:
            if not re.fullmatch(r"[a-zA-Z0-9]+://[^:/\s]+:\d{1,5}", r):
                return messagebox.showwarning(
                    "提示", "中继地址格式不对：%s\n应该像 tcp://host:11010" % r)

        et_path = find_bin("easytier-core.exe")
        if not et_path:
            return messagebox.showerror(
                "错误", "找不到 easytier-core.exe！\n请把它放到 bin 目录（或 exe 同目录）。")
        if not find_bin("wintun.dll"):
            self.log("[⚠️] 没找到 wintun.dll，EasyTier 可能建不了虚拟网卡")
        if not is_admin():
            self.log("[⚠️] 当前不是管理员，EasyTier 创建虚拟网卡大概率会失败")

        # 起之前先看看有没有上一次残留的 EasyTier 占着 11010：
        # 被任务管理器强杀 / 程序崩溃时，子进程会活下来，下一次就会报 10048
        stale = find_easytier_processes()
        if stale:
            self.log("[!] 发现 %d 个残留的 EasyTier 进程：PID %s"
                     % (len(stale), ", ".join(str(p) for p in stale)))
            if messagebox.askyesno(
                    "有残留进程",
                    "检测到 %d 个上次没退干净的 EasyTier 进程：\n\nPID：%s\n\n"
                    "它们占着 11010 端口，新连接会直接失败。\n先结束它们再继续吗？"
                    % (len(stale), ", ".join(str(p) for p in stale))):
                for pid in stale:
                    kill_process(pid)
                time.sleep(0.8)
                self.log("[*] 已清理残留进程")
            else:
                self.log("[!] 保留了残留进程，连接大概率会因端口占用失败")

        self.btn_p2p.configure(text="⏳ 正在检测中继…", state="disabled")
        self._set_status("p2p", "● P2P：检测中继…", "#FFD166")
        self.log(f"[*] 正在加入房间: {room}")

        # 中继测速 + 版本探测都要起子进程/连网，放后台做，别卡界面
        def prepare():
            candidates = list(dict.fromkeys(relays + load_my_relays() + [COMMUNITY_RELAY]))
            results = probe_relays(candidates, timeout=3.0)
            major = probe_easytier_major(et_path)
            self.post(lambda: self._after_relay_check(et_path, room, pwd, vip, results, major))

        threading.Thread(target=prepare, daemon=True).start()

    def _after_relay_check(self, et_path, room, pwd, vip, results, major, retried=False):
        ok_rows = []
        for uri, ok, ms, msg in results:
            if ok:
                ok_rows.append((uri, ms))
                self.log("[✅] 中继 TCP 可达：%s — %s" % (uri, msg))
            else:
                self.log("[❌] 中继不可用：%s — %s" % (uri, msg))

        if not ok_rows:
            detail = "\n".join("· %s：%s" % (r[0], r[3]) for r in results)

            # 第一层：探测偶尔会超时，先给一次重测机会
            if not retried and messagebox.askyesno(
                    "中继都连不上",
                    "试过的中继全部不可用：\n\n%s\n\n"
                    "探测偶尔会因为网络抖动超时，要现在重新测一次吗？" % detail):
                self.btn_p2p.configure(text="⏳ 正在重新测速…", state="disabled")
                self._set_status("p2p", "● P2P：重新测速…", "#FFD166")
                self.log("[*] 重新测速…")

                def again():
                    candidates = list(dict.fromkeys(
                        split_relays(self.entry_relay.get())
                        + load_my_relays() + [COMMUNITY_RELAY]))
                    res = probe_relays(candidates, timeout=3.0)
                    self.post(lambda: self._after_relay_check(
                        et_path, room, pwd, vip, res, major, True))

                threading.Thread(target=again, daemon=True).start()
                return

            # 第二层：明确告知"继续也没用"，要不要强行继续由用户决定
            if messagebox.askyesno(
                    "强行继续？",
                    "中继确实连不上（不是探测超时的问题）。\n\n"
                    "继续的话 EasyTier 会一直重连，基本不可能组网成功，\n"
                    "只适合配合日志排查。\n\n仍要继续吗？"):
                self.log("[!] 中继已知不可用，仍按你的要求继续尝试")
                self._start_p2p(et_path, room, pwd, [r[0] for r in results], vip, major)
                return

            self.btn_p2p.configure(text="🔗 一键加入虚拟局域网", state="normal")
            self._set_status("p2p", "● P2P：未连接", "gray")
            return

        ok_relays = [u for u, _ms in ok_rows]
        self.log("[*] 测速完成：%s 最快（%d ms），共 %d 个可用"
                 % (ok_relays[0], int(ok_rows[0][1] or 0), len(ok_relays)))

        configured = split_relays(self.entry_relay.get())
        if not configured or configured[0] != ok_relays[0]:
            self.entry_relay.delete(0, "end")
            self.entry_relay.insert(0, ok_relays[0])
            self.log("[!] 已自动把中继换成最快的那一个：%s" % ok_relays[0])

        if any(("easytier.cn" in r) or ("225284.xyz" in r) for r in ok_relays):
            self.log("[!] 公共/社区中继是第三方服务：连接元数据会经过它，数据由 EasyTier 加密。")

        self._start_p2p(et_path, room, pwd, ok_relays, vip, major)

    def _start_p2p(self, et_path, room, pwd, relays, vip, major):
        cmd = build_et_command(et_path, room, pwd, relays, vip, major)
        self._et_vip = vip
        save_last_room(room, pwd, relays, vip)
        self._user_stopped = False
        flag_style = "短参数(1.x)" if (major is not None and major < 2) else "长参数(2.x)"
        self.log("[*] EasyTier %s，使用%s，中继 %d 个" % (
            ("v%d" % major) if major else "版本未知", flag_style, len(relays)))

        self._et_started_at = time.time()
        self._et_ready = False
        self._et_peer_seen = False
        self._et_relay_errors = 0
        proc = self._spawn(cmd, self._read_et_output, assign="et_proc")
        if proc is None:
            self.btn_p2p.configure(text="🔗 一键加入虚拟局域网", state="normal")
            self._set_status("p2p", "● P2P：未连接", "gray")
            return
        threading.Thread(target=self._ip_watchdog, args=(proc,), daemon=True).start()

    def _ip_watchdog(self, proc):
        """12 秒还没拿到 IP：先分清是「连不上中继」还是「连上了但没网卡」"""
        time.sleep(12)
        if self.et_proc is proc and not self._et_ready:
            relay = ", ".join(split_relays(self.entry_relay.get())[:2]) or "（空）"
            if not getattr(self, "_et_peer_seen", False):
                # 一次都没连上对端：别再甩锅给"网卡/管理员"
                self.log("[⚠️] 12 秒内一次都没连上中继（已经失败 %d 次）。"
                         % getattr(self, "_et_relay_errors", 0))
                self.log("    中继：%s" % relay)
                self.log("    这不是网卡问题：中继本身挂了，或者你到它的这条出网不通。")
                self.log("    可以：换成自己的中继 / 用 IPv6 地址直连 / 稍后再试。")
                self.post(lambda: self._set_status("p2p", "● P2P：中继连不上", "#FF6B6B"))
                return
            self.log("[⚠️] 已经连上中继，但 12 秒内没拿到虚拟 IP。")
            self.log("    常见原因：不是管理员（建不了虚拟网卡）、EasyTier 网卡被系统禁用、或对方不在线。")
            self.log("    可以打开「网络连接」看有没有名为 easytier 的网卡。")
            self.post(lambda: self._set_status("p2p", "● P2P：已连中继，但未拿到虚拟 IP", "#FFD166"))

    def _read_et_output(self, proc):
        """读 EasyTier 输出；把多行错误堆栈折叠掉，别刷屏"""
        ip = None
        last_error = ""
        in_error_block = False
        err_count = 0
        last_flush = time.time()

        def flush_errors(force=False):
            nonlocal err_count, last_flush
            if err_count and (force or time.time() - last_flush >= 5):
                self.log("[!] 连接中继失败 %d 次（错误堆栈已折叠）" % err_count)
                err_count = 0
                last_flush = time.time()
                self.post(lambda: self._set_status("p2p", "● P2P：中继连不上，重试中…", "#FF6B6B"))

        for line in proc.stdout:
            clean = (line or "").rstrip()
            if not clean.strip():
                continue
            low = clean.lower()

            # 错误块：`connect to peer error` 后面跟着十几行结构体，全部吞掉
            if "connect to peer error" in low or "dns lookup_ip failed" in low:
                err_count += 1
                self._et_relay_errors = getattr(self, "_et_relay_errors", 0) + 1
                in_error_block = True
                if not last_error:
                    if "dns lookup_ip failed" in low:
                        last_error = "中继域名解析失败（NXDomain）"
                    else:
                        last_error = "连接中继失败"
                flush_errors()
                continue
            if in_error_block:
                if re.match(r"^\d{4}-\d{2}-\d{2}T", clean.strip()):
                    in_error_block = False      # 新的日志行了，错误块结束
                else:
                    continue                     # 堆栈续行，丢掉
            if err_count:
                flush_errors()

            self.log("[EasyTier] " + clean.strip())
            if ("new peer connection added" in low or "new peer added" in low
                    or "peer connected" in low):
                self._et_peer_seen = True
            if "error" in low or "unexpected argument" in low:
                last_error = clean.strip()[:160]
            if ip is None:
                cand = extract_virtual_ip(clean, getattr(self, "_et_vip", ""))
                if cand:
                    ip = cand
                    # 这里先落状态：万一进程下一秒就没了，_on_p2p_closed 也能知道"曾经连上过"
                    self._et_ready = True
                    self.post(lambda v=ip: self._on_p2p_ready(v))
                elif "tun device ready" in low:
                    self.post(lambda: self._set_status(
                        "p2p", "● P2P：网卡已就绪，等分配 IP…", "#FFD166"))
        flush_errors(force=True)
        proc.wait()
        code = proc.returncode
        if self.et_proc is proc:
            self.et_proc = None
            fast_exit = (time.time() - getattr(self, "_et_started_at", 0)) < 8
            running = (time.time() - getattr(self, "_et_started_at", 0))
            self.log("[*] EasyTier 进程已退出（exit code=%s，运行了 %.1f 秒）"
                     % (code, running))
            if last_error:
                self.log("    最后一条错误：%s" % last_error[:160])
            self.post(lambda e=last_error, f=fast_exit, c=code:
                      self._on_p2p_closed(e, f, c))

    def _on_p2p_ready(self, ip):
        if self.et_proc is None:
            return
        self._et_ready = True
        self._reconnect_tries = 0
        self.btn_p2p.configure(text="🛑 退出虚拟局域网", state="normal", fg_color="#8B0000")
        self.lbl_p2p_ip.configure(text=f"本机虚拟 IP：{ip}  （朋友用这个 IP 连你）")
        self._set_status("p2p", f"● P2P：已连接 ({ip})", "#7FE08A")
        # 连上后顺手把大厅拉起来：人数、队友、线路一眼能看到
        self.after(1200, self.refresh_lobby)

    def _on_p2p_closed(self, last_error="", fast_exit=False, exit_code=None):
        was_ready = getattr(self, "_et_ready", False)
        self.btn_p2p.configure(text="🔗 一键加入虚拟局域网", state="normal",
                               fg_color=["#3B8ED0", "#1F6AA5"])
        self.lbl_p2p_ip.configure(text="")
        self._set_status("p2p", "● P2P：未连接", "gray")
        if fast_exit and not was_ready:
            if is_port_conflict(last_error):
                self._handle_port_conflict()
                return
            self.log("[❌] EasyTier 没能启动。常见原因：")
            self.log("    · 本机 11010 端口被别的程序（或上一次没退干净的 EasyTier）占用")
            self.log("    · 不是管理员（建虚拟网卡需要）")
            self.log("    · bin 里的 easytier-core 版本和参数不匹配（程序会自动识别 1.x/2.x）")
            self.log("    · 端口/防火墙/中继不可用")
            if last_error:
                self.log("    最后一条错误：" + last_error[:160])
        elif was_ready and not self._user_stopped:
            # 已经连上过又掉了：明确说是"意外退出"，带上退出码
            self.log("[!] 已经连上过，但 EasyTier 意外退出了（exit code=%s）。" % exit_code)
            self.log("    · code=0 通常是被别的东西正常关掉的（杀软/计划任务/手动结束）")
            self.log("    · code 非 0 多半是它自己出错，上面几行日志里会有原因")
        else:
            self.log("[*] P2P 网络已断开。")

        # 意外断开（不是用户点的退出）→ 指数退避自动重连
        if was_ready and not self._user_stopped:
            self._schedule_reconnect()

    def _schedule_reconnect(self):
        if self._reconnect_job is not None or self._user_stopped:
            return
        if self._reconnect_tries >= 5:
            self.log("[!] 自动重连 5 次都没成功，先停下；点「一键加入」可以手动再试。")
            self._reconnect_tries = 0
            return
        delay = min(60, 5 * (2 ** self._reconnect_tries))
        self._reconnect_tries += 1
        self.log("[!] 连接断了，%d 秒后自动重连（第 %d/5 次）" % (delay, self._reconnect_tries))
        self._set_status("p2p", "● P2P：%d 秒后重连…" % delay, "#FFD166")

        def fire():
            self._reconnect_job = None
            if self._user_stopped or self.et_proc is not None:
                return
            self.toggle_p2p()

        self._reconnect_job = self.after(delay * 1000, fire)

    def _cancel_reconnect(self):
        if self._reconnect_job is not None:
            try:
                self.after_cancel(self._reconnect_job)
            except Exception:
                pass
            self._reconnect_job = None

    def _handle_port_conflict(self):
        """11010 被占：多半是上一次的 EasyTier 没退干净（被任务管理器强杀 / 程序崩溃）"""
        pids = find_easytier_processes()
        self.log("[❌] EasyTier 起不来：本机 11010 端口已被占用（os error 10048）。")
        if not pids:
            self.log("    没找到残留的 easytier-core 进程，可能是别的程序占了 11010。")
            self.log("    可以换个端口试：用 netstat -ano | findstr 11010 看是谁。")
            return
        self.log("    检测到残留进程 PID：%s" % ", ".join(str(p) for p in pids))
        if not messagebox.askyesno(
                "端口被占用",
                "本机 11010 端口被一个残留的 EasyTier 进程占着：\n\n"
                "PID：%s\n\n"
                "一般都是上次被强杀/崩溃后没退干净。结束它们并重新加入吗？"
                % ", ".join(str(p) for p in pids)):
            return
        killed = [p for p in pids if kill_process(p)]
        self.log("[*] 已结束 %d 个残留进程，2 秒后重试…" % len(killed))
        self.after(2000, self.toggle_p2p)

    def stop_p2p(self, wait=False):
        self._user_stopped = True
        self._cancel_reconnect()
        self._reconnect_tries = 0
        proc = self.et_proc
        self.et_proc = None
        if proc is not None:
            self._terminate(proc, wait)
        self._on_p2p_closed()

    # ================= 通用 =================
    @staticmethod
    def _terminate(proc, wait=False):
        """terminate；wait=True 时等它退出（退出程序用），否则后台等 5 秒再 kill"""
        try:
            proc.terminate()
        except Exception:
            pass
        if wait:
            try:
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            return

        def _reaper():
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        threading.Thread(target=_reaper, daemon=True).start()

    def _on_close(self):
        busy = []
        if self.cf_proc is not None:
            busy.append("内网穿透")
        if self.et_proc is not None:
            busy.append("P2P 连接")
        if self.transfer_server is not None:
            busy.append("局域网快传")
        if busy:
            if not messagebox.askyesno("确认退出", "正在运行：%s\n退出会断开这些连接，确定吗？" % "、".join(busy)):
                return
        self._user_stopped = True
        self._cancel_reconnect()
        self.stop_cf(wait=True)
        self.stop_p2p(wait=True)
        self._stop_transfer()
        self._stop_server()
        self.destroy()


if __name__ == "__main__":
    app = App()
    app.mainloop()
