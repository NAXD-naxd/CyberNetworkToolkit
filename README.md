<p align="center">
  <img src="https://img.shields.io/badge/%E2%9A%A0%EF%B8%8F_%E5%85%8D%E8%B4%A3%E5%A3%B0%E6%98%8E-%E4%BB%85%E9%99%90%E4%B8%AA%E4%BA%BA%E5%AD%A6%E4%B9%A0_%C2%B7_%E5%B1%80%E5%9F%9F%E7%BD%91%E4%BC%A0%E6%96%87%E4%BB%B6_%C2%B7_%E6%9C%8B%E5%8F%8B%E8%81%94%E6%9C%BA-dc2626?style=for-the-badge&labelColor=7f1d1d" alt="免责声明">
  <img src="https://img.shields.io/badge/CyberNetworkToolkit-%E7%BD%91%E7%BB%9C%E5%B7%A5%E5%85%B7%E7%AE%B1-1e40af?style=for-the-badge" alt="网络工具箱">
</p>

> ## ⚠️ 免责声明 · 使用前必读
>
> **本工具仅供个人学习、局域网文件传输、朋友间游戏联机测试使用。**
>
> **严禁用于搭建违法违规网站、非法穿透或任何违反当地法律法规的行为。**
>
> **使用者需自行承担所有网络行为产生的法律责任。**

# 网络工具箱 · CyberNetworkToolkit

一个 Windows 桌面小工具，把三件常做的事塞进一个窗口：

- **内网穿透** —— 把一个本地目录临时发布到公网（Cloudflare 快速隧道），带随机访问口令
- **P2P 联机** —— 基于 EasyTier 的虚拟局域网，和朋友一起玩《我的世界》《泰拉瑞亚》《星露谷》这类需要"同一个局域网"的游戏
- **局域网快传** —— 选几个文件，生成一个只在同一房间/同一局域网能打开的下载页

[![release](https://img.shields.io/github/v/release/NAXD-naxd/CyberNetworkToolkit?sort=semver&label=release)](https://github.com/NAXD-naxd/CyberNetworkToolkit/releases)
[![license](https://img.shields.io/github/license/NAXD-naxd/CyberNetworkToolkit)](LICENSE)
[![python](https://img.shields.io/badge/python-3.10%2B-blue)](LocalTunnel.py)
[![platform](https://img.shields.io/badge/platform-Windows-lightgrey)](#)

<p align="center">
  <img src="docs/p2p.png" width="820" alt="P2P 联机">
</p>

## 目录

- [功能](#功能)
- [截图](#截图)
- [快速开始](#快速开始)
- [内网穿透：原理与用法](#内网穿透原理与用法)
- [P2P 联机：怎么和朋友连上](#p2p-联机怎么和朋友连上)
- [局域网快传](#局域网快传)
- [安全设计](#安全设计)
- [常见问题（含杀软误报）](#常见问题含杀软误报)
- [构建与测试](#构建与测试)
- [项目结构](#项目结构)
- [第三方组件](#第三方组件)
- [License](#license)
- [English](#english)

## 功能

| 功能 | 做什么 | 依赖 |
|---|---|---|
| **内网穿透 (Web)** | 把本地目录用 Cloudflare 快速隧道发布到公网，链接带随机口令，没口令一律 404 | cloudflared |
| **P2P 虚拟局域网** | 输入房间名 + 密码，一键加入虚拟局域网；支持自定义虚拟 IP、自选/自建中继 | EasyTier |
| **联机大厅** | 看房间人数、成员、线路质量（直连/中继）、房间内开了哪些服务；生成房间二维码 | easytier-cli |
| **局域网快传** | 选中的文件生成下载页，同房间的人点开就下；只服务选中的文件 | 内置 HTTP 服务 |

## 截图

| 内网穿透 | P2P 联机 |
|---|---|
| ![](docs/share.png) | ![](docs/p2p.png) |
| **联机大厅** | **局域网快传** |
| ![](docs/lobby.png) | ![](docs/transfer.png) |

## 快速开始

### 方式一：下载 exe

到 [Releases](https://github.com/NAXD-naxd/CyberNetworkToolkit/releases) 下载 `CyberNetworkToolkit-v4.5.0.exe`（约 53 MB，已内置 cloudflared / EasyTier / 驱动），双击运行。

> exe 带了 `requireAdministrator` 清单，**双击就会弹 UAC**——EasyTier 建虚拟网卡必须要管理员权限，
> 这是功能需要，不是耍流氓。只想用内网穿透的话，也可以从源码运行，不需要提权。

### 方式二：从源码运行

```powershell
python -m pip install customtkinter
powershell -ExecutionPolicy Bypass -File scripts\fetch_bins.ps1   # 下载第三方二进制到 bin/
python LocalTunnel.py
```

需要 Python 3.10+。

`fetch_bins.ps1` 会从各家官方发布页下载 cloudflared、EasyTier（core + cli）、wintun、WinDivert，放进 `bin/`。
没有第三方二进制也能启动界面，只是点「内网穿透」「加入房间」时会提示找不到程序。

## 内网穿透：原理与用法

### 原理（三段）

```
浏览器  ──HTTPS──►  Cloudflare 边缘节点  ──隧道──►  cloudflared（你机器上）
                                                      │
                                                      ▼
                                              127.0.0.1:<随机端口>
                                                      │
                                                      ▼
                                       本工具内置的静态文件服务（带口令校验）
```

1. **cloudflared 主动向外连** Cloudflare，建立一条长连接（所以你家路由器**不需要**端口映射、不需要公网 IP）
2. Cloudflare 给你分配一个 `https://xxxx.trycloudflare.com` 的临时域名
3. 外面的人访问这个域名 → Cloudflare 顺着那条长连接把请求转给你本机的 `127.0.0.1:端口`
4. 本机的服务只监听 `127.0.0.1`，**外网无法直连**，只能从 Cloudflare 进来

### 用法

1. 选要分享的目录
2. 点「启动本地服务」——日志里会给出**访问口令**和 `127.0.0.1` 的本地链接（先自己点开确认一下）
3. 点「开启公网穿透」——等几秒，日志里出现 `https://xxx.trycloudflare.com/<口令>/`
4. 把这条**带口令**的链接发给对方

注意事项：

- 链接**每次重启都会变**，口令也是每次随机
- 免费快速隧道对同一个出口 IP 有频率限制，短时间内反复建会 429（界面会把 429 单独解释清楚）
- 别把带口令的链接发到公开群；口令就是唯一的一道门

## P2P 联机：怎么和朋友连上

EasyTier 会把你们几台机器放进同一个虚拟局域网（类似 ZeroTier / 蒲公英），游戏以为你们在同一个路由器下面。

### 主机（开游戏的那台）

1. 切到 **P2P 虚拟局域网** 页
2. 房间名称：随便起一个**别人猜不到**的英文名，比如 `mc-7f3a9c`
3. 房间密码：点输入框旁边的 🎲 随机生成（**别用 123456**，公共中继上房间名+弱密码等于没锁）
4. 中继服务器：默认官方节点即可；想更稳可以在「选预设」里换成自己的中继，或从联机大厅里挑延迟低的
5. 点「一键加入虚拟局域网」，等日志出现 `tun device ready` 和虚拟 IP
6. 回游戏里开房间（局域网联机 / 对局域网开放），记下游戏的端口（《我的世界》默认随机，会显示在聊天栏）

### 加入方

1. 同样切到 P2P 页
2. 房间名、密码填**完全一样**的（可以让主机点「复制房间信息」把分享码发给你，或者扫联机大厅里的二维码）
3. 加入后，在游戏里「多人游戏 → 直接连接」，输入主机虚拟 IP + 端口，例如 `10.126.0.5:25565`

### 小技巧

- **虚拟 IP** 留空会自动分配（DHCP）；想固定就用 `10.126.0.x` 这种同网段地址
- **联机大厅**里能看到房间里有谁、谁是直连谁是中继——直连延迟低，中继会多一跳
- 两边都显示「中继」时，说明 NAT 打洞没成功（对称型 NAT / 运营商 CGNAT），换中继节点或换人当主机试试

## 局域网快传

1. 切到 **局域网快传** 页，选几个文件（可以多选）
2. 点「开启快传」，得到一条 `http://<虚拟IP>:<端口>/<token>/` 的链接
3. 同一个房间（或同一个局域网）的人在浏览器里打开就能下载

只有**选中的文件**会被服务，其他路径一律 404；链接里的 token 是随机生成的，猜不到。

## 安全设计

| 点 | 做法 |
|---|---|
| 公网分享 | 所有请求必须带 `/<口令>/` 前缀，口令每次随机 10 位；不带口令返回 404 |
| 本地服务 | 只 `bind 127.0.0.1`，外网无法直连，只能经 Cloudflare 进来 |
| 房间密码 | 默认随机 12 位，不再用 `123456`；填弱密码时界面会提示 |
| 快传 | 只映射本次选中的文件，路径穿越（`../`）会被 404 |
| 客户端断言 | 扫 `tun device ready` 等上下文才认虚拟 IP，避免把对端地址当成本机 |
| 隐私 | 不采集、不上报任何使用数据；房间信息只存在本地 `%APPDATA%\CyberBox\` |

## 常见问题（含杀软误报）

<details open>
<summary><b>为什么 Windows Defender / 360 会报毒？</b></summary>

这个工具干的事，恰好每一条都踩在杀软的"可疑行为"清单上：

1. **会起本地 HTTP 服务并监听端口** —— 木马常见的回连/服务端特征
2. **会做 P2P 打洞**（EasyTier 连中继、NAT 穿透）—— 远控木马也这么干
3. **加载内核驱动**（wintun / WinDivert）—— 需要管理员权限 + 驱动加载，敏感度更高
4. **PyInstaller 单文件 exe** —— 解压自身再执行，勒索软件常用手法
5. **没有代码签名** —— 新面孔 + 高风险行为

所以基本可以确定是**误报**（启发式命中），但它确实是有"权力"的工具，所以：

| 建议 | 说明 |
|---|---|
| **在虚拟机里跑** | 最稳，快照随便造 |
| **加白名单 / 排除项** | 把 exe 所在目录加进 Defender 排除 |
| **跑源码** | `python LocalTunnel.py`，不涉及新编译的未知 exe |
| **自己构建** | `git clone` 后照 README 打一遍，产物是你自己编的 |
| **核对哈希** | Release 页给了 SHA256，对不上就别用 |

</details>

<details>
<summary><b>提示 429 / "failed to request quick tunnel"？</b></summary>

Cloudflare 免费快速隧道对**同一个出口 IP** 有频率限制。等 10~30 分钟，或者改用 P2P 联机（不走 Cloudflare，也就没这个限制）。

</details>

<details>
<summary><b>P2P 连上了，但游戏里看不到对方？</b></summary>

按顺序排查：

1. 两边房间里显示**同一台主机**、**不同虚拟 IP**（联机大厅里能看到成员列表）
2. 主机有没有在游戏里「对局域网开放」？端口记下来
3. 加入方用「直接连接」填 `主机虚拟 IP:端口`，别用自动搜索（虚拟网卡不一定能广播）
4. 双方 Windows 防火墙是否拦了游戏？第一次开游戏时会弹窗，要点「允许」

</details>

<details>
<summary><b>一定要管理员权限吗？</b></summary>

只有 **P2P 联机**需要（建虚拟网卡）。只用内网穿透 / 快传的话，从源码跑不需要提权。

</details>

<details>
<summary><b>公共中继连不上怎么办？</b></summary>

社区中继经常挂。可以在「中继服务器 → 选预设」里换节点，或自己搭一个 EasyTier 中继填进去；
`scripts/` 里的说明和程序里的"批量测速"都能帮你挑。

</details>

<details>
<summary><b>会不会偷偷上传我的文件？</b></summary>

不会。内网穿透只服务你**主动选中的目录**，而且必须带口令；快传只服务**选中的文件**。
所有网络行为都能在日志里看到，代码就一个文件，可以自己审。

</details>

## 构建与测试

```powershell
python -m pip install pyinstaller customtkinter
powershell -ExecutionPolicy Bypass -File scripts\fetch_bins.ps1
python -m PyInstaller CyberNetworkToolkit.spec --noconfirm --clean
# 产物：dist\CyberNetworkToolkit.exe
```

`CyberNetworkToolkit.spec` 的关键点：

- customtkinter 的数据文件用 `collect_data_files` 收集，**不写死任何本机路径**
- 只打包用到的 6 个二进制（`easytier-web` 那两个从来没被调用过，省 54 MB）
- `uac_admin=True`：让 exe 带 `requireAdministrator` 清单
- 排除 `numpy`（setuptools 的 hook 会硬塞，白占 20 MB）

测试全部在 `127.0.0.1` + 临时目录里跑，**不需要任何公网连接、不需要第三方二进制**：

```powershell
python tests\test_network.py
```

覆盖：端口占用检测、带口令的静态服务（404 分支）、快传的路径穿越拦截、中继地址规整、
分享码往返、EasyTier 新旧命令行参数、cloudflared 失败归类、子网计算等。

## 项目结构

```
LocalTunnel.py             主程序（单文件，约 2400 行）
CyberNetworkToolkit.spec   PyInstaller 配置（路径无关）
version_info.txt           exe 版本信息资源
favicon.ico                图标（版权见 LICENSE）
bin/README.md              第三方二进制的下载说明（二进制本身不入库）
scripts/fetch_bins.ps1     一键下载 cloudflared / EasyTier / 驱动
docs/                      界面截图
tests/test_network.py      核心逻辑自测
CHANGELOG.md               版本改动记录
```

## 第三方组件

仓库**不包含**这些二进制，构建时由 `scripts/fetch_bins.ps1` 从官方发布页下载：

| 组件 | 用途 | 许可证 | 来源 |
|---|---|---|---|
| [cloudflared](https://github.com/cloudflare/cloudflared) | 内网穿透（快速隧道） | Apache-2.0 | github.com/cloudflare/cloudflared |
| [EasyTier](https://github.com/EasyTier/EasyTier) | P2P 虚拟局域网核心与 CLI | LGPL-3.0 | github.com/EasyTier/EasyTier |
| [wintun](https://www.wintun.net/) | 用户态 TUN 驱动 | GPL-2.0（另有商业授权） | wintun.net |
| [WinDivert](https://github.com/basil00/WinDivert) | 抓包驱动（`Packet.dll` / `WinDivert64.sys`） | LGPL-3.0 / GPL-2.0 双授权 | github.com/basil00/WinDivert |
| [CustomTkinter](https://github.com/TomSchimansky/CustomTkinter) | GUI 控件 | MIT | PyPI |

> Release 里的 exe 内置了上面这些二进制。如果你要再分发，请一并保留来源和许可证信息。

## License

代码与文档以 [MIT](LICENSE) 授权，署名 NAXD-naxd。

图标 `favicon.ico` **不在 MIT 范围内**（网络二次元头像，《蔚蓝档案》角色 砂狼白子），版权归原权利人。
详见 [LICENSE](LICENSE)。

---

## English

**CyberNetworkToolkit** is a Windows GUI that bundles three everyday networking chores:

- **Quick tunnel** — publish a local folder to the internet through a Cloudflare quick tunnel, protected by a random URL token.
- **P2P LAN** — an EasyTier-based virtual LAN so you and your friends can play LAN-only games over the internet.
- **LAN transfer** — pick a few files, get a local download page reachable by everyone in the same room.

> ⚠️ **For personal study, LAN file transfer and testing game connections with friends only.**
> Do not use it to host illegal content or to access networks/devices without authorization.
> **You are solely responsible for your own use.**

Third-party binaries (cloudflared, EasyTier, wintun, WinDivert) are **not** in this repository;
`scripts/fetch_bins.ps1` downloads them from their official release pages at build time.
MIT licensed (code only; the icon is third-party art).
