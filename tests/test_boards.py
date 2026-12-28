"""Device isolation. No installed eNSP, running VMs or vendor images required."""

import asyncio
import io
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from ensp_mcp import boards, firstboot as fb, native, power, server
from ensp_mcp.topo import Topology


class BoardTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = str(Path(folder.name) / "mixed.topo")
        self.topo = Topology()
        self.a = self.topo.add_device("AP2010", "AP1")
        self.b = self.topo.add_device("AP2010", "AP2")
        self.topo.add_device("PC", "PC1")
        self.topo.add_device("USG5500", "FW")
        self.topo.add_device("AP6010", "Legacy")
        self.topo.add_device("CE6800", "CE")
        self.topo.save(self.path)

    def call(self, action, name="AP1"):
        return json.loads(asyncio.run(server.topo_lifecycle(self.path, action, [name], probe_console=False)))

    def test_inventory(self):
        rows = json.loads(server.list_models())["models"]
        self.assertEqual(len(rows), 43)
        self.assertEqual({r["model"] for r in rows if r["lifecycle"]["standalone"]}, boards.MODELS | set(native.PORTS))
        for row in rows:
            model = row["model"]
            self.assertEqual(row["lifecycle"], json.loads(server.list_models(model=model))["model"]["lifecycle"])
            self.assertEqual(row["lifecycle"]["directLink"], model in {"AR2220", "S5700", "S3700"})

    def test_isolated_when_another_device_has_the_same_model(self):
        def manage(manager, device, vm, action, timeout, path):
            self.assertEqual(device.name, "AP1")
            other = Topology.load(path)
            other.add_device("PC", "AddedDuringBoot")
            other.save(path)
            return dict(ok=True, stateAfter="running", vrpReady=True)

        with (patch.object(power, "power", return_value=dict(manager="mgr", vms=[])) as inventory,
              patch.object(fb, "manage", side_effect=manage) as control):
            self.assertTrue(self.call("start")["completed"])
            control.assert_called_once()
            self.assertEqual(inventory.call_args.kwargs["device_ids"], {self.a.dev_id.lower()})
        after = Topology.load(self.path)
        self.assertEqual(after.find("AP1").bootmode, "1")
        self.assertEqual(after.find("AP2").bootmode, "0")
        self.assertIsNotNone(after.find("AddedDuringBoot"))

    def test_no_false_success_for_builtin_or_local_devices(self):
        with patch.object(power, "power") as inventory:
            for name in ("PC1", "Legacy"):
                self.assertTrue(self.call("status", name)["completed"])
                for action in ("start", "stop", "hard_stop"):
                    self.assertFalse(self.call(action, name)["completed"])
            inventory.assert_not_called()
        with patch.object(power, "power", return_value={"vms": []}):
            self.assertIn("svrpbox.img", self.call("start", "CE")["devices"][0]["hint"])

    def test_wrong_family_and_wrong_model_rejected(self):
        vm = dict(name="AR_Clone_" + self.a.dev_id, uuid="test")
        with patch.object(power, "power", return_value={"vms": [vm]}) as dispatch:
            self.assertFalse(self.call("hard_stop")["ok"])
            dispatch.assert_called_once()
        vm.update(name=fb.name_for(self.a))
        with patch.object(fb, "location", return_value=Path(self.path).parent):
            (Path(self.path).parent / "ownership.json").write_text(json.dumps(dict(vm, model="AP2030")))
            with self.assertRaises(power.PowerError):
                fb.ownership(self.a, vm)

    def test_runtime_retries_sharing_violation(self):
        with (patch.object(Path, "read_text", side_effect=[PermissionError(), '{"phase":"ready"}']),
              patch.object(fb.time, "sleep")):
            self.assertEqual(fb.runtime(Path("."))["phase"], "ready")

    def test_socket_order_and_network_rewrite(self):
        text = "device_type = 12\ninterface[0] = socket[local:a:1 dest:b:2 role:client]\n"
        result = boards.configure(text, self.a.system_mac, [31234])
        self.assertIn(b"local:10.0.2.15:10000 dest:10.0.2.2:31234", result)
        for invalid in (text * 2, text.replace("[0]", "[1]"), text.replace("socket", "other")):
            with self.assertRaises(power.PowerError):
                boards.configure(invalid, self.a.system_mac, [31234])

    def test_ge_model_identity(self):
        for model, ident in (("AR2220", 3), ("AR2240", 4), ("AR3260", 5)):
            device = self.topo.add_device(model, model)
            data = fb.resource(device)
            self.assertIn(f"device_type = {ident}\r\n".encode(), data)
            self.assertEqual(data.count(b"interface["), 3)

    def test_ar1220_board_and_logical_interfaces(self):
        device = self.topo.add_device("AR1220", "AR")
        data = fb.resource(device)
        self.assertIn(b"device_type = 8\r\n", data)
        self.assertEqual(data.count(b"port_name:GigabitEthernet"), 2)
        self.assertEqual(data.count(b"port_name:Ethernet"), 8)
        self.assertIn(b"cpu_port:9 encap_flag:0 engine_type:3 port_type:0 mod_id:0 port_id:9", data)
        self.assertLessEqual(len(data)+7, fb.RESOURCE_END - fb.RESOURCE_START + 257)
        with self.assertRaises(power.PowerError):
            fb.resource(device, [11000] * 3)

    def test_wrong_wlan_resource_is_rejected(self):
        image = boards.image(Path(self.path).parent, "AP2010")
        folder = image.parents[3] / "consoleserver/resource"
        folder.mkdir(parents=True)
        file = folder / "resource_ap2010DN.cfg"
        for board, count in [(12, 3), (111, 4), (12, 4)]:
            file.write_bytes(b"{Begin}\n" + f"device_type = {board}\n".encode() +
                             b"interface[0]\n" * count + b"{End}")
            if (board, count) == (12, 4):
                self.assertIn("device_type = 12", boards.description(image, "AP2010"))
            else:
                with self.assertRaises(power.PowerError):
                    boards.description(image, "AP2010")

    def test_large_private_resource_preserves_other_blocks(self):
        # Reproduce only the metadata checked on the AD backup.
        disk = io.BytesIO()
        sb = 2097152 + 63 * 512 + 1024
        gd = sb + 3072 + 32
        disk.seek(sb + 12)
        disk.write(struct.pack("<I", 20))
        disk.seek(sb + 56)
        disk.write(b"\x53\xef")
        desc = bytearray(30)
        desc[12] = 8
        prefix = bytes(16) + struct.pack("<I", 1)
        disk.seek(gd)
        disk.write(desc + boards._checksum(prefix + desc))
        inode = bytearray(256)
        struct.pack_into("<I", inode, 4, 2432)
        struct.pack_into("<I", inode, 28, 8)
        struct.pack_into("<HHHHIIHHI", inode, 40, 0xf30a, 1, 4, 0, 0, 0, 1, 0, 33005)
        disk.seek(2559744)
        disk.write(inode)
        disk.seek(boards.AD.offset)
        disk.write(b"{Begin}")
        disk.seek(6249984 + 4096)
        disk.write(b"next")
        payload = b"x" * 6400
        boards.write_large(disk, boards.AD, payload)
        buf = disk.getvalue()
        self.assertEqual(buf[boards.AD.offset:boards.AD.offset + len(payload)], payload)
        self.assertEqual(buf[-4:], b"next")
        self.assertEqual(buf[2416157], 64)
        self.assertEqual(buf[gd + 30:gd + 32], boards._checksum(prefix + buf[gd:gd + 30]))
        for size in (6400, 9000):
            with self.assertRaises(power.PowerError):
                boards.write_large(disk, boards.AD, b"x" * size)
        self.assertEqual(buf, disk.getvalue())
