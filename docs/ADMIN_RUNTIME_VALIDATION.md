# 管理员模式运行验收记录

## 验收时间

2026-12-22（Windows，东八区）

## 环境

- eNSP `1.3.00.100`
- VirtualBox `5.2.44r139111`
- 测试拓扑：`codex-test-ar-admin.topo`
- 测试型号：`AR2220`
- 设备名：`AdminAR`
- eNSP 客户端在本次验收时使用 `~WIN7RTM RUNASADMIN`

## 管理员 GUI 可访问性

Codex 以管理员身份重启后，Computer Use 的 `@oai/sky` 能读取 eNSP 的完整 accessibility tree，并能对画布和工具栏执行点击。此前普通权限 helper 读取管理员 eNSP 时会收到 UIPI 完整性级别限制，无法完成工具栏点击。该问题通过让 Codex 与 eNSP 使用相同的管理员完整性级别解决。

## eNSP GUI 启动和关闭

1. 以管理员模式打开 `codex-test-ar-admin.topo`。
2. 在画布中选中 `AdminAR`，设备图标变为选中状态。
3. 点击 eNSP 绿色“开启设备”按钮。
4. eNSP 创建动态克隆 `AR_Clone_ED9D3A4E-11EC-4cdf-916E-3FF1C730523B`。`VBoxManage showvminfo` 确认 `VMState="running"`，`SessionName="headless"`。
5. 点击 eNSP 红色“停止设备”按钮。
6. 约 5 秒后 `VBoxManage showvminfo` 确认 `VMState="poweroff"`。`VBoxManage list runningvms` 为空。
7. 关闭 eNSP 后注销并删除临时动态克隆，确认 VirtualBox 中没有残留 `AR_Clone_*` 测试机。

## 结论

管理员 Codex 环境下，eNSP GUI 的设备启动和关闭点击均已实际验收通过。启动动作由 eNSP GUI 触发，VirtualBox 运行状态提供独立证据，关闭动作由 eNSP GUI 触发并最终得到 `poweroff`。测试全过程没有启动、修改或删除 `AR_Base`、`WLAN_*_Base` 等 eNSP 基模板。验收结束后已恢复 eNSP 的 `~WIN7RTM RUNASINVOKER` 兼容层，避免改变后续普通拓扑编辑环境。需要再次通过 GUI 启动虚拟设备时，应让 Codex 与 eNSP 同时以管理员身份运行。
