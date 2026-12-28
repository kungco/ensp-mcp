"""Loopback transport, topology changes and bounded batch launch without VBox."""

import asyncio
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import support
from ensp_mcp import firstboot, power, server, wire
from ensp_mcp.topo import Topology


class WireTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = str(self.root / "lab.topo")
        self.t = Topology()
        self.a, self.b = [self.t.add_device("AR2220", name) for name in ("R1", "R2")]
        self.t.connect("R1", "R2", 0, 1)
        self.t.save(self.path)
        self.names, self.links = wire.topology(self.path)
        self.left, self.right = self.links[0]

    def test_mapping_and_ambiguous_port_blocked(self):
        self.assertEqual(self.left, (self.a.dev_id.lower(), 0))
        self.assertEqual(self.right, (self.b.dev_id.lower(), 1))
        self.t.links.append(self.t.links[0])
        self.t.save(self.path)
        with self.assertRaisesRegex(ValueError, "重复"):
            wire.topology(self.path)

    def test_only_ready_members_in_same_lab(self):
        scope = wire.key(self.path)
        with patch.object(wire, "directory", return_value=self.root):
            for ident, network in zip(self.names, (scope, "other")):
                folder = self.root / "guests" / (firstboot.PREFIX + ident)
                folder.mkdir(parents=True)
                (folder / "ownership.json").write_text(json.dumps({
                    "name": folder.name, "udpPorts": [50110, 50111, 50112]}))
                (folder / "runtime.json").write_text(json.dumps({
                    "phase": "ready", "network": network, "token": "session"}))
            active = wire.participants(self.names, scope)
            self.assertEqual(list(active), [self.left[0]])
            self.assertEqual(wire.participants(self.names, "unrelated"), {})
            folder = self.root / "guests" / (firstboot.PREFIX + self.left[0])
            (folder / "ownership.json").write_text(json.dumps({
                "model": "AR2240", "name": folder.name, "udpPorts": [50110, 50111, 50112]}))
            self.assertEqual(wire.participants(self.names, scope), {})

    def test_switch_endpoints_and_relay_scope(self):
        a = self.t.add_device("S5700", "SW1")
        b = self.t.add_device("S3700", "SW2")
        self.t.connect("SW1", "SW2", 23, 22)
        self.t.connect("R1", "SW1", 1, 0)
        self.t.save(self.path)
        models = {}
        names, pairs = wire.topology(self.path, models)
        first, second = a.dev_id.lower(), b.dev_id.lower()
        self.assertIn(((first, 23), (second, 22)), pairs)
        self.assertIn(((self.a.dev_id.lower(), 1), (first, 0)), pairs)
        scope = wire.key(self.path)
        folder = self.root / "native" / first
        folder.mkdir(parents=True)
        meta = dict(ident=first, topology=scope, model="S5700")
        state = dict(phase="ready", offset=4000, token="s", network=scope, wiredPorts=[23, 0])
        with patch.object(wire, "directory", return_value=self.root):
            (folder / "runtime.json").write_text(json.dumps(state))
            for key in ("model", "ident", "topology"):
                invalid = {**meta, key: "other"}
                (folder / "ownership.json").write_text(json.dumps(invalid))
                self.assertEqual(wire.participants(names, scope, models), {})
            (folder / "ownership.json").write_text(json.dumps(meta))
            self.assertEqual(wire.participants(names, scope, models),
                             {first: ("s", {0: (30000, 31000), 23: (30023, 31023)})})
            (folder / "runtime.json").write_text(json.dumps(dict(state, wiredPorts=[24])))
            self.assertEqual(wire.participants(names, scope, models), {})

    def test_only_assigned_switch_port_can_register(self):
        relay = wire.Relay()
        self.addCleanup(relay.close)
        source = wire.bind(0)
        self.addCleanup(source.close)
        port = wire.allocate(1)[0]
        endpoint = ("switch", 3)
        peer = ("other", 7)
        members = {"switch": ("test", {3: (source.getsockname()[1], port)})}
        relay.update(members, [(endpoint, peer)])
        self.assertFalse(relay.errors)
        now = time.monotonic()
        relay.receive(endpoint, wire.HELLO, (wire.LOCAL, port), now)
        self.assertFalse(relay.alive(endpoint, now))
        relay.receive(endpoint, wire.HELLO, source.getsockname(), now)
        self.assertTrue(relay.alive(endpoint, now))
        relay.update(members, [(("switch", 4), peer)])
        self.assertIn("重启", relay.errors[0])

    def test_native_socket_ranges_are_unique_and_validated(self):
        ports = [p for offset in range(4000, 9800, 200) for i in range(24)
                 for p in wire.switch_ports(offset, i)]
        self.assertEqual(len(ports), len(set(ports)))
        for offset, idx in [(4100, 2), (4000, -1), (4000, 24), (4000, False)]:
            with self.assertRaises(ValueError):
                wire.switch_ports(offset, idx)

    def test_data_plane_and_live_disconnect(self):
        relay = wire.Relay()
        self.addCleanup(relay.close)
        # Use port 0 so each endpoint has an independently assigned loopback socket.
        members = {}
        def bind():
            s = wire.bind(0)
            self.addCleanup(s.close)
            return s
        free = [bind() for _ in range(3)]
        numbers = [s.getsockname()[1] for s in free]
        for s in free:
            s.close()
        members[self.left[0]] = ("one", numbers[:1])
        members[self.right[0]] = ("two", numbers[1:])
        relay.update(members, self.links)
        self.assertFalse(relay.errors)
        a, b = bind(), bind()
        for s in (a, b):
            s.settimeout(0.2)
        def send(sock, endpoint, payload):
            sock.sendto(payload, relay.bound[endpoint][1].getsockname())
            relay.pump(0.5)

        send(a, self.left, wire.HELLO)
        self.assertFalse(relay.summary(self.names, self.links)["ready"])
        send(b, self.right, wire.HELLO)
        self.assertEqual(b.recv(16), wire.ACK)
        send(a, self.left, wire.HELLO)
        self.assertEqual(a.recv(16), wire.ACK)
        self.assertTrue(relay.summary(self.names, self.links)["ready"])
        for src, left, dst, right in ((a, self.left, b, self.right), (b, self.right, a, self.left)):
            frame = bytes(range(80))
            send(src, left, frame)
            data, addr = dst.recvfrom(128)
            self.assertEqual(data, frame)
            self.assertEqual(addr, relay.bound[right][1].getsockname())
        self.assertEqual(relay.frames[self.left], 1)
        self.assertEqual(relay.frames[self.right], 1)
        # Unknown sender and a stale guest cannot inject traffic on an active port.
        send(bind(), self.left, b"unknown")
        relay.receive(self.left, b"expired", a.getsockname(), time.monotonic() + wire.LEASE + 1)
        with self.assertRaises(socket.timeout):
            b.recv(128)
        relay.update(members, [])
        send(a, self.left, b"no longer wired")
        with self.assertRaises(socket.timeout):
            b.recv(128)
        relay.update(members, self.links)
        self.assertFalse(relay.summary(self.names, self.links)["ready"])
        relay.update({}, [])
        self.assertFalse(relay.bound)

    def test_duplicate_udp_port_cannot_bridge_devices(self):
        relay = wire.Relay()
        self.addCleanup(relay.close)
        relay.update({ident: ("token", [51010]) for ident in self.names}, self.links)
        self.assertFalse(relay.bound)
        self.assertTrue(relay.errors)

    def test_shutdown_tolerates_temporary_unreadable_state(self):
        with (patch.object(power, "_state_after", side_effect=["stopping", None, "poweroff"]),
              patch.object(power.time, "sleep")):
            self.assertEqual(power._wait_for_poweroff("mgr", {}, 2)[0], "poweroff")

    def test_concurrent_batch_and_partial_failure(self):
        barrier = threading.Barrier(2, timeout=5)

        def start(manager, dev, vm, action, timeout, path):
            barrier.wait()
            self.assertEqual(path, self.path)
            if dev.name == "R2":
                raise power.PowerError("port busy")
            return dict(ok=True, vrpReady=True, stateAfter="running", state="running")

        with (patch.object(power, "power", return_value={"manager": "fake", "vms": []}),
              patch.object(firstboot, "manage", side_effect=start)):
            result = json.loads(asyncio.run(server.topo_lifecycle(self.path, "start", ["R1", "R2"])))
        self.assertFalse(result["completed"])
        self.assertEqual([row["name"] for row in result["devices"]], ["R1", "R2"])
        self.assertEqual(result["devices"][1]["error"], "port busy")
        self.assertEqual([d.bootmode for d in Topology.load(self.path).devices], ["1", "0"])

    def test_private_image_ports(self):
        data = firstboot.resource(self.a, [45003, 45024, 45059])
        for i, port in enumerate((45003, 45024, 45059)):
            self.assertIn(f":{10000+i} dest:10.0.2.2:{port} ".encode(), data)

    def test_port_conflict_preflight_does_not_start_guests(self):
        self.b.com_port = self.a.com_port
        self.t.save(self.path)
        with (patch.object(power, "power", return_value={"manager": "fake", "vms": []}),
              patch.object(firstboot, "manage") as manage):
            result = json.loads(asyncio.run(server.topo_lifecycle(self.path, "start", ["R1", "R2"])))
        self.assertFalse(result["ok"])
        manage.assert_not_called()
