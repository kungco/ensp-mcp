"""Small, guarded VirtualBox lifecycle wrapper used by the MCP server."""

from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path

from .preflight import find_vbox

TEMPLATE_NAMES = {
    "AR_Base",
    "WLAN_AC_Base",
    "WLAN_AD_Base",
    "WLAN_SAP_Base",
    "WLAN_AP_Base",
    "ARBaseBackup",
    "WlanBaseBackup",
}


class PowerError(RuntimeError):
    pass


def _run(manager: str, args: list[str], timeout: float = 30.0) -> dict:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            [manager, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=flags,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "returnCode": None, "output": str(exc)}
    return {"ok": result.returncode == 0, "returnCode": result.returncode, "output": result.stdout.strip()}


def _vm_list(manager: str) -> list[dict]:
    result = _run(manager, ["list", "vms"])
    if not result["ok"]:
        raise PowerError(f"VBoxManage list vms 失败：{result['output']}")
    found = []
    for line in result["output"].splitlines():
        match = re.match(r'^"(.*)"\s+\{([^}]+)\}\s*$', line.strip())
        if match:
            found.append({"name": match.group(1), "uuid": match.group(2)})
    return found


def _state(manager: str, vm: dict) -> str | None:
    result = _run(manager, ["showvminfo", vm["uuid"], "--machinereadable"])
    if not result["ok"]:
        return None
    match = re.search(r'^VMState="([^"]+)"$', result["output"], re.MULTILINE)
    return match.group(1) if match else None


def _is_template(vm: dict) -> bool:
    name = vm["name"]
    return name in TEMPLATE_NAMES or name.endswith("_Base")


def _select(vms: list[dict], vm_names: list[str], name_prefix: str, include_all: bool = False) -> list[dict]:
    by_name = {item["name"]: item for item in vms}
    if vm_names:
        missing = [name for name in vm_names if name not in by_name]
        if missing:
            raise PowerError(f"找不到 VirtualBox 虚拟机：{', '.join(missing)}")
        selected = [by_name[name] for name in vm_names]
    elif name_prefix:
        selected = [item for item in vms if item["name"].startswith(name_prefix)]
    elif include_all:
        selected = [item for item in vms if not _is_template(item)]
    else:
        selected = []
    blocked = [item["name"] for item in selected if _is_template(item)]
    if blocked:
        raise PowerError(f"拒绝直接操作 eNSP 基机模板：{', '.join(blocked)}")
    return selected


def _state_after(manager: str, vm: dict) -> str | None:
    """Read the state after a lifecycle command without hiding command success."""
    return _state(manager, vm)


def _wait_for_poweroff(manager: str, vm: dict, timeout: float) -> tuple[str | None, float]:
    """Wait briefly for a guest to leave running state after an ACPI request."""
    started = time.monotonic()
    deadline = started + max(0.0, timeout)
    current = _state_after(manager, vm)
    # VBox can briefly lock its settings during concurrent shutdown. A missing
    # read is not evidence of power-off. Retry the read, never the command.
    while current in {None, "running", "stopping", "saving"} and time.monotonic() < deadline:
        time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
        current = _state_after(manager, vm)
    return current, round(time.monotonic() - started, 3)


def power(action: str, vm_names: list[str] | None = None, name_prefix: str = "", timeout: float = 45.0,
          *, device_ids: set[str] | None = None) -> dict:
    """Control registered VirtualBox guests, excluding eNSP base templates."""
    if action not in {"status", "start", "stop", "hard_stop"}:
        raise PowerError("action 只能是 status / start / stop / hard_stop。")
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0 or timeout > 300:
        raise PowerError("timeout 必须是 0 到 300 秒之间的数值。")
    record = find_vbox()
    manager = record.get("executable")
    if not manager or not Path(manager).is_file():
        raise PowerError("未找到 VBoxManage.exe。")
    selected = _select(_vm_list(manager), vm_names or [], name_prefix.strip(), include_all=action == "status")
    if device_ids is not None:
        selected = [vm for vm in selected if vm["name"].casefold().rsplit("_clone_", 1)[-1] in device_ids
                    and "_clone_" in vm["name"].casefold()]
    if action == "start" and any(vm["name"].casefold().startswith(("mcp_ar_clone_", "mcp_wlan_clone_")) for vm in selected):
        raise PowerError("独立克隆需要串口初始化，请使用 topo_lifecycle 启动。")
    if action in {"start", "stop", "hard_stop"} and not selected:
        raise PowerError("没有匹配到可操作的虚拟机。请提供 vm_names 或 name_prefix。")
    results = []
    for vm in selected:
        before = _state(manager, vm)
        item = {"name": vm["name"], "uuid": vm["uuid"], "stateBefore": before}
        if action == "start":
            if before == "running":
                item.update(ok=True, state="already_running", stateAfter=before, command=None)
            else:
                command = ["startvm", vm["uuid"], "--type", "headless"]
                run = _run(manager, command, timeout)
                after = _state_after(manager, vm) if run["ok"] else None
                item.update(
                    ok=run["ok"],
                    state="running" if after == "running" else ("start_requested" if run["ok"] else "error"),
                    stateAfter=after,
                    command=command,
                    output=run["output"],
                )
        elif action == "stop":
            if before != "running":
                item.update(ok=True, state="already_stopped", stateAfter=before, command=None)
            else:
                command = ["controlvm", vm["uuid"], "acpipowerbutton"]
                run = _run(manager, command, timeout)
                after, waited = _wait_for_poweroff(manager, vm, timeout) if run["ok"] else (None, 0.0)
                item.update(
                    ok=run["ok"],
                    state="stopped" if after in {"poweroff", "aborted", "saved"} else ("stop_requested" if run["ok"] else "error"),
                    stateAfter=after,
                    command=command,
                    output=run["output"],
                    waitedSeconds=waited,
                )
                if run["ok"] and after == "running":
                    item["hint"] = "ACPI 关机请求已发送，但客户机仍在运行。可在确认后调用 hard_stop。"
        elif action == "hard_stop":
            if before != "running":
                item.update(ok=True, state="already_stopped", stateAfter=before, command=None)
            else:
                command = ["controlvm", vm["uuid"], "poweroff"]
                run = _run(manager, command, timeout)
                after = _state_after(manager, vm) if run["ok"] else None
                item.update(
                    ok=run["ok"],
                    state="poweroff" if after in {"poweroff", "aborted", "saved"} else ("hard_stop_requested" if run["ok"] else "error"),
                    stateAfter=after,
                    command=command,
                    output=run["output"],
                )
        else:
            item.update(ok=True, state=before or "unknown", stateAfter=before, command=None)
        results.append(item)
    return {"ok": all(item["ok"] for item in results), "action": action, "manager": manager, "count": len(results), "vms": results}
