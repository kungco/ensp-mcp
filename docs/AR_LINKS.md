# 独立设备联网实验与验收结果

## 范围

使用与[单机启动](FIRST_BOOT.md)相同的 Windows、eNSP 环境，AR 还需 VirtualBox。
设备须在同一台主机、同一个拓扑文件内。实测组合为默认三接口 AR2220 双机、
S5700 双机、S5700 与 S3700，以及两台 AR2220 通过 S5700 跨 VLAN 通信。
从 1.7.0 起新建的 AR2220 独立实例各有三个 UDP 端口。1.6.0 已有的私有磁盘仍可连接控制台，
返回 `networkCapable=false`。要试用联网功能，请保留旧磁盘并在测试拓扑中新建设备，
确保使用新的设备 ID。复制同一份拓扑文件不会更换设备 ID。

原生 eNSP 克隆、PC、Cloud、旧 Router、串行接口及宿主机物理网卡没有接入此转发路径。
启动不会自动更改设备的 IP 或路由表。

## 两台 AR2220 通过 S5700 跨 VLAN 通信

在同一份新建拓扑中添加 LabAR1、LabSW、LabAR2，先连接下表中的接口，再用
`topo_lifecycle` 指定这三个名称和 `action="start"`。使用同一 MCP 会话完成实验。
如果测试宿主退出，先用 `status` 检查实际状态。仅凭拓扑中的 `bootmode` 无法确认设备仍在运行。

| 路由器 GE0/0/0 | 交换机接口 | Access VLAN | 交换机三层接口 |
| --- | --- | --- | --- |
| LabAR1 192.0.2.1/30 | GE0/0/1（索引 0） | 10 | Vlanif10 192.0.2.2/30 |
| LabAR2 198.51.100.1/30 | GE0/0/2（索引 1） | 20 | Vlanif20 198.51.100.2/30 |

通过 `device_exec` 在空白实验设备上分步配置。先在交换机系统视图执行
`vlan batch 10 20`，进入对应物理端口，分别执行 `port link-type access` 与
`port default vlan 10` 或 `port default vlan 20`。回到系统视图，分别创建
`interface Vlanif 10` 和 `interface Vlanif 20`。等待接口日志稳定后，按表配置
`ip address <地址> 30`。若某条写命令超时，先读回接口状态，避免重复写入。

在两台路由器的 GE0/0/0 上分别设置表内地址并执行 `undo shutdown`。回到系统视图，
在 LabAR1 执行 `ip route-static 198.51.100.0 30 192.0.2.2`，
在 LabAR2 执行 `ip route-static 192.0.2.0 30 198.51.100.2`。
用 `device_probe` 的 `interfaces`、`vlan`、`route` 核对端口归属、Vlanif 和路由。
等待生成树收敛后先测试各自网关，再双向 ping 对端路由器。

实机验收时两台路由器分别 ping 网关及对端均为 3/3。删除 LabAR2 到 LabSW 的连线后，
跨 VLAN 双向各 0/2，LabAR1 仍能 ping 通自己的网关（2/2）。这时 `network.ready` 仍可为真，
因为它只统计当前拓扑中的链路。验收时还应核对 `network.links` 中的设备、端口和链路数量。
恢复原端口连线并等待收敛后，跨 VLAN 双向各 3/3。单独停止 LabAR2 后，
Vlanif20 变为 down/down，Vlanif10 保持 up/up，LabAR1 到网关仍为 3/3。
实验结束已关闭全部三台设备，未执行 VRP 保存命令。复测时需重新配置。

## 交换机直连与验收

1. 在空白测试拓扑添加两台交换机，命名为 SW1 和 SW2，先用 `topo_connect` 将
   SW1 的端口索引 0 接到 SW2 的索引 1。S5700 有 24 个 GE，S3700 有 22 个 Ethernet
   和 2 个 GE。用 `topo_lifecycle` 指定 `devices=["SW1","SW2"]` 和
   `action="start"`，建议 `timeout=120`。两台按顺序启动。检查 `wiredPorts` 和 `network.links`。
2. 通过 `device_exec` 分别运行以下命令，将第二台的地址改为 `192.0.2.2`。

   ```text
   system-view
   interface Vlanif 1
   ip address 192.0.2.1 30
   return
   display ip interface brief
   ```

3. 等待默认生成树收敛，确认 Vlanif1 为 up/up，再用下方 AR 步骤 6 的
   `device_probe` 测试双向 ping，替换路径和设备名。保留默认超时。
4. 可用 `topo_remove` 删除测试连线，再用 `topo_connect` 恢复原端口。运行期间改到
   启动时未接线的交换机端口会在 `network.errors` 中提示重启相应设备。
   使用 `stop` 关机前按需保存配置。以下实测没有保存地址，复测需重新配置。

| 实测连接 | 双向各收到 | 删除连线后 | 恢复原端口后 |
| --- | --- | --- | --- |
| S5700 GE0/0/1 ↔ S5700 GE0/0/2 | 3/3 | 各 0/2 | 各 3/3 |
| S5700 GE0/0/1 ↔ S3700 Ethernet0/0/2 | 3/3 | 未测 | 未测 |

## AR2220 双机复现

1. 通过 `topo_create` 创建 `D:/lab/pair.topo`，通过 `topo_add_devices` 添加两台
   AR2220，分别命名为 LabAR1、LabAR2。确认两个 console 端口唯一且空闲。
2. 调用 `topo_connect`，指定两端 GE 接口。已有这条线时跳过本步。

```json
{"path":"D:/lab/pair.topo","links":[{"from":"LabAR1","fromPort":0,"to":"LabAR2","toPort":1}]}
```

3. 调用 `topo_lifecycle` 批量启动。

```json
{"path":"D:/lab/pair.topo","action":"start","devices":["LabAR1","LabAR2"],"timeout":90}
```

4. 等待两个 `devices[].vrpReady` 和对应 `network.links[].up` 为真。
   每批最多四台，单台失败会保留其他设备的结果。检查每台的错误和实际电源状态。
   将动作换成 `status` 可复查。若没有链路或存在未就绪的 AR 直连，`network.ready`
   为假。链路信号只能说明二层端口握手，不代表业务 IP 已配置。
5. 在空白测试机上分别用 `device_exec` 设置接口地址。下列两行各调用一次。

```jsonl
{"topo_path":"D:/lab/pair.topo","target":"LabAR1","commands":["system-view","interface GigabitEthernet 0/0/0","ip address 192.0.2.1 255.255.255.252","undo shutdown","return","display ip interface brief"]}
{"topo_path":"D:/lab/pair.topo","target":"LabAR2","commands":["system-view","interface GigabitEthernet 0/0/1","ip address 192.0.2.2 255.255.255.252","undo shutdown","return","display ip interface brief"]}
```

6. 两端接口应显示 `up/up`。调用 `device_probe`，检查 `parsed.received` 和
   `parsed.lossPercent`。仅检查 `ok` 无法判断连通性。

```jsonl
{"topo_path":"D:/lab/pair.topo","target":"LabAR1","action":"ping","destination":"192.0.2.2","count":3}
{"topo_path":"D:/lab/pair.topo","target":"LabAR2","action":"ping","destination":"192.0.2.1","count":3}
```

7. 用 `topo_edit` 断开这一条线，等待接口状态收敛后复测。重复第 2 步恢复连线，
   等待两端重新上线，再做同样的双向测试。整个过程无需重启设备。

```json
{"path":"D:/lab/pair.topo","links":[{"match":{"from":"LabAR1","fromPort":0,"to":"LabAR2","toPort":1},"remove":true}]}
```

8. 将第 3 步的动作改为 `stop`，确认两台都已 `poweroff`。停止保留实例磁盘，
   需要保留配置时请先在设备中保存。程序不会自动强制断电。

## AR2220 实测

在 Windows、eNSP 1.3.00.100、VirtualBox 5.2.44 上用 MCP stdio 会话实际调用上述工具。
首次批量创建、再次启动复用和批量停止均已验证。两个接口的编号不同。

| 测试阶段 | LabAR1 → LabAR2 | LabAR2 → LabAR1 |
| --- | --- | --- |
| 已连接 | 3/3 | 3/3 |
| 删除连线后 | 0/3 | 0/3 |
| 恢复连线后 | 3/3 | 3/3 |

最后一次恢复连线后，两端各有 8 帧转发记录，计数包括 ICMP 以外的流量。
两台正常关机，拓扑 `bootmode` 均为 0，测试实例已清理。

## 运行原理与诊断

- `wire.py` 和设备辅助进程一起运行，按拓扑文件路径分组。一个辅助进程取得文件锁后
  负责转发，其他进程等待接管。MCP 转发服务只绑定回环地址。华为模拟器自身可能在
  `0.0.0.0` 上监听部分 UDP 端口，请在受信任的隔离实验环境运行。握手规则参考
  [公开的 AR 端口通信说明](https://github.com/yaoyaoming485-creator/ensp-mcp/blob/main/src/ensp_mcp/host.py)。
- 按设备 ID 和端口序号配对，仅处理两端均已就绪的直连。AR 接口从本机 NAT
  学习源端点，交换机按实例偏移和接口索引校验本机 UDP 源端口。
  只有来自已登记端点的帧才会通过对端接口的套接字转发。
  无对端时不回送链路应答。更改接线或转发进程切换后帧计数可能重置。
- 转发进程约每半秒检查一次拓扑变更，VRP 端口状态收敛还需数秒。
  运行期间请勿移动、删除或同时写入同一文件。出现重复端口、文件解析或端口绑定错误时，
  检查 `network.errors`。端口被占用时先解决占用，不要修改基机或直接覆盖私有磁盘。
