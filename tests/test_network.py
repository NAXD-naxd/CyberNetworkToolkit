"""网络工具箱核心逻辑自测

全部在 127.0.0.1 上跑，不依赖任何公网连接、不需要第三方二进制。
用法：python tests\\test_network.py
"""

import functools
import http.client
import os
import socket
import sys
import tempfile
import threading
import urllib.error
import urllib.request

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJ)

# CI 的 Windows 控制台默认是 cp1252，直接 print 中文会 UnicodeEncodeError
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import LocalTunnel as M

failures = []


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else "  -> " + str(extra)))
    if not cond:
        failures.append(name)


def http_get(url, timeout=5):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception as e:
        return None, str(e).encode()


class Serve:
    """在后台线程里起一个本地 HTTP 服务，退出时自动关"""

    def __init__(self, server):
        self.server = server
        self.thread = threading.Thread(target=server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.base = "http://%s:%d" % (host, port)
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        return False


print("== 1. 端口 ==")
p = M.free_port()
check("free_port 返回合法端口", isinstance(p, int) and 1024 < p < 65536, p)

s = socket.socket()
s.bind(("127.0.0.1", 0))
busy = s.getsockname()[1]
try:
    ok = False
    try:
        s2 = socket.socket()
        s2.bind(("127.0.0.1", busy))
        s2.close()
    except OSError:
        ok = True
    check("被占用的端口再 bind 会失败", ok)
finally:
    s.close()

check("is_port_conflict 命中 10048", M.is_port_conflict("Only one usage of each socket address ... 10048") is True)
check("is_port_conflict 命中 failed to listen",
      M.is_port_conflict("failed to listen on tcp://0.0.0.0:11010") is True)
check("is_port_conflict 不误报普通日志",
      M.is_port_conflict("peer connected, cost=p2p") is False)

print("== 2. 带口令的静态文件服务（只在 127.0.0.1）==")
tmp = tempfile.mkdtemp(prefix="net_test_")
old_cwd = os.getcwd()
try:
    with open(os.path.join(tmp, "hello.txt"), "w", encoding="utf-8") as f:
        f.write("hello from share")
    os.makedirs(os.path.join(tmp, "sub"))
    with open(os.path.join(tmp, "sub", "a.txt"), "w", encoding="utf-8") as f:
        f.write("nested")

    os.chdir(tmp)
    handler = functools.partial(M.SecureShareHandler, token="tok123")
    srv = M.ThreadingTCPServer(("127.0.0.1", 0), handler)
    with Serve(srv) as server:
        code, body = http_get(server.base + "/tok123/hello.txt")
        check("带口令能下载到文件", code == 200 and body == b"hello from share", (code, body[:40]))

        code, _ = http_get(server.base + "/hello.txt")
        check("不带口令一律 404", code == 404, code)

        code, _ = http_get(server.base + "/wrong/hello.txt")
        check("口令不对也是 404", code == 404, code)

        code, body = http_get(server.base + "/tok123/")
        check("目录页可访问（带口令）", code == 200, code)

        code, body = http_get(server.base + "/tok123/sub/a.txt")
        check("子目录文件可访问", code == 200 and body == b"nested", (code, body[:40]))
    os.chdir(tmp)

    print("== 3. 局域网快传（只服务选中的文件）==")
    shared = os.path.join(tmp, "big.bin")
    with open(shared, "wb") as f:
        f.write(b"\x00\x01\x02" * 1000)
    mapping = {"big.bin": shared, "gone.bin": os.path.join(tmp, "not-exist.bin")}
    th = functools.partial(M.TransferHandler, mapping=mapping, token="abc987")
    srv2 = M.ThreadingTCPServer(("127.0.0.1", 0), th)
    with Serve(srv2) as server:
        code, body = http_get(server.base + "/abc987/")
        check("首页能列出文件", code == 200 and "big.bin".encode() in body, code)

        code, body = http_get(server.base + "/abc987/f/big.bin")
        check("能下载映射里的文件", code == 200 and len(body) == 3000, (code, len(body)))

        code, _ = http_get(server.base + "/abc987/f/gone.bin")
        check("文件不存在返回 404", code == 404, code)

        code, _ = http_get(server.base + "/abc987/f/..%2F..%2Fetc%2Fpasswd")
        check("路径穿越被拒绝", code == 404, code)

        code, _ = http_get(server.base + "/nope/")
        check("口令不对返回 404", code == 404, code)
finally:
    os.chdir(old_cwd)

print("== 4. 中继地址规整 ==")
check("裸域名补 tcp 和默认端口", M.normalize_relay("relay.example.com") == "tcp://relay.example.com:11010",
      M.normalize_relay("relay.example.com"))
check("带端口保留", M.normalize_relay("1.2.3.4:12000") == "tcp://1.2.3.4:12000",
      M.normalize_relay("1.2.3.4:12000"))
check("已有的 udp 协议不动", M.normalize_relay("udp://x.example:11010") == "udp://x.example:11010",
      M.normalize_relay("udp://x.example:11010"))
check("空串返回空", M.normalize_relay("") == "")

check("parse_relay_uri 解析 IPv4", M.parse_relay_uri("tcp://1.2.3.4:11010") == ("1.2.3.4", 11010))
check("parse_relay_uri 解析 IPv6",
      M.parse_relay_uri("tcp://[2408:8207::1]:11010") == ("2408:8207::1", 11010),
      M.parse_relay_uri("tcp://[2408:8207::1]:11010"))
check("parse_relay_uri 拒绝乱写", M.parse_relay_uri("hello") is None)

check("split_relays 去重", M.split_relays("a.com, a.com，b.com:1234") == ["tcp://a.com:11010", "tcp://b.com:1234"],
      M.split_relays("a.com, a.com，b.com:1234"))

print("== 5. 分享码 ==")
code = M.build_share_code("mc_server", "s3cret42", ["tcp://public.easytier.cn:11010"], "10.126.0.9")
check("分享码带前缀", code.startswith(M.SHARE_PREFIX), code[:12])
parsed = M.parse_share_code(code)
check("分享码往返一致",
      parsed and parsed["room"] == "mc_server" and parsed["secret"] == "s3cret42"
      and parsed["vip"] == "10.126.0.9",
      parsed)
check("分享码能识别空格式", M.parse_share_code("随便一坨") is None)
check("分享码容忍前后空白与换行", (M.parse_share_code("  %s\n" % code) or {}).get("room") == "mc_server")

print("== 6. EasyTier 启动参数 ==")
cmd2 = M.build_et_command("et.exe", "room1", "pwd1", ["tcp://r:11010"], "10.126.0.5", major=2)
check("新版本用长参数", "--network-name" in cmd2 and "--network-secret" in cmd2, cmd2)
check("新版本带 peers", "--peers" in cmd2, cmd2)
check("新版本带虚拟 IP", "--ipv4" in cmd2 or "10.126.0.5" in cmd2, cmd2)

cmd1 = M.build_et_command("et.exe", "room1", "pwd1", ["tcp://r:11010"], "", major=1)
check("老版本用短参数", "-n" in cmd1 and "-p" in cmd1, cmd1)
check("老版本默认 DHCP", "-d" in cmd1, cmd1)

cmd_none = M.build_et_command("et.exe", "r", "p", [], "", major=None)
check("没有中继也能拼出命令", cmd_none[0] == "et.exe" and "--peers" not in cmd_none, cmd_none)

print("== 7. 各种解析 ==")
hosts = M.subnet_hosts("10.126.126.1")
check("子网主机数 /24-1", len(hosts) == 253, len(hosts))
check("子网排除自己", "10.126.126.1" not in hosts)
check("子网站首尾正确", hosts[0] == "10.126.126.2" and hosts[-1] == "10.126.126.254",
      (hosts[0], hosts[-1]))
check("非法 IP 返回空", M.subnet_hosts("abc") == [])

check("cost=p2p 显示直连", M.cost_label("p2p") == "直连")
check("cost=relay 显示中继", "中继" in M.cost_label("relay"))
check("未知 cost 原样返回", M.cost_label("weird") == "weird")

check("解析 Virtual IP", M.parse_virtual_ip("| Virtual IP | 10.126.0.9 |") == "10.126.0.9")
check("解析不到返回空", M.parse_virtual_ip("nothing here") == "")

check("human_size 1024 -> 1.0 KB", M.human_size(1024) == "1.0 KB", M.human_size(1024))

print("== 8. cloudflared 失败归类 ==")
check("429 -> 限流", M.classify_cf_failure("failed to request quick Tunnel: 429 Too Many Requests") == M.CF_FAIL_RATE)
check("403 -> 被拒", M.classify_cf_failure("request failed: 403 Forbidden") == M.CF_FAIL_DENIED)
check("timeout -> 超时", M.classify_cf_failure("context deadline exceeded") == M.CF_FAIL_TIMEOUT)
check("no such host -> 网络", M.classify_cf_failure("dial tcp: lookup api.trycloudflare.com: no such host") == M.CF_FAIL_NET)
check("正常输出不归类", M.classify_cf_failure("INF Registered tunnel connection") is None)

print("== 9. 路径与运行时 ==")
check("app_dir 指向项目根", os.path.samefile(M.app_dir(), PROJ), M.app_dir())
check("find_bin 找不到返回 None", M.find_bin("definitely-not-here.exe") is None)
check("find_bin 不抛异常", M.find_bin("cloudflared.exe") is None or os.path.exists(M.find_bin("cloudflared.exe")))
check("is_admin 返回布尔", isinstance(M.is_admin(), bool))
check("随机口令长度正确", len(M.random_secret(12)) == 12 and len(M.random_token(10)) == 10)
check("随机口令只用字母数字",
      all(ch.isalnum() for ch in M.random_secret(20) + M.random_token(20)))

try:
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)
except Exception:
    pass

print()
if failures:
    print("FAILED %d: %s" % (len(failures), failures))
    sys.exit(1)
print("ALL PASSED")
