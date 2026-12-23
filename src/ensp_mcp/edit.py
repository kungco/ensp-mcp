"""Atomic device moves, partial terminal settings and precise link edits."""

from __future__ import annotations

import math
import re

from . import catalog
from .topo import Device, Link, Topology, TopologyError, port_of


def _fields(entry: dict, allowed: set[str]) -> None:
    if not isinstance(entry, dict) or not entry or set(entry) - allowed:
        raise TopologyError(f"需要非空对象，可用字段为 {sorted(allowed)}。")


def _name(entry: dict, key: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or not value.strip():
        raise TopologyError(f"{key} 必须是非空设备名。")
    return value


def _settings(device: Device, updates: dict) -> None:
    kind = device.spec.settings_kind
    allowed = set(catalog.SETTINGS_FIELDS.get(kind, ())) - {"mac", "sn"}
    _fields(updates, allowed)
    for key, value in updates.items():
        if not isinstance(value, str) or not value:
            raise TopologyError(f"settings.{key} 必须是非空字符串。")
    # Use the same IP/mask validation as creation without resetting other fields.
    catalog.render_settings(device.spec, device.system_mac, updates)
    host_args = {"ip": "ipaddr", "mask": "ipmask", "gateway": "gateway", "dns1": "ipv4dns"}
    prefix = "simsta_" if kind == "sta" else "simpc_"
    for key, value in updates.items():
        flag = host_args[key] if kind == "host" else prefix + key
        pattern = rf"(?<!\S)(-{flag}\s+)(?!-)\S+"
        device.settings, count = re.subn(pattern, lambda m: m[1] + value, device.settings)
        if count != 1:
            raise TopologyError(f"{device.name} 的 {flag} 缺少或重复，无法安全更新。")


def _move(topo: Topology, device: Device, entry: dict) -> None:
    x, y = entry.get("x", device.cx), entry.get("y", device.cy)
    for value in (x, y):
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
            raise TopologyError("设备坐标必须为有限数值。")
    dx, dy = x - device.cx, y - device.cy
    if device.edit_left is not None:
        device.edit_left += int(x) - int(device.cx)
    if device.edit_top is not None:
        device.edit_top += int(y) - int(device.cy)
    device.cx, device.cy = x, y
    for link in topo.links:
        if link._element is None or device.dev_id not in (link.src_id, link.dst_id):
            continue
        pair = link._element.find("interfacePair")
        side = "src" if device.dev_id == link.src_id else "tar"
        if pair is not None and pair.get(side + "BoundRectIsMoved") == "1":
            for axis, delta in (("X", dx), ("Y", dy)):
                key = side + "BoundRect_" + axis
                if key in pair.attrib:
                    pair.set(key, f"{float(pair.attrib[key]) + delta:.6f}")


def _port(entry: dict, key: str) -> str | int:
    value = entry[key]
    if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).strip():
        raise TopologyError(f"{key} 需要接口名或序号。")
    return value


def match_link(topo: Topology, match: dict) -> tuple[int, bool]:
    """Return the original list index and whether the selector is reversed."""
    _fields(match, {"from", "to", "fromPort", "toPort"})
    a, b = [topo.find(_name(match, key)) for key in ("from", "to")]
    src = topo.resolve_port(a, _port(match, "fromPort")).index if "fromPort" in match else None
    dst = topo.resolve_port(b, _port(match, "toPort")).index if "toPort" in match else None
    matches = []
    for index, link in enumerate(topo.links):
        if {link.src_id, link.dst_id} != {a.dev_id, b.dev_id}:
            continue
        reverse = link.src_id != a.dev_id
        left, right = (link.dst_index, link.src_index) if reverse else (link.src_index, link.dst_index)
        if (src is None or src == left) and (dst is None or dst == right):
            matches.append((index, reverse))
    if len(matches) != 1:
        raise TopologyError(f"{a.name} 与 {b.name} 匹配到 {len(matches)} 条线，请检查或指定端口。")
    return matches[0]


def _replace(topo: Topology, old: Link, reverse: bool, updates: dict) -> Link:
    _fields(updates, {"from", "to", "fromPort", "toPort", "lineType"})
    by_id = topo.by_id()
    ends = []
    for key, dev_id, index in zip(("to", "from") if reverse else ("from", "to"),
                                  (old.src_id, old.dst_id), (old.src_index, old.dst_index)):
        dev = topo.find(_name(updates, key)) if key in updates else by_id[dev_id]
        port = _port(updates, key + "Port") if key + "Port" in updates else (
            index if dev.dev_id == dev_id else None)
        ends.append((dev.name, port))
    line_type = updates.get("lineType", old.line_type)
    if not isinstance(line_type, str) or not line_type:
        raise TopologyError("lineType 必须为非空线型。")
    (a, pa), (b, pb) = ends
    new, _, _ = topo.connect(a, b, pa, pb, line_type)
    new._element = old._element
    if new._element is not None:
        pair = new._element.find("interfacePair")
        for side, moved in (("src", old.src_id != new.src_id), ("tar", old.dst_id != new.dst_id)):
            if moved and pair is not None:
                pair.set(side + "BoundRectIsMoved", "0")
                for axis in ("X", "Y"):
                    pair.set(side + "Offset_" + axis, "0.000000")
    return new


def describe(topo: Topology, link: Link) -> dict:
    by_id = topo.by_id()
    a, b = by_id[link.src_id], by_id[link.dst_id]
    return {"from": a.name, "fromPort": port_of(a, link.src_index).name, "to": b.name,
            "toPort": port_of(b, link.dst_index).name, "lineType": link.line_type}


def apply(topo: Topology, devices: list[dict], links: list[dict]) -> dict:
    """Work on a freshly loaded topology. The caller commits once after success."""
    if not isinstance(devices, list) or not isinstance(links, list) or not (devices or links):
        raise TopologyError("需提供非空 devices 或 links 列表。")
    if len({d.name.casefold() for d in topo.devices}) != len(topo.devices):
        raise TopologyError("设备名重复，不能安全定位。")
    changed = {}
    for entry in devices:
        _fields(entry, {"name", "x", "y", "settings"})
        dev = topo.find(_name(entry, "name"))
        if len(entry) == 1 or dev.dev_id in changed:
            raise TopologyError(f"{dev.name} 更新为空或重复。")
        if "x" in entry or "y" in entry:
            _move(topo, dev, entry)
        if "settings" in entry:
            _settings(dev, entry["settings"])
        changed[dev.dev_id] = dict(name=dev.name, x=dev.cx, y=dev.cy, settings=entry.get("settings", {}))

    plan = {}
    for entry in links:
        _fields(entry, {"match", "set", "remove"})
        if ("set" in entry) == ("remove" in entry) or ("remove" in entry and entry["remove"] is not True):
            raise TopologyError("每条连线需提供 set 或 remove=true，二选一。")
        index, reverse = match_link(topo, entry.get("match"))
        if index in plan:
            raise TopologyError("同一条线不能重复编辑。")
        plan[index] = (reverse, entry)
    # Free all edited ports before allocating replacements, including port swaps.
    original = topo.links
    topo.links = [link for i, link in enumerate(original) if i not in plan]
    results = []
    final = []
    for index, old in enumerate(original):
        if index not in plan:
            final.append(old)
            continue
        reverse, entry = plan[index]
        new = None
        if "set" in entry:
            new = _replace(topo, old, reverse, entry["set"])
            final.append(new)
        results.append({"before": describe(topo, old), "after": describe(topo, new) if new else None})
    topo.links = final
    return dict(devices=list(changed.values()), links=results, linkCount=len(final))
