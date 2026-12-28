"""eNSP 一站式 MCP：搭拓扑 + 配设备。

拓扑编辑使用离线文件。设备侧通过 eNSP 或独立 AR 实例的 console 连接。
"""

from __future__ import annotations

import json
import os
import asyncio
import copy
import functools
import ipaddress
import math
import re
import threading
import time
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.fastmcp import FastMCP

from . import annotations, catalog, console, doctor, edit, export, firstboot, layout, power, render, validate, wire, xmlio
from . import native
from .topo import Topology, TopologyError, card_inventory

pool = console.ConsolePool()


@asynccontextmanager
async def _lifespan(app):
    try:
        yield {}
    finally:
        await pool.close_all()


mcp = FastMCP("eNSP MCP", lifespan=_lifespan)
_file_lock = threading.RLock()
_lifecycle_lock = threading.Lock()
_environment_cache: dict[tuple, tuple[float, dict]] = {}
_ENVIRONMENT_CACHE_TTL = 15.0


def _serialised(function):
    @functools.wraps(function)
    def wrapped(*args, **kwargs):
        with _file_lock:
            return function(*args, **kwargs)
    return wrapped

# topo_* 工具用过的最后一个拓扑，供 device_* 按设备名找 console 端口时兜底
_last_topo: str | None = None


def _dump(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _ok(**payload: Any) -> str:
    return _dump({"ok": True, **payload})


def _err(message: str, **extra: Any) -> str:
    return _dump({"ok": False, "error": message, **extra})


def _load(path: str) -> Topology:
    global _last_topo
    if not os.path.exists(path):
        raise TopologyError(f"找不到文件 {path}。先用 topo_create 建一个，或检查路径。")
    topo = Topology.load(path)
    _last_topo = os.path.abspath(path)
    return topo


def _save(topo: Topology, path: str) -> None:
    global _last_topo
    topo.save(path)
    _last_topo = os.path.abspath(path)
    _clear_environment_cache()


# ---------------------------------------------------------------------------
# 设备库
# ---------------------------------------------------------------------------


@mcp.tool()
@_serialised
def list_models(category: str = "", model: str = "", topo_path: str = "") -> str:
    """列出 eNSP 支持的设备型号，以及每种型号的接口清单。

    搭拓扑前先调这个，就知道有哪些型号可选、每个型号有几个口、口叫什么名字。
    连线时 fromPort / toPort 填的就是这里的接口名。

    Args:
        category: 只看某一类，可选 AR（路由器）、LSW（交换机）、WLAN（无线）、
            FW（防火墙）、CLIENT（终端）、OTHER（其它）。留空看全部。
        model: 只看某一个型号，例如 "S5700"。填了会连完整接口列表一起返回。
        topo_path: 可选。给一份现成 .topo，会顺带核对内置型号表和这份文件
            里实际写出的接口布局是否一致，用于确认 eNSP 版本差异。
    """
    try:
        if model:
            spec = catalog.get_model(model)
            payload = spec.describe()
            payload["lifecycle"] = firstboot.capability(spec.name)
            payload["advisory"] = catalog.advisory(spec.name)
            if spec.settings_kind:
                payload["settingsFields"] = list(
                    catalog.SETTINGS_FIELDS.get(spec.settings_kind, ())
                )
            result = {"model": payload}
            if topo_path:
                learned = catalog.learn_models_from_topo(topo_path)
                selected = {k: v for k, v in learned.items() if k.lower() == model.lower()}
                result["catalogCheck"] = {"modelsInFile": sorted(selected), "differences": catalog.diff_against_builtin(selected)}
            return _ok(**result)

        models = []
        for spec in catalog.sort_models():
            if category and spec.category.upper() != category.upper():
                continue
            models.append(
                {
                    "model": spec.name,
                    "category": spec.category,
                    "categoryLabel": catalog.CATEGORY_LABELS.get(spec.category, ""),
                    "portCount": spec.port_count,
                    "portsPreview": [p.name for p in spec.ports[:3]],
                    "hasConsole": spec.has_console,
                    "lifecycle": firstboot.capability(spec.name),
                    "note": spec.note,
                    "advisory": catalog.advisory(spec.name),
                }
            )

        defaults = {
            key: value
            for key, value in catalog.CATEGORY_DEFAULTS.items()
            if not category or key.upper() == category.upper()
        }
        result: dict[str, Any] = {
            "count": len(models),
            "models": models,
            "categoryDefaults": defaults,
            "selectionPolicy": "显式 model 始终按指定型号创建；没有硬性型号要求时采用 categoryDefaults。",
        }
        if topo_path:
            learned = catalog.learn_models_from_topo(topo_path)
            result["catalogCheck"] = {
                "modelsInFile": sorted(learned),
                "differences": catalog.diff_against_builtin(learned) or ["无差异"],
            }
        return _ok(**result)
    except (KeyError, ValueError, OSError) as exc:
        return _err(str(exc))


# ---------------------------------------------------------------------------
# 拓扑
# ---------------------------------------------------------------------------


@mcp.tool()
@_serialised
def topo_create(path: str, overwrite: bool = False) -> str:
    """新建一个空的 .topo 文件。

    Args:
        path: 要写到哪，例如 "D:/work/campus.topo"。
        overwrite: 目标已存在时是否覆盖，默认不覆盖。
    """
    try:
        if os.path.exists(path) and not overwrite:
            return _err(f"{path} 已经存在。要覆盖就把 overwrite 设成 true。")
        topo = Topology()
        _save(topo, path)
        return _ok(path=os.path.abspath(path), deviceCount=0, linkCount=0)
    except (OSError, ValueError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_inspect(path: str) -> str:
    """读一份 .topo，返回设备清单、链路清单和每台设备的空闲接口。

    每台设备会带上 consolePort，那就是 device_* 工具要用的端口号。
    """
    try:
        topo = _load(path)
        model_advisories = []
        for model_name in dict.fromkeys(device.model for device in topo.devices):
            try:
                policy = catalog.advisory(model_name)
            except (KeyError, ValueError):
                continue
            if policy["selectionTier"] == "conditional" or policy["runtimePrerequisites"]:
                model_advisories.append(policy)
        return _ok(
            path=os.path.abspath(path),
            **topo.summary(),
            annotations=annotations.summary(topo),
            modelAdvisories=model_advisories,
        )
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_add_devices(path: str, devices: list[dict]) -> str:
    """往拓扑里批量加设备。

    Args:
        path: .topo 文件路径。
        devices: 设备列表，每项支持这些字段：

            - model（必填）：型号，见 list_models。
            - name：设备名，省略则按 eNSP 习惯自动编号（S5700 叫 LSW1、
              AR2220 叫 AR1，重名自动往后排）。
            - count：一次加几台，默认 1；配合省略 name 可以批量生成。
            - x / y：画布坐标，省略则先堆在原点，之后跑 topo_layout 自动摆开。
            - settings：终端类设备的初始参数，PC/Server 可填
              {"ip": "...", "mask": "...", "gateway": "..."}，
              AP 可填 {"mac": "...", "sn": "..."}。具体字段见
              list_models 返回的 settingsFields。

        举例：[{"model": "S5700", "name": "Core", "count": 2},
              {"model": "PC", "settings": {"ip": "192.168.1.10"}}]

    console 端口会自动从 2000 起顺序分配，不会和已有设备冲突。
    """
    try:
        topo = _load(path)
        added = []
        advisories = []
        if not devices:
            return _err("devices 不能为空。")
        for entry in devices:
            if not isinstance(entry, dict) or not entry.get("model"):
                return _err(f"每一项都要有 model 字段，收到 {entry!r}")
            count = entry.get("count", 1)
            if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 1000:
                return _err("count 必须是 1–1000 的整数。")
            if len(topo.devices) + count > 1000:
                return _err("单个拓扑最多支持 1000 台设备。")
            base_name = entry.get("name")
            if base_name is not None and (not isinstance(base_name, str) or not base_name.strip()):
                return _err("name 必须是非空文本。")
            if entry.get("settings") is not None and not isinstance(entry["settings"], dict):
                return _err("settings 必须是对象。")
            for n in range(count):
                name = base_name
                if name and count > 1:
                    name = topo.unique_name(f"{base_name}{n + 1}")
                elif name and topo.has(name):
                    return _err(f"设备名 {name!r} 已存在，换个名字或省略 name 让它自动编号。")
                device = topo.add_device(
                    model_name=entry["model"],
                    name=name,
                    cx=entry.get("x"),
                    cy=entry.get("y"),
                    settings=entry.get("settings"),
                )
                added.append(
                    {
                        "name": device.name,
                        "model": device.model,
                        "consolePort": device.com_port or None,
                        "ports": device.spec.port_count,
                    }
                )
                policy = catalog.advisory(device.model)
                if (policy["selectionTier"] == "conditional" or policy["runtimePrerequisites"]) and not any(
                    item["model"] == policy["model"] for item in advisories
                ):
                    advisories.append(policy)
        _save(topo, path)
        return _ok(added=added, deviceCount=len(topo.devices), advisories=advisories)
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


def _card_index(entry: dict, key: str) -> int:
    return _validated_card_index(entry.get(key), key)


def _validated_card_index(value: object, key: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TopologyError(f"{key} 必须是非负整数。")
    return value


def _card_source(inventory: list[dict], entry: dict) -> dict | None:
    source_slot = entry.get("fromSlotIndex")
    source_card = entry.get("fromCardIndex")
    if source_slot is None and source_card is None:
        return None
    if source_slot is None or source_card is None:
        raise TopologyError("fromSlotIndex 和 fromCardIndex 必须同时提供。")
    source_key = (
        _validated_card_index(source_slot, "fromSlotIndex"),
        _validated_card_index(source_card, "fromCardIndex"),
    )
    for item in inventory:
        if (item["slotIndex"], item["cardIndex"]) == source_key:
            return item
    raise TopologyError(
        f"找不到要复制的板卡 slotIndex={source_key[0]}, cardIndex={source_key[1]}。"
    )


@mcp.tool()
@_serialised
def topo_add_cards(path: str, devices: list[dict]) -> str:
    """给 card 格式设备添加板卡，并同步生成接口 XML。

    Args:
        path: .topo 文件路径。
        devices: 设备列表，每项包含 device 和 cards。cards 每项包含
            slotIndex、cardIndex、type、portCount，可选 category（默认 Ethernet）。
            也可以用 fromSlotIndex/fromCardIndex 复制该设备已有板卡的类型和端口数。

        例如给 CE6800 增加一块 20 口 GE 板卡：
        [{"device":"CE1","cards":[{"slotIndex":2,"cardIndex":0,
          "type":"GE","portCount":20}]}]
    """
    try:
        topo = _load(path)
        if not isinstance(devices, list) or not devices:
            return _err("devices 不能为空。")
        added = []
        for entry in devices:
            if not isinstance(entry, dict) or not isinstance(entry.get("device"), str) or not entry["device"].strip():
                return _err(f"每一项都要有非空 device 字段，收到 {entry!r}")
            cards = entry.get("cards")
            if not isinstance(cards, list) or not cards:
                return _err(f"{entry['device']} 的 cards 不能为空。")
            inventory = card_inventory(topo.find(entry["device"]))
            for card in cards:
                if not isinstance(card, dict):
                    return _err(f"板卡项必须是对象，收到 {card!r}")
                slot_index = _card_index(card, "slotIndex")
                card_index = _card_index(card, "cardIndex")
                source = _card_source(inventory, card)
                kind = card.get("type", source["type"] if source else "")
                category = card.get("category", source["category"] if source else "Ethernet")
                port_count = card.get("portCount", source["portCount"] if source else None)
                if port_count is None:
                    return _err("portCount 未提供时必须指定 fromSlotIndex 和 fromCardIndex。")
                added.append(topo.add_card(entry["device"], slot_index, card_index, category, kind, port_count))
                inventory = card_inventory(topo.find(entry["device"]))
        _save(topo, path)
        return _ok(added=added, deviceCount=len(topo.devices), linkCount=len(topo.links))
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_remove_cards(path: str, devices: list[dict]) -> str:
    """删除 card 格式设备的板卡。

    Args:
        path: .topo 文件路径。
        devices: 设备列表，每项包含 device 和 cards。cards 每项包含
            slotIndex、cardIndex。板卡仍有链路或已经是最后一块板卡时拒绝删除。
    """
    try:
        topo = _load(path)
        if not isinstance(devices, list) or not devices:
            return _err("devices 不能为空。")
        removed = []
        for entry in devices:
            if not isinstance(entry, dict) or not isinstance(entry.get("device"), str) or not entry["device"].strip():
                return _err(f"每一项都要有非空 device 字段，收到 {entry!r}")
            cards = entry.get("cards")
            if not isinstance(cards, list) or not cards:
                return _err(f"{entry['device']} 的 cards 不能为空。")
            for card in cards:
                if not isinstance(card, dict):
                    return _err(f"板卡项必须是对象，收到 {card!r}")
                removed.append(
                    topo.remove_card(
                        entry["device"],
                        _card_index(card, "slotIndex"),
                        _card_index(card, "cardIndex"),
                    )
                )
        _save(topo, path)
        return _ok(removed=removed, deviceCount=len(topo.devices), linkCount=len(topo.links))
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_cards(path: str, device: str = "") -> str:
    """查询 card 格式设备的板卡清单和端口占用情况。

    Args:
        path: .topo 文件路径。
        device: 可选设备名。省略时返回拓扑中所有 card 格式设备。
    """
    try:
        topo = _load(path)
        selected = [topo.find(device)] if device.strip() else topo.devices
        records = []
        for item in selected:
            if item.spec.slot_format != "card":
                if device.strip():
                    return _err(f"{item.name}（{item.model}）不是 card 格式设备。")
                continue
            used = topo.used_ports(item.dev_id)
            cards = card_inventory(item)
            for card in cards:
                prefix = (
                    f"{catalog.interface_full_prefix(card['type'])}"
                    f"{card['slotIndex']}/{card['cardIndex']}/"
                )
                card["portsUsed"] = sum(
                    1 for port in item.spec.ports
                    if port.name.startswith(prefix) and port.index in used
                )
                card["portsFree"] = card["portCount"] - card["portsUsed"]
            records.append(
                {
                    "name": item.name,
                    "model": item.model,
                    "cards": cards,
                    "portsTotal": item.spec.port_count,
                    "portsUsed": len(used),
                    "portsFree": item.spec.port_count - len(used),
                }
            )
        return _ok(path=os.path.abspath(path), devices=records, deviceCount=len(records))
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_connect(path: str, links: list[dict]) -> str:
    """批量连线。

    Args:
        path: .topo 文件路径。
        links: 链路列表，每项支持：

            - from / to（必填）：两端设备名。
            - fromPort / toPort：接口名（"GE0/0/1"、"GigabitEthernet0/0/1"
              都认）或接口序号。省略则自动挑该设备第一个空闲口。
            - lineType：线型，默认按接口类型自动判断（串口给 Serial，
              其余给 Copper）。也可显式写 Copper / Fiber / Serial。

        举例：[{"from": "Core1", "to": "Core2", "fromPort": "GE0/0/1",
               "toPort": "GE0/0/1"},
              {"from": "Core1", "to": "PC1"}]

    一个接口只能连一条线，重复占用会直接报错并指出是哪个口。
    """
    try:
        topo = _load(path)
        made = []
        for entry in links:
            if not isinstance(entry, dict) or not entry.get("from") or not entry.get("to"):
                return _err(f"每一项都要有 from 和 to，收到 {entry!r}")
            link, src_port, dst_port = topo.connect(
                src_name=entry["from"],
                dst_name=entry["to"],
                src_port=entry.get("fromPort"),
                dst_port=entry.get("toPort"),
                line_type=entry.get("lineType"),
            )
            made.append(
                {
                    "from": entry["from"],
                    "fromPort": src_port.name,
                    "to": entry["to"],
                    "toPort": dst_port.name,
                    "lineType": link.line_type,
                }
            )
        _save(topo, path)
        return _ok(connected=made, linkCount=len(topo.links))
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_edit(path: str, devices: list[dict] | None = None, links: list[dict] | None = None,
              dry_run: bool = False) -> str:
    """批量编辑已有设备和连线。dry_run=true 仅预览，所有修改校验成功后才一次写入。

    devices 示例 [{"name":"PC1","x":220,"y":100,"settings":{"ip":"192.168.1.2"}}]。
    x/y 为绝对坐标。终端按型号支持 ip、mask、gateway、dns1、dns2 的部分更新。
    links 示例 [{"match":{"from":"AR1","to":"PC1","fromPort":0},"set":{"fromPort":1}}]。
    match 按原连线两端查找，平行线请指定 fromPort 或 toPort。set 支持修改 from、to、
    fromPort、toPort、lineType。换设备未指定接口时自动选空闲口。可用 remove=true
    代替 set 仅删除匹配的一条线。允许同一批中互换接口。
    """
    try:
        topo = _load(path)
        result = edit.apply(topo, [] if devices is None else devices, [] if links is None else links)
        if not dry_run:
            _save(topo, path)
        return _ok(dryRun=dry_run, **result)
    except (TopologyError, KeyError, TypeError, ValueError, OSError, OverflowError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_remove(path: str, devices: list[str] | None = None, links: list[dict] | None = None) -> str:
    """删设备或删连线。

    Args:
        path: .topo 文件路径。
        devices: 要删的设备名列表，删设备会连带删掉它身上所有的线。
        links: {"from":"A","to":"B"} 删除两者所有连线。指定 fromPort 或 toPort 则只删唯一匹配的线。
    """
    try:
        topo = _load(path)
        removed_devices = []
        removed_links = 0
        for name in devices or []:
            removed_devices.append(topo.remove_device(name).name)
        for entry in links or []:
            if not isinstance(entry, dict) or set(entry) - {"from", "to", "fromPort", "toPort"}:
                return _err("连线仅支持 from、to、fromPort 和 toPort。")
            if "fromPort" in entry or "toPort" in entry:
                index, _ = edit.match_link(topo, entry)
                del topo.links[index]
                removed_links += 1
            else:
                removed_links += topo.disconnect(entry["from"], entry["to"])
        _save(topo, path)
        return _ok(
            removedDevices=removed_devices,
            removedLinks=removed_links,
            deviceCount=len(topo.devices),
            linkCount=len(topo.links),
        )
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_rename(path: str, devices: list[dict]) -> str:
    """批量重命名设备，保留设备 ID、接口和现有链路。

    Args:
        path: .topo 文件路径。
        devices: 重命名列表，每项为 {"from": "旧名称", "to": "新名称"}。
            新名称必须唯一，不能与未重命名的设备冲突。
    """
    try:
        topo = _load(path)
        if not isinstance(devices, list) or not devices:
            return _err("devices 不能为空。")

        mappings: list[tuple[Any, str]] = []
        source_keys: set[str] = set()
        target_keys: set[str] = set()
        existing_keys = {device.name.casefold() for device in topo.devices}
        for entry in devices:
            if not isinstance(entry, dict):
                return _err(f"每一项都必须是对象，收到 {entry!r}")
            old_name = entry.get("from")
            new_name = entry.get("to")
            if not isinstance(old_name, str) or not old_name.strip():
                return _err(f"每一项都要有非空 from 字段，收到 {entry!r}")
            if not isinstance(new_name, str) or not new_name.strip():
                return _err(f"每一项都要有非空 to 字段，收到 {entry!r}")
            device = topo.find(old_name)
            source_key = device.name.casefold()
            target_name = new_name.strip()
            target_key = target_name.casefold()
            if source_key in source_keys:
                return _err(f"设备 {device.name!r} 在本批次重复重命名。")
            if target_key in target_keys:
                return _err(f"新设备名 {target_name!r} 在本批次重复。")
            if any(ord(char) < 32 for char in target_name):
                return _err("设备名不能包含控制字符。")
            if target_key in existing_keys and target_key != source_key:
                return _err(f"设备名 {target_name!r} 已存在。")
            source_keys.add(source_key)
            target_keys.add(target_key)
            mappings.append((device, target_name))

        renamed = []
        for device, target_name in mappings:
            old_name = device.name
            topo.rename_device(old_name, target_name)
            renamed.append({"from": old_name, "to": device.name, "model": device.model})
        _save(topo, path)
        return _ok(renamed=renamed, deviceCount=len(topo.devices), linkCount=len(topo.links))
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_layout(
    path: str,
    mode: str = "layered",
    groups: list[list[str]] | None = None,
    root: str = "",
    columns: int = 0,
    zones: list[dict] | None = None,
    replace_annotations: bool = False,
    include_unassigned: bool = True,
    zone_columns: int = 0,
    allow_annotation_desync: bool = False,
) -> str:
    """自动排布设备坐标，不用手工填 x/y。

    Args:
        path: .topo 文件路径。
        mode: 布局方式。

            - layered（默认）：按连线关系自动分层，出口在上、终端在下，
              最贴近常见的园区网拓扑图。
            - tree：从 root 出发按层级展开。
            - grid：网格铺开，适合还没连线的时候。
            - ring：环形，适合环网。
        groups: 只在 layered 下有效。手工指定每一层放哪些设备，
            例如 [["Internet"], ["AR1"], ["Core1","Core2"]]。
            没列进去的设备会自动补到最后一层。
        root: 只在 tree 下有效，指定树根设备名。省略则挑连线最多的那台。
        columns: 只在 grid 下有效，每行几台。省略则自动取平方根。
        zones: 可选的分区列表。每项包含 title（或 name）、devices，可选
            color（#RRGGBB）和 columns。给了 zones 后会使用分区布局，
            mode/groups/root/columns 不再参与排布。
        replace_annotations: 拓扑已有背景图形或文字时，是否明确清空并按 zones
            重建。默认拒绝覆盖，因为 eNSP 标注没有稳定 ID，无法可靠区分手工项。
        include_unassigned: zones 未包含的设备是否自动放入“未分区”背景框，默认是。
        zone_columns: 整体画布每行放几个分区；0 表示自动。
        allow_annotation_desync: 普通布局遇到已有标注时是否仍移动设备。默认否，
            避免背景框和文字留在旧位置；仅在确认标注无需同步时才设为 true。
    """
    try:
        topo = _load(path)
        if zones is not None:
            result = annotations.apply_zones(
                topo,
                zones,
                replace_annotations=replace_annotations,
                include_unassigned=include_unassigned,
                zone_columns=zone_columns or None,
            )
        else:
            has_annotations = bool(
                list(topo.root.iterfind("./shapes/*"))
                or list(topo.root.iterfind("./txttips/*"))
            )
            if has_annotations and not allow_annotation_desync:
                return _err(
                    "拓扑已有背景图形或文字；普通布局只移动设备，会导致标注错位。"
                    "请使用 zones 重建分区，或确认这些标注无需同步后设置 "
                    "allow_annotation_desync=true。"
                )
            result = layout.apply(
                topo,
                mode=mode,
                groups=groups,
                root=root or None,
                columns=columns or None,
            )
        reset_count = layout.reset_link_labels(topo)
        result["linkLabelsReset"] = reset_count
        _save(topo, path)
        return _ok(**result)
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_validate(path: str) -> str:
    """检查拓扑有没有问题，建议在交给 eNSP 打开之前跑一次。

    errors 会让 eNSP 打开异常或链路失效，必须改；warnings 只是提醒。
    查的内容包括：设备重名、接口序号越界、一个口接了多条线、
    console 端口冲突、孤立设备、图标/文字/背景框重叠，以及条件型号风险。
    """
    try:
        topo = _load(path)
        return _ok(**validate.check(topo))
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_render(path: str, out_path: str = "", scale: float = 1.0, show_ports: bool = True) -> str:
    """可选：把拓扑画成辅助 PNG，不用开 eNSP 就能粗看布局。

    PNG 不是 eNSP 原生界面，也不能证明 VirtualBox、镜像或设备能启动；
    正常建图和验收流程不依赖它。

    Args:
        path: .topo 文件路径。
        out_path: 图片输出路径，省略则和 .topo 同名同目录，扩展名换成 .png。
        scale: 缩放比例，设备多、连线挤的时候调大到 1.5 左右。
        show_ports: 是否在连线两端标出接口名，默认标。
    """
    try:
        topo = _load(path)
        target = out_path or os.path.splitext(path)[0] + ".png"
        return _ok(**render.render(topo, target, scale=scale, show_ports=show_ports))
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


# ---------------------------------------------------------------------------
# eNSP / VirtualBox 启动前检查
# ---------------------------------------------------------------------------


@mcp.tool()
@_serialised
def environment_check(
    path: str = "", models: list[str] | None = None, ensp_home: str = "", refresh: bool = False
) -> str:
    """只读检查 eNSP、VirtualBox、模板机和设备镜像，不启动或修改任何虚拟机。

    检查结果的 readyForTopology=true 才表示这份拓扑的已知前置条件
    已满足。检查会识别 VirtualBox 版本、Hyper-V/VBS 冲突、Host-Only 网卡、
    AR/WLAN 基机、SVRP 镜像和 USG6000V 镜像/注册状态。

    Args:
        path: 可选的 .topo。给出后按其中实际型号判断 readyForTopology。
        models: 可选的计划型号列表；还没创建拓扑时可先检查，例如
            ["AR2220", "USG5500"]。与 path 同时给出时合并检查。
        ensp_home: 可选的 eNSP 安装目录；省略时从环境、注册表和常见目录查找。
        refresh: 是否忽略最近 15 秒的诊断缓存，默认 false。
    """
    try:
        if models is not None and not isinstance(models, list):
            return _err("models 必须是型号名称列表。")
        if models is not None and any(
            not isinstance(model, str) or not model.strip() for model in models
        ):
            return _err("models 中每一项都必须是非空型号名称。")
        key = _environment_cache_key(path, models, ensp_home)
        now = time.monotonic()
        cached = _environment_cache.get(key)
        if not refresh and cached and now - cached[0] < _ENVIRONMENT_CACHE_TTL:
            result = copy.deepcopy(cached[1])
            result["cached"] = True
            result["cacheAgeSeconds"] = round(now - cached[0], 3)
            return _dump(result)
        result = doctor.inspect_environment(path, ensp_home, models)
        _environment_cache[key] = (now, copy.deepcopy(result))
        result["cached"] = False
        result["cacheAgeSeconds"] = 0.0
        return _dump(result)
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


@mcp.tool()
@_serialised
def topo_export(path: str, format: str = "mermaid", out_path: str = "") -> str:
    """把拓扑导成写文档用得上的格式。

    Args:
        path: .topo 文件路径。
        format: mermaid（流程图源码）、drawio（可导入 draw.io）、
            csv（设备表 + 接口连接表）。
        out_path: 输出文件路径，省略则只把内容返回、不落盘。
            csv 会写成两个文件，分别加 _devices / _links 后缀。
    """
    try:
        topo = _load(path)
        fmt = format.lower()
        if fmt not in export.FORMATS:
            return _err(f"format 只能是 {', '.join(export.FORMATS)}，收到 {format!r}")

        if fmt == "csv":
            tables = export.to_csv(topo)
            written = {}
            if out_path:
                stem = os.path.splitext(out_path)[0]
                for key, content in tables.items():
                    target = f"{stem}_{key}.csv"
                    xmlio.atomic_write(target, content, encoding="utf-8-sig")
                    written[key] = os.path.abspath(target)
            return _ok(format=fmt, files=written or None, devices=tables["devices"], links=tables["links"])

        content = export.to_mermaid(topo) if fmt == "mermaid" else export.to_drawio(topo)
        written_path = None
        if out_path:
            xmlio.atomic_write(out_path, content)
            written_path = os.path.abspath(out_path)
        return _ok(format=fmt, file=written_path, content=content)
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _err(str(exc))


# ---------------------------------------------------------------------------
# 设备配置
# ---------------------------------------------------------------------------


def _resolve_target(target: str, topo_path: str = "") -> tuple[int, str]:
    text = str(target).strip()
    if text.isdigit():
        port = int(text)
        if not 1 <= port <= 65535:
            raise TopologyError("console 端口必须在 1–65535 之间。")
        return port, text
    path = topo_path or _last_topo
    if not path:
        raise TopologyError("按设备名连接需要 topo_path，或先调用 topo_inspect。")
    device = Topology.load(path).find(text)
    if not 1 <= device.com_port <= 65535:
        raise TopologyError(f"{device.name} 没有可用的 console 端口。")
    return device.com_port, device.name


def _failure(exc: Exception) -> str:
    payload = {"code": getattr(exc, "code", "invalid_request")}
    if isinstance(exc, console.ConsoleError) and exc.partial_output:
        payload["partialOutput"] = exc.partial_output
    return _err(str(exc), **payload)


def _environment_cache_key(path: str, models: list[str] | None, ensp_home: str) -> tuple:
    """Return a key that changes when the inspected topology changes."""
    topology_marker: tuple | None = None
    if path:
        try:
            stat = os.stat(path)
            topology_marker = (os.path.normcase(os.path.abspath(path)), stat.st_mtime_ns, stat.st_size)
        except OSError:
            topology_marker = (os.path.normcase(os.path.abspath(path)), None, None)
    return (topology_marker, tuple(models or ()), os.path.normcase(os.path.abspath(ensp_home)) if ensp_home else "")


def _clear_environment_cache() -> None:
    _environment_cache.clear()


@asynccontextmanager
async def _connection(target, topo_path, host, username, password, new_password):
    credentials = console.validate_credentials(username, password, new_password)
    port, label = _resolve_target(target, topo_path)
    if not host.strip() or any(ord(c) < 33 for c in host):
        raise ValueError("host 必须是有效的主机名或 IP 地址。")
    async with pool.lock_for(port, host):
        options = {"single_cr": True} if firstboot.is_direct_console(port, host) else {}
        device = await pool.acquire(port, host, credentials=credentials, new_password=new_password, **options)
        yield device, port, label


def _validate_commands(commands: list[str]) -> list[str]:
    if not commands or len(commands) > 10000:
        raise ValueError("commands 必须包含 1–10000 条命令。")
    for command in commands:
        if not isinstance(command, str) or any(ord(c) < 32 for c in command):
            raise ValueError("每条命令必须是单行文本，不能包含控制字符。")
    active = [c.strip() for c in commands if c.strip() and not c.strip().startswith(("#", "!"))]
    if not active:
        raise ValueError("没有可执行的命令。")
    return active


async def _execute(device, commands, save, stop_on_error, confirm="Y") -> dict:
    results = await device.send_many(commands, confirm=confirm, stop_on_error=stop_on_error)
    failures = [r for r in results if r["error"]]
    saved = None
    save_status = {"requested": save, "status": "not_requested"}
    if save:
        if failures or len(results) != len(commands):
            save_status["status"] = "skipped_due_to_errors"
        else:
            try:
                saved = await device.save_config()
                save_status.update(status="saved", ok=True)
            except console.ConsoleError as exc:
                save_status.update(status="failed", ok=False, code=exc.code, error=str(exc), output=exc.partial_output)
    ok = not failures and len(results) == len(commands) and save_status["status"] != "failed"
    payload = {"ok": ok, "results": results, "failures": failures, "errorCount": len(failures) + int(save_status["status"] == "failed"),
               "executedCount": len(results), "requestedCount": len(commands), "stoppedEarly": len(results) < len(commands),
               "saved": saved, "saveStatus": save_status,
               "view": device.prompt.view if device.prompt else "unknown", "hostname": device.prompt.hostname if device.prompt else None}
    if not ok:
        payload["error"] = "部分命令或保存未成功；请检查 results 和 saveStatus。"
    return payload


@mcp.tool()
async def device_exec(target: str, commands: list[str], topo_path: str = "", host: str = "127.0.0.1",
                      view: str = "keep", save: bool = False, username: str = "", password: str = "",
                      new_password: str = "", stop_on_error: bool = True, confirm: str = "Y") -> str:
    """在已启动的 eNSP 设备 console 上逐条执行命令。

    target 为设备名（配 topo_path）或端口号。view 为 keep/user/system。
    username/password 用于需要登录的 console，只有密码的 console 可只给 password。
    new_password 仅在设备要求初次设置或修改密码时使用；不主动修改已有密码。
    stop_on_error 默认遇错停止；失败时不 save。confirm 为 Y/N/YES/NO。
    返回 ok、逐条 results、errorCount、stoppedEarly 和 saveStatus；超时断线不会重试命令。
    """
    try:
        commands = _validate_commands(commands)
        if view not in ("keep", "user", "system"):
            return _err("view 只能是 keep / user / system。")
        if confirm.upper() not in ("Y", "N", "YES", "NO"):
            return _err("confirm 只能是 Y / N / YES / NO。")
        async with _connection(target, topo_path, host, username, password, new_password) as (device, port, label):
            if view == "user":
                await device.to_user_view()
            elif view == "system":
                await device.to_system_view()
            payload = await _execute(device, commands, save, stop_on_error, confirm)
        return _dump({"device": label, "consolePort": port, **payload})
    except (console.ConsoleError, ValueError, KeyError, TypeError, OSError) as exc:
        return _failure(exc)


def _config_commands(config: str) -> list[str]:
    commands = []
    boundary = False
    for raw in config.splitlines():
        line = raw.strip()
        if not line or line.startswith("!"):
            continue
        if line.startswith("#"):
            boundary = bool(commands) if line == "#" else boundary
            continue
        if line == "return":
            boundary = bool(commands)
            continue
        if line == "system-view" and not commands:
            continue
        if boundary:
            commands.extend(["return", "system-view"])
            boundary = False
        commands.append(line)
    return _validate_commands(commands)


@mcp.tool()
async def device_push_config(target: str, config: str = "", config_file: str = "", topo_path: str = "",
                             host: str = "127.0.0.1", save: bool = True, username: str = "", password: str = "",
                             new_password: str = "", stop_on_error: bool = True) -> str:
    """从文本或 UTF-8 .cfg 下发配置，config/config_file 必须且只能选一个。

    自动进入系统视图，支持带 # 分段的 display current-configuration 配置文本，
    分段时退出子视图再进入系统视图。默认遇错停止且不保存；不会自动回滚已生效配置。
    username/password/new_password 与 device_exec 相同。save 默认 true。
    CE 提示符标记存在未提交改动时，保存前先 commit；任何保存异常都返回失败状态。
    """
    try:
        if bool(config) == bool(config_file):
            return _err("config 和 config_file 必须给一个，且只给一个。")
        if config_file:
            with open(config_file, "r", encoding="utf-8-sig") as handle:
                config = handle.read()
        commands = _config_commands(config)
        async with _connection(target, topo_path, host, username, password, new_password) as (device, port, label):
            await device.to_system_view()
            payload = await _execute(device, commands, save, stop_on_error)
        return _dump({"device": label, "consolePort": port, "lineCount": len(commands), **payload})
    except (console.ConsoleError, ValueError, KeyError, TypeError, OSError) as exc:
        return _failure(exc)


@mcp.tool()
async def device_fetch_config(target: str, topo_path: str = "", host: str = "127.0.0.1", save_to: str = "",
                              compare_with: str = "", username: str = "", password: str = "", new_password: str = "") -> str:
    """读回运行配置；save_to 可保存 UTF-8 文件，compare_with 可与基线文件比较。

    diff 同时提供 identical、onlyOnDevice、onlyInFile 和带上下文的 unifiedDiff，
    保留行顺序及重复行。命令失败或超时不写出配置文件。登录参数与 device_exec 相同。
    """
    try:
        baseline = None
        if compare_with:
            with open(compare_with, "r", encoding="utf-8-sig") as handle:
                baseline = handle.read()
        async with _connection(target, topo_path, host, username, password, new_password) as (device, port, label):
            await device.to_user_view()
            text = await device.send("display current-configuration", timeout=25.0)
        error = console._error_in(text)
        if error:
            return _err(error, code="command_failed", output=text)
        if not text.strip():
            return _err("设备未返回配置内容。", code="empty_configuration")
        payload = {"device": label, "consolePort": port, "config": text, "lineCount": len(text.splitlines())}
        if baseline is not None:
            payload["diff"] = console.compare_configs(baseline, text)
        if save_to:
            xmlio.atomic_write(save_to, text + "\n")
            payload["savedTo"] = os.path.abspath(save_to)
        return _ok(**payload)
    except (console.ConsoleError, ValueError, KeyError, TypeError, OSError) as exc:
        return _failure(exc)


def _destination(value: str) -> str:
    if not value or len(value) > 253 or any(ord(c) < 33 for c in value):
        raise ValueError("destination 必须是单个 IP 地址或主机名。")
    try:
        ipaddress.ip_address(value)
        return value
    except ValueError:
        labels = value.rstrip(".").split(".")
        if not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label) for label in labels):
            raise ValueError("destination 必须是单个 IP 地址或主机名。")
        return value


@mcp.tool()
async def device_probe(target: str, action: str = "ping", destination: str = "", count: int = 5,
                       topo_path: str = "", host: str = "127.0.0.1", username: str = "", password: str = "",
                       new_password: str = "") -> str:
    """设备连通性和状态查询。action: ping/tracert/interfaces/arp/mac/route/vlan/ospf。

    ping/tracert 需要 destination；ping count 为 1–100。ping 返回统计和 reachable，
    无法解析时 reachable 为 null；其他查询返回 output 原文。ok 表示命令执行状态，
    ping 是否连通看 parsed.reachable。登录参数与 device_exec 相同。
    """
    try:
        commands = {"interfaces": "display ip interface brief", "arp": "display arp", "mac": "display mac-address",
                    "route": "display ip routing-table", "vlan": "display vlan", "ospf": "display ospf peer brief"}
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 100:
            return _err("count 必须是 1–100 的整数。")
        timeout = None
        if action in ("ping", "tracert"):
            destination = _destination(destination)
            command = f"ping -c {count} {destination}" if action == "ping" else f"tracert {destination}"
            timeout = max(25.0, count * 5.0 + 5.0) if action == "ping" else 180.0
        elif action in commands:
            command = commands[action]
        else:
            return _err("不支持的 action。")
        async with _connection(target, topo_path, host, username, password, new_password) as (device, port, label):
            await device.to_user_view()
            output = await device.send(command, timeout=timeout)
        error = console._error_in(output)
        payload = {"device": label, "consolePort": port, "action": action, "command": command, "output": output}
        if error:
            return _err(error, code="command_failed", **payload)
        if action == "ping":
            payload["parsed"] = console.parse_ping(output)
        return _ok(**payload)
    except (console.ConsoleError, ValueError, KeyError, TypeError, OSError) as exc:
        return _failure(exc)


@mcp.tool()
async def device_sessions(action: str = "list", target: str = "", host: str = "127.0.0.1") -> str:
    """查看或关闭 console 会话。action 为 list/close/close_all。

    close 时 target 为端口号。后台每 30 秒回收空闲超过 5 分钟的连接；
    服务退出时关闭所有连接。关闭操作等待该连接正在执行的命令结束。
    """
    try:
        if action == "list":
            await pool.reap_expired()
            return _ok(sessions=pool.sessions())
        if action == "close":
            if not target.isdigit():
                return _err("target 必须是 console 端口号。")
            port, _ = _resolve_target(target)
            return _ok(closed=await pool.close(port, host), port=port)
        if action == "close_all":
            return _ok(closed=await pool.close_all())
        return _err("action 只能是 list / close / close_all。")
    except (console.ConsoleError, ValueError, OSError) as exc:
        return _failure(exc)


@mcp.tool()
async def topo_power(
    path: str,
    action: str = "status",
    devices: list[str] | None = None,
    host: str = "127.0.0.1",
) -> str:
    """管理拓扑中的设备电源意图，并检查 console 是否可达。

    action 为 start、stop 或 status。start/stop 会把目标设备的 bootmode 写成
    eNSP 使用的 1/0，并保存拓扑。eNSP 需要重新加载拓扑后按这个意图启动设备。
    stop 还会关闭 MCP 自己保持的 console 会话。status 只读检查 console TCP
    端口，不会启动虚拟机。eNSP 没有公开的本地电源控制 API，因此该工具不会
    强行终止 eNSP_VBoxServer 或 VirtualBox 进程。
    """
    try:
        if action not in {"start", "stop", "status"}:
            return _err("action 只能是 start / stop / status。")
        if not isinstance(host, str) or not host.strip() or any(ord(c) < 33 for c in host):
            return _err("host 必须是有效的主机名或 IP 地址。")
        topo = _load(path)
        selected = topo.devices if devices is None else [topo.find(name) for name in devices]
        if not selected:
            return _err("devices 不能为空，或拓扑中没有设备。")
        records = []
        changed = 0
        for device in selected:
            record = {
                "name": device.name,
                "model": device.model,
                "consolePort": device.com_port or None,
                "bootmode": device.bootmode,
            }
            if action == "start":
                if device.model == "Cloud":
                    record["warning"] = "Cloud 没有可启动的 console，仍保留关闭状态。"
                elif device.bootmode != "1":
                    device.bootmode = "1"
                    changed += 1
                record["bootmode"] = device.bootmode
                record["state"] = "start_requested"
            elif action == "stop":
                if device.bootmode != "0":
                    device.bootmode = "0"
                    changed += 1
                if device.com_port:
                    record["sessionClosed"] = await pool.close(device.com_port, host)
                record["bootmode"] = device.bootmode
                record["state"] = "stop_requested"
            else:
                record["state"] = "unknown"
                if device.com_port:
                    try:
                        reader, writer = await asyncio.wait_for(
                            asyncio.open_connection(host, device.com_port), timeout=1.0
                        )
                        writer.close()
                        await writer.wait_closed()
                        record["consoleReachable"] = True
                        record["state"] = "running"
                    except (OSError, asyncio.TimeoutError):
                        record["consoleReachable"] = False
                        record["state"] = "stopped_or_starting"
                else:
                    record["consoleReachable"] = None
                    record["state"] = "not_applicable"
            records.append(record)
        if action in {"start", "stop"} and changed:
            _save(topo, path)
        return _ok(
            action=action,
            path=os.path.abspath(path),
            changed=changed,
            devices=records,
            note="启动/停止意图已写入拓扑。请在 eNSP 中重新加载拓扑并执行对应的启动或停止操作。",
        )
    except (TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _failure(exc)


async def _probe_console(host: str, port: int) -> bool:
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=1.0
        )
        writer.close()
        await writer.wait_closed()
        return True
    except (OSError, asyncio.TimeoutError):
        return False


@mcp.tool()
async def topo_lifecycle(
    path: str,
    action: str = "status",
    devices: list[str] | None = None,
    host: str = "127.0.0.1",
    timeout: float = 45.0,
    probe_console: bool = True,
    auto_create: bool = True,
) -> str:
    """统一管理拓扑设备、eNSP 动态克隆和 VirtualBox 电源状态。

    action 为 status、start、stop 或 hard_stop。工具按照 eNSP 动态克隆的命名
    规则，将 VirtualBox VM 名称末尾的拓扑设备 ID 与 .topo 中的设备关联。
    单台启停指定 devices=["设备名"]。先查 list_models 的 lifecycle.standalone。
    start 显式传 devices 时，支持的 AR 与 WLAN 型号可从本机出厂备份
    创建独立控制台实例（Windows，建议 timeout=120）。S5700、S3700、Router 和 USG5500
    使用本机模拟器进程，stop 与 hard_stop 都会结束实例进程，不自动保存配置。
    USG5500 每台主机限一个独立实例，运行时独占保护 TCP 80，使用本机 10198 和拓扑 console 端口。
    devices 可显式指定多台，原生进程逐台启动。独立 AR2220、S5700 和 S3700 可按同一
    拓扑的连线转发以太网帧，network 返回各链路状态和双向帧计数。交换机启动前请先连线，
    运行中新增未初始化端口需重启对应交换机。独立实例不接入 GUI。
    传 auto_create=false 禁用创建。不会操作 *_Base 模板。

    独立启动要求 VRP 响应才报告 completed 并写入 bootmode。stop
    和 hard_stop 会关闭 MCP 保持的 console 会话。status 只读检查 VM 和可选
    的 console TCP 状态。
    """
    if not _lifecycle_lock.acquire(blocking=False):
        return _err("正在执行其他生命周期操作，请稍后再试。")
    try:
        if action not in {"status", "start", "stop", "hard_stop"}:
            return _err("action 只能是 status / start / stop / hard_stop。")
        if not isinstance(host, str) or not host.strip() or any(ord(c) < 33 for c in host):
            return _err("host 必须是有效的主机名或 IP 地址。")
        if not isinstance(probe_console, bool) or not isinstance(auto_create, bool):
            return _err("probe_console 和 auto_create 必须是布尔值。")
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0 or timeout > 300:
            return _err("timeout 必须是 0 到 300 秒之间的数值。")
        if devices is not None and (not isinstance(devices, list) or not devices
                                    or not all(isinstance(name, str) and name.strip() for name in devices)):
            return _err("devices 必须是非空设备名列表。")

        topo = _load(path)
        selected = topo.devices if devices is None else [topo.find(name) for name in devices]
        if not selected:
            return _err("拓扑中没有设备。")

        ids = {dev.dev_id.casefold() for dev in selected}
        if ("" in ids or len(ids) != len(selected)
                or len({dev.dev_id.casefold() for dev in topo.devices}) != len(topo.devices)
                or len({dev.name.casefold() for dev in topo.devices}) != len(topo.devices)):
            return _err("设备 ID 为空、名称或选择重复，无法安全操作。")
        vm_ids = {d.dev_id.casefold() for d in selected
                  if d.com_port and firstboot.capability(d.model)["registeredClone"]}
        inventory = await asyncio.to_thread(power.power, "status", device_ids=vm_ids) if vm_ids else {}
        registered_vms = inventory.get("vms", [])
        by_device: dict[str, dict] = {}
        standalone = []
        used_vm_names: set[str] = set()
        records: list[dict] = []
        for device in selected:
            record = {
                "name": device.name,
                "model": device.model,
                "deviceId": device.dev_id,
                "consolePort": device.com_port or None,
                "bootmode": device.bootmode,
            }
            cap = firstboot.capability(device.model)
            record["lifecycle"] = cap
            if device.model in native.PORTS and device.com_port:
                if host not in ("127.0.0.1", "localhost"):
                    return _err("原生实例只支持本机控制台。")
                record.update(mode="native", registered=False)
                standalone.append((device, None, record))
                records.append(record)
                continue
            if not cap["registeredClone"] or not device.com_port:
                state = "not_applicable" if cap["backend"] == "built_in" else "unsupported"
                record.update(ok=action == "status", registered=False, state=state,
                              hint=cap["hint"] if not cap["registeredClone"] else "该设备缺少 console 端口。")
                records.append(record)
                continue
            suffix = "_clone_" + device.dev_id.casefold()
            matches = [
                vm for vm in registered_vms
                if str(vm.get("name", "")).casefold().endswith(suffix)
            ]
            if len(matches) > 1:
                return _err(
                    f"设备 {device.name!r} 匹配到多个 eNSP 动态克隆："
                    f"{', '.join(vm['name'] for vm in matches)}。"
                )
            if matches and not firstboot.valid_clone(device.model, matches[0]["name"], suffix):
                return _err(f"{device.name} 存在未知来源的同 ID 虚拟机，拒绝操作。")
            create = (not matches and action == "start" and auto_create and devices is not None
                      and cap["standalone"])
            if create or (matches and matches[0]["name"].casefold().startswith(("mcp_ar_clone_", "mcp_wlan_clone_"))):
                if host not in ("127.0.0.1", "localhost"):
                    return _err("独立控制台只支持 127.0.0.1 或 localhost。")
                vm = None if create else matches[0]
                record.update(registered=bool(vm), mode="standalone", created=False)
                standalone.append((device, vm, record))
                records.append(record)
                continue
            if not matches:
                record.update(
                    ok=action == "status",
                    registered=False,
                    state="unregistered",
                    registrationRequired=True,
                    hint=cap["hint"],
                )
                records.append(record)
                continue
            vm = matches[0]
            if vm["name"] in used_vm_names:
                return _err(f"多个拓扑设备映射到同一个 VirtualBox VM {vm['name']!r}。")
            used_vm_names.add(vm["name"])
            by_device[device.name] = {"device": device, "vm": vm, "record": record}
            record.update(
                ok=True,
                registered=True,
                vmName=vm["name"],
                vmUuid=vm["uuid"],
                stateBefore=vm.get("stateAfter"),
                stateAfter=vm.get("stateAfter"),
                state=vm.get("stateAfter") or "unknown",
            )
            records.append(record)

        if action != "status":
            for device in selected:
                if device.com_port and sum(d.com_port == device.com_port for d in topo.devices) != 1:
                    return _err(f"{device.name} 的 console 端口与其他设备重复。")
        if action == "start" and standalone:
            if any(d.model in wire.PORT_COUNTS for d, _, _ in standalone):
                wire.topology(path)
            macs = [d.system_mac.casefold() for d, _, _ in standalone if d.system_mac]
            if len(macs) != len(set(macs)):
                return _err("所选独立设备的 MAC 地址不能重复。")
        action_result = None
        if action in {"stop", "hard_stop"}:
            for item in by_device.values():
                device = item["device"]
                if device.com_port:
                    item["record"]["sessionClosed"] = await pool.close(device.com_port, host)
        if action != "status" and by_device:
            action_result = await asyncio.to_thread(
                power.power,
                action,
                vm_names=[item["vm"]["name"] for item in by_device.values()],
                timeout=timeout,
            )
            results_by_vm = {item["name"]: item for item in action_result.get("vms", [])}
            for item in by_device.values():
                record = item["record"]
                result = results_by_vm.get(record["vmName"])
                if result is None:
                    record.update(ok=False, state="unknown", error="VirtualBox 没有返回该 VM 的状态。")
                    continue
                record.update(
                    ok=result.get("ok", False),
                    state=result.get("state", "unknown"),
                    stateBefore=result.get("stateBefore"),
                    stateAfter=result.get("stateAfter"),
                )

        # Some native simulator builds exit on overlapping cold starts.
        native_slots = asyncio.Semaphore(1 if action == "start" else 4)

        async def manage_one(device, vm, record):
            try:
                if record["mode"] == "native":
                    async with native_slots:
                        record.update(await asyncio.to_thread(native.manage, device, action, timeout, path,
                                                              auto_create and devices is not None))
                    if action in {"stop", "hard_stop"} and record.get("stateBefore") == "running":
                        record["sessionClosed"] = await pool.close(device.com_port, host)
                    return
                if vm and action in {"stop", "hard_stop"}:
                    firstboot.ownership(device, vm)
                    record["sessionClosed"] = await pool.close(device.com_port, host)
                record.update(await asyncio.to_thread(firstboot.manage, inventory["manager"], device,
                                                      vm, action, timeout, os.path.abspath(path)))
            except (power.PowerError, OSError, KeyError, TypeError, ValueError) as exc:
                record.update(ok=False, state="error", error=str(exc))

        # Bound simultaneous cold starts to keep memory and VBox RPC usage predictable.
        for index in range(0, len(standalone), 4):
            await asyncio.gather(*(manage_one(*item) for item in standalone[index:index + 4]))

        changed = 0
        for device, record in zip(selected, records):
            after = record.get("stateAfter")
            if not record.get("ok"):
                continue
            if action == "start" and after == "running" and record.get("vrpReady", True) and device.bootmode != "1":
                device.bootmode = "1"
                changed += 1
            elif action in {"stop", "hard_stop"} and after in {"poweroff", "aborted", "saved"} and device.bootmode != "0":
                device.bootmode = "0"
                changed += 1
            record["bootmode"] = device.bootmode
        if changed:
            try:
                with _file_lock:
                    # A cold start can take minutes. Preserve unrelated edits made meanwhile.
                    current = _load(path)
                    for device, record in zip(selected, records):
                        if not record.get("ok") or action == "status":
                            continue
                        latest = current.find(device.name)
                        if (latest.dev_id, latest.model, latest.com_port, latest.system_mac) != (
                                device.dev_id, device.model, device.com_port, device.system_mac):
                            raise TopologyError(f"{device.name} 在启停期间发生变化，未写入。")
                        latest.bootmode = device.bootmode
                    _save(current, path)
            except (TopologyError, OSError) as exc:
                return _err(f"电源操作已执行，但 bootmode 写入失败：{exc}",
                            devices=records, completed=False, bootmodeSynced=False)

        if probe_console:
            probes = []
            for record in records:
                if record.get("registered") and record.get("stateAfter") == "running" and record.get("consolePort"):
                    if record.get("mode") in {"standalone", "native"}:
                        record["consoleReachable"] = record.get("vrpReady", False)
                    else:
                        probes.append((record, _probe_console(host, record["consolePort"])))
            for record, task in probes:
                record["consoleReachable"] = await task
        overall = all(record.get("ok", False) for record in records)
        for record in records:
            if not record.get("ok"):
                record["completed"] = False
            elif action == "status":
                record["completed"] = True
            elif action == "start":
                record["completed"] = record.get("stateAfter") == "running" and record.get("vrpReady", True)
            else:
                record["completed"] = record.get("stateAfter") in {"poweroff", "aborted", "saved"}
        completed = all(record.get("completed", False) for record in records)
        network = wire.snapshot(path)
        if action == "start" and any(r.get("vrpReady") and r.get("networkCapable") for r in records):
            targets = {r["name"] for r in records if r.get("vrpReady") and r.get("networkCapable")}
            limit = 25 if any(r.get("wiredPorts") for r in records) else 8
            deadline = time.monotonic() + min(limit, timeout)
            while time.monotonic() < deadline and not network["errors"]:
                if network["active"] and all(link["up"] for link in network["links"]
                                             if {link["from"], link["to"]} <= targets):
                    break
                await asyncio.sleep(0.25)
                network = wire.snapshot(path)
        return _dump({
            "ok": overall,
            "completed": completed,
            "action": action,
            "path": os.path.abspath(path),
            "changed": changed,
            "registrationRule": "按型号和 *_Clone_<deviceId> 匹配 VM，原生独立实例核对拓扑路径与设备归属。",
            "devices": records,
            "power": action_result,
            "network": network,
        })
    except (power.PowerError, TopologyError, KeyError, TypeError, ValueError, OSError) as exc:
        return _failure(exc)
    finally:
        _lifecycle_lock.release()


@mcp.tool()
def virtualbox_power(
    action: str = "status",
    vm_names: list[str] | None = None,
    name_prefix: str = "",
    timeout: float = 45.0,
) -> str:
    """直接控制已注册的 VirtualBox 虚拟设备。

    action 为 status、start、stop 或 hard_stop。start 使用 headless 模式，
    stop 发送 ACPI 关机信号，hard_stop 执行强制断电。status 不指定目标时
    列出所有非模板虚拟机，其他操作必须提供 vm_names 或 name_prefix。
    返回值含 stateBefore 和 stateAfter，便于区分命令已发送与电源状态已改变。
    eNSP 的 *_Base 基机模板始终拒绝操作。
    这项控制面向已经由 eNSP 注册的克隆机，不能替代 eNSP 为 AR/WLAN/SVRP
    动态创建克隆机的流程。
    """
    try:
        if vm_names is not None and (
            not isinstance(vm_names, list)
            or not vm_names
            or any(not isinstance(name, str) or not name.strip() for name in vm_names)
        ):
            return _err("vm_names 必须是非空虚拟机名称列表。")
        return _ok(**power.power(action, vm_names, name_prefix, timeout))
    except (power.PowerError, ValueError, OSError) as exc:
        return _err(str(exc), code="virtualbox_power_failed")


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
