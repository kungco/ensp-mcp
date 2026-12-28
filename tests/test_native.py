"""Local simulators are mocked in CI. Never start installed executables here."""

import asyncio
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ensp_mcp import native, power, preflight, server
from ensp_mcp.topo import Topology


class NativeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = str(self.root / "native.topo")
        self.t = Topology()
        self.sw = self.t.add_device("S5700", "SW1")
        self.other = self.t.add_device("S5700", "SW2")
        self.t.save(self.path)
        self.meta = native.identity(self.sw, self.path)

    def test_native_ports(self):
        for model, counts in (("S5700", (24, 0, 0)), ("S3700", (2, 22, 0)), ("Router", (4, 2, 4))):
            meta = dict(self.meta, model=model)
            data = native.config(meta, 4200, 50000)
            self.assertEqual(tuple(data.count("Add" + kind + " ") for kind in ("GE", "Ethernet", "Serial")), counts)
            self.assertIn("SetConsoleCom " + str(self.sw.com_port), data)
            self.assertIn("SetDeviceID " + meta["ident"], data)
            self.assertIn("SetWinSockOffset 4200", data)
            self.assertNotIn("0.0.0.0", data)

    def test_model_capabilities_and_invalid_names(self):
        self.assertEqual(preflight.runtime_kind("AP6010"), "retired_ap")
        self.assertTrue(json.loads(server.list_models(model="USG5500"))["model"]["lifecycle"]["standalone"])
        self.assertFalse(json.loads(server.list_models(model="AP6010"))["model"]["lifecycle"]["standalone"])
        for field, value in (("ident", "../device"), ("model", "Other"), ("console", "3000\nexit"),
                             ("mac", "00-00-00-00-00-00\nexit")):
            with self.assertRaises((ValueError, power.PowerError)):
                native._check_meta(dict(self.meta, **{field: value}))

    def test_firewall_blank_mac_is_model_specific(self):
        self.assertEqual(native._mac("USG5500", ""), "")
        for model, mac in (("S5700", ""), ("USG5500", "invalid"), ("USG5500", None)):
            with self.assertRaises(ValueError):
                native._mac(model, mac)

    def test_firewall_reserves_http_without_serving_and_fails_closed(self):
        with (patch.object(native.socket, "SO_EXCLUSIVEADDRUSE", 123, create=True),
              patch.object(native.socket, "socket") as factory):
            with native._web_guard("S5700"):
                factory.assert_not_called()
            guard = factory.return_value.__enter__.return_value
            with native._web_guard("USG5500"):
                guard.setsockopt.assert_called_once_with(native.socket.SOL_SOCKET, 123, 1)
                guard.bind.assert_called_once_with(("0.0.0.0", 80))
                guard.listen.assert_not_called()
                factory.return_value.__exit__.assert_not_called()
            factory.return_value.__exit__.assert_called_once()
            guard.bind.side_effect = OSError("occupied")
            with self.assertRaisesRegex(power.PowerError, "TCP 80"):
                with native._web_guard("USG5500"):
                    self.fail("a port conflict must prevent simulator launch")

    def test_firewall_profile_requires_both_components_and_no_sim_argument(self):
        fw = self.t.add_device("USG5500", "LabFW")
        meta = native.identity(fw, self.path)
        native._check_meta(meta)
        meta["console"] = native.FW_CONSOLE
        exe = self.root / preflight.LOCAL_EXECUTABLES["USG5500"][0]
        exe.parent.mkdir(parents=True)
        exe.touch()
        (exe.parent / "flash.dat").write_bytes(b"factory")
        slot = self.root / "slot17"
        for i in (1, 2):
            with self.assertRaisesRegex(power.PowerError, f"FW_P{i}"):
                native.prepare(self.root, slot, meta, 0, 51113)
            folder = exe.parent / f"component{i}"
            folder.mkdir()
            (folder / f"eNSP_FW_P{i}.exe").touch()
        self.assertEqual(native.prepare(self.root, slot, meta, 0, 51113), [str(exe)])
        cfg = (slot / "hardcfg.tcl").read_bytes()
        self.assertEqual(cfg.count(b"AddEthernet "), 9)
        self.assertIn(b"SetConsoleCom 10198\r\nSetWinSockOffset 0", cfg)
        self.assertTrue(cfg.endswith(b"SetShareMemStartAddr 0x0"))
        with patch.object(native, "_lease", return_value=None):
            with self.assertRaisesRegex(power.PowerError, "USG5500"):
                native._offset(self.root, model=fw.model)

    def test_supervisor_uses_private_pipe_for_unicode_paths(self):
        path = str(self.root / "测试拓扑" / ("abc" * 90 + ".topo"))
        with (patch.object(native.subprocess, "Popen") as popen,
              patch.object(native.subprocess, "CREATE_NO_WINDOW", 0, create=True),
              patch.object(native.threading, "Thread")):
            child = native._spawn_supervisor(self.meta, "a" * 32, path)
        args, kwargs = popen.call_args
        self.assertEqual(args[0][-2:], ["-m", "ensp_mcp.native"])
        self.assertNotIn(path, args[0])
        self.assertEqual(kwargs["stdin"], subprocess.PIPE)
        payload = child.stdin.__enter__.return_value.write.call_args.args[0]
        self.assertEqual(json.loads(payload), [self.meta, "a" * 32, os.path.abspath(path)])
        child.stdin.__exit__.assert_called_once()

    def test_firewall_requires_version_and_owned_listener(self):
        meta = dict(self.meta, model="USG5500", console=native.FW_CONSOLE)
        with patch.object(native.socket, "create_connection") as connect:
            conn = connect.return_value.__enter__.return_value
            for banner, ready in ((b"VRP WVSP Software Version VRPV500R003C07", True),
                                  (b"VRP S5700 V200", False)):
                conn.recv.side_effect = [b"<SRG>", banner + b"\r\n<SRG>"]
                self.assertEqual(native._ready(meta), ready)
        with (patch.dict(os.environ, SystemRoot="C:/Windows"),
              patch.object(native.subprocess, "CREATE_NO_WINDOW", 0, create=True),
              patch.object(native.subprocess, "check_output",
                           side_effect=subprocess.TimeoutExpired("netstat", 5))):
            self.assertFalse(native._listener(123, native.FW_CONSOLE))

    def test_firewall_bridge_forwards_both_directions_on_loopback(self):
        with socket.socket() as listener, socket.socket() as backend:
            for sock in (listener, backend):
                sock.bind(("127.0.0.1", 0))
                sock.listen(1)
                sock.settimeout(3)
            port = backend.getsockname()[1]
            done = threading.Event()
            with (patch.object(native, "FW_CONSOLE", port),
                  patch.object(native, "_listener", return_value=True) as owned):
                worker = threading.Thread(target=native._bridge, args=(listener, 2026, done), daemon=True)
                worker.start()
                try:
                    with socket.create_connection(listener.getsockname(), timeout=3) as client:
                        with backend.accept()[0] as guest:
                            guest.settimeout(3)
                            client.sendall(b"A")
                            self.assertEqual(guest.recv(1), b"A")
                            guest.sendall(b"B")
                            self.assertEqual(client.recv(1), b"B")
                    owned.assert_called_once_with(2026, port)
                finally:
                    done.set()
                    worker.join(2)
                self.assertFalse(worker.is_alive())

    def test_only_wired_switch_ports_get_loopback_destinations(self):
        cfg = native.config(dict(self.meta, model="S3700"), 4200, 51000, [0, 22])
        self.assertIn("AddEthernet -local 127.0.0.1 -lport 30032 -dest 127.0.0.1 -dport 31032", cfg)
        self.assertIn("AddGE -local 127.0.0.1 -lport 30054 -dest 127.0.0.1 -dport 31054", cfg)
        self.assertEqual(cfg.count("-dest "), 2)
        self.assertEqual(cfg.count("-lport 0"), 22)
        with self.assertRaises(power.PowerError):
            native.config(dict(self.meta, model="Router"), 4200, 51000, [0])

    def test_prepare_keeps_private_flash(self):
        exe = self.root / preflight.LOCAL_EXECUTABLES["S5700"][0]
        exe.parent.mkdir(parents=True)
        exe.touch()
        (exe.parent / "flash.dat").write_bytes(b"factory")
        slot = self.root / "slot17"
        args = native.prepare(self.root, slot, self.meta, 4600, 51113)
        self.assertEqual(args[0], str(exe))
        self.assertEqual((slot / "flash.dat").read_bytes(), b"factory")
        (slot / "flash.dat").write_bytes(b"saved")
        native.prepare(self.root, slot, self.meta, 4800, 51114)
        self.assertEqual((slot / "flash.dat").read_bytes(), b"saved")
        self.assertEqual((exe.parent / "flash.dat").read_bytes(), b"factory")

    def test_ready_waits_for_pager_and_matching_version(self):
        with patch.object(native.socket, "create_connection") as connect:
            conn = connect.return_value.__enter__.return_value
            conn.recv.side_effect = [b"<Huawei>", b"VRP (S5700 V200) ---- More ----", b"\r\n<Huawei>"]
            self.assertTrue(native._ready(self.meta))
            conn.sendall.assert_called_with(b"q")
            conn.recv.side_effect = [b"<Huawei>", b"VRP (S3700 V200)\r\n<Huawei>"]
            self.assertFalse(native._ready(self.meta))

    def test_no_vbox_or_unselected_sibling(self):
        with (patch.object(power, "power", side_effect=AssertionError("unexpected VBox call")),
              patch.object(native, "manage", return_value=dict(ok=True, stateAfter="running",
                           registered=True, vrpReady=True)) as manage):
            result = json.loads(asyncio.run(server.topo_lifecycle(self.path, "start", ["SW1"])))
        self.assertTrue(result["completed"])
        self.assertEqual(manage.call_count, 1)
        self.assertEqual(manage.call_args.args[0].dev_id, self.sw.dev_id)
        self.assertTrue(manage.call_args.args[-1])
        self.assertEqual([d.bootmode for d in Topology.load(self.path).devices], ["1", "0"])

    def test_no_implicit_creation(self):
        with patch.object(native, "manage", return_value=dict(ok=False, state="unregistered")) as manage:
            for kw in ({}, {"devices": ["SW1"], "auto_create": False}):
                result = json.loads(asyncio.run(server.topo_lifecycle(self.path, "start", **kw)))
                self.assertFalse(result["completed"])
                self.assertFalse(manage.call_args.args[-1])

    def test_local_start_parallelism_is_bounded(self):
        names = ["SW1", "SW2", "SW3", "SW4"]
        for name in names[2:]:
            self.t.add_device("S3700", name)
        self.t.save(self.path)
        lock = threading.Lock()
        busy = peak = 0

        def launch(*args):
            nonlocal busy, peak
            with lock:
                busy += 1
                peak = max(peak, busy)
            time.sleep(0.05)
            with lock:
                busy -= 1
            return dict(ok=True, stateAfter="running", vrpReady=True)

        with patch.object(native, "manage", side_effect=launch):
            result = json.loads(asyncio.run(server.topo_lifecycle(self.path, "start", names)))
        self.assertTrue(result["completed"])
        self.assertEqual(peak, 1)

    def test_wrong_origin_never_signals_another_process(self):
        (self.root / "ownership.json").write_text(json.dumps(self.meta))
        with (patch.object(native, "folder", return_value=self.root),
              patch.object(native, "os") as env,
              patch.object(native, "active") as active):
            env.name = "nt"
            for action in ("start", "stop", "hard_stop"):
                with self.assertRaises(power.PowerError):
                    native.manage(self.sw, action, 10, self.path + ".other", True)
            active.assert_not_called()

    def test_stop_signals_only_own_supervisor(self):
        (self.root / "ownership.json").write_text(json.dumps(self.meta))
        token = "a" * 32
        with (patch.object(native, "folder", return_value=self.root),
              patch.object(native, "os") as env,
              patch.object(native.firstboot, "runtime", return_value={"token": token, "phase": "ready"}),
              patch.object(native, "active", side_effect=[True, False, False])):
            env.name = "nt"
            result = native.manage(self.sw, "stop", 3, self.path, False)
        self.assertEqual(result["stateAfter"], "poweroff")
        self.assertTrue((self.root / (token + ".stop")).is_file())
