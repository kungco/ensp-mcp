# 从 Codex 独立启停设备

## 已验证范围

目录共有 43 个型号。下列 29 种默认配置已用本机出厂镜像或模拟器启动、核对 VRP 版本并关闭。

| 设备 | 型号 |
| --- | --- |
| 原生模拟器 | S5700、S3700、Router、USG5500 |
| AR | AR201、AR1220、AR2220、AR2240、AR3260 |
| AC、AD、远端单元 | AC6005、AC6605、AD9430、R250D |
| AP | AP2010、AP2030、AP2050、AP3030、AP4030、AP4050、AP5010、AP5030、AP6050、AP6510、AP6610、AP7030、AP7050、AP8030、AP8130、AP9131 |

用 `list_models` 查看各型号的 `lifecycle`。其中 `standalone` 表示支持独立创建，
`registeredClone` 表示可尝试匹配已注册克隆，均不保证本机已备齐所需镜像。
AR2220、S5700、S3700 的 `directLink` 为真。已验证的设备组合见[链路实验](AR_LINKS.md)。
其余型号仅验证电源和控制台，未验证无线关联或数据转发。

- AP6010 在本机导入时被 eNSP 明确拒绝，不自动替换成其他 AP。
- CE6800、CE12800 和 NE40E 依赖 `svrpbox.img`，USG6000V 依赖 `vfw_usg.vdi`。先检查 `environment_check`。
- PC、Client、Server、MCS、STA、Cellphone、Cloud、HUB、FRSW 为内置对象。没有独立 VM 电源时，启停返回 `completed=false`，不会通过修改 bootmode 模拟运行。

1.8.0 实测中，MCP stdio 同时启动两台 AP2010 后，单独关闭 AP1，确认两个 bootmode
分别为 0 和 1，AP2 仍能执行 `display version`。单独关闭 AR2240 后 AR3260 也保持可用。
四机混合测试中 AP2010 可独立关闭和重启。一次并发测试中 AP8130 控制通道超时，
经核对后对临时副本强制断电，重新创建后验证正常关机。所有测试副本已回收。

## USG5500 独立控制台（1.11.0）

已在 Windows 和 eNSP 1.3.00.100 上实测。需要本机的 USG5500 主程序、两个配套程序及固件。
用 `environment_check` 核对文件。每台主机一次只能运行一个独立 USG5500，请勿同时在
eNSP GUI 启动防火墙。只支持控制台，未接入独立链路转发。

在新建的测试拓扑添加名为 LabFW 的 USG5500，依次调用以下工具。

| 工具 | 参数 |
| --- | --- |
| `topo_lifecycle` | `{"path":"D:/lab/fw.topo","action":"start","devices":["LabFW"],"timeout":120}` |
| `device_exec` | `{"topo_path":"D:/lab/fw.topo","target":"LabFW","commands":["display version"]}` |
| `topo_lifecycle` | `{"path":"D:/lab/fw.topo","action":"stop","devices":["LabFW"]}` |
| `topo_lifecycle` | `{"path":"D:/lab/fw.topo","action":"status","devices":["LabFW"]}` |

- 监护进程用匿名管道接收设备参数，模拟器以无命令行参数方式运行。设备使用私有 flash，
  启动时会校验归属、进程和本机端口。控制台返回 `VRP WVSP Software Version VRPV500R003C07`
  和提示符才报告就绪。停止会结束该实例进程树，不会代为保存配置。
- 固件内部 TCP 10198 和转发到拓扑的 console 均使用回环地址。为防止模拟器开启外部 HTTP，
  监护进程在运行期间独占绑定 IPv4 TCP 80，不调用 listen。TCP 80、内部控制台或配套 UDP
  端口冲突时拒绝启动。请勿为实验关闭生产服务。
- 两次新 MCP stdio 会话中，LabFW 分别约 29 和 31 秒就绪，版本查询均成功。再次发出
  `start` 复用同一进程，`stop` 后复查为 `poweroff`、`bootmode=0`，端口已释放。

## 1.9.0 原生进程和 AR1220

`topo_lifecycle` 传入 `devices=["SW1"]` 和 `action="start"`，建议 timeout 设为 120 秒。
查询、停止时保持相同的设备列表和拓扑路径。省略设备列表会选中整个拓扑。
使用独立实例时，不要同时在 GUI 打开相同实验并启动同一台设备。

- S5700、S3700 和旧 Router 直接运行本机 eNSP 安装目录下的模拟器，不需要 VirtualBox。
  `native.py` 为每个设备生成端口配置，私有文件保存在
  `%LOCALAPPDATA%\ensp-mcp\native\<设备 ID>\slot17`。关闭后复用 flash.dat。
  归属校验包含原拓扑路径、设备 ID、型号、MAC 和控制台端口。
- 确认回环监听端口属于本次模拟器进程，读到匹配型号的版本和命令提示符才报告就绪。
  模拟器还可能使用本机其他 UDP 端口。持久辅助进程持有设备锁及独立的 Windows 作业对象。
  `stop` 和 `hard_stop` 都会结束指定模拟器进程，不执行 VRP 保存命令。
- 新 MCP stdio 实测两台 S5700 同时启动，单独关闭 SW1 后 SW2 继续返回 S5700-28C-HI。
  SW1 重启后同样可读取版本，最后两台均关闭。并发冷启动时曾出现模拟器退出，
  1.10.0 起在一次请求内逐台启动原生设备。若返回 error，请检查端口和实例状态。
  S5700 和 S3700 启动时根据拓扑初始化端口，返回的 `wiredPorts` 使用从 0 开始的索引。
- AR1220 使用 eNSP 生成的板型 8、两个 GE 和八个 Ethernet 端口。只在已校验的
  AR 备份私有副本内使用配置文件原注释区域扩充端口表。实测 VRP 返回 AR1220 并正常关机。

## VirtualBox 适用环境

Windows、eNSP 1.3.00.100、VirtualBox 5.2.44。独立模式使用本机安装目录下
`vboxserver/ARBaseBackup` 或 `vboxserver/WlanBaseBackup` 下的出厂备份。
仅接受与 `firstboot.py` 或 `boards.py` 中 SHA256 一致的镜像。MCP 不分发镜像，
也不启动或更改已注册的基机。校验失败时请勿跳过指纹检查。其他版本的 VDI
内部布局可能不同，需单独验证。

独立 AR 和 WLAN 使用 VirtualBox NAT。其控制与 console 端口以及 MCP 转发服务的 UDP 端口
仅绑定 127.0.0.1，本机其他进程也可访问。原生交换机模拟器自身的部分 UDP 端口可能监听
所有网卡，请在受信任的隔离环境中使用。独立实例不会出现在 eNSP 画布中。
从 1.7.0 开始，新建独立实例支持[同拓扑 AR2220 直连和运行中改线](AR_LINKS.md)。
旧版磁盘继续支持控制台，工具不会自动改写既有镜像。

## 操作

1. 用 `topo_create` 和 `topo_add_devices` 创建一个测试拓扑，添加默认 AR2220 并命名为
   `AR1`。确认拓扑内其 console 端口唯一且在本机空闲。
2. 向 `topo_lifecycle` 传入拓扑路径、`devices=["AR1"]` 和 `action="status"`。
   首次查询应返回 `unregistered`。状态查询不会创建磁盘。
3. 使用相同的路径和设备列表，传入 `action="start"`、`timeout=90`。默认允许按名称首次
   创建。若只想操作现有克隆，指定 `auto_create=false`。已有原生克隆优先沿用原有
   VirtualBox 操作流程。多个同 ID 克隆会触发拒绝，不会任意选择其中一个。
4. 对于 `mode="standalone"`，请等待 `completed=true` 且 `vrpReady=true`。
   `serial`、`control`、`booting` 分别表示等待串口配置、设备控制连接、VRP 提示符。
   仅 VirtualBox 显示 `running` 时还不能认定设备可配置。等待超时后辅助进程仍会
   继续尝试初始化，启动阶段最长约 150 秒。再次调用 `start` 可以同步就绪后的
   `bootmode`。若已返回 `error`，请检查错误与实际电源状态。
5. 用 `device_exec` 指定 `topo_path`、`target="AR1"`、
   `commands=["display version","display interface brief"]`，确认命令输出逐条对应。
6. 使用 `topo_lifecycle` 的 `stop` 关闭设备，复查 `stateAfter="poweroff"`。
   尚未保存的配置可能丢失。需要保存时先在设备内完成保存。
   如果辅助进程异常退出且设备一直运行，核对 VM 名称、UUID 和未保存的更改后，
   才考虑显式调用 `hard_stop`。程序不会自动升级为强制断电。

## 实现与数据

- `firstboot.py` 创建独立实例 `MCP_AR_Clone_<deviceId>` 或 `MCP_WLAN_Clone_<deviceId>`。
  私有副本使用新磁盘 UUID、设备 MAC 和对应的端口资源。WLAN 配置来自
  `consoleserver/resource`，包含内部接口。AC6605、AD9430 的资源需要第二个文件块，
  仅在匹配的副本上检查并分配空闲块，更新文件长度、区段、位图、计数和块组校验。
- `ar_guest.py` 在本机启动单实例辅助进程，处理 COM2、设备身份校验和控制连接。
  收到 VRP 提示符才标记就绪。停止时关闭控制连接，随后等待 VirtualBox 确认关机。
  辅助进程随连接结束退出。协议参考[公开的 eNSP 主客机通信说明](https://github.com/yaoyaoming485-creator/ensp-mcp#3-how-the-guest-agent-talks-to-the-host)，本项目在本机 VirtualBox 5.2 环境独立验证。
- 私有目录位于 `%LOCALAPPDATA%\ensp-mcp\guests\<实例名>`。
  停机后保留虚拟磁盘及归属记录，以便以后复用。勿直接移动、改名或将目录上传到仓库。
  删除拓扑中的设备不会删除虚拟机。若确需回收空间，先保存配置并确认已经关机，
  核对归属记录与 VirtualBox UUID 后只移除对应的私有虚拟机及其目录。

## 1.6.0 单机实测记录

2026-12-23，通过新启动的 MCP stdio 服务测试 AR2220 和 PC1。全程未打开 eNSP GUI。
`topo_edit` 先预览再实际移动 PC1、设置 IPv4 参数并把连线从 GE0/0/0 改到
GE0/0/1。预览前后文件字节一致，保存后重新加载验证通过，拓扑校验 0 个错误、
1 条 AR 虚拟化依赖提醒。

| 操作 | 观察结果 |
| --- | --- |
| 首次查询、启动 | `unregistered` → `created=true`，`running`，`vrpReady=true` |
| 重复启动 | `created=false`，VM UUID 保持一致 |
| 查询设备 | 返回 AR2220 的 VRP 5.130 (AR2200 V200R003C00) 和实际接口摘要 |
| 正常停止 | console 会话关闭，`poweroff`，`bootmode=0` |
| 新 MCP 进程再次启动 | 复用原 UUID，再次完成 VRP 查询与正常停止 |
| 清理 | 测试机已注销并删除，按本次实例名复查注册数为 0 |

以上记录覆盖 1.6.0 的单机控制台与离线拓扑编辑。1.7.0 的双机实测见[链路验收记录](AR_LINKS.md)。
