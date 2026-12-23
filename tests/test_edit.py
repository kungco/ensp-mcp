import json
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

from tests.support import ROOT
from ensp_mcp import server
from ensp_mcp.topo import Topology


class EditTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "edit.topo"
        t = Topology()
        t.add_device("AR2220", "A")
        t.add_device("AR2220", "B")
        pc = t.add_device("PC", "PC1", cx=90, cy=20, settings={"dns1": "192.0.2.2"})
        pc.settings += " -vendor abc"
        t.connect("A", "B", 0, 0)
        t.connect("A", "B", 1, 1)
        t.connect("A", "PC1", 2, 0)
        t.save(str(self.path))
        t = Topology.load(str(self.path))
        pair = t.links[0]._element.find("interfacePair")
        pair.set("custom", "kept")
        ET.SubElement(pair, "extension")
        t.links[2]._element.find("interfacePair").attrib.update(
            tarBoundRectIsMoved="1", tarBoundRect_X="102", tarBoundRect_Y="29")
        t.save(str(self.path))
        self.original = self.path.read_bytes()
        self.match = {"from": "A", "to": "B", "fromPort": 0}

    def edit(self, **args):
        return json.loads(server.topo_edit(str(self.path), **args))

    def test_move_and_partial_settings_preserve_custom_xml(self):
        before = Topology.load(str(self.path)).find("PC1")
        result = self.edit(devices=[{"name": "PC1", "x": 300, "settings": {"ip": "192.0.2.7"}}])
        self.assertTrue(result["ok"], result)
        t = Topology.load(str(self.path))
        d = t.find("PC1")
        self.assertEqual((d.cx, d.cy, d.dev_id), (300, 20, before.dev_id))
        self.assertEqual(d.edit_left, before.edit_left + 210)
        self.assertIn("-simpc_ip 192.0.2.7", d.settings)
        self.assertIn("-simpc_dns1 192.0.2.2", d.settings)
        self.assertIn("-vendor abc", d.settings)
        self.assertEqual(float(t.links[2]._element.find("interfacePair").get("tarBoundRect_X")), 312)

    def test_swap_parallel_links_reversed(self):
        changes = [{"match": self.match, "set": {"fromPort": 1, "lineType": "Fiber"}},
                   {"match": {"from": "B", "to": "A", "toPort": 1}, "set": {"toPort": 0}}]
        preview = self.edit(links=changes, dry_run=True)
        self.assertTrue(preview["ok"], preview)
        self.assertEqual(self.path.read_bytes(), self.original)
        saved = self.edit(links=changes)
        self.assertEqual(preview["links"], saved["links"])
        t = Topology.load(str(self.path))
        self.assertEqual([(l.src_index, l.dst_index) for l in t.links], [(1, 0), (0, 1), (2, 0)])
        self.assertEqual(t.links[0].line_type, "Fiber")
        pair = t.links[0]._element.find("interfacePair")
        self.assertEqual(pair.get("custom"), "kept")
        self.assertIsNotNone(pair.find("extension"))

    def test_rewire_and_delete_single(self):
        changes = [{"match": self.match, "remove": True},
                   {"match": {"from": "A", "to": "PC1"}, "set": {"from": "B"}}]
        self.assertTrue(self.edit(links=changes)["ok"])
        t = Topology.load(str(self.path))
        self.assertEqual(len(t.links), 2)
        self.assertEqual(t.links[-1].src_id, t.find("B").dev_id)
        self.assertEqual(t.links[-1].src_index, 0)

    def test_remove_by_port(self):
        resp = json.loads(server.topo_remove(str(self.path), links=[self.match]))
        self.assertEqual(resp["removedLinks"], 1)
        self.assertEqual(Topology.load(str(self.path)).links[0].src_index, 1)

    def test_invalid_batch_is_atomic(self):
        for change in [
            {"match": {"from": "A", "to": "B"}, "remove": True},
            {"match": self.match, "set": {"fromPort": 2}},
            {"match": self.match, "set": {"to": "A"}},
            {"match": self.match, "set": {"lineType": "Serial"}},
            {"match": self.match, "set": {"toPort": True}},
            {"match": self.match, "set": {"to": "Missing"}},
            {"match": self.match, "remove": False},
            {"match": self.match, "set": {"unknown": 0}},
        ]:
            with self.subTest(change=change):
                self.assertFalse(self.edit(devices=[{"name": "PC1", "x": 888}], links=[change])["ok"])
                self.assertEqual(self.path.read_bytes(), self.original)

    def test_bad_device_edits(self):
        for args in [dict(x=float("nan")), dict(x=True), dict(settings={"ip": "x"}),
                     dict(settings={"mask": "255.1.2.3"}), dict(settings={"typo": "x"})]:
            self.assertFalse(self.edit(devices=[dict(name="PC1", **args)])["ok"])
            self.assertEqual(self.path.read_bytes(), self.original)
