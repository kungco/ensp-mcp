# 从 Codex 首次启动 AR2220

## 适用环境

Windows、eNSP 1.3.00.100、VirtualBox 5.2.44。独立模式使用本机安装目录下
`vboxserver/ARBaseBackup/AR_Base/AR_Base.vdi` 的出厂备份。仅支持与
`firstboot.FACTORY_SHA256` 一致的镜像及默认三接口 AR2220。MCP 不分发镜像，
也不启动或更改已注册的基机。校验失败时请勿跳过指纹检查。其他版本的 VDI
内部布局可能不同，需单独验证。

该模式用于运行 VRP 命令和单设备配置练习。独立机使用 VirtualBox NAT，
只有控制端口和 console 端口映射到 127.0.0.1。本机其他进程也可访问这些端口。
独立机不会出现在 eNSP 画布中，不实现设备间的二层转发。修改拓扑文件中的
连线不会改变已运行实例的转发路径。多设备连通性实验请在原生 eNSP 中进行。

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

- `firstboot.py` 创建独立实例 `MCP_AR_Clone_<deviceId>`。仅操作本次创建的私有副本，
  设置新磁盘 UUID、设备 MAC、型号和三接口资源。每份磁盘起始约 150 MB，后续可能增长。
- `ar_guest.py` 在本机启动单实例辅助进程，处理 COM2、设备身份校验和控制连接。
  收到 VRP 提示符才标记就绪。停止时关闭控制连接，随后等待 VirtualBox 确认关机。
  辅助进程随连接结束退出。协议参考[公开的 eNSP 主客机通信说明](https://github.com/yaoyaoming485-creator/ensp-mcp#3-how-the-guest-agent-talks-to-the-host)，本项目在本机 VirtualBox 5.2 环境独立验证。
- 私有目录位于 `%LOCALAPPDATA%\ensp-mcp\guests\MCP_AR_Clone_<deviceId>`。
  停机后保留虚拟磁盘及归属记录，以便以后复用。勿直接移动、改名或将目录上传到仓库。
  删除拓扑中的设备不会删除虚拟机。若确需回收空间，先保存配置并确认已经关机，
  核对归属记录与 VirtualBox UUID 后只移除对应的私有虚拟机及其目录。

## 本机实测记录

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

以上验收覆盖单机控制台与离线拓扑编辑。没有进行跨设备报文转发测试。
