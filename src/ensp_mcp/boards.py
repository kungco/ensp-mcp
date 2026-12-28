"""Exact local factory images and eNSP's own per-model port descriptions."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import struct

from . import catalog
from .power import PowerError


@dataclass(frozen=True)
class Factory:
    family: str
    memory: int
    offset: int
    digest: str


AC = Factory("AC", 650, 171003649, "2ccb610154d8680418ad707357547c55dfd37823cdaea1ea40b6051cb6d90fc6")
AD = Factory("AD", 530, 6246145, "ce3a39c9278fccf25c7c299f42452ec2ccced81e575e83cf7d0ae2c98d246326")
AP = Factory("AP", 530, 6246145, "ebb25377d6aa71f130a38672b49b38cfcd16a8ee739ecb63a73146f7d2549e18")
SAP = Factory("SAP", 530, 6246145, "7d6b4aa115bdc7860f78fcc261cbbe4383738359ed5db16474e7b6be2986222e")

# Factory, resource name, board ID, socket count (includes internal AP ports).
WLAN = {
    "AC6005": (AC, "ac_6005", 33, 8),
    "AC6605": (AC, "ac_6605", 22, 24),
    "AD9430": (AD, "ad9430DN", 245, 28),
    "R250D": (SAP, "R250D", 323, 3),
    "AP2010": (AP, "ap2010DN", 12, 4),
    "AP2030": (AP, "ap2030DN", 111, 7),
    "AP2050": (AP, "ap2050DN", 325, 7),
    "AP3030": (AP, "ap3030DN", 110, 3),
    "AP4030": (AP, "ap4030TN", 103, 4),
    "AP4050": (AP, "ap4050DN_E", 321, 4),
    "AP5010": (AP, "ap5010SN", 7, 2),
    "AP5030": (AP, "ap5030DN", 74, 4),
    "AP6050": (AP, "ap6050DN", 258, 4),
    "AP6510": (AP, "ap6510DN_AGN_US", 9, 3),
    "AP6610": (AP, "ap6610DN_AGN_US", 8, 3),
    "AP7030": (AP, "ap7030DE", 228, 4),
    "AP7050": (AP, "ap7050DE", 261, 4),
    "AP8030": (AP, "ap8030DN", 229, 5),
    "AP8130": (AP, "ap8130DN", 230, 5),
    "AP9131": (AP, "ap9131DN", 75, 4),
}
GE_BOARDS = {"AR1220": 8, "AR2220": 3, "AR2240": 4, "AR3260": 5}
MODELS = {"AR201", *GE_BOARDS, *WLAN}


def image(home: Path, model: str) -> Path:
    if model in WLAN:
        stem = f"WLAN_{WLAN[model][0].family}_Base"
        return home / "vboxserver" / "WlanBaseBackup" / stem / (stem + ".vdi")
    if model not in MODELS:
        raise PowerError("该设备没有受支持的独立镜像。")
    return home / "vboxserver/ARBaseBackup/AR_Base/AR_Base.vdi"


def description(source: Path, model: str) -> str:
    if model == "AR201":
        # This is the stock AR201 board in the verified AR backup.
        with source.open("rb") as handle:
            handle.seek(20975361)
            raw = handle.read(2345)
    else:
        home = source.parents[3]
        raw = (home / "consoleserver/resource" / f"resource_{WLAN[model][1]}.cfg").read_bytes()
    start, end = raw.find(b"{Begin}"), raw.find(b"{End}")
    if not 0 <= start < end or raw.count(b"{Begin}") != 1 or raw.count(b"{End}") != 1:
        raise PowerError("设备资源描述缺少开始或结束标记。")
    text = raw[start:end].decode("ascii")
    board, sockets = (33, 9) if model == "AR201" else WLAN[model][2:]
    types = re.findall(r"(?m)^device_type\s*=\s*(\d+)\r?$", text)
    if types != [str(board)] or text.count("interface[") != sockets:
        raise PowerError(f"{model} 的板型或端口配置与出厂版本不匹配。")
    return text


def configure(text: str, mac: str, ports: list[int]) -> bytes:
    text = text.replace("\r", "")
    mac = catalog.normalise_mac(mac)
    if "system_mac" in text or len(re.findall(r"(?m)^device_type\s*=\s*\d+$", text)) != 1:
        raise PowerError("设备类型字段缺失或重复。")
    text = text.replace("device_type", f"system_mac = {mac}\ndevice_type", 1)
    used = []
    def endpoint(match):
        index = int(match[1])
        if index != len(used) or index >= len(ports):
            raise PowerError("资源文件接口编号与预期不符。")
        used.append(index)
        return (f"interface[{index}] = socket[local:10.0.2.15:{10000 + index} "
                f"dest:10.0.2.2:{ports[index]} ")
    text = re.sub(r"(?m)^interface\[(\d+)\]\s*=\s*socket\[local:\S+ dest:\S+ ", endpoint, text)
    if len(used) != len(ports) or text.count("socket[") != len(used):
        raise PowerError("设备资源描述与实际端口数量不一致。")
    return text.replace("\n", "\r\n").encode("ascii")


def _checksum(data: bytes) -> bytes:
    """ext4 GDT_CSUM (CRC16), for the two verified factory layouts only."""
    crc = 0xffff
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xa001 if crc & 1 else 0)
    return struct.pack("<H", crc)


def write_large(out, factory: Factory, data: bytes) -> None:
    """Grow resource.cfg on a digest-checked private VDI by one free ext4 block.

    Physical offsets refer to the exact backup, never a registered or booted disk.
    The AC block immediately following the file belongs to another file.
    """
    # inode offset, first and second filesystem blocks, bitmap byte, second VDI offset
    layouts = {AC: (28481024, 4227085, 4227088, 28347906, 171015680),
               AD: (2559744, 33005, 33006, 2416157, 6249984)}
    if factory not in layouts or not 4096 < len(data) + 257 <= 8192:
        raise PowerError("不支持该镜像的资源文件大小。")
    inode_pos, first, second, bitmap_pos, second_pos = layouts[factory]
    group = first // 32768
    sb_pos = 2097152 + 63 * 512 + 1024
    gd_pos = sb_pos - 1024 + 4096 + 32 * group

    def read(pos, length):
        out.seek(pos)
        buf = out.read(length)
        if len(buf) != length:
            raise PowerError("不完整的出厂镜像。")
        return bytearray(buf)

    sb = read(sb_pos, 120)
    gd = read(gd_pos, 32)
    inode = read(inode_pos, 256)
    bitmap = read(bitmap_pos, 1)[0]
    mask = 1 << (second % 8)
    prefix = sb[104:120] + struct.pack("<I", group)
    free = struct.unpack_from("<I", sb, 12)[0]
    group_free = struct.unpack_from("<H", gd, 12)[0]
    if (sb[56:58] != b"\x53\xef" or _checksum(prefix + gd[:30]) != gd[30:]
            or not free or not group_free or bitmap & mask
            or struct.unpack_from("<I", inode, 4)[0] != 2432
            or struct.unpack_from("<I", inode, 28)[0] != 8
            or struct.unpack_from("<HHHHIIHHI", inode, 40) != (0xf30a, 1, 4, 0, 0, 0, 1, 0, first)
            or read(factory.offset, 7) != b"{Begin}"):
        raise PowerError("镜像资源布局不匹配或目标块已占用。")
    struct.pack_into("<I", inode, 4, len(data) + 257)
    struct.pack_into("<I", inode, 28, 16)
    struct.pack_into("<H", inode, 42, 2)
    struct.pack_into("<IHHI", inode, 64, 1, 1, 0, second)
    struct.pack_into("<H", gd, 12, group_free - 1)
    gd[30:] = _checksum(prefix + gd[:30])
    split = 4096 - 257
    for pos, buf in ((sb_pos + 12, struct.pack("<I", free - 1)), (gd_pos, gd),
                     (bitmap_pos, bytes([bitmap | mask])), (inode_pos, inode),
                     (factory.offset, data[:split]), (second_pos, data[split:].ljust(4096, b"\0"))):
        out.seek(pos)
        out.write(buf)
