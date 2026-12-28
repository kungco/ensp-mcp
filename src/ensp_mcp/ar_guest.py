"""Drive one private AR or WLAN guest with a persistent control connection.

Protocol reference: https://github.com/yaoyaoming485-creator/ensp-mcp
Only the local, per-VM forwarded port is contacted. No LAN discovery.
"""

from __future__ import annotations

import json
import os
import re
import socket
import struct
import sys
import threading
import time
from pathlib import Path

from . import wire

LOOPBACK = "127.0.0.1"
GUEST_IP = "10.0.2.15"
GATEWAY = "10.0.2.2"


def pipe_name(device_id: str) -> str:
    return rf"\\.\pipe\ensp-mcp-{device_id}"


def serial_config(device_id: str, request: bytes) -> bytes:
    if len(request) != 4 or len(device_id) != 36:
        raise ValueError("AR serial configuration requires four bytes and a GUID")
    identity = device_id.encode("ascii")
    return struct.pack("!4sH2x4s4s10s2x27s", request, 50000, socket.inet_aton(GUEST_IP),
                       socket.inet_aton("255.255.255.0"), identity[:10], identity[10:])


def configure(device_id: str, deadline: float) -> None:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
    peek.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                     ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    peek.restype = wintypes.BOOL
    while time.monotonic() < deadline:
        try:
            pipe = open(pipe_name(device_id), "r+b", buffering=0)
        except OSError:
            time.sleep(0.1)
            continue
        with pipe:
            count = wintypes.DWORD()
            while time.monotonic() < deadline:
                if not peek(msvcrt.get_osfhandle(pipe.fileno()), None, 0, None, ctypes.byref(count), None):
                    raise ctypes.WinError(ctypes.get_last_error())
                if count.value >= 4:
                    reply = serial_config(device_id, pipe.read(4))
                    for part in (reply[:28], reply[28:]):
                        if pipe.write(part) != len(part):
                            raise OSError("incomplete COM2 configuration")
                    return
                time.sleep(0.05)
    raise TimeoutError("AR COM2 did not request its configuration")


def control(port: int, device_id: str, deadline: float) -> socket.socket:
    while time.monotonic() < deadline:
        try:
            sock = socket.create_connection((LOOPBACK, port), timeout=1.0)
        except OSError:
            time.sleep(0.3)
            continue
        try:
            frame = b""
            while len(frame) < 44:
                part = sock.recv(44 - len(frame))
                if not part:
                    raise ConnectionError("AR is booting")
                frame += part
            if frame[:4] != bytes(4) or frame[4:41].rstrip(b"\0") != device_id.encode("ascii"):
                raise ValueError("unexpected AR device identity")
            sock.sendall(struct.pack("!I37s3x", 1, frame[4:41]))
            return sock
        except OSError:
            sock.close()
            time.sleep(0.3)
        except Exception:
            sock.close()
            raise
    raise TimeoutError("AR did not open its control channel")


def console_ready(port: int) -> bool:
    # VBox accepts TCP connections before VRP starts. Require a guest response.
    try:
        with socket.create_connection((LOOPBACK, port), timeout=1.0) as conn:
            conn.sendall(b"\r")
            buf = b""
            deadline = time.monotonic() + 2
            while len(buf) < 8192 and time.monotonic() < deadline:
                chunk = conn.recv(1024)
                if not chunk:
                    break
                buf += chunk
                if re.search(rb"(?im)(?:^|[\r\n])(?:<[^<>\r\n]+>|\[[^\[\]\r\n]+\]|(?:username|password):)\s*$", buf):
                    return True
            return False
    except OSError:
        return False


def supervise(folder: Path, device_id: str, port: int, console: int, token: str, path: str) -> None:
    network = wire.key(path) if path else None
    stop = threading.Event()
    worker = None
    def report(phase: str, error: str = "") -> None:
        tmp = folder / f"{token}.tmp"
        tmp.write_text(json.dumps(dict(token=token, phase=phase, error=error, network=network)), encoding="utf8")
        for attempt in range(5):
            try:
                os.replace(tmp, folder / "runtime.json")
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)

    try:
        deadline = time.monotonic() + 150
        report("serial")
        configure(device_id, deadline)
        report("control")
        with control(port, device_id, deadline) as channel:
            report("booting")
            channel.settimeout(0.5)
            ready = False
            buffer = b""
            while not (folder / f"{token}.stop").exists():
                try:
                    part = channel.recv(4096)
                    if not part:
                        break
                    buffer += part
                    while len(buffer) >= 44:
                        code = int.from_bytes(buffer[:4], "big")
                        buffer = buffer[44:]
                        if code in (3, 5, 7, 9):
                            raise RuntimeError(f"AR initialization failed ({code})")
                except socket.timeout:
                    pass
                if not ready:
                    if time.monotonic() > deadline:
                        raise TimeoutError("VRP console did not respond")
                    if console_ready(console):
                        ready = True
                        report("ready")
                        if path:
                            worker = threading.Thread(target=wire.run, args=(path, stop), daemon=True)
                            worker.start()
        report("closed")
    except Exception as exc:
        report("error", str(exc))
    finally:
        stop.set()
        if worker is not None:
            worker.join(timeout=2)
        (folder / f"{token}.stop").unlink(missing_ok=True)


if __name__ == "__main__":
    supervise(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), sys.argv[5], sys.argv[6])
