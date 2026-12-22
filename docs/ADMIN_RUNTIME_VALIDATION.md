# 管理员模式运行验收记录

## 验收时间

2026-12-22（Windows，东八区）

## 环境

- eNSP `1.3.00.100`
- VirtualBox `5.2.44r139111`
- eNSP 客户端兼容层：`~WIN7RTM RUNASADMIN`
- 测试拓扑：`codex-test-ar-admin.topo`
- 测试型号：`AR2220`，设备名 `AdminAR`

## 实际步骤和结果

1. 关闭原 eNSP 客户端，设置 `RUNASADMIN`，以管理员模式重新打开 `codex-test-ar-admin.topo`。
2. Computer Use 读取到 eNSP 管理员窗口。窗口报告高于 helper 的 Windows 完整性级别，普通权限点击被 UIPI 拦截，无法用工具栏按钮完成 eNSP GUI 启动动作。
3. 从 eNSP 的 `AR_Base` 复制出隔离克隆 `CodexAdmin_AR_20261222`。测试过程没有启动、修改或删除 `AR_Base`。
4. 调用 `virtualbox_power(start)`，实际状态从 `poweroff` 变为 `running`。
5. 调用 `virtualbox_power(status)`，确认状态为 `running`。
6. 调用 `virtualbox_power(stop, timeout=20)`，VBoxManage 成功发送 `acpipowerbutton`，等待约 20 秒后状态仍为 `running`，返回了 `hard_stop` 提示。
7. 调用 `virtualbox_power(hard_stop)`，实际状态从 `running` 变为 `poweroff`。
8. 再次调用 `status` 确认 `poweroff`，随后注销并删除临时克隆。最终 `VBoxManage list runningvms` 为空。

## 结论

VirtualBox 生命周期控制在管理员模式 eNSP 环境下已实际验证。启动和强制关闭成功，正常 ACPI 关机取决于客户机镜像是否响应。此次运行验收的启动动作由 `virtualbox_power` 直接执行，eNSP GUI 的管理员窗口点击受 UIPI 限制，因此这份记录不宣称 eNSP 工具栏按钮本身已经完成点击验收。
