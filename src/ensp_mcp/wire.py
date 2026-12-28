"""Point-to-point links for local switches and standalone AR2220 guests.

Each connected port has its own loopback UDP socket. One helper per topology
owns them all. A different helper takes over when that guest stops.
"""

from __future__ import annotations

import hashlib
import json
import os
import selectors
import socket
import time
import uuid
from collections import Counter
from pathlib import Path
from threading import Event

from . import xmlio

LOCAL = "127.0.0.1"
HELLO = (1).to_bytes(4, "big")
ACK = (2).to_bytes(4, "big")
LEASE = 4.0
Endpoint = tuple[str, int]
Pair = tuple[Endpoint, Endpoint]
SWITCHES = {"S5700", "S3700"}
PORT_COUNTS = {"AR2220": 3, "S5700": 24, "S3700": 24}


def switch_ports(offset: int, index: int) -> tuple[int, int]:
    """Private source and relay ports scoped to the native supervisor's offset lease."""
    if (type(offset) is not int or offset not in range(4000, 9800, 200)
            or type(index) is not int or not 0 <= index < 24):
        raise ValueError("无效的交换机端口或实例偏移。")
    slot = (offset - 4000) // 200 * 32 + index
    return 30000 + slot, 31000 + slot


def key(path: str) -> str:
    return hashlib.sha256(os.path.normcase(os.path.realpath(path)).encode("utf-8")).hexdigest()


def directory() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "ensp-mcp"


def bind(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((LOCAL, port))
        sock.setblocking(False)
        return sock
    except Exception:
        sock.close()
        raise


def allocate(count: int = 3) -> list[int]:
    sockets = []
    try:
        for _ in range(count):
            sockets.append(bind(0))
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


def topology(path: str, models: dict | None = None) -> tuple[dict[str, str], list[Pair]]:
    root = xmlio.parse(path)
    names = {}
    types = {}
    for dev in root.findall("./devices/dev"):
        model = dev.get("model")
        if model not in PORT_COUNTS:
            continue
        ident = dev.get("id", "")
        if str(uuid.UUID(ident)) != ident.lower() or ident.lower() in names:
            raise ValueError("独立设备 ID 无效或重复。")
        names[ident.lower()] = dev.get("name", ident)
        types[ident.lower()] = model
    pairs = []
    occupied = set()
    for line in root.findall("./lines/line"):
        a = line.get("srcDeviceID", "").lower()
        b = line.get("destDeviceID", "").lower()
        for pair in line.findall("interfacePair"):
            left = (a, int(pair.get("srcIndex", "0")))
            right = (b, int(pair.get("tarIndex", "0")))
            for endpoint in (left, right):
                if endpoint[0] in names:
                    if endpoint in occupied or not 0 <= endpoint[1] < PORT_COUNTS[types[endpoint[0]]]:
                        raise ValueError("独立链路存在重复或越界端口。")
                    occupied.add(endpoint)
            if a in names and b in names:
                if a == b or pair.get("lineName", "Copper") not in ("Copper", "Fiber"):
                    raise ValueError("独立链路不支持自连或非以太网接口。")
                pairs.append((left, right))
    if models is not None:
        models.clear()
        models.update(types)
    return names, pairs


def participants(names: dict[str, str], scope: str, models: dict | None = None) -> dict:
    result = {}
    for ident in names:
        # Windows paths are case-insensitive. The UUID was validated by topology().
        model = (models or {}).get(ident, "AR2220")
        folder = (directory() / "native" / ident if model in SWITCHES else
                  directory() / "guests" / ("MCP_AR_Clone_" + ident))
        try:
            state = json.loads((folder / "runtime.json").read_text(encoding="utf8"))
            if state.get("network") != scope or state["phase"] != "ready":
                continue
            meta = json.loads((folder / "ownership.json").read_text(encoding="utf8"))
            if model in SWITCHES:
                if meta["ident"] == ident and meta["model"] == model and meta["topology"] == scope:
                    ports = {idx: switch_ports(state["offset"], idx) for idx in state["wiredPorts"]}
                    result[ident] = (state["token"], ports)
                continue
            ports = meta.get("udpPorts", [])
            if (meta.get("model", "AR2220") == model == "AR2220"
                    and meta["name"].lower() == folder.name.lower() and len(ports) == 3
                    and all(type(n) is int and 1024 <= n <= 65535 for n in ports)):
                result[ident] = (state["token"], ports)
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            continue
    return result


class Relay:
    def __init__(self):
        self.selector = selectors.DefaultSelector()
        self.bound = {}
        self.sources = {}
        self.acknowledged = set()
        self.routes = {}
        self.frames = Counter()
        self.errors = []

    def close(self):
        for _, sock in self.bound.values():
            sock.close()
        self.selector.close()

    def update(self, members: dict, pairs: list[Pair]):
        wanted = {}
        self.errors = []
        for ident, (token, ports) in members.items():
            if isinstance(ports, dict):
                for i, (source, port) in ports.items():
                    wanted[ident, i] = (token, port, source)
            else:
                for i, port in enumerate(ports):
                    wanted[ident, i] = (token, port, None)
        counts = Counter(spec[1] for spec in wanted.values())
        for endpoint, (_, port, _) in list(wanted.items()):
            if counts[port] > 1:
                self.errors.append(f"UDP {port} 重复，已禁用冲突端口。")
                del wanted[endpoint]
        for endpoint, (spec, sock) in list(self.bound.items()):
            if wanted.get(endpoint) != spec:
                self.selector.unregister(sock)
                sock.close()
                del self.bound[endpoint]
                self.sources.pop(endpoint, None)
                self.acknowledged.discard(endpoint)
                self.frames.pop(endpoint, None)
        for endpoint, spec in wanted.items():
            if endpoint not in self.bound:
                try:
                    sock = bind(spec[1])
                except OSError:
                    self.errors.append(f"UDP {spec[1]} 无法绑定。")
                    continue
                self.selector.register(sock, selectors.EVENT_READ, endpoint)
                self.bound[endpoint] = (spec, sock)
        routes = {}
        for a, b in pairs:
            for ident, idx in (a, b):
                if ident in members:
                    ports = members[ident][1]
                    if isinstance(ports, dict) and idx not in ports:
                        self.errors.append(f"交换机 {ident} 的新端口 {idx} 需重启该设备后生效。")
            if a in self.bound and b in self.bound:
                routes[a], routes[b] = b, a
        for endpoint in set(self.routes) | set(routes):
            if self.routes.get(endpoint) != routes.get(endpoint):
                self.frames.pop(endpoint, None)
                self.acknowledged.discard(endpoint)
        self.routes = routes

    def alive(self, endpoint, now):
        return endpoint in self.sources and now - self.sources[endpoint][1] < LEASE

    def receive(self, endpoint, data, addr, now):
        if addr[0] != LOCAL:
            return
        source = self.bound[endpoint][0][2]
        if source is not None and source != addr[1]:
            return
        if data == HELLO:
            if self.alive(endpoint, now) and self.sources[endpoint][0] != addr:
                return
            if not self.alive(endpoint, now):
                self.acknowledged.discard(endpoint)
            self.sources[endpoint] = (addr, now)
        elif (len(data) <= 4 or not self.alive(endpoint, now)
              or self.sources[endpoint][0] != addr):
            return
        peer = self.routes.get(endpoint)
        if not self.alive(peer, now):
            return
        if data == HELLO:
            self.bound[endpoint][1].sendto(ACK, addr)
            self.acknowledged.add(endpoint)
        else:
            # Answer through the receiving guest's own NAT mapping.
            self.bound[peer][1].sendto(data, self.sources[peer][0])
            self.frames[endpoint] += 1

    def pump(self, timeout: float):
        for event, _ in self.selector.select(timeout):
            try:
                data, addr = event.fileobj.recvfrom(65535)
                self.receive(event.data, data, addr, time.monotonic())
            except OSError:
                # Windows may report a previous ICMP port-unreachable after a VM exits.
                continue

    def summary(self, names, pairs):
        now = time.monotonic()
        links = []
        for a, b in pairs:
            up = (self.routes.get(a) == b and self.alive(a, now) and self.alive(b, now)
                  and {a, b} <= self.acknowledged)
            links.append({"from": names[a[0]], "fromPort": a[1], "to": names[b[0]], "toPort": b[1],
                          "up": up, "framesForward": self.frames[a], "framesReverse": self.frames[b]})
        return dict(links=links, errors=self.errors, active=True, updated=time.time(),
                    ready=bool(links) and not self.errors and all(link["up"] for link in links))


def snapshot(path: str) -> dict:
    empty = dict(active=False, ready=False, links=[], errors=[])
    if not os.environ.get("LOCALAPPDATA"):
        return empty
    try:
        state = json.loads((directory() / "networks" / (key(path) + ".json")).read_text(encoding="utf8"))
        if 0 <= time.time() - state["updated"] < 3:
            return state
    except (OSError, KeyError, ValueError, TypeError):
        pass
    return empty


def _serve(path: str, scope: str, state: Path, stop: Event):
    relay = Relay()
    marker = None
    models = {}
    try:
        while not stop.is_set():
            try:
                stamp = os.stat(path)
                revision = (stamp.st_mtime_ns, stamp.st_size, stamp.st_ino)
                if revision != marker:
                    names, pairs = topology(path, models)
                    marker = revision
                relay.update(participants(names, scope, models), pairs)
            except (ValueError, OSError) as exc:
                marker, names, pairs = None, {}, []
                relay.update({}, [])
                relay.errors.append(str(exc))
            tmp = state.with_suffix(".tmp")
            try:
                tmp.write_text(json.dumps(relay.summary(names, pairs)), encoding="utf8")
                os.replace(tmp, state)
            except PermissionError:
                pass
            deadline = time.monotonic() + 0.5
            while not stop.is_set() and time.monotonic() < deadline:
                if relay.bound:
                    relay.pump(0.1)
                else:
                    stop.wait(0.1)
    finally:
        relay.close()
        state.unlink(missing_ok=True)


def run(path: str, stop: Event):
    """Hold a process-scoped Windows byte lock, released even after a crash."""
    import msvcrt

    scope = key(path)
    root = directory() / "networks"
    root.mkdir(exist_ok=True, parents=True)
    with (root / (scope + ".lock")).open("a+b") as lock:
        while not stop.is_set():
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                stop.wait(0.5)
                continue
            try:
                _serve(path, scope, root / (scope + ".json"), stop)
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            return
