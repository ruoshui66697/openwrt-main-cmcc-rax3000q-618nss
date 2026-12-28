# RAX3000Q 把 WAN/LAN MAC 写入 `0:art`（操作记录与避坑）

适用：CMCC RAX3000Q / RAX3000QY，OpenWrt main（`qualcommax/ipq50xx`），
`0:art` 对应 `/dev/mtd13`，擦除块 `0x20000`（128 KiB），页大小 2048 B，
`0x1000` 起是 2.4G caldata，`0x26800` 起是 5G caldata。

## MAC 在 ART 里的布局

DTS（`ipq5018-rax3000q.dts`）只从 `0:art` 读两个地址：

| 偏移 | 用途 | 读取方式 |
| --- | --- | --- |
| `0x0` | WAN MAC | `0:art` nvmem `macaddr_art_0` → DSA `wan` 端口 |
| `0x6` | LAN MAC | `0:art` nvmem `macaddr_art_6` → `gmac1`（`eth0`），lan1-3/br-lan 继承 |

本次设备写入值：WAN `7c:6a:60:35:68:7a`，LAN `7c:6a:60:35:68:79`。
`0x0` 到 `0xFFF` 其余字节必须保持 `0xff`，**不要动 `0x1000` 之后的 caldata**。

## 自动化脚本（推荐）

仓库提供了 `scripts/write-art-mac.py`，在 PC 上通过 SSH 自动完成下面“正确步骤”的全部流程：
备份 `0:art` → 生成保留 caldata 的第 0 块镜像 → 上传 → `mtd -f write` 擦写第 0 块 →
回读与 nvmem cell/ECC 校验。只依赖 Python 3 标准库和 `ssh`。

```sh
# 在仓库根目录执行；不传 --wan 时默认取 LAN + 1
python3 scripts/write-art-mac.py \
    --host 192.168.1.1 --user root \
    --lan 7C:6A:60:35:68:79 --wan 7C:6A:60:35:68:7A

# 密码交互输入；非交互可用环境变量（避免把密码写进命令行历史）
ROUTER_PASSWORD='...' python3 scripts/write-art-mac.py --lan 7C:6A:60:35:68:79

# 只下载检查、不写 flash
python3 scripts/write-art-mac.py --dry-run --lan 7C:6A:60:35:68:79
```

脚本会在当前目录保存 `art_backup_<host>_<时间>.bin` 和
`art_block0_fixed_<host>_<时间>.bin`；如果 ART 里已有不同的 MAC 会拒绝覆盖，
确认要覆盖才加 `--force`。写入并校验成功后执行 `reboot` 生效。

## 为什么第一次 `dd` 不行

第一次执行的是：

```sh
dd if=/tmp/artmac.bin of=/dev/mtd13 bs=2048 count=1
```

- 数据回读看起来是对的（`7c 6a 60 35 68 7a 7c 6a 60 35 68 79 ...`），
  但内核 nvmem 读 `mac-address@0,0` / `mac-address@6,0` 报 `Bad message`（EBADMSG），
  `ecc_failures` 增加；重启后 `eth0` 仍回退到 `00:11:22:33:44:56`。
- 原因：**NAND 不能像普通文件一样原地覆盖一页**。页 0 在 NAND/OOB 层面并非干净
  的已擦除状态（即使数据字节看起来是 `ff`），直接 `dd` 编程一页不会执行
  “擦除块 → 编程”的流程；硬件 ECC 字节和旧 OOB 位无法被正确重写，导致整页 ECC
  校验失败。`/dev/mtd` 字符设备即使返回了数据，也只是忽略了 ECC 错误把原始数据
  交给了用户态（`mtdchar_read` 对 `-EBADMSG` 会照样返回数据），所以回读“看起来正常”。
- NAND 只能按擦除块擦除（128 KiB），不能只擦一页；要重写第 0 页，必须擦除并重写
  第 0 个擦除块（`0x0–0x1FFFF`）。这块里同时包含 `0x1000` 开始的 2.4G caldata，
  因此必须先从备份重建完整的 128 KiB 块，再整块写回，不能直接擦掉写 MAC。

## 正确步骤（下次照做）

### 1. 先备份整个 `0:art`

路由器上（目录可自选）：

```sh
dd if=/dev/mtd13 of=/tmp/art.bin bs=2048 count=512     # 1 MiB
# 或 nanddump -f /tmp/art.bin /dev/mtd13
```

把 `/tmp/art.bin` 拷回 PC 保存（不要只存 4 KiB；整分区留作恢复用）。
确认前 4 KiB 是全 `ff`（或者本来已有自己的 MAC，先看清楚再动）：

```sh
dd if=/dev/mtd13 bs=4096 count=1 2>/dev/null | hexdump -C | head
```

### 2. 在 PC 上生成“修复后的第 0 块”

以备份 `art.bin`（或 `router-backup-.../mtd13_0_ART.bin`）为基础，**只改前 12 字节**：

```python
import sys

src = sys.argv[1]                 # 原始 1 MiB ART 备份
dst_block = sys.argv[2]           # 输出的 128 KiB 第 0 块
wan = bytes.fromhex("7c6a6035687a")   # 改成自己的 WAN MAC
lan = bytes.fromhex("7c6a60356879")   # 改成自己的 LAN MAC

backup = bytearray(open(src, "rb").read())
assert len(backup) == 1048576
block0 = bytearray(backup[:0x20000])   # 128 KiB，含 0x1000 起的 2.4G caldata
block0[0:6] = wan                       # 0x0 WAN
block0[6:12] = lan                      # 0x6 LAN
open(dst_block, "wb").write(block0)
```

检查：`block0` 长度必须是 `131072`（`0x20000`），与备份相比只有前 12 字节不同，
`0x1000` 处仍应是 `01 00 04 04 ...` 的 caldata。

### 3. 传到路由器并校验

```sh
scp block0.bin root@192.168.1.1:/tmp/
# 路由器上
md5sum /tmp/block0.bin
```

### 4. 擦除第 0 块并整块写回

路由器上执行（**设备必须写 `/dev/mtd13`，不要写标签 `0:art`**：
`mtd` 工具会把冒号当成多个设备分隔符，报 `Could not open mtd device: 0`）：

```sh
mtd -f write /tmp/block0.bin /dev/mtd13
sync
```

说明：文件大小正好等于擦除块 `0x20000`，`mtd write` 只会擦除并重写第 0 块，
不会碰 `0x20000` 之后的块；写入前会先擦除块 0，再通过内核 MTD/ECC 路径整块编程，
这样 ECC 才是合法的。

### 5. 写入后校验（必须全过再重启）

```sh
echo "ecc=$(cat /sys/class/mtd/mtd13/ecc_failures)"

# 第 0 块回读，应与 block0.bin 的 md5 完全一致
dd if=/dev/mtd13 bs=131072 count=1 2>/dev/null | md5sum

# nvmem cell 应直接读出 MAC，不能报 Bad message
cat /sys/bus/nvmem/devices/mtd13/cells/mac-address@0,0 | hexdump -C   # WAN
cat /sys/bus/nvmem/devices/mtd13/cells/mac-address@6,0 | hexdump -C   # LAN

# 读完后 ecc_failures 不应增加；caldata 起始应保持不变
dd if=/dev/mtd13 bs=4096 count=1 2>/dev/null | hexdump -C | head
cat /sys/class/mtd/mtd13/ecc_failures
```

本次成功时的现象：两个 cell 分别读出 `7c 6a 60 35 68 7a` 和 `7c 6a 60 35 68 79`，
`ecc_failures` 为 0 且读取后不增长。

### 6. 重启后验证

```sh
reboot
```

起来后：

```sh
cat /sys/class/net/eth0/address       # 应为 LAN MAC
cat /sys/class/net/wan/address        # 应为 WAN MAC
for n in eth0 br-lan wan lan1 lan2 lan3; do echo "$n $(cat /sys/class/net/$n/address)"; done
dmesg | grep -iE "device MAC address|gmac"   # 不应出现 00:11:22:33:44:56 回退
```

## 绝对不要做的事

1. **不要直接 `dd` 只写一页到 `/dev/mtd13` 而不擦除块**：ECC 会坏，nvmem 读不了；
   也可能多次编程同一非擦除页损坏页。
2. **不要 `mtd erase 0:art` / `mtd erase /dev/mtd13`**：会擦掉整个 1 MiB
   （包括 0x1000 和 0x26800 的 caldata，及以后所有 ART 内容）。
3. **不要用 `mtd write /tmp/artmac.bin /dev/mtd13` 写一个 2 KiB 的文件**：
   `mtd write` 会把文件补齐到 `0x20000`（后面的字节填 `0xff`）并擦写第 0 块，
   直接覆盖掉 `0x1000` 起的 2.4G caldata。
4. **不要用设备标签 `0:art` 作为 `mtd` 工具参数**：用 `/dev/mtd13`。
5. **不要在未确认前 4 KiB 状态时写入**；先把整个 0:art 备份到 PC。
6. 写入后先看 `ecc_failures` 和 nvmem cell 是否正常，再重启；如果失败，用
   `art.bin` 按同样方法恢复整个第 0 块（或整分区）。

## 本次故障处理记录

- 第一次：`dd if=/tmp/artmac.bin of=/dev/mtd13 bs=2048 count=1`——数据正确，
  但页 0 ECC 失败（nvmem cell `Bad message`，`eth0` 回退 `00:11:22:33:44:56`）。
- 第二次：生成 `block0_fixed.bin`（备份第 0 块，仅改前 12 字节，保留 caldata），
  路由器上 `mtd -f write /tmp/block0_fixed.bin /dev/mtd13`——擦除并重写第 0 块。
- 结果：nvmem cell 正常读出 WAN/LAN，`ecc_failures=0`，整分区回读 md5 与
  `art_fixed.bin` 一致；重启后 `eth0`/`br-lan`/`lan1-3` = `7c:6a:60:35:68:79`，
  `wan` = `7c:6a:60:35:68:7a`。
- 备份文件：`router-backup-20261226_111249/mtd13_0_ART.bin`（原始）、
  `live_art_after_write.bin`（第一次失败后现场）、`block0_fixed.bin`、`art_fixed.bin`。

## 备注

- 部分 CMCC 机器出厂时 `0:art` 前 `0x1000` 全是 `ff`，没有出厂 MAC；
  写入真实 MAC 后，DTS 的 `macaddr_art_0/6` 会自动生效，重置配置后有线 MAC 不丢。
- WiFi 的 MAC（`radio0/radio1` 的 `macaddr_base`）不在 ART 里。固件里的
  `files/etc/uci-defaults/99-rax3000q-firstboot` 会在首次开机/重置配置时，
  从 `0:art` 偏移 `0x6` 的 LAN MAC 自动写入 `radio0 = LAN+2`、
  `radio1 = LAN+3`（已有 `macaddr_base` 或 `macaddr` 配置不覆盖）。
  ART 为空或 MAC 无效时不写入。
