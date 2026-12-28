"""Provision standalone AR and WLAN guests from local eNSP backups."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from . import ar_guest, boards, catalog, power, preflight, wire
from .power import PowerError
from .topo import Device

PREFIX = "MCP_AR_Clone_"
WLAN_PREFIX = "MCP_WLAN_Clone_"
# Exact eNSP 1.3.00.100 factory VDI. Only this layout has been verified.
FACTORY_SHA256 = "0e001ea413f50798c6d78e07a64f81960b6f62b810a6d5d054df3ae5ab9e3ce3"
RESOURCE_START = 20975361
RESOURCE_END = 20977706
NOTICE = "独立 AR 模式，支持同一拓扑中的独立以太网链路，不接入 eNSP 画布。"


def capability(model: str) -> dict:
    """Static capability, independent of local installation and VM state."""
    backend = preflight.runtime_kind(model)
    from .native import PORTS
    standalone = model in boards.MODELS or model in PORTS
    clone = backend.startswith("virtualbox") or backend in {"svrp_image", "ngfw_image"}
    if model == "USG5500":
        hint = "本机仅限一台独立 USG5500，需空闲 TCP 80、10198 和拓扑控制台端口。仅支持控制台，停止前请保存配置。"
    elif model in PORTS:
        hint = "显式指定 devices 和 start 启动本机模拟器。独立控制台，不接入画布。停止前请自行保存配置。"
    elif backend == "retired_ap":
        hint = "当前 eNSP 客户端已不支持 AP6010。"
    elif standalone:
        hint = "使用 devices=[设备名] 和 start，允许 auto_create。需匹配的本机出厂备份及默认接口布局。"
    elif backend in {"svrp_image", "ngfw_image"}:
        image = "svrpbox.img" if backend == "svrp_image" else "vfw_usg.vdi"
        hint = f"先用 environment_check 核对 {image}，再由 eNSP 创建对应的动态克隆。"
    elif clone:
        hint = "尚无独立启动配置。请先由 eNSP 创建对应的动态克隆。"
    elif backend == "built_in":
        hint = "eNSP 内置对象没有可由此工具独立控制的虚拟机电源。"
    else:
        hint = "该型号需由 eNSP 客户端管理，暂不支持独立启停。"
    return dict(backend=backend, standalone=standalone, registeredClone=clone,
                directLink=model in wire.PORT_COUNTS, hint=hint)


def valid_clone(model: str, name: str, suffix: str) -> bool:
    family = preflight.runtime_kind(model)
    prefixes = {"virtualbox_ar": {"ar"}, "svrp_image": {"svrp", "ce", "ne", "svrpbox"},
                "ngfw_image": {"usg", "usg6000v", "ngfw", "vfw"}}
    allowed = prefixes.get(family, set()) | {model.casefold()}
    if family.startswith("virtualbox_wlan"):
        base = preflight.WLAN_BASES.get(model, "WLAN_AP_Base")
        allowed.update({"wlan", base[:-5].casefold()})
    if model in boards.MODELS:
        allowed.add("mcp_wlan" if model in boards.WLAN else "mcp_ar")
    return name.casefold() in {prefix + suffix for prefix in allowed}


def name_for(device: Device) -> str:
    if str(uuid.UUID(device.dev_id)) != device.dev_id.lower():
        raise PowerError("设备 ID 必须是标准 GUID。")
    return (WLAN_PREFIX if device.model in boards.WLAN else PREFIX) + device.dev_id


def location(device: Device) -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "ensp-mcp" / "guests" / name_for(device)


def check_device(device: Device) -> None:
    name_for(device)
    if device.model not in boards.MODELS or device.spec.ports != catalog.get_model(device.model).ports:
        raise PowerError("没有匹配此型号及接口布局的独立启动模板。")
    if not 1024 <= device.com_port <= 65535:
        raise PowerError("独立启动要求 1024 到 65535 之间的 console 端口。")
    catalog.normalise_mac(device.system_mac)
    if os.name != "nt" or not os.environ.get("LOCALAPPDATA"):
        raise PowerError("首次启动需要 Windows、eNSP 和 VirtualBox。")


def resource(device: Device, ports: list[int] | None = None) -> bytes:
    count = 10 if device.model == "AR1220" else 3
    if ports is None:
        ports = list(range(30000, 30000 + count))
    if len(ports) != count:
        raise PowerError("AR 接口数量不匹配。")
    mac = catalog.normalise_mac(device.system_mac)
    lines = ["{Begin}", "{Total Resource}", "total_core_num = 4", "cap_total_size = 0x10000000",
             "lctl_total_size = 0x20000000", f"system_mac = {mac}",
             f"device_type = {boards.GE_BOARDS[device.model]}"]
    for i in range(count):
        kind, params = "GigabitEthernet", "encap_flag:5 engine_type:1 port_type:1 mod_id:1"
        if device.model == "AR1220":
            kind = "GigabitEthernet" if i < 2 else "Ethernet"
            params = f"encap_flag:0 engine_type:{2 if i < 2 else 3} port_type:{int(i < 2)} mod_id:0"
        lines.append(
            f"interface[{i}] = socket[local:{ar_guest.GUEST_IP}:{10000+i} "
            f"dest:{ar_guest.GATEWAY}:{ports[i]} role:client protocol:udp]"
            f"[port_phy card_id:0 panel_port:0 port_name:{kind} cpu_port:{i} "
            f"{params} port_id:{i} phy_id:1]"
        )
    lines += ["{CAP Resource}", "cap_core_mask = 0xE", "cap_mem_size = 0x10000000",
              "{LCTL Resource}", "lctl_core_mask = 0x1", "lctl_mem_size = 0x20000000",
              "lctl_inf_mask = 0x3"]
    return ("\r\n".join(lines) + "\r\n").encode("ascii")


def private_disk(source: Path, target: Path, device: Device, ports: list[int] | None = None) -> None:
    """Make a full copy. Unknown layouts are rejected before editing the copy."""
    digest = hashlib.sha256()
    offset, size, expected = RESOURCE_START, RESOURCE_END - RESOURCE_START, FACTORY_SHA256
    if device.model == "AR1220":
        # Use the 257-byte comment header of the same verified file for its extra port.
        offset -= 257
        size += 257
    if device.model in boards.WLAN:
        factory = boards.WLAN[device.model][0]
        offset, size, expected = factory.offset, 2173, factory.digest
    with source.open("rb") as src, target.open("x+b") as out:
        while block := src.read(1024 * 1024):
            digest.update(block)
            out.write(block)
        if digest.hexdigest() != expected:
            raise PowerError("不支持此备份镜像版本，未注册虚拟机。")
        # VDI 1.1 uuidCreate. The factory UUID must never be registered twice.
        out.seek(392)
        out.write(uuid.uuid4().bytes_le)
        if device.model in boards.GE_BOARDS:
            data = resource(device, ports)
        else:
            text = boards.description(source, device.model)
            data = boards.configure(text, device.system_mac, ports or [])
        if device.model in {"AC6605", "AD9430"}:
            boards.write_large(out, factory, data + b"{End}\r\n")
            return
        if len(data) + 7 > size:
            raise PowerError("设备配置超出镜像中预留的空间。")
        out.seek(offset)
        out.write(data.ljust(size - 7) + b"\r\n{End}")


def _run(manager: str, *args: str) -> None:
    result = power._run(manager, list(args))
    if not result["ok"]:
        raise PowerError(f"VirtualBox {args[0]} 失败：{result['output'][-480:]}")


def available(port: int = 0) -> int:
    with socket.socket() as probe:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        probe.bind((ar_guest.LOOPBACK, port))
        return probe.getsockname()[1]


def provision(manager: str, device: Device) -> dict:
    check_device(device)
    home = preflight.find_ensp()
    if not home["found"]:
        raise PowerError("找不到 eNSP 安装目录。")
    source = boards.image(Path(home["path"]), device.model)
    if not source.is_file():
        raise PowerError(f"找不到 eNSP 的 {device.model} 出厂备份镜像。")
    folder = location(device)
    if folder.exists():
        raise PowerError(f"目标目录已存在，拒绝覆盖：{folder}")
    name, vm_id = name_for(device), str(uuid.uuid4())
    console = available(device.com_port)
    agent = available()
    count = (device.spec.port_count if device.model in boards.GE_BOARDS
             else boards.description(source, device.model).count("interface["))
    if not 1 <= count <= 32:
        raise PowerError("无效的设备端口数。")
    ports = wire.allocate(count)
    memory = boards.WLAN[device.model][0].memory if device.model in boards.WLAN else 256
    if agent == console:
        raise PowerError("控制端口和 console 端口冲突。")
    folder.parent.mkdir(parents=True, exist_ok=True)
    _run(manager, "createvm", "--name", name, "--uuid", vm_id, "--basefolder",
         str(folder.parent), "--ostype", "Linux", "--register")
    disk = folder / "router.vdi"
    marker = folder / "ownership.json"
    try:
        private_disk(source, disk, device, ports)
        _run(manager, "modifyvm", vm_id, "--memory", str(memory), "--pae", "off",
             "--nic1", "nat", "--nictype1", "Am79C973",
             "--natpf1", f"console,tcp,127.0.0.1,{console},,40000",
             "--natpf1", f"agent,tcp,127.0.0.1,{agent},,56789",
             "--uart2", "0x2F8", "3", "--uartmode2", "server", ar_guest.pipe_name(device.dev_id))
        _run(manager, "storagectl", vm_id, "--name", "IDE", "--add", "ide", "--controller", "PIIX4")
        _run(manager, "storageattach", vm_id, "--storagectl", "IDE", "--port", "0",
             "--device", "0", "--type", "hdd", "--medium", str(disk))
        meta = dict(name=name, uuid=vm_id, console=console, agent=agent, mac=device.system_mac,
                    model=device.model, udpPorts=ports if device.model == "AR2220" else [])
        marker.write_text(json.dumps(meta), encoding="utf8")
        return meta
    except Exception:
        # Only undo the VM registered by this call, by its newly generated UUID.
        _run(manager, "unregistervm", vm_id, "--delete")
        disk.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
        raise


def ownership(device: Device, vm: dict) -> dict:
    meta = json.loads((location(device) / "ownership.json").read_text(encoding="utf8"))
    if (meta["uuid"] != vm["uuid"] or meta["name"] != vm["name"] or vm["name"] != name_for(device)
            or meta.get("model", "AR2220") != device.model):
        raise PowerError("独立克隆与本机创建记录不一致，拒绝操作。")
    return meta


def runtime(folder: Path) -> dict:
    # Windows can briefly deny a read while the supervisor replaces the file.
    for attempt in range(5):
        try:
            return json.loads((folder / "runtime.json").read_text(encoding="utf8"))
        except FileNotFoundError:
            return {}
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05)


def start(manager: str, device: Device, meta: dict, timeout: float, path: str = "") -> dict:
    folder = location(device)
    check_device(device)
    if (meta["console"], meta["mac"]) != (device.com_port, device.system_mac):
        raise PowerError("独立克隆的 console 端口或 MAC 已改变，拒绝启动。")
    available(meta["console"])
    available(meta["agent"])
    token = uuid.uuid4().hex
    # Keep the channel alive across MCP requests and process restarts.
    proc = subprocess.Popen(
        [sys.executable, "-I", "-B", "-m", "ensp_mcp.ar_guest", str(folder), device.dev_id,
         str(meta["agent"]), str(meta["console"]), token, path if meta.get("udpPorts") else ""],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        _run(manager, "startvm", meta["uuid"], "--type", "headless")
    except Exception:
        proc.terminate()
        proc.wait(timeout=5)
        raise
    deadline = time.monotonic() + timeout
    threading.Thread(target=proc.wait, daemon=True).start()
    while time.monotonic() < deadline:
        status = runtime(folder)
        if status.get("token") == token and status.get("phase") in {"ready", "error", "closed"}:
            break
        if proc.poll() is not None:
            raise PowerError("设备启动辅助进程提前结束。")
        time.sleep(0.25)
    status = runtime(folder)
    return status if status.get("token") == token else {"phase": "starting"}


def is_direct_console(port: int, host: str) -> bool:
    if host not in (ar_guest.LOOPBACK, "localhost") or not os.environ.get("LOCALAPPDATA"):
        return False
    root = Path(os.environ["LOCALAPPDATA"]) / "ensp-mcp"
    for path in (*root.glob("guests/MCP_*_Clone_*/ownership.json"), *root.glob("native/*/ownership.json")):
        try:
            if (json.loads(path.read_text(encoding="utf8"))["console"] == port
                    and runtime(path.parent).get("phase") == "ready"):
                return True
        except (OSError, KeyError, TypeError, ValueError):
            continue
    return False


def manage(manager: str, device: Device, vm: dict | None, action: str, timeout: float, path: str = "") -> dict:
    """Only a named start may provision. Stop signals this instance's own supervisor."""
    if vm is None and action != "start":
        raise PowerError("未注册的设备只能通过 start 创建。")
    meta = provision(manager, device) if vm is None else ownership(device, vm)
    folder = location(device)
    before = "unregistered" if vm is None else vm.get("stateAfter")
    after = before
    status = runtime(folder)
    if action == "start" and (vm is None or before in {"poweroff", "aborted"}):
        try:
            status = start(manager, device, meta, timeout, path)
        except (OSError, PowerError, ValueError) as exc:
            # Registration succeeded. Retain the private disk for an explicit retry.
            status = {"phase": "error", "error": str(exc)}
        after = power._state(manager, meta)
    elif action == "stop" and before == "running":
        token = status.get("token", "")
        if not re.fullmatch("[0-9a-f]{32}", token):
            raise PowerError("找不到该设备的运行记录。")
        (folder / f"{token}.stop").touch()
        after, _ = power._wait_for_poweroff(manager, meta, timeout)
        status = runtime(folder)
    elif action == "hard_stop" and before == "running":
        _run(manager, "controlvm", meta["uuid"], "poweroff")
        after, _ = power._wait_for_poweroff(manager, meta, timeout)
        status = runtime(folder)
    phase = status.get("phase", "unknown")
    matches = (meta["console"], meta["mac"]) == (device.com_port, device.system_mac)
    ready = after == "running" and phase == "ready" and matches
    info = dict(ok=after is not None, registered=True, created=vm is None, vmName=meta["name"],
                vmUuid=meta["uuid"], stateBefore=before, stateAfter=after, state=after or "unknown",
                vrpReady=ready, bootPhase=phase, mode="standalone", notice=NOTICE)
    if action == "start" and not ready:
        info["ok"] = after == "running" and phase in {"starting", "serial", "control", "booting"}
        info["hint"] = "等待 VRP 初始化后重新调用 start 同步状态。" if info["ok"] else "检查启动阶段和虚拟机状态。"
    if phase == "error":
        info["error"] = status.get("error")
    info["networkCapable"] = bool(meta.get("udpPorts"))
    if not info["networkCapable"]:
        info["notice"] = "该实例仅支持独立启停和控制台，不接入独立转发网络。"
    elif path and ready and status.get("network") != wire.key(path):
        info.update(vrpReady=False, hint="实例正在其他拓扑中运行，请先在原拓扑停止。")
        if action == "start":
            info["ok"] = False
    if not matches:
        info["hint"] = "独立克隆的 console 端口或 MAC 与拓扑不一致，请还原对应设备参数。"
    if action == "stop" and after == "running":
        info["hint"] = "设备仍在运行，请检查启动阶段，确认后再选择 hard_stop。"
    return info
