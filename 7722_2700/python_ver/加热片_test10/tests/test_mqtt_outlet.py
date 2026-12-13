import json
import queue
import time
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

from communication.mqtt_outlet import DEVICE, TOPICS, Settings, Wps2, power_cycle
from ui.outlet import OutletMixin, Recovery, read_bindings
from instruments.serial_transport import ScanFailure


class OutletTests(unittest.TestCase):
    def test_ten_seconds_between_confirmed_off_and_on(self):
        events = []
        plug = Mock()
        plug.switch.side_effect = lambda state: events.append(('relay', state))

        @contextmanager
        def connect():
            yield plug, 1

        power_cycle(connect, Mock(), lambda seconds: events.append(('wait', seconds)))
        self.assertEqual(events, [('relay', 0), ('wait', 10), ('relay', 1)])

    def test_initial_off_stays_off(self):
        plug = Mock()

        @contextmanager
        def connect():
            yield plug, 0

        with self.assertRaisesRegex(RuntimeError, '原先已断电'):
            power_cycle(connect, Mock(), Mock())
        plug.switch.assert_not_called()

    def test_broker_loss_after_off_retries_only_on(self):
        first, restored = Mock(), Mock()
        first.switch.side_effect = [TimeoutError('lost OFF reply'), OSError('link lost')]
        sessions = iter([(first, 1), (restored, 0)])

        @contextmanager
        def connect():
            yield next(sessions)

        delay = Mock()
        power_cycle(connect, Mock(), delay)
        delay.assert_called_once_with(10)
        self.assertEqual([c.args[0] for c in first.switch.call_args_list], [0, 1])
        restored.switch.assert_called_once_with(1)

    def test_status_requires_fresh_matching_device_topic_and_binary_state(self):
        plug = Wps2(Settings(host='localhost'))
        plug.response_topic = TOPICS[1]
        def deliver(device=DEVICE, value=1, retained=False, topic=TOPICS[1]):
            payload = json.dumps({'status': {'device_id': device, 'power1': value}}).encode()
            plug.on_message(None, None, SimpleNamespace(payload=payload, retain=retained, topic=topic))
        deliver(device='different')
        deliver(retained=True)
        deliver(topic=TOPICS[0])
        deliver(value=2)
        self.assertIsNone(plug.reply)
        deliver()
        self.assertEqual(plug.reply, 1)

    def test_only_selected_port_or_locked_panel_starts_one_cycle(self):
        ui = OutletMixin()
        ui.outlet = Settings(enabled=True, host='localhost')
        ui.bindings = {DEVICE: dict(port='COM5', key='power_port', panel='下')}
        ui.recoveries, ui.position_since = {DEVICE: Recovery(confirmed_binding=True)}, {}
        ui.closing = False
        ui.outlet_password = ''
        ui.session_active = Mock(return_value=True)
        ui.events = queue.Queue()
        ui.report_status = Mock()
        with patch('ui.outlet.threading.Thread') as thread:
            ui.outlet_fault('COM6', 'timeout')
            ui.outlet_camera(dict(monotonic=time.monotonic(), optical={'fault_slots': ['上']}))
            ui.outlet_camera(dict(monotonic=time.monotonic() - 20, optical={'fault_slots': ['下']}))
            thread.assert_not_called()
            ui.outlet_camera(dict(monotonic=time.monotonic(), optical={'fault_slots': ['下']}))
            ui.outlet_fault('COM5', 'timeout')
            ui.recoveries[DEVICE].busy = False
            ui.outlet_fault('COM5', 'timeout')
            thread.return_value.start.assert_called_once()

    def test_probe_after_power_return_requires_matching_assignment(self):
        ui = OutletMixin()
        ui.outlet = Settings()
        ui.bindings = {DEVICE: dict(port='COM5')}
        ui.recoveries = {DEVICE: Recovery()}
        ui.outlet_states = {}
        ui.render_scan_table = Mock()
        ui.scan_window_open = Mock(return_value=False)
        ui.report_status = Mock()
        ui.outlet_event('outlet_done', (DEVICE,''))
        self.assertFalse(ui.outlet_probe)
        ui.bindings[DEVICE].update(key='heater_port', baud=9600, identity='ID')
        variable = Mock()
        variable.get.return_value = 'COM5'
        ui.variables = {'heater_port': [variable]}
        ui.outlet_event('outlet_done', (DEVICE,''))
        self.assertTrue(ui.outlet_probe)
        ui.recoveries[DEVICE].sources = {'serial'}
        ui.outlet_event('outlet_probe_result', ('COM5', 'wrong', ''))
        self.assertTrue(ui.outlet_probe)
        ui.outlet_event('outlet_probe_result', ('COM5', 'ID', ''))
        self.assertFalse(ui.outlet_probe)
        self.assertFalse(ui.recoveries[DEVICE].sources)

    def test_idle_monitor_requires_two_link_failures_and_ignores_wrong_identity(self):
        ui = OutletMixin()
        ui.outlet = Settings(enabled=True)
        ui.bindings = {DEVICE: dict(port='COM5', identity='expected')}
        ui.recoveries = {}
        ui.outlet_fault = Mock()
        link_error = ScanFailure('timeout')
        link_error.communication = True
        def result(error):
            ui.outlet_event('outlet_idle_check', ('COM5', '', error))
        result(link_error)
        result('different instrument')
        result(link_error)
        ui.outlet_fault.assert_not_called()
        result(link_error)
        ui.outlet_fault.assert_called_once()
