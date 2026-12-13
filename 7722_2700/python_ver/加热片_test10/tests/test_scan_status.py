import queue
import threading
import tkinter as tk
import unittest
from unittest.mock import MagicMock, Mock, patch

from instruments.serial_transport import scan_port
from ui.scan import ScanMixin


class IdentityRetryTest(unittest.TestCase):
    profile = dict(baud=9600, bits=8, parity='N', stop=1, flow='none')

    def probe(self, initial, reply):
        port = MagicMock()
        now = [0.]
        data = bytearray()
        def write(payload):
            self.assertEqual(payload, b'*IDN?\r\n')
            data.extend(initial if port.write.call_count == 1 else reply)
            return len(payload)
        def read(n):
            now[0] += .001 if data else .1
            return bytes([data.pop(0)]) if data else b''
        port.write.side_effect = write
        port.read.side_effect = read
        factory = MagicMock()
        factory.return_value.__enter__.return_value = port
        with patch('instruments.serial_transport.time.monotonic', side_effect=lambda: now[0]):
            result = scan_port('COM6', [self.profile], factory)
        return result, port.write.call_count

    def test_silent_first_query_retries_on_same_port(self):
        result, count = self.probe(b'', b'ITECH,IT-M7722,123,1.0\r\n')
        self.assertEqual((result[0], count), ('7722电源', 2))

    def test_partial_identity_never_triggers_retry_or_binding(self):
        result, count = self.probe(b'ITECH,IT-M7722', b',123,1.0\r')
        self.assertEqual((result[0], count), ('未识别', 1))

    def test_silent_link_stops_after_one_retry(self):
        result, count = self.probe(b'', b'')
        self.assertEqual((result[0], count), ('未识别', 2))


class OfflineRetryStatusTest(unittest.TestCase):
    def test_unchanged_retries_are_silent_and_recovery_is_announced_once(self):
        ui = ScanMixin()
        ui.scanning = ui.closing = False
        ui.worker = None
        ui.run_finished = True
        ui.scan_known = {}
        ui.scan_profiles = []
        ui.scan_retry_ports = set()
        ui.scan_table = Mock()
        ui.scan_table.winfo_exists.return_value = False
        ui.scan_status = Mock()
        ui.scan_status.get.return_value = '离线串口：COM5；空闲时自动重试，可关闭窗口。'
        ui.refresh_run_buttons = Mock()
        ui.refresh_ports = Mock()
        ui.report_status = Mock()
        offline = ('COM5', '未识别', '无响应', None)
        ui.handle_scan_event('scan_record', offline)
        ui.handle_scan_event('scan_done', [offline])
        self.assertIn('离线串口：COM5', ui.scan_status.set.call_args.args[0])
        ui.scan_status.set.reset_mock()
        with patch('ui.scan.DiscoveryJob') as job:
            job.return_value.only_ports = {'COM5'}
            for record in (offline, offline, ('COM5', '7722电源', 'IT-M7722', {'baud': 9600})):
                ui.scan_retry_at = 0
                ui.retry_discovery()
                ui.handle_scan_event('scan_progress', '正在识别 COM5')
                ui.handle_scan_event('scan_record', record)
                ui.handle_scan_event('scan_done', [record])
            self.assertEqual(job.return_value.start.call_count, 3)
        ui.scan_status.set.assert_called_once_with('串口已恢复：COM5')
        self.assertFalse(ui.scan_retry_ports)
        self.assertTrue(all(not call.kwargs['announce'] for call in ui.refresh_ports.call_args_list))

    def test_auto_meter_fast_path_and_usb_port_change_fallback(self):
        root = tk.Tk()
        root.withdraw()
        try:
            ui = ScanMixin()
            ui.scanning = ui.closing = False
            ui.worker = None
            ui.run_finished = True
            ui.events = queue.Queue()
            ui.bindings = {'F2C274': dict(port='COM6', key='power_port')}
            ui.scan_roles = {}
            ui.scan_window = None
            ui.refresh_run_buttons = Mock()
            ui.status = tk.StringVar(root, '')
            ui.variables = {
                'power_port': (tk.StringVar(root, 'COM6'), str),
                'heater_port': (tk.StringVar(root, 'COM5'), str),
                'heater_enabled': (tk.StringVar(root, 'True'), bool),
                'heater_temperature_enabled': (tk.StringVar(root, 'False'), bool),
                'meter_port': (tk.StringVar(root, 'COM4'), str),
                'meter_baud': (tk.StringVar(root, '9600'), int),
                'meter_flow': (tk.StringVar(root, 'False'), bool),
            }

            probed = []
            def fake_fast_call(action, payload, *_):
                if action == 'ports':
                    return dict(ok=True, value=[('COM4', ''), ('COM5', ''), ('COM6', '')])
                probed.append(payload['port'])
                return dict(ok=True, value=('COM4', '采集设备', 'KEITHLEY,MODEL 2700', dict(baud=9600, flow='none')))

            with patch('ui.scan.bounded_call', side_effect=fake_fast_call):
                status, meters, _ = ui.probe_meter_candidates(threading.Event())
            self.assertEqual(status, 'verified')
            self.assertEqual(probed, ['COM4'])
            self.assertEqual(meters[0][0], 'COM4')

            # Now simulate 2700 moved to COM8 (and COM4 unplugged, user left meter_port stale/blank)
            probed.clear()
            def fake_moved_call(action, payload, *_):
                if action == 'ports':
                    return dict(ok=True, value=[('COM5', ''), ('COM6', ''), ('COM8', '')])
                port = payload['port']
                probed.append(port)
                if port == 'COM8':
                    return dict(ok=True, value=('COM8', '采集设备', 'KEITHLEY,MODEL 2700', dict(baud=19200, flow='xon')))
                return dict(ok=True, value=(port, '7722电源', 'ITECH,IT-M7722', dict(baud=9600, flow='none')))

            ui.port_desc = {'COM5': '', 'COM6': '', 'COM8': ''}
            ui.refresh_ports = Mock()
            with patch('ui.scan.bounded_call', side_effect=fake_moved_call):
                ui.ensure_meter_port(required=True)
            self.assertNotIn('COM6', probed)  # bound AC outlet port never touched
            self.assertEqual(ui.variables['meter_port'][0].get(), 'COM8')
            self.assertEqual(ui.variables['meter_baud'][0].get(), '19200')
            self.assertEqual(ui.variables['meter_flow'][0].get(), 'True')
            self.assertIn('COM8', ui.status.get())
        finally:
            root.destroy()

