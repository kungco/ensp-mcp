# eNSP MCP

[![Tests](https://github.com/kungco/ensp-mcp/actions/workflows/tests.yml/badge.svg)](https://github.com/kungco/ensp-mcp/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

给华为 eNSP 用的一站式 MCP：**搭拓扑**和**配设备**在同一个工具集里完成。

An unofficial MCP server for building Huawei eNSP topologies and configuring
lab devices through their console ports.

当前主仓库由 GitHub 用户 [kungco](https://github.com/kungco) 所有、维护和发布。Python 包名与命令继续使用 `ensp-mcp`，以保持现有 Codex 配置兼容。

当前版本 **1.11.0**，共 24 个 MCP 工具。支持按设备名独立启停
[29 种设备](docs/FIRST_BOOT.md)。USG5500 在同一台主机上限一个独立实例。
独立 AR2220、S5700、S3700 可按拓扑转发以太网帧。双 AR2220、双 S5700、
S5700 与 S3700 混接，以及两台 AR2220 经 S5700 跨 VLAN 通信均已通过[双向 ping 验收](docs/AR_LINKS.md)。
详见 [更新记录](CHANGELOG.md) 与
[开发及验收说明](docs/DEVELOPMENT.md) 以及
[管理员模式运行验收记录](docs/ADMIN_RUNTIME_VALIDATION.md)。

设备命令需要可用的 console。独立模式可以不打开 eNSP 客户端。
**运行中保存拓扑连线会改变这些实例的通信路径。** 预览请用 `topo_edit(dry_run=true)`。
设备须位于本机同一拓扑。AR2220 需使用 1.7.0 起创建的默认三接口实例。
交换机请先接线再启动。原端口可在线断开和恢复，启用新端口需重启对应交换机。

## 能干什么

- 按型号加设备、按接口名连线，接口序号和 `.topo` 的 XML 细节都不用管
- 自动分层布局，自动分配 console 端口，自动生成 MAC 和 AP 序列号
- 用 eNSP 原生背景矩形和文字创建分区，自动给标题、设备名和分区留出间距
- 交给 eNSP 之前检查拓扑结构，以及 VirtualBox、Hyper-V/VBS、模板机和镜像
- 可选渲染 PNG 辅助预览；拓扑创建和验收不依赖预览图
- 导出 Mermaid / draw.io / CSV，直接拿去写文档
- telnet 进设备批量下发配置、读回实配做对比、跑 ping 和各种 display
- 按设备写入启动/停止意图，查询 console 是否可达，并在停止时关闭 MCP 会话
- 对 card 格式设备增删板卡，连线占用板卡时拒绝删除并保留接口编号

## 安装

基本环境：Python 3.10 或更高版本。实际运行 eNSP 和连接设备需要 Windows 与
已安装的 eNSP；使用 AR、WLAN、NE/CE 或 USG6000V 时，还需要与 eNSP 版本
匹配的 VirtualBox、模板机或设备镜像。仓库不提供这些厂商软件。

```powershell
git clone https://github.com/kungco/ensp-mcp.git
cd ensp-mcp
python -m pip install -e .
```

也可以在本地构建并安装 wheel。

```powershell
uv build --wheel
python -m pip install .\dist\ensp_mcp-1.11.0-py3-none-any.whl
```

在 MCP 客户端配置文件中注册：

```json
{
  "mcpServers": {
    "ensp-mcp": {
      "command": "ensp-mcp"
    }
  }
}
```

也可以用 Python 解释器启动，便于切换虚拟环境：`python -m ensp_mcp.server`。
开发更新后要在客户端重启 MCP 服务，已运行的进程不会自动加载新源码。

环境自检：`python -m ensp_mcp.doctor`。给定拓扑并把运行前置条件作为退出状态：
`python -m ensp_mcp.doctor --topo lab.topo --strict-runtime`。运行测试：
`python -B -m unittest discover -s tests -t . -v`。

## 典型流程

```
environment_check    先检查 eNSP、VirtualBox、模板机和镜像
list_models          看型号、接口和选择建议；普通防火墙默认 USG5500
topo_create          建一个空拓扑
topo_add_devices     批量加设备
topo_connect         批量连线
topo_edit            按需移动设备、修改终端参数、改接已有连线
topo_layout          自动摆开；需要时生成分区背景和标题
topo_validate        检查
topo_render          （可选）出辅助预览图
topo_lifecycle       显式指定独立设备列表并启动，检查 network.links
device_push_config   灌配置
device_probe         ping 一下验证
```

## 工具

### 设备库

| 工具 | 干什么 |
|---|---|
| `list_models` | 列出 43 种型号、接口、默认选择和启动风险。给 `topo_path` 还能核对内置表和实际 eNSP 版本有没有出入 |

没有明确型号要求时，`categoryDefaults` 中的防火墙默认值是 `USG5500`。
显式传入 `USG6000V` 仍会严格按该型号创建，同时返回外部镜像和启动风险提示，
不会静默换成端口结构不同的型号。

### 拓扑

| 工具 | 干什么 |
|---|---|
| `topo_create` | 新建空 `.topo` |
| `topo_inspect` | 读出设备、链路、每台设备的空闲接口和 console 端口 |
| `topo_add_devices` | 批量加设备，支持 `count` 批量克隆和终端 IP 预设 |
| `topo_add_cards` | 给 card 格式设备增加板卡和接口，也可以复制已有板卡布局 |
| `topo_remove_cards` | 删除未连线的板卡，禁止删除最后一块板卡 |
| `topo_cards` | 查询 card 格式设备的槽位、板卡型号、端口数和占用情况 |
| `topo_connect` | 批量连线，接口可写名字也可省略让它自动挑空闲口 |
| `topo_edit` | 移动设备、局部修改终端设置、换端口或线型、改接设备，支持预览和批量交换端口 |
| `topo_remove` | 删设备或断连线，指定端口可只删除一条平行线 |
| `topo_rename` | 批量重命名设备，保留设备 ID、接口和链路 |
| `topo_layout` | `layered` / `tree` / `grid` / `ring` 四种普通布局，也可按 `zones` 生成原生分区背景和标题 |
| `topo_validate` | 重名、接口越界、一口多连、console 冲突、孤立设备、图标/文字/分区碰撞和条件型号风险 |
| `topo_power` | 把设备 bootmode 设为启动或停止意图，或检查 console 是否可达 |
| `topo_lifecycle` | 按名独立或批量启停 AR、WLAN、S5700、S3700、USG5500 和旧 Router，管理已有克隆、查询状态并同步 bootmode |
| `virtualbox_power` | 直接查询、启动、ACPI 关机或强制关闭已注册的 VirtualBox 克隆机 |
| `topo_render` | 可选的 Pillow PNG 辅助示意图 |
| `topo_export` | 导出 Mermaid / draw.io / CSV |

#### 精确修改已有拓扑

向 `topo_edit` 传入下列参数，先预览 PC1 的新位置、IP 和 AR1 的新接口。确认后将
`dry_run` 改为 `false` 再调用。任何一项校验失败，整个批次都不会写入。

```json
{
  "path": "D:/lab/campus.topo",
  "dry_run": true,
  "devices": [{"name":"PC1","x":410,"y":165,"settings":{"ip":"192.0.2.10","mask":"255.255.255.0"}}],
  "links": [{"match":{"from":"AR1","to":"PC1","fromPort":0},"set":{"fromPort":1}}]
}
```

`match` 按原拓扑匹配，支持反向查找。平行线需补充端口以唯一定位。`set` 可含
`from`、`to`、`fromPort`、`toPort`、`lineType`。更换设备时默认分配新设备的空闲口。
把 `set` 替换为 `"remove": true` 可单独断开匹配的线。`topo_remove` 只给两端名称
会删除双方全部连线。终端设置按型号支持 IP、掩码、网关及 DNS，保留其他参数。

#### 分区示例

```json
{
  "path": "D:/lab/campus.topo",
  "zones": [
    {"title": "总部核心区", "devices": ["Core1", "Core2", "FW1"], "color": "#E8F1FF"},
    {"title": "办公区", "devices": ["Access1", "PC1", "PC2"], "color": "#EAF8EE"}
  ]
}
```

分区布局使用 eNSP 原生 `shape`/`txttip` 字段，按设备名宽度计算单元格，并给
背景框、标题栏和相邻分区预留固定间距。未列出的设备默认进入“未分区”。
eNSP 的标注没有稳定 ID，因此拓扑已有手工图形或文字时默认拒绝覆盖；确实要
全部重建时显式传 `replace_annotations=true`。普通布局遇到已有标注也默认拒绝
移动设备，避免背景框留在旧坐标。

### 启动环境

| 工具 | 干什么 |
|---|---|
| `environment_check` | 只读检查 eNSP、VirtualBox 版本和硬件虚拟化、Hyper-V/VBS 冲突、Host-Only 网卡、AR/WLAN 基机、SVRP 与 USG6000V 镜像 |

传入 `path` 后查看 `readyForTopology` 和每个 `modelChecks[].blockers`；还没建图时
也可传 `models=["AR2220", "USG5500"]` 预检计划型号。CLI 对应参数可重复写，
例如 `python -m ensp_mcp.doctor --model AR2220 --model USG5500 --strict-runtime`。
该检查不会启动虚拟机，不会关闭 Windows 功能，也不会注册或修改镜像。

eNSP 1.3.00.200T 优先使用经验证的 VirtualBox 5.2.x。VirtualBox 驱动处于
Running 并不能证明设备可启动：如果 Hyper-V/VBS 占用 AMD-V/VT-x，老版本
VirtualBox 仍会报 raw-mode 错误。诊断会把这种情况单独报为
`VBOX_HYPERV_CONFLICT`。

`USG6000V` 是条件使用型号，通常要另行安装并注册 `vfw_usg.vdi`；只有实验明确
要求该型号或其独有能力时再选。一般防火墙实验优先 `USG5500`，它使用 eNSP
自带的本地模拟器和固件，支持[独立启停和控制台](docs/FIRST_BOOT.md)。`NE40E`、`CE6800`、`CE12800` 还依赖已注册的
SVRP 镜像。

### 设备配置

`target` 既接受设备名（如 `Core1`，需要配 `topo_path`），也接受 console
端口号（如 `2002`）。

| 工具 | 干什么 |
|---|---|
| `device_exec` | 执行任意命令并返回回显 |
| `device_push_config` | 灌整份配置，可以来自文本或 `.cfg` 文件 |
| `device_fetch_config` | 读回运行配置，可存盘，可和基线逐行对比 |
| `device_probe` | ping / tracert / 接口状态 / ARP / MAC / 路由 / VLAN / OSPF |
| `device_sessions` | 查看和关闭保持中的 console 连接 |

五个操作设备的工具都支持 `username`、`password`、`new_password`。
无需认证时省略；仅密码的 console 可只给 `password`；`new_password` 仅在
设备要求首次设置或修改密码时使用，不会主动触发改密。

**执行结果。** 检查返回的 `ok`、逐条 `results` 和 `saveStatus`。
`device_exec` / `device_push_config` 默认 `stop_on_error=true`，遇错停止；
出错后不自动保存，也不自动回滚已生效的配置。超时或断线会关闭连接并报告
明确错误，不会自动重放命令。`saveStatus.status=saved` 才表示识别到保存成功。

**整份配置。** `device_push_config` 支持以 `#` 分段的运行配置，每个分段
回到系统视图后再执行。`device_fetch_config` 的差异包含 `unifiedDiff`，
保留上下文、行顺序及重复项。

**探测结果。** ping 结果中的 `parsed.reachable` 才表示是否连通；`null`
表示回显不足，不能判断。其他 display 查询目前返回原始回显。

## 几个说明

**接口命名。** 交换机从 1 开始（`GigabitEthernet0/0/1`），路由器和 AP 从 0
开始（`GigabitEthernet0/0/0`）。写 `GE0/0/1`、`Gi0/0/1`、
`GigabitEthernet0/0/1` 都认，也可以直接写扁平序号。

**console 端口。** eNSP 把有 console 的设备映射到本机 2000 起的 TCP 端口。
PC、Server、STA、Cloud、HUB 这些没有 console，只能在 eNSP 界面里双击配置。

**Cloud。** 它的接口是在 eNSP 界面里手工添加并绑定真实网卡的，`.topo` 里
接口数写作 0。连线时按序号给（0、1、2……），校验会提醒你去界面里补配置。

**设备开关机。** `environment_check` 只做环境预检。设备运行以 `topo_lifecycle`
的状态、控制台响应和实际命令结果为准。

**文件格式。** eNSP 写出的 `.topo` 声明 `encoding="UNICODE"` 但实际是
UTF-8、CRLF 换行。本工具按同样的形态写回，读的时候两种编码都认。

编辑已有拓扑时保留标注、扩展属性和实际板卡 XML，使用原子写入；若文件在
读取后被其他程序修改，会拒绝覆盖并要求重新读取。避免同时在 eNSP 和 MCP
中保存同一文件。读取兼容 UTF-8、UTF-16 以及官方中文样例使用的 CP936/
GB18030。接口与线型校验不替代真实设备的启动和连通性验收。

`topo_render` 是 Pillow 生成的示意图，并非从 eNSP 导出的截图；它不验证真实
界面、镜像或启动状态。Mermaid/draw.io/CSV 导出主要表达设备和链路，不保证
原生分区标注的视觉等价。

`topo_power` 的 `start` 和 `stop` 会修改 `.topo` 中设备的 `bootmode`，供 eNSP
重新加载拓扑时使用。`status` 只检查 console TCP 端口。

### 批量启动与链路互通

在同一个拓扑中添加两台默认 AR2220，连接 AR1 的 GE0/0/0 与 AR2 的 GE0/0/1。
向 `topo_lifecycle` 传入以下参数，首次使用会创建两份独立的私有磁盘。

```json
{"path":"D:/lab/pair.topo","action":"start","devices":["AR1","AR2"],"timeout":90}
```

每批处理最多四台，原生模拟器在同一次请求中逐台启动。结果按请求顺序返回。
`completed` 表示设备启动是否完成，`network.ready` 表示受支持的直连链路均已握手且无转发错误。
检查 `network.links` 中的 `up`、`framesForward`、`framesReverse` 及 `network.errors`。
启动不会自动分配业务 IP。用 `device_exec` 为两端分别配置 `192.0.2.1/30`、
`192.0.2.2/30`，再用 `device_probe` 双向 ping。详见[联网实验与验收结果](docs/AR_LINKS.md)。

### 在 Codex 单独启停设备

先看 `list_models` 的 `lifecycle.standalone`。在 Windows 安装匹配的 eNSP 后调用
`topo_lifecycle`，AR 与 WLAN 还需 VirtualBox。例如只启动名为 AP1 的设备，查询或关闭时
保留同一 `devices` 列表，将 `action` 改为 `status` 或 `stop`。省略列表将选中整个拓扑。

```json
{"path":"D:/lab/campus.topo","action":"start","devices":["AP1"],"timeout":120}
```

- 已有克隆时按 `*_Clone_<deviceId>` 匹配并复用。没有克隆时，仅在显式指定
  `devices` 的 `start` 请求中创建独立实例。传 `auto_create:false` 可以禁用创建。
- S5700、S3700、USG5500 和旧 Router 使用本机模拟器，`mode=native`，支持独立控制台。
  停止会结束该实例的进程，重要配置请先在设备内保存。这些实例不接入画布，旧 Router 和 USG5500 不参与独立转发。
- USG5500 启动前需确保 TCP 80、10198 与指定的 console 端口空闲。运行期间独占保留
  TCP 80，不提供 Web 服务。已有服务占用时会拒绝启动，不会结束其他服务。
- 支持的本地备份来自 eNSP 1.3.00.100。每台 VirtualBox 独立实例使用私有磁盘及 NAT，
  控制和 console 端口仅绑定本机。其他镜像布局、非默认板卡或不支持的型号不会自动创建。
- 独立实例的 `created` 表示本次创建，`vrpReady` 表示 VRP 提示符已经响应。
  `completed=false` 时先看 `bootPhase`、`stateAfter` 和 `hint`。等待超时后可查询
  `status`，就绪后重复 `start` 同步 `bootmode`，不会重复创建。
- 启动完成后用 `device_exec` 执行 `display version`。结束时将动作改为 `stop`，
  独立 VirtualBox 实例通过释放控制通道关机，保留磁盘供下次复用。必要时确认后再调用 `hard_stop`。
  详见[独立启动的限制与实测记录](docs/FIRST_BOOT.md)。

`virtualbox_power` 面向已经由 eNSP 注册的克隆机。它支持 `status`、`start`、
`stop` 和 `hard_stop`，分别对应状态查询、headless 启动、ACPI 关机和强制断电。
`status` 省略目标时会列出所有非模板虚拟机，启动和关闭仍必须显式提供
`vm_names` 或 `name_prefix`。返回结果包含 `stateBefore` 和 `stateAfter`，
并始终拒绝操作 `*_Base` 基机模板。
`stop` 会在 ACPI 请求后轮询实际状态，超时仍运行时返回 `hint`，提示确认后使用
`hard_stop`。独立实例启动需要串口初始化，请始终使用 `topo_lifecycle`。

`topo_add_cards` 和 `topo_remove_cards` 面向 XML 使用 `slot id` 和
`slotIndex/cardIndex/interfaceIndex` 的 card 格式设备，例如 CE6800、CE12800、
NE40E 和 USG6000V。增加板卡时可以显式提供 `type`、`category`、`portCount`，
也可以复制同一设备已有板卡。删除板卡前会检查所有链路，最后一块板卡也不能删除。
板卡槽位和型号是否被当前 eNSP 版本支持，仍需通过 eNSP 实际打开验证。

### eNSP GUI 权限模式

eNSP 客户端的 manifest 通常要求管理员权限，普通权限的 Computer Use helper 会因
Windows UIPI 无法点击高权限窗口。只做拓扑编辑时，可以为当前用户设置
`RUNASINVOKER` 兼容层，重启 eNSP 后即可交互：

```powershell
$exe = 'C:\Program Files\Huawei\eNSP\eNSP_Client.exe'
$key = 'HKCU:\Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers'
Set-ItemProperty $key -Name $exe -Value '~WIN7RTM RUNASINVOKER'
```

该模式尚未替代设备运行时的管理员模式。需要启动虚拟设备时，建议恢复
`~WIN7RTM RUNASADMIN`，或让 Codex 与 eNSP 处于相同的管理员完整性级别。管理员 GUI 启动和关闭已在 [管理员模式运行验收记录](docs/ADMIN_RUNTIME_VALIDATION.md) 中实际验证。

## 小规模端到端验收

```powershell
python examples/e2e_lab.py create --directory ./work/e2e-lab
# 在 eNSP 中打开生成的 acceptance.topo 并启动两台交换机
python examples/e2e_lab.py run --directory ./work/e2e-lab --apply
# 手动重启两台设备后，只读复验保存和连通性
python examples/e2e_lab.py run --directory ./work/e2e-lab
```

脚本会保留实际 MCP 结果和读回配置。自动测试的 Telnet 服务是协议测试桩，
不能替代真实 eNSP 设备测试，也不表示 43 种型号均已完成联调。

## 开源许可与声明

本项目代码采用 [MIT License](LICENSE)。项目是社区维护的非官方工具，与华为
及 eNSP 官方没有隶属或授权关系。Huawei、eNSP 及相关产品名称归各自权利人
所有。

当前主仓库由 `kungco` 独立维护。项目代码基于上游项目 [Heaxu/ensp-mcp](https://github.com/Heaxu/ensp-mcp) 继续演进，
并保留原项目的版权和 MIT 许可声明。

仓库不包含 eNSP、VirtualBox、USG6000V/SVRP 镜像或其他厂商软件。请从合法
来源自行取得所需软件和镜像，并遵守相应许可。问题和改进建议可提交到
[GitHub Issues](https://github.com/kungco/ensp-mcp/issues)。
