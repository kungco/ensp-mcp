"""Private Windows workspaces for the eNSP local simulators (no VirtualBox)."""

from __future__ import annotations

import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, ExitStack
from pathlib import Path

from . import ar_guest, catalog, firstboot, preflight, wire
from .power import PowerError

FW_CONSOLE = 10198
PORTS = {
    "USG5500": (("Ethernet", 9),),
    "S5700": (("GE", 24),),
    "S3700": (("Ethernet", 22), ("GE", 2)),
    "Router": (("Ethernet", 2), ("GE", 4), ("Serial", 4)),
}
NOTICE = "原生独立控制台，不接入画布。停止会结束该模拟器进程树，不自动保存配置。"


def _mac(model: str, value: str) -> str:
    # eNSP exports USG5500 with an empty system_mac, unlike the switches.
    if model == "USG5500" and value == "":
        return ""
    return catalog.normalise_mac(value)


@contextmanager
def _web_guard(model: str):
    """Reserve the simulator's wildcard HTTP port without ever listening on it."""
    if model != "USG5500":
        yield
        return
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as guard:
        try:
            guard.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            guard.bind(("0.0.0.0", 80))
        except OSError as exc:
            raise PowerError("无法独占保护 TCP 80，拒绝启动 USG5500。请检查已有服务或端口占用。") from exc
        yield


def identity(device, path: str) -> dict:
    ident = str(uuid.UUID(device.dev_id))
    if ident != device.dev_id.lower() or device.model not in PORTS:
        raise PowerError("不支持的设备 ID 或原生型号。")
    if not 1024 <= device.com_port <= 65535:
        raise PowerError("无效的原生 console 端口。")
    mac = _mac(device.model, device.system_mac)
    return dict(ident=ident, model=device.model, console=device.com_port, mac=mac, topology=wire.key(path))


def folder(meta: dict) -> Path:
    return wire.directory() / "native" / meta["ident"]


def config(meta: dict, offset: int, server: int, wired=()) -> str:
    ident, model, port = meta["ident"], meta["model"], meta["console"]
    kinds = [kind for kind, n in PORTS[model] for _ in range(n)]
    bindings = ["0"] * len(kinds)
    for index in wired:
        if model not in wire.SWITCHES:
            raise PowerError("不支持该型号的独立端口转发。")
        local, relay = wire.switch_ports(offset, index)
        bindings[index] = f"{local} -dest 127.0.0.1 -dport {relay}"
    ports = [f"Add{kind} -local 127.0.0.1 -lport {binding}" for kind, binding in zip(kinds, bindings)]
    endpoints = ["SetServerIp 127.0.0.1", f"SetServerPort {server}"]
    if model == "USG5500":
        # The USG firmware uses slot 0 in the slot17 workspace. It rewrites
        # the last directive in place, so it must stay last, without CRLF.
        lines = [*ports, "set vrp3user 127.0.0.1", "set RTA_local $vrp3user",
                 "set RTB_local $vrp3user", "SetRouterId 0", "SetSelfSlot 0", "SetMainSlot 0",
                 f"SetConsoleCom {port}", f"SetWinSockOffset {offset}", "SetMemorySize 160",
                 *endpoints, f"SetDeviceID {ident}", "SetLocalIp 127.0.0.1",
                 "SetVosReservedMemSize 1", "SetVosDopraStaticMemSize 2",
                 "SetVosDopraDynamicMemSize 1", "SetVosUserStaticMemSize 1",
                 "SetVosUserDynamicMemSize 32", "SetVosBlockMemSize 8", "SetVosSimpleMemSize 1",
                 "SetOnLineVcpu 0x05", "SetShareMemSize 512", "SetShareMemStartAddr 0x0"]
        return "\n".join(lines)
    lines = [f"SetWVRPInstanceName {ident}", f"SetDeviceID {ident}", "SetLocalIp 127.0.0.1",
             *endpoints, *ports, f"SetMemorySize {288 if model == 'Router' else 128}",
             f"SetWinSockOffset {offset}", "SetSelfSlot 17 -ChassisId 1 -ChassisType forward -SysType centeral",
             f"SetConsoleCom {port}"]
    return "\n".join(lines) + "\n"


def prepare(home: Path, slot: Path, meta: dict, offset: int, server: int, wired=()) -> list[str]:
    model = meta["model"]
    exe = home / preflight.LOCAL_EXECUTABLES[model][0]
    if not exe.is_file():
        raise PowerError(f"找不到 {model} 原生模拟器。")
    slot.mkdir(exist_ok=True)
    # Retain the device's own flash, never write to the vendor directory.
    for src in exe.parent.iterdir():
        if src.name == "flash.dat" and (slot / src.name).exists():
            continue
        if src.suffix.lower() in {".xml", ".res", ".txt"} or src.name == "flash.dat":
            shutil.copyfile(src, slot / src.name)
    if not (slot / "flash.dat").is_file():
        raise PowerError("缺少原生模拟器 flash.dat。")
    if model == "USG5500":
        for i in (1, 2):
            if not (exe.parent / f"component{i}" / f"eNSP_FW_P{i}.exe").is_file():
                raise PowerError(f"缺少 USG5500 组件 eNSP_FW_P{i}.exe。")
    (slot / "hardcfg.tcl").write_text(config(meta, offset, server, wired), encoding="ascii", newline="\r\n")
    if model == "USG5500":
        return [str(exe)]
    return [str(exe), "sim", "system_mac=" + meta["mac"], "MCP" + meta["ident"][:8]]


def _lease(path: Path):
    """A byte lock is released by Windows even if the helper crashes."""
    import msvcrt
    handle = path.open("a+b")
    handle.seek(0)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        handle.close()
        if isinstance(exc, PermissionError):
            return None
        raise
    return handle


def active(root: Path) -> bool:
    lock = root / "run.lock"
    if not lock.exists():
        return False
    lease = _lease(lock)
    if lease is None:
        return True
    lease.close()
    return False


def _check_meta(meta: dict) -> None:
    # Only canonical, validated fields may become a path or a Tcl directive.
    if (meta["model"] not in PORTS or str(uuid.UUID(meta["ident"])) != meta["ident"]
            or not isinstance(meta["console"], int) or not 1024 <= meta["console"] <= 65535
            or _mac(meta["model"], meta["mac"]) != meta["mac"]):
        raise PowerError("原生实例参数无效。")


def _offset(root: Path, previous: int | None = None, model: str = ""):
    if model == "USG5500":
        # This image starts two child processes on a fixed set of loopback ports.
        lease = _lease(root.parent / "offset-0.lock")
        if lease is None:
            raise PowerError("已有独立 USG5500 占用端口组，本机只支持一个实例。")
        return 0, lease
    # Router also uses base + 10000 and base + 20000. Stay within one band.
    # Avoid reusing the previous simulator's socket range on a rapid restart.
    offsets = list(range(4000, 9800, 200))
    if previous in offsets:
        offsets.remove(previous)
        offsets.append(previous)
    for offset in offsets:
        lease = _lease(root.parent / f"offset-{offset}.lock")
        if lease is not None:
            return offset, lease
    raise PowerError("没有空闲的模拟器端口组。")


def _launch_options(model: str) -> dict:
    if model != "USG5500":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": subprocess.CREATE_NEW_CONSOLE, "startupinfo": startup}


def _contain_helper():
    """Put this dedicated helper and all future children in a kill-on-close job."""
    import ctypes as ct
    from ctypes import wintypes as wt
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wt.HANDLE
    kernel.GetCurrentProcess.restype = wt.HANDLE
    kernel.SetInformationJobObject.argtypes = [wt.HANDLE, wt.DWORD, wt.LPVOID, wt.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, LimitFlags at byte 16.
    buf = ct.create_string_buffer(144 if ct.sizeof(ct.c_void_p) == 8 else 112)
    wt.DWORD.from_buffer(buf, 16).value = 0x2000
    if (not job or not kernel.SetInformationJobObject(job, 9, buf, len(buf))
            or not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess())):
        raise ct.WinError(ct.get_last_error())
    # The sole, non-inheritable handle lives until helper exit.


def _listener(pid: int, port: int) -> bool:
    try:
        result = subprocess.check_output(
            [str(Path(os.environ["SystemRoot"]) / "System32/netstat.exe"), "-ano", "-p", "TCP"],
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=5)
    except subprocess.TimeoutExpired:
        # A slow host query must not kill a booting device or prove ownership.
        return False
    address = f"127.0.0.1:{port}".encode()
    return any(len(cols) == 5 and cols[1] == address and cols[2] == b"0.0.0.0:0"
               and cols[4] == str(pid).encode() for cols in map(bytes.split, result.splitlines()))


def _ready(meta: dict) -> bool:
    """An early banner/prompt can precede the actual VRP command loop."""
    expected = "eNSP V100" if meta["model"] == "Router" else meta["model"] + " V"
    if meta["model"] == "USG5500":
        expected = "VRP WVSP Software Version VRPV500R003C07"
    try:
        with socket.create_connection((ar_guest.LOOPBACK, meta["console"]), timeout=1.5) as conn:
            conn.sendall(b"\r")
            if not re.search(rb"<[^<>\r\n]+>\s*$", conn.recv(4096)):
                return False
            conn.sendall(b"display version\r")
            data = b""
            quit_pager = False
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and len(data) < 8192:
                part = conn.recv(2048)
                if not part:
                    break
                data += part
                # The simulator retains pager state across console connections.
                if b"More" in data and not quit_pager:
                    conn.sendall(b"q")
                    quit_pager = True
                if re.search(rb"<[^<>\r\n]+>\s*$", data):
                    return expected.encode() in data and b"VRP" in data
    except OSError:
        pass
    return False


def _bridge(listener: socket.socket, pid: int, done: threading.Event) -> None:
    """Forward one console session at a time to this simulator's loopback port."""
    listener.settimeout(0.3)
    while not done.is_set():
        try:
            client, _ = listener.accept()
        except TimeoutError:
            continue
        except OSError:
            break
        try:
            with client:
                if not _listener(pid, FW_CONSOLE):
                    continue
                with socket.create_connection((wire.LOCAL, FW_CONSOLE), timeout=2) as guest:
                    client.settimeout(2)
                    while not done.is_set():
                        readable, _, _ = select.select([client, guest], [], [], 0.3)
                        for src in readable:
                            data = src.recv(16384)
                            if not data:
                                break
                            (guest if src is client else client).sendall(data)
                        else:
                            continue
                        break
        except (OSError, subprocess.SubprocessError):
            continue


def supervise(meta: dict, token: str, path: str) -> None:
    _check_meta(meta)
    if not re.fullmatch("[a-f0-9]{32}", token):
        raise PowerError("无效的运行标识。")
    root = folder(meta)
    if wire.key(path) != meta["topology"] or json.loads((root / "ownership.json").read_text(encoding="utf8")) != meta:
        raise PowerError("实例归属已改变。")
    lease = _lease(root / "run.lock")
    if lease is None:
        return
    proc = None
    previous = firstboot.runtime(root).get("offset")
    offset = None
    wired = []
    done = threading.Event()
    worker = None
    listener = None
    guest = meta

    def report(phase, error=""):
        tmp = root / (token + ".tmp")
        tmp.write_text(json.dumps(dict(token=token, phase=phase, offset=offset, pid=proc.pid if proc else None,
                                       supervisor=os.getpid(),
                                       network=meta["topology"], wiredPorts=wired,
                                       error=error)), encoding="utf8")
        for attempt in range(5):
            try:
                tmp.replace(root / "runtime.json")
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)

    stop = root / (token + ".stop")
    try:
        _contain_helper()
        report("starting")
        home = preflight.find_ensp()
        if not home["found"]:
            raise PowerError("未安装 eNSP。")
        offset, reservation = _offset(root, previous, meta["model"])
        with reservation, _web_guard(meta["model"]), wire.bind(0) as sink, ExitStack() as stack:
            output = subprocess.DEVNULL
            slot = root / "slot17"
            if meta["model"] == "USG5500":
                firstboot.available(FW_CONSOLE)
                guest = dict(meta, console=FW_CONSOLE)
                output = stack.enter_context(tempfile.TemporaryFile(mode="w+b"))
                if meta["console"] != FW_CONSOLE:
                    listener = stack.enter_context(socket.socket())
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    listener.bind((wire.LOCAL, meta["console"]))
                for port in (2953, 2968, 2969, 2970, 2972, 2973, 2974, 3065, 3066, 4000, 10000):
                    try:
                        wire.bind(port).close()
                    except OSError as exc:
                        raise PowerError(f"USG5500 需要的本机 UDP {port} 已被占用。") from exc
            if meta["model"] in wire.SWITCHES:
                models = {}
                _, pairs = wire.topology(path, models)
                if models.get(meta["ident"]) != meta["model"]:
                    raise PowerError("启动期间拓扑设备发生变化。")
                wired = sorted(i for pair in pairs for ident, i in pair if ident == meta["ident"])
                for index in wired:
                    for port in wire.switch_ports(offset, index):
                        wire.bind(port).close()
            args = prepare(Path(home["path"]), slot, guest, offset, sink.getsockname()[1], wired)
            firstboot.available(guest["console"])
            proc = subprocess.Popen(args, cwd=slot, stdin=subprocess.DEVNULL, stdout=output,
                                    stderr=output, **_launch_options(meta["model"]))
            report("booting")
            deadline = time.monotonic() + 150
            ready = False
            firewall = meta["model"] == "USG5500"
            while not stop.exists():
                if proc.poll() is not None:
                    raise PowerError(f"原生模拟器已退出 ({proc.returncode})。")
                if firewall:
                    try:
                        sink.recvfrom(4096)
                    except (BlockingIOError, ConnectionResetError):
                        pass
                if not ready:
                    if time.monotonic() > deadline:
                        raise PowerError("等待原生模拟器控制台超时。")
                    if _listener(proc.pid, guest["console"]) and _ready(guest):
                        if listener is not None:
                            listener.listen(1)
                            worker = threading.Thread(target=_bridge, args=(listener, proc.pid, done), daemon=True)
                            worker.start()
                        report("ready")
                        ready = True
                        if meta["model"] in wire.SWITCHES:
                            worker = threading.Thread(target=wire.run, args=(path, done), daemon=True)
                            worker.start()
                time.sleep(1 if firewall and not ready else 0.4)
            if proc.poll() is None:
                proc.terminate()
            proc.wait(10)
            report("closed")
    except Exception as exc:
        report("error", str(exc))
    finally:
        done.set()
        if worker:
            worker.join(timeout=2)
        stop.unlink(missing_ok=True)


def _spawn_supervisor(meta: dict, token: str, path: str):
    # Keep the helper command short and independent of topology paths. Send
    # ownership data once via an anonymous pipe, never via the MCP stream.
    payload = json.dumps([meta, token, os.path.abspath(path)], ensure_ascii=True).encode("ascii")
    proc = subprocess.Popen([sys.executable, "-I", "-B", "-X", "utf8", "-u", "-m", "ensp_mcp.native"],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    threading.Thread(target=proc.wait, daemon=True).start()
    with proc.stdin as pipe:
        pipe.write(payload)
    return proc


def manage(device, action: str, timeout: float, path: str, create: bool) -> dict:
    meta = identity(device, path)
    result = dict(mode="native", registered=False, created=False, notice=NOTICE,
                  networkCapable=False, vrpReady=False)
    if os.name != "nt" or not os.environ.get("LOCALAPPDATA"):
        return dict(result, ok=action == "status", state="unsupported", hint="原生模拟器需要 Windows。")
    root = folder(meta)
    marker = root / "ownership.json"
    if not marker.is_file():
        if action != "start" or not create:
            return dict(result, ok=action == "status", state="unregistered",
                        hint="需显式指定 devices 和 start，允许 auto_create。")
        if device.spec.ports != catalog.get_model(device.model).ports:
            raise PowerError("仅支持默认接口布局。")
        firstboot.available(device.com_port)
        root.mkdir(parents=True, exist_ok=False)
        marker.write_text(json.dumps(meta), encoding="utf8")
        result["created"] = True
    if json.loads(marker.read_text(encoding="utf8")) != meta:
        raise PowerError("原生实例归属、拓扑路径、设备型号、MAC 或 console 不匹配，拒绝操作。")
    running = active(root)
    before = "running" if running else "poweroff"
    status = firstboot.runtime(root)
    deadline = time.monotonic() + timeout
    if action == "start":
        token = status.get("token")
        if not running:
            firstboot.available(device.com_port)
            token = uuid.uuid4().hex
            proc = _spawn_supervisor(meta, token, path)
            status = {}
            while time.monotonic() < deadline:
                state = firstboot.runtime(root)
                if state.get("token") == token:
                    status = state
                    break
                if proc.poll() is not None:
                    raise PowerError("原生辅助进程退出或已有其他实例正在启动。")
                time.sleep(0.1)
        while time.monotonic() < deadline and status.get("phase") not in {"ready", "error", "closed"}:
            time.sleep(0.25)
            status = firstboot.runtime(root)
            if status.get("token") != token or not active(root):
                break
    if action in {"stop", "hard_stop"} and running:
        token = status.get("token", "")
        if not re.fullmatch("[a-f0-9]{32}", token):
            raise PowerError("原生实例缺少有效的运行标识。")
        (root / (token + ".stop")).touch()
        while time.monotonic() < deadline and active(root):
            time.sleep(0.15)
        status = firstboot.runtime(root)
    running = active(root)
    phase = status.get("phase", "unknown")
    after = "running" if running else "poweroff"
    internal = FW_CONSOLE if device.model == "USG5500" else device.com_port
    ready = running and phase == "ready" and _listener(status.get("pid"), internal)
    if ready and internal != device.com_port:
        ready = _listener(status.get("supervisor"), device.com_port)
    ok = action != "start" or (running and phase not in {"error", "closed"})
    result.update(ok=ok, registered=True, stateBefore=before, stateAfter=after, state=after,
                  bootPhase=phase, vrpReady=ready, pid=status.get("pid") if running else None)
    if device.model in wire.SWITCHES and "wiredPorts" in status:
        result.update(networkCapable=True, wiredPorts=status["wiredPorts"])
    if phase == "error" and action in {"status", "start"}:
        result["error"] = status.get("error")
    return result


if __name__ == "__main__":
    supervise(*json.load(sys.stdin))
