# -*- mode: python ; coding: utf-8 -*-
# 构建：python -m PyInstaller CyberNetworkToolkit.spec --noconfirm --clean
#
# 相对旧版 spec 的改动：
#   1. customtkinter 的数据文件用 collect_data_files 收集，不写死本机绝对路径
#   2. 只打包真正用到的 bin 文件（easytier-web / easytier-web-embed 从来没被调用过，省 54MB）
#   3. 排掉 numpy —— setuptools 的 hook 会写死 hiddenimports += ['numpy']，白占 20MB+
#   4. 关 UPX（这类网络工具 + UPX 很容易被杀软误报）
#   5. 补版本信息资源，文件属性页有版本号
#   6. uac_admin=True —— EasyTier 建虚拟网卡必须要管理员，干脆在清单里声明
#   7. 产物用英文名 CyberNetworkToolkit.exe（GitHub Release 会吞掉非 ASCII 资源名）
#
# 注意：bin/ 里的第三方二进制不随仓库提供，构建前先跑 scripts/fetch_bins.ps1，
# 或者手动按 README 的「第三方组件」一节下载放到 bin/。

from PyInstaller.utils.hooks import collect_data_files

a = Analysis(
    ['LocalTunnel.py'],
    pathex=[],
    binaries=[],
    datas=[
        ('bin/cloudflared.exe', 'bin'),
        ('bin/easytier-core.exe', 'bin'),
        ('bin/easytier-cli.exe', 'bin'),
        ('bin/wintun.dll', 'bin'),
        ('bin/Packet.dll', 'bin'),
        ('bin/WinDivert64.sys', 'bin'),
    ] + collect_data_files('customtkinter'),
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['numpy', 'setuptools', 'pkg_resources', 'pytest', 'pip', 'PIL.ImageQt'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='CyberNetworkToolkit',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    uac_admin=True,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['favicon.ico'],
    version='version_info.txt',
)
