"""The normal suite never launches VirtualBox or needs a vendor image."""

import asyncio
import hashlib
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tests.support import Writer
from ensp_mcp import ar_guest, console, firstboot as fb, power, server
from ensp_mcp.topo import Topology


class FirstBootTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = str(self.root / "fresh.topo")
        t = Topology()
        self.ar = t.add_device("AR2220", "R1")
        t.add_device("S5700", "SW")
        t.save(self.path)
        self.name = fb.name_for(self.ar)
        self.meta = dict(name=self.name, uuid="private", console=self.ar.com_port,
                         agent=40001, mac=self.ar.system_mac)
        self.inventory = dict(manager="VBoxManage", vms=[], ok=True)

    def invoke(self, action="start", **kwargs):
        with patch.object(power, "power", return_value=self.inventory) as mocked:
            result = json.loads(asyncio.run(server.topo_lifecycle(
                self.path, action, probe_console=False, **kwargs)))
        self.assertLessEqual(mocked.call_count, 1)
        return result

    def test_only_explicit_named_start_can_create(self):
        original = Path(self.path).read_bytes()
        with patch.object(fb, "manage") as manage:
            for action in ("status", "stop", "hard_stop"):
                result = self.invoke(action, devices=["R1"])
                self.assertEqual(result["devices"][0]["state"], "unregistered")
            for params in ({}, {"devices": ["R1"], "auto_create": False}, {"devices": ["SW"]},
                           {"devices": ["R1", "r1"]}, {"devices": ["R1"], "host": "remote"}):
                self.assertFalse(self.invoke(**params)["ok"])
            manage.assert_not_called()
        self.assertEqual(Path(self.path).read_bytes(), original)

    def test_console_readiness_controls_bootmode(self):
        with patch.object(fb, "manage") as manage:
            manage.return_value = dict(registered=True, ok=True, stateAfter="running",
                                       vrpReady=False, bootPhase="booting")
            result = self.invoke(devices=["R1"])
            self.assertTrue(result["ok"])
            self.assertFalse(result["completed"])
            self.assertIsNone(manage.call_args.args[2])
            self.assertEqual(Topology.load(self.path).find("R1").bootmode, "0")
            self.inventory["vms"] = [self.meta]
            manage.return_value.update(vrpReady=True, bootPhase="ready")
            result = self.invoke(devices=["R1"])
            self.assertTrue(result["completed"])
            self.assertEqual(manage.call_args.args[2]["uuid"], "private")
            self.assertEqual(Topology.load(self.path).find("R1").bootmode, "1")

    def test_ambiguous_and_foreign_clones_block_start(self):
        other = dict(name="Backup_Clone_" + self.ar.dev_id, uuid="foreign")
        with patch.object(fb, "manage") as manage:
            for vms in [[other], [other, self.meta]]:
                self.inventory["vms"] = vms
                self.assertFalse(self.invoke(devices=["R1"])["ok"])
            manage.assert_not_called()

    def test_registration_error_keeps_topology(self):
        before = Path(self.path).read_bytes()
        with patch.object(fb, "manage", side_effect=power.PowerError("bad image")):
            result = self.invoke(devices=["R1"])
        self.assertFalse(result["completed"])
        self.assertEqual(result["devices"][0]["error"], "bad image")
        self.assertEqual(Path(self.path).read_bytes(), before)

    def test_registration_survives_start_error_for_retry(self):
        with (patch.object(fb, "provision", return_value=self.meta),
              patch.object(fb, "location", return_value=self.root),
              patch.object(fb, "start", side_effect=power.PowerError("VT-x unavailable")),
              patch.object(power, "_state", return_value="poweroff")):
            result = self.invoke(devices=["R1"])
        self.assertFalse(result["ok"])
        self.assertTrue(result["devices"][0]["created"])
        self.assertEqual(result["devices"][0]["vmUuid"], "private")
        self.assertEqual(result["devices"][0]["stateAfter"], "poweroff")

    def test_stop_checks_local_ownership_and_target(self):
        vm = {**self.meta, "stateAfter": "running"}
        token = "a" * 32
        (self.root / "ownership.json").write_text(json.dumps(self.meta))
        (self.root / "runtime.json").write_text(json.dumps(dict(token=token, phase="ready")))
        with (patch.object(fb, "location", return_value=self.root),
              patch.object(power, "_wait_for_poweroff", return_value=("poweroff", 1.0)),
              patch.object(power, "_run") as run):
            with self.assertRaises(power.PowerError):
                fb.manage("mgr", self.ar, {**vm, "uuid": "foreign"}, "hard_stop", 10)
            self.assertEqual(fb.manage("mgr", self.ar, vm, "stop", 10)["stateAfter"], "poweroff")
            self.assertTrue((self.root / f"{token}.stop").exists())
            run.assert_not_called()

    def test_serial_device_id_split_and_identity_guard(self):
        data = ar_guest.serial_config(self.ar.dev_id, b"abcd")
        self.assertEqual(len(data), 55)
        self.assertEqual(data[:4], b"abcd")
        self.assertEqual(data[16:26] + data[28:54], self.ar.dev_id.encode("ascii"))
        self.assertEqual(data[26:28], b"\0\0")
        sock = Mock()
        sock.recv.side_effect = [bytes(6), bytes(38)]
        with patch.object(socket, "create_connection", return_value=sock):
            with self.assertRaises(ValueError):
                ar_guest.control(4567, self.ar.dev_id, float("inf"))
        sock.sendall.assert_not_called()

    def test_tcp_open_is_not_readiness(self):
        with patch.object(socket, "create_connection") as connect:
            sock = connect.return_value.__enter__.return_value
            sock.recv.side_effect = [b"Starting", b""]
            self.assertFalse(ar_guest.console_ready(2000))
            sock.recv.side_effect = [b"\r\n<Hua", b"wei>"]
            self.assertTrue(ar_guest.console_ready(2000))

    def test_private_disk_rejects_unknown_and_never_changes_source(self):
        src = self.root / "fixture.vdi"
        data = bytes(4096)
        src.write_bytes(data)
        with self.assertRaises(power.PowerError):
            fb.private_disk(src, self.root / "bad.vdi", self.ar)
        dst = self.root / "copy.vdi"
        with (patch.object(fb, "FACTORY_SHA256", hashlib.sha256(data).hexdigest()),
              patch.object(fb, "RESOURCE_START", 512), patch.object(fb, "RESOURCE_END", 3600)):
            fb.private_disk(src, dst, self.ar)
        self.assertEqual(src.read_bytes(), data)
        self.assertEqual(dst.stat().st_size, len(data))
        self.assertIn(self.ar.system_mac.encode(), dst.read_bytes())
        self.assertNotEqual(dst.read_bytes()[392:408], bytes(16))

    def test_failed_creation_only_rolls_back_own_vm(self):
        image = self.root / "vboxserver/ARBaseBackup/AR_Base/AR_Base.vdi"
        image.parent.mkdir(parents=True)
        image.write_bytes(b"unknown")
        with (patch.object(fb, "check_device"), patch.object(fb, "available", side_effect=[2000, 25000]),
              patch.object(fb, "location", return_value=self.root / self.name),
              patch.object(fb.preflight, "find_ensp", return_value=dict(found=True, path=str(self.root))),
              patch.object(fb, "private_disk", side_effect=power.PowerError("unknown")),
              patch.object(fb, "_run") as run):
            with self.assertRaises(power.PowerError):
                fb.provision("mgr", self.ar)
        create, rollback = [c.args for c in run.call_args_list]
        self.assertEqual(create[1:4], ("createvm", "--name", self.name))
        self.assertEqual(rollback, ("mgr", "unregistervm", create[5], "--delete"))
        self.assertEqual(image.read_bytes(), b"unknown")

    def test_independent_console_only_uses_one_cr(self):
        for direct, expected in [(True, "\r"), (False, "\r\n")]:
            writer = Writer()
            c = console.Console("127.0.0.1", 2000, writer=writer, single_cr=direct)
            c._write("display version\r\n")
            self.assertEqual(writer.sent, ["display version" + expected])
