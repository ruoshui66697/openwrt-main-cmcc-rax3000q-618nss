##1、取得telnet
-网上找下多尝试，很多方法

##2、备份分区
- 查看分区 cat /proc/mtd
- uboot、mibib、art分区
- 配置信息分区
- 全部备分

##3、刷入uboot与大分区文件

- 把 `rax3000qy_uboot.mbn` 与 `rax3000qy_mibib.bin` 放到路由器 `/tmp` 文件夹下

- 进入路由器终端 输入如下两个命令：

  ```bash
  mtd write /tmp/rax3000qy_uboot.mbn /dev/mtd11
  #合并rootfs与rootfs_1
  mtd write /tmp/rax3000qy_mibib.bin /dev/mtd1
  ```

- 此时 uboot 已经刷入完毕，可以断开电源。

##4、刷入openwrt固件

- 电脑进入控制面板内的网络接口设置网口为静态 ip `192.168.1.2` 子网掩码 `255.255.255.0`
- 在路由器按住 `reset`，插上电源 10 秒后松开 reset，浏览器输入 `192.168.1.1` 进入 `Uboot`
- 选择 `*cmcc_rax3000q-squashfs-sysupgrade.bin` 刷机包刷入即可
- 刷入完毕后机器将会重启，耐心等待一会即可进入系统，用户名为 `root` 


	文