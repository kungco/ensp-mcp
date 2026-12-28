import asyncio
import concurrent.futures
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from tests.support import ROOT
from ensp_mcp import catalog, power, server, xmlio
from ensp_mcp.doctor import inspect_environment
from ensp_mcp.topo import Topology


class DiagnosticTests(unittest.TestCase):
    def test_doctor_module_entrypoint(self):
        result = subprocess.run([sys.executable, '-B', '-m', 'ensp_mcp.doctor'],
            env={**os.environ, 'PYTHONPATH':str(ROOT / 'src'), 'PYTHONIOENCODING':'utf-8'},
            capture_output=True, text=True, encoding='utf-8', timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['version'], '1.11.0')

    def test_doctor_missing_topology_exit_status(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, '-B', '-m', 'ensp_mcp.doctor', '--topo', str(Path(directory) / 'missing.topo')],
                env={**os.environ, 'PYTHONPATH':str(ROOT / 'src'), 'PYTHONIOENCODING':'utf-8'},
                capture_output=True, text=True, encoding='utf-8', timeout=30)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(json.loads(result.stdout)['ok'])

    def test_runtime_and_version(self):
        status = inspect_environment()
        self.assertTrue(status['ok'])
        self.assertEqual(status['version'], '1.11.0')
        self.assertEqual(status['modelCount'], 43)

    def test_same_count_different_card_slot_detected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'custom.topo')
            topo = Topology()
            topo.add_device('CE6800')
            topo.save(path)
            root = xmlio.parse(path)
            root.find('./devices/dev/slot/interface').set('slotIndex', '4')
            xmlio.write(path, root)
            self.assertTrue(catalog.diff_against_builtin(catalog.learn_models_from_topo(path)))
            result = json.loads(server.list_models(model='CE6800', topo_path=path))
            self.assertTrue(result['catalogCheck']['differences'])

    def test_same_model_second_variant_detected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'variants.topo')
            topo = Topology()
            topo.add_device('S5700')
            topo.add_device('S5700')
            topo.save(path)
            root = xmlio.parse(path)
            root.findall('./devices/dev')[1].find('slot/interface').set('count', '4')
            xmlio.write(path, root)
            learned = catalog.learn_models_from_topo(path)
            self.assertEqual(len(learned['S5700']['interfaceVariants']), 2)
            self.assertTrue(catalog.diff_against_builtin(learned))

    def test_concurrent_mcp_edits_do_not_lose_devices(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'concurrent.topo')
            server.topo_create(path)
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
                results = list(executor.map(lambda index: json.loads(server.topo_add_devices(path, [{'model':'PC', 'name':f'PC{index}'}])), range(20)))
            self.assertTrue(all(result['ok'] for result in results), results)
            self.assertEqual(len(Topology.load(path).devices), 20)

    def test_e2e_lab_generation_and_overwrite_protection(self):
        spec = importlib.util.spec_from_file_location('lab_example', ROOT / 'examples/e2e_lab.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as directory:
            result = module.create(Path(directory))
            self.assertTrue(result['ok'])
            self.assertEqual(inspect_environment(result['topology'])['topology']['deviceCount'], 2)
            self.assertTrue((Path(directory) / 'MCP-LSW1.cfg').exists())
            with self.assertRaises(ValueError):
                module.create(Path(directory))

    def test_topo_power_changes_bootmode_without_touching_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'power.topo')
            server.topo_create(path)
            server.topo_add_devices(path, [{'model': 'S5700', 'name': 'SW1'}])
            started = json.loads(asyncio.run(server.topo_power(path, action='start')))
            self.assertTrue(started['ok'])
            self.assertEqual(started['changed'], 1)
            self.assertEqual(Topology.load(path).devices[0].bootmode, '1')
            stopped = json.loads(asyncio.run(server.topo_power(path, action='stop')))
            self.assertTrue(stopped['ok'])
            self.assertEqual(stopped['changed'], 1)
            self.assertEqual(Topology.load(path).devices[0].bootmode, '0')

    def test_topo_lifecycle_maps_dynamic_clone_and_syncs_bootmode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'lifecycle.topo')
            topo = Topology()
            device = topo.add_device('AR2220', name='AR1')
            device.dev_id = 'ABCDEF12-3456-4abc-8DEF-0123456789AB'
            topo.save(path)
            vm_name = f'AR_Clone_{device.dev_id}'
            inventory = {
                'ok': True,
                'action': 'status',
                'vms': [{'name': vm_name, 'uuid': 'vm-1', 'stateAfter': 'poweroff'}],
            }
            started = {
                'ok': True,
                'action': 'start',
                'vms': [{'name': vm_name, 'uuid': 'vm-1', 'ok': True,
                         'stateBefore': 'poweroff', 'stateAfter': 'running', 'state': 'running'}],
            }
            with patch('ensp_mcp.server.power.power', side_effect=[inventory, started]) as mocked:
                result = json.loads(asyncio.run(server.topo_lifecycle(path, action='start', probe_console=False)))
            self.assertTrue(result['ok'], result)
            self.assertTrue(result['completed'])
            self.assertEqual(result['devices'][0]['vmName'], vm_name)
            self.assertEqual(result['devices'][0]['stateAfter'], 'running')
            self.assertEqual(Topology.load(path).devices[0].bootmode, '1')
            self.assertEqual(mocked.call_args.args[0], 'start')
            self.assertEqual(mocked.call_args.kwargs['vm_names'], [vm_name])

    def test_topo_lifecycle_reports_unregistered_clone_without_changing_topology(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'lifecycle.topo')
            topo = Topology()
            topo.add_device('AR2220', name='AR1')
            topo.save(path)
            before = Path(path).read_bytes()
            with patch('ensp_mcp.server.power.power', return_value={'ok': True, 'vms': []}):
                result = json.loads(asyncio.run(server.topo_lifecycle(path, action='start', probe_console=False)))
            self.assertFalse(result['ok'])
            self.assertFalse(result['completed'])
            self.assertEqual(result['devices'][0]['state'], 'unregistered')
            self.assertEqual(Path(path).read_bytes(), before)

    def test_virtualbox_power_guards_templates_and_controls_selected_guest(self):
        vms = [{"name": "AR_Base", "uuid": "base"}, {"name": "AR_Clone_test", "uuid": "clone"}]
        with (
            patch("ensp_mcp.power.find_vbox", return_value={"executable": "VBoxManage.exe"}),
            patch("ensp_mcp.power.Path.is_file", return_value=True),
            patch("ensp_mcp.power._vm_list", return_value=vms),
            patch("ensp_mcp.power._state", return_value="powered_off"),
            patch("ensp_mcp.power._run", return_value={"ok": True, "returnCode": 0, "output": ""}) as run,
        ):
            started = power.power("start", ["AR_Clone_test"])
            self.assertTrue(started["ok"])
            self.assertEqual(run.call_args.args[1][:2], ["startvm", "clone"])
            with self.assertRaises(power.PowerError):
                power.power("start", ["AR_Base"])

    def test_virtualbox_status_lists_only_non_template_guests_by_default(self):
        vms = [{"name": "AR_Base", "uuid": "base"}, {"name": "AR_Clone_test", "uuid": "clone"}]
        with (
            patch("ensp_mcp.power.find_vbox", return_value={"executable": "VBoxManage.exe"}),
            patch("ensp_mcp.power.Path.is_file", return_value=True),
            patch("ensp_mcp.power._vm_list", return_value=vms),
            patch("ensp_mcp.power._state", return_value="poweroff"),
        ):
            result = power.power("status")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["vms"][0]["name"], "AR_Clone_test")
        self.assertEqual(result["vms"][0]["stateAfter"], "poweroff")

    def test_virtualbox_stop_reports_verified_state_after_command(self):
        vms = [{"name": "AR_Clone_test", "uuid": "clone"}]
        with (
            patch("ensp_mcp.power.find_vbox", return_value={"executable": "VBoxManage.exe"}),
            patch("ensp_mcp.power.Path.is_file", return_value=True),
            patch("ensp_mcp.power._vm_list", return_value=vms),
            patch("ensp_mcp.power._state", side_effect=["running", "poweroff"]),
            patch("ensp_mcp.power._run", return_value={"ok": True, "returnCode": 0, "output": ""}),
        ):
            result = power.power("stop", ["AR_Clone_test"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["vms"][0]["state"], "stopped")
        self.assertEqual(result["vms"][0]["stateAfter"], "poweroff")
        self.assertEqual(result["vms"][0]["waitedSeconds"], 0.0)

    def test_virtualbox_stop_reports_acpi_timeout_hint(self):
        vms = [{"name": "AR_Clone_test", "uuid": "clone"}]
        with (
            patch("ensp_mcp.power.find_vbox", return_value={"executable": "VBoxManage.exe"}),
            patch("ensp_mcp.power.Path.is_file", return_value=True),
            patch("ensp_mcp.power._vm_list", return_value=vms),
            patch("ensp_mcp.power._state", return_value="running"),
            patch("ensp_mcp.power._run", return_value={"ok": True, "returnCode": 0, "output": ""}),
            patch("ensp_mcp.power.time.sleep", return_value=None),
        ):
            result = power.power("stop", ["AR_Clone_test"], timeout=0.01)
        item = result["vms"][0]
        self.assertTrue(result["ok"])
        self.assertEqual(item["state"], "stop_requested")
        self.assertEqual(item["stateAfter"], "running")
        self.assertIn("hard_stop", item["hint"])
