# eNSP GUI 权限模式

eNSP 客户端通常在可执行文件 manifest 中声明 `requireAdministrator`。当 eNSP
以高完整性运行，而 Codex 的 Computer Use helper 以普通完整性运行时，Windows
UIPI 会阻止点击、拖拽和快捷键注入。

## GUI 编辑模式

拓扑编辑只需要打开文件、查看画布和操作菜单时，可以为当前用户设置
`RUNASINVOKER`。先关闭 eNSP，再执行：

```powershell
$exe = 'C:\Program Files\Huawei\eNSP\eNSP_Client.exe'
$key = 'HKCU:\Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers'
Set-ItemProperty $key -Name $exe -Value '~WIN7RTM RUNASINVOKER'
```

重启 eNSP 后，helper 和 eNSP 处于相同的普通完整性级别。该设置是用户级的，
不会修改 eNSP 文件，也不会改变其他程序的权限。

## 设备运行模式

`RUNASINVOKER` 适合 GUI 交互，设备启动、VirtualBox 克隆和 eNSP 服务是否需要
管理员权限取决于本机安装方式。运行设备前可恢复原管理员层：

```powershell
$key = 'HKCU:\Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers'
$exe = 'C:\Program Files\Huawei\eNSP\eNSP_Client.exe'
Set-ItemProperty $key -Name $exe -Value '~WIN7RTM RUNASADMIN'
```

也可以让 Codex 与 eNSP 以相同的管理员完整性启动。切换后必须完全退出并重新
打开 eNSP，旧进程不会自动改变完整性级别。

## 验证

检查当前配置：

```powershell
$key = 'HKCU:\Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers'
$exe = 'C:\Program Files\Huawei\eNSP\eNSP_Client.exe'
(Get-ItemProperty $key).$exe
```

GUI 验收应能打开 eNSP 菜单和设备右键菜单。设备运行验收还要执行
`environment_check`，并按返回的 SVRP、VirtualBox 和 Hyper-V/VBS 诊断处理前置条件。
