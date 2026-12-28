#!/usr/bin/env python3
"""把 WAN/LAN MAC 写入 CMCC RAX3000Q 的 0:art 分区。

场景：设备从原厂固件（或其它固件）首次刷入 OpenWrt 后运行。通过 SSH 连接
OpenWrt 路由器，备份整个 0:art，生成只修改前 12 字节的第 0 个擦除块
（保留 0x1000 起的 caldata），用 mtd 工具擦除并重写该块，最后校验 ECC 和
nvmem cell。

布局（由 ipq5018-rax3000q.dts 决定）：
  0:art + 0x0  WAN MAC（6 字节）
  0:art + 0x6  LAN MAC（6 字节）

为什么不能直接 dd 一页：NAND 必须按擦除块（0x20000 = 128 KiB）擦除后再整块
编程，否则 ECC 会损坏，nvmem cell 读取会报 EBADMSG。脚本使用
`mtd -f write block0.bin /dev/mtdN`，其中 block0.bin 恰好是一个擦除块大小，
所以只会擦写第 0 个擦除块，不会动后面的 caldata / 其它块。

依赖：PC 上有 OpenSSH 客户端（ssh）；路由器上有 busybox（dd、md5sum、
hexdump、mtd）。只需要 Python 3 标准库。

用法示例：
  python3 scripts/write-art-mac.py \\
      --host 192.168.1.1 --user root \\
      --lan 7C:6A:60:35:68:79 --wan 7C:6A:60:35:68:7A

不传 --wan 时默认取 LAN + 1。密码可以交互输入，也可以用环境变量
ROUTER_PASSWORD，或 --password（不建议，会留在 shell 历史里）。
"""

import argparse
from datetime import datetime
import getpass
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile


class ScriptError(RuntimeError):
    pass


class SSHCommandError(ScriptError):
    def __init__(self, cmd, rc, stderr):
        self.cmd = cmd
        self.rc = rc
        self.stderr = stderr
        msg = stderr.decode("utf-8", "replace").strip()
        super().__init__(f"远程命令失败 (rc={rc}): {cmd}\n{msg}")


def parse_mac(text, name):
    compact = re.sub(r"[:\-.\s]", "", text.strip())
    if not re.fullmatch(r"[0-9a-fA-F]{12}", compact):
        raise ScriptError(f"{name} 不是合法 MAC: {text!r}")
    mac = bytes.fromhex(compact)
    if mac == b"\x00" * 6 or mac == b"\xff" * 6:
        raise ScriptError(f"{name} 不能是全 00 或全 FF: {text!r}")
    if mac[0] & 0x01:
        raise ScriptError(f"{name} 是组播/广播地址，不能作为设备 MAC: {text!r}")
    return mac


def mac_add(mac, delta):
    value = (int.from_bytes(mac, "big") + delta) & 0xFFFFFFFFFFFF
    out = value.to_bytes(6, "big")
    if out[0] & 0x01:
        raise ScriptError(f"MAC 加 {delta} 后变成组播地址: {format_mac(out)}")
    return out


def format_mac(mac):
    return ":".join(f"{b:02x}" for b in mac)


def md5_hex(data):
    return hashlib.md5(data).hexdigest()


class RouterSSH:
    def __init__(self, host, port, user, password=None, timeout=60):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.timeout = timeout
        self._tmpdir = None
        self._askpass = None
        self._env = os.environ.copy()
        if password is not None:
            # 密码放在环境变量里，askpass 脚本本身不包含密码。
            self._tmpdir = tempfile.mkdtemp(prefix="art-mac-ssh-")
            self._askpass = os.path.join(self._tmpdir, "askpass.sh")
            with open(self._askpass, "w", encoding="utf-8") as f:
                f.write('#!/bin/sh\nprintf \'%s\\n\' "$ART_WRITE_SSH_PASSWORD"\n')
            os.chmod(self._askpass, 0o700)
            self._env["SSH_ASKPASS"] = self._askpass
            self._env["SSH_ASKPASS_REQUIRE"] = "force"
            self._env["ART_WRITE_SSH_PASSWORD"] = password

    def _ssh_args(self):
        args = [
            "ssh",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=8",
            "-o", "LogLevel=ERROR",
            "-p", str(self.port),
        ]
        if self.password is not None:
            args += [
                "-o", "PreferredAuthentications=password",
                "-o", "PubkeyAuthentication=no",
                "-o", "NumberOfPasswordPrompts=1",
            ]
        else:
            args += ["-o", "BatchMode=yes"]
        args.append(f"{self.user}@{self.host}")
        return args

    def run(self, command, input_data=None, check=True):
        argv = self._ssh_args() + [command]
        try:
            proc = subprocess.run(
                argv,
                input=input_data,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self._env,
                timeout=self.timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise ScriptError(f"SSH 命令超时: {command}") from exc
        if check and proc.returncode != 0:
            raise SSHCommandError(command, proc.returncode, proc.stderr)
        return proc.stdout

    def close(self):
        if self._tmpdir:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = None


def probe_art(ssh):
    text = ssh.run("cat /proc/mtd").decode("utf-8", "replace")
    art = None
    for line in text.splitlines():
        m = re.match(r'^mtd(\d+):\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+"?([^"\s]+)"?', line)
        if not m:
            continue
        idx = int(m.group(1))
        size = int(m.group(2), 16)
        erasesize = int(m.group(3), 16)
        label = m.group(4).strip('"')
        if label.lower() == "0:art":
            art = (idx, size, erasesize)
            break
    if art is None:
        raise ScriptError("路由器 /proc/mtd 中没有找到 0:art 分区")

    idx, size, erasesize = art
    dev = f"/dev/mtd{idx}"
    try:
        writesize = int(ssh.run(f"cat /sys/class/mtd/mtd{idx}/writesize").strip())
    except ScriptError:
        writesize = 2048
    try:
        name = ssh.run(f"cat /sys/class/mtd/mtd{idx}/name").decode().strip()
    except ScriptError:
        name = "0:art"

    if name.lower() != "0:art":
        raise ScriptError(f"mtd{idx} 的名称是 {name!r}，不是 0:art")
    if writesize <= 0 or size <= 0 or size % writesize != 0:
        raise ScriptError(f"MTD 参数异常: size={size}, writesize={writesize}")
    if erasesize < 0x1000:
        raise ScriptError(f"擦除块太小，不符合本机布局: erasesize=0x{erasesize:x}")
    if size % erasesize != 0:
        raise ScriptError(f"分区大小不是擦除块整数倍: size={size}, erasesize={erasesize}")

    return {
        "idx": idx,
        "size": size,
        "erasesize": erasesize,
        "writesize": writesize,
        "dev": dev,
    }


def read_art(ssh, info):
    pages = info["size"] // info["writesize"]
    cmd = f"dd if={info['dev']} bs={info['writesize']} count={pages} 2>/dev/null"
    data = ssh.run(cmd)
    if len(data) != info["size"]:
        raise ScriptError(f"读取 {info['dev']} 失败: 得到 {len(data)} 字节，期望 {info['size']}")
    return data


def read_ecc_failures(ssh, info):
    try:
        out = ssh.run(f"cat /sys/class/mtd/mtd{info['idx']}/ecc_failures").strip()
        return int(out)
    except Exception:
        return None


def upload_block0(ssh, info, block0):
    remote = "/tmp/art_block0_fixed.bin"
    ssh.run(f"cat > {remote}", input_data=block0)
    want = md5_hex(block0)
    out = ssh.run(f"md5sum {remote}").decode("utf-8", "replace").split()
    got = out[0] if out else ""
    if got.lower() != want:
        raise ScriptError(f"上传到路由器后 MD5 不一致: 远端 {got}, 本地 {want}")
    return remote


def read_cell(ssh, info, name):
    path = f"/sys/bus/nvmem/devices/mtd{info['idx']}/cells/{name}"
    try:
        data = ssh.run(f"cat {path}")
    except SSHCommandError as exc:
        msg = exc.stderr.decode("utf-8", "replace")
        if "No such file" in msg or "not found" in msg:
            return None
        raise ScriptError(f"读取 nvmem cell {name} 失败（ECC 可能损坏）: {msg.strip()}") from exc
    return data


def verify_after_write(ssh, info, block0, backup, wan, lan, remote):
    expected_full = bytearray(backup)
    expected_full[:len(block0)] = block0
    expected_full = bytes(expected_full)

    # 写入后、任何读取前先记录 ECC 错误计数；后续所有读操作都不应使其增加
    ecc_before = read_ecc_failures(ssh, info)

    # 1) 读回第 0 块和整个分区，校验数据与预期一致（caldata 也包含在内）
    pages0 = info["erasesize"] // info["writesize"]
    block0_remote = ssh.run(
        f"dd if={info['dev']} bs={info['writesize']} count={pages0} 2>/dev/null"
    )
    if block0_remote != bytes(block0):
        raise ScriptError("写入后第 0 块回读与 block0 不一致")

    full_remote = read_art(ssh, info)
    if full_remote != expected_full:
        raise ScriptError("写入后整个 0:art 回读与预期不一致（caldata 或其它块被改动）")

    # 2) 读 nvmem cell（会触发第 0 页的 ECC 校验），内容必须正确
    cell_wan = read_cell(ssh, info, "mac-address@0,0")
    cell_lan = read_cell(ssh, info, "mac-address@6,0")
    if cell_wan is not None and cell_wan != wan:
        raise ScriptError(
            f"nvmem WAN cell 读出 {cell_wan.hex()}，期望 {wan.hex()}"
        )
    if cell_lan is not None and cell_lan != lan:
        raise ScriptError(
            f"nvmem LAN cell 读出 {cell_lan.hex()}，期望 {lan.hex()}"
        )
    if cell_wan is None or cell_lan is None:
        print("警告: 内核未提供 nvmem mac-address cells，跳过 cell 内容校验")

    ecc_after = read_ecc_failures(ssh, info)
    if ecc_before is not None and ecc_after is not None and ecc_after != ecc_before:
        raise ScriptError(
            f"写入后 ECC 错误计数增加: {ecc_before} -> {ecc_after}，请检查 ART 写入"
        )

    ssh.run(f"rm -f {remote}", check=False)


def main():
    ap = argparse.ArgumentParser(
        description="把 WAN/LAN MAC 写入 RAX3000Q 的 0:art 分区（0x0=WAN，0x6=LAN）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python3 scripts/write-art-mac.py --lan 7C:6A:60:35:68:79\n"
            "  python3 scripts/write-art-mac.py --lan 7C:6A:60:35:68:79 --wan 7C:6A:60:35:68:7A\n"
            "  ROUTER_PASSWORD=xxx python3 scripts/write-art-mac.py --lan 7C:6A:60:35:68:79\n"
        ),
    )
    ap.add_argument("--host", default="192.168.1.1", help="路由器地址（默认 192.168.1.1）")
    ap.add_argument("--port", type=int, default=22, help="SSH 端口（默认 22）")
    ap.add_argument("--user", default="root", help="SSH 用户（默认 root）")
    ap.add_argument("--password", help="SSH 密码（建议改用交互输入或环境变量 ROUTER_PASSWORD）")
    ap.add_argument("--lan", required=True, help="LAN MAC；例如 7C:6A:60:35:68:79")
    ap.add_argument("--wan", help="WAN MAC；不传时默认取 LAN + 1")
    ap.add_argument("--backup-dir", default=".", help="本地保存 ART/block0 备份的目录（默认当前目录）")
    ap.add_argument("--force", action="store_true", help="ART 0x0..0xb 已有不同 MAC 时仍覆盖")
    ap.add_argument("--dry-run", action="store_true", help="只下载并检查，不写 flash")
    args = ap.parse_args()

    lan = parse_mac(args.lan, "--lan")
    if args.wan:
        wan = parse_mac(args.wan, "--wan")
    else:
        wan = mac_add(lan, 1)
    if wan == lan:
        raise ScriptError("WAN 和 LAN MAC 不能相同")

    if shutil.which("ssh") is None:
        raise ScriptError("找不到 ssh 命令，请先安装 OpenSSH 客户端")

    password = args.password or os.environ.get("ROUTER_PASSWORD")
    ssh = RouterSSH(args.host, args.port, args.user, password=password)
    if password is None:
        # 先尝试 SSH key；失败再交互输入密码
        try:
            ssh.run("true")
        except SSHCommandError:
            if not sys.stdin.isatty():
                raise ScriptError(
                    "SSH 认证失败。请配置 SSH key，或设置 ROUTER_PASSWORD 环境变量，"
                    "或在终端交互运行时输入密码"
                )
            ssh.close()
            password = getpass.getpass(f"{args.user}@{args.host} 的 SSH 密码: ")
            ssh = RouterSSH(args.host, args.port, args.user, password=password)

    try:
        info = probe_art(ssh)
        print(
            f"找到 0:art: mtd{info['idx']} ({info['dev']}), "
            f"size=0x{info['size']:x}, erasesize=0x{info['erasesize']:x}, "
            f"writesize={info['writesize']}"
        )
        print(f"目标 MAC: WAN={format_mac(wan)}  LAN={format_mac(lan)}")

        backup = read_art(ssh, info)
        os.makedirs(args.backup_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        backup_path = os.path.join(
            args.backup_dir, f"art_backup_{args.host}_{stamp}.bin"
        )
        while os.path.exists(backup_path):
            stamp += "_1"
            backup_path = os.path.join(
                args.backup_dir, f"art_backup_{args.host}_{stamp}.bin"
            )
        with open(backup_path, "wb") as f:
            f.write(backup)
        print(f"已备份原始 0:art 到: {backup_path} (md5={md5_hex(backup)})")

        existing = backup[:12]
        desired = wan + lan
        if any(b != 0xFF for b in existing) and existing != desired:
            msg = (
                f"ART 0x0..0xb 已有内容: {existing.hex()}，"
                f"与目标 {desired.hex()} 不同"
            )
            if not args.force:
                raise ScriptError(msg + "；确认要覆盖请加 --force")
            print("警告: " + msg + "；--force 已指定，继续覆盖")

        block0 = bytearray(backup[: info["erasesize"]])
        block0[0:6] = wan
        block0[6:12] = lan
        block0 = bytes(block0)
        block0_path = os.path.join(
            args.backup_dir, f"art_block0_fixed_{args.host}_{stamp}.bin"
        )
        n = 1
        while os.path.exists(block0_path):
            block0_path = os.path.join(
                args.backup_dir,
                f"art_block0_fixed_{args.host}_{stamp}_{n}.bin",
            )
            n += 1
        with open(block0_path, "wb") as f:
            f.write(block0)
        print(
            f"已生成第 0 擦除块镜像: {block0_path} "
            f"(size={len(block0)}, md5={md5_hex(block0)})"
        )

        if args.dry_run:
            print("--dry-run: 不写入 flash，结束")
            return 0

        remote = upload_block0(ssh, info, block0)
        print(f"已上传到路由器: {remote} (md5 校验通过)，开始擦写第 0 块...")
        out = ssh.run(f"mtd -f write {remote} {info['dev']} 2>&1").decode(
            "utf-8", "replace"
        )
        if out:
            print(out, end="" if out.endswith("\n") else "\n")
        ssh.run("sync")
        print("写入完成，开始校验...")

        verify_after_write(ssh, info, block0, backup, wan, lan, remote)
        print("校验通过：MAC 已正确写入 0:art，ECC/nvmem cell 正常，caldata 保持原样")
        print("重启后生效：reboot")
        print(f"如出现异常，可用备份恢复第 0 块: {block0_path}（原始备份: {backup_path}）")
        return 0
    finally:
        ssh.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ScriptError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n已取消", file=sys.stderr)
        sys.exit(130)
