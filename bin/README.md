# bin 目录：第三方二进制放这里

仓库**不带**这些文件（加起来约 90 MB，且各有各的许可证）。从源码运行或重新打包前，
先跑一键下载脚本：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\fetch_bins.ps1
```

脚本会从各家官方发布页下载并解压出下面这些文件，**文件名必须完全一致**：

| 文件名 | 来源 | 用途 | 许可证 |
|---|---|---|---|
| `cloudflared.exe` | [cloudflare/cloudflared releases](https://github.com/cloudflare/cloudflared/releases)（`cloudflared-windows-amd64.exe`） | 内网穿透（trycloudflare 快速隧道） | Apache-2.0 |
| `easytier-core.exe` | [EasyTier releases](https://github.com/EasyTier/EasyTier/releases)（`easytier-windows-x86_64-*.zip`） | P2P 虚拟局域网核心 | LGPL-3.0 |
| `easytier-cli.exe` | 同上 | 读房间成员 / 线路质量 | LGPL-3.0 |
| `wintun.dll` | 同上（或 [wintun.net](https://www.wintun.net/)） | 用户态 TUN 驱动 | GPL-2.0 / 商业双授权 |
| `Packet.dll` | [basil00/WinDivert](https://github.com/basil00/WinDivert/releases) | 抓包驱动 | LGPL-3.0 / GPL-2.0 |
| `WinDivert64.sys` | 同上 | 抓包驱动 | LGPL-3.0 / GPL-2.0 |

放好之后：

```
bin/
├── cloudflared.exe
├── easytier-core.exe
├── easytier-cli.exe
├── wintun.dll
├── Packet.dll
└── WinDivert64.sys
```

## 说明

- `CyberNetworkToolkit.spec` 只打包上面这 6 个文件，放别的东西不会被打进去。
- 源码运行时程序按 **exe / 脚本同目录下的 `bin/`** 找这些文件（`find_bin()`），
  找不到会提示"请把它放到 bin 目录（或 exe 同目录）"。
- 打好的 exe 也会优先用**自己同目录**下的新版 `cloudflared.exe` / `easytier-*.exe`，
  想单独升级某个组件时直接替换即可，不用重新打包。
