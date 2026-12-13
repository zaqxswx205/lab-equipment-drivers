import queue
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import numpy as np

from camera_monitor.process import CameraMonitor, snapshot
from camera_monitor.read_itech_display import confirm_panels, decode_displays, values_agree
from camera_monitor.usb_camera import FrameStream
from camera_monitor.display_gui import locked_readings
from camera_monitor.panel_fault import INTERFACE_DISCONNECTED, interface_disconnected
from camera_monitor.read_itech_display import ScanBurst
from PIL import Image
from pathlib import Path


def panel(y, mode, voltage):
    quad = np.float32([(0, y), (200, y), (200, y+40), (0, y+40)])
    values = dict(voltage_v=voltage, current_a='0.50', power_w='1.50',
                  pf='0.98' if mode == 'AC' else None)
    return quad, None, (values, mode)


class CameraMonitorTest(unittest.TestCase):
    def test_alert_clears_only_when_its_panel_is_read_normally(self):
        from types import SimpleNamespace
        from ui.app import App
        from ui.notices import StatusCenter
        center = StatusCenter()
        ui = SimpleNamespace(report_status=lambda text, level, source, record: center.update(source, text, level))
        upper = dict(camera=0, box=[.1,.1,.4,.3], fault=True, power=None)
        lower = dict(upper, box=[.1,.6,.4,.8])
        def scan(panels, warnings):
            return App.update_panel_alerts(ui, dict(panels=panels, faults=warnings))
        center.update('serial-COM6', '串口故障', 'alarm')
        self.assertEqual(scan([upper,lower], ['上屏故障','下屏故障']), ['上屏故障','下屏故障'])
        self.assertEqual(scan([], []), ['上屏故障','下屏故障'])
        self.assertEqual(scan([dict(upper,fault=False,power=0)], []), ['下屏故障'])
        self.assertEqual(scan([dict(lower,fault=False,power=1)], []), [])
        self.assertEqual(center.alert, '串口故障')
        self.assertNotIn('屏故障', center.render())

    def test_warning_detected_in_one_raw_frame_and_not_reported_as_zero(self):
        path = Path(__file__).resolve().parents[1]/'camera_monitor'/'interface_disconnected.png'
        with Image.open(path) as image:
            letters = np.array(image)
        gray = np.zeros((96, 508), dtype=np.uint8)
        gray[24:60, 63:465] = letters
        rgb = np.repeat(gray[:, :, None], 3, axis=2)
        burst = ScanBurst(np.zeros_like(rgb), check_fault=True)
        burst.add(rgb)
        burst.add(np.zeros_like(rgb))
        self.assertIsNotNone(burst.fault_frame)
        gray[:, :240] = 0
        self.assertFalse(interface_disconnected(gray))  # "disconnected" alone
        device = panel(0, 'AC', '0.00')
        positions = {}
        locked_readings(positions, 0, [device], [device[2]])
        reading = (dict.fromkeys(device[2][0]), INTERFACE_DISCONNECTED)
        optical = locked_readings(positions, 0, [(device[0], None, reading)], [reading])
        self.assertNotIn('AC', optical)
        self.assertIn('固定 AC 位置', optical['faults'][0])
        unbound = locked_readings({}, 0, [(device[0], None, reading)], [reading])
        self.assertIn('显示区 1', unbound['faults'][0])

    def test_fixed_positions_confirm_dark_and_reject_moved_or_missing_panels(self):
        ac, dc = panel(100, 'AC', '3.00'), panel(0, 'DC', '2.00')
        anchors = {}
        def inspect(panels):
            return locked_readings(anchors, 0, panels, [p[2] for p in panels])
        self.assertEqual(inspect([dc, ac])['locked'], ['AC', 'DC'])
        fault = (ac[0], None, (dict.fromkeys(ac[2][0]), INTERFACE_DISCONNECTED))
        self.assertEqual(inspect([fault])['fault_slots'], ['下'])
        self.assertEqual(locked_readings({}, 0, [fault], [fault[2]])['fault_slots'], [])
        dark = (ac[0], None, (dict.fromkeys(ac[2][0]), 'OFF'))
        self.assertEqual(inspect([dark])['AC'], dict(dark=True, power=None))
        self.assertNotIn('DC', inspect([dark]))
        self.assertNotIn('AC', inspect([panel(260, 'AC', '0.00')]))
        self.assertNotIn('DC', inspect([panel(100, 'DC', '0.00')]))
        self.assertNotIn('AC', inspect([ac, dark]))

    def test_preview_advances_independently_and_ocr_gets_distinct_frames(self):
        source = Mock(index=0)
        incoming = queue.Queue()
        source.read.side_effect = lambda: incoming.get(timeout=2)
        stream = FrameStream(source)
        with ThreadPoolExecutor(max_workers=2) as pool:
            capture = pool.submit(stream.capture)
            try:
                incoming.put('first')
                self.assertEqual(stream.read(), 'first')
                incoming.put('second')
                incoming.put('third')
                with stream.changed:
                    self.assertTrue(stream.changed.wait_for(lambda: stream.sequence == 3, timeout=1))
                self.assertEqual(stream.latest(), (3, 'third', None))
                self.assertEqual(stream.read(), 'third')
                waiting = pool.submit(stream.read)
                stream.stop()
                with self.assertRaises(OSError):
                    waiting.result(timeout=1)
            finally:
                stream.stop()
                incoming.put(None)
                capture.result(timeout=1)
        source.close.assert_called_once()

    def test_two_panels_confirm_independently_and_use_mode_for_role(self):
        ac = panel(100, 'AC', '3.00')
        dc = panel(0, 'DC', '2.00')
        readings = confirm_panels([ac, dc], [dc, ac])
        data = snapshot('scanned', '', readings)
        self.assertEqual(data['AC']['status'], 'confirmed')
        self.assertEqual(data['DC']['status'], 'confirmed')
        self.assertEqual(data['DC']['reading']['voltage_v'], 2)
        self.assertEqual(data['AC']['reading']['pf'], .98)
        self.assertIsNone(data['DC']['reading']['pf'])

        changed = panel(100, 'AC', '3.10')
        data = snapshot('scanned', '', confirm_panels([dc, ac], [dc, changed]))
        self.assertEqual(data['DC']['status'], 'confirmed')
        self.assertEqual(data['AC']['status'], 'partial')
        self.assertIsNone(data['AC']['reading']['voltage_v'])

    def test_duplicate_and_unassigned_modes_have_no_selected_reading(self):
        ac = panel(0, 'AC', '1.00')[2]
        blank = dict.fromkeys(ac[0])
        data = snapshot('scanned', '', [ac, ac, (blank, 'OFF'), (blank, None)])
        self.assertEqual(data['AC'], dict(status='ambiguous', reading=None))
        self.assertEqual(data['DC'], dict(status='missing', reading=None))
        self.assertEqual([p['mode'] for p in data['panels']], ['AC', 'AC', 'OFF', None])

    def test_process_loss_and_stall_clear_values(self):
        monitor = CameraMonitor.__new__(CameraMonitor)
        monitor.updates = queue.Queue()
        monitor.process = Mock()
        monitor.process.is_alive.return_value = True
        old = snapshot('scanned', '', [panel(0, 'AC', '3.00')[2]])
        old['monotonic'] -= 20
        monitor.updates.put(old)
        self.assertEqual(monitor.poll()['state'], 'stale')
        self.assertIsNone(monitor.latest['AC']['reading'])
        self.assertIsNone(monitor.poll())
        monitor.process.is_alive.return_value = False
        self.assertEqual(monitor.poll()['state'], 'failed')

    def test_main_window_places_camera_button_after_curves_and_merges_status_into_status_view(self):
        from ui import App
        app = App(start_camera=False, start_mqtt=False)
        app.withdraw()
        try:
            scan_row = app.scan_button.master
            self.assertEqual([w.cget('text') for w in scan_row.pack_slaves()],
                             ['设备配置', '保存配置', '打开实时曲线', '相机监护…', '神经网络训练'])
            actions = scan_row.master
            self.assertEqual(actions.grid_size()[1], 2)
            app.refresh_ports(found=[('COM4', '2700'), ('COM6', '7722')])
            self.assertNotIn('已扫描串口', app.system_text.get())
            app.bindings.clear()
            app.panel_locations.clear()
            app.status.set('配置已保存')
            ac = panel(100, 'AC', '3.00')
            dc = panel(0, 'DC', '2.00')
            data = snapshot('scanned', '', confirm_panels([ac, dc], [dc, ac]))
            data['optical'] = dict(locked=['AC', 'DC'], panels=[], faults=[])
            app.update_camera_snapshot(data)
            lines = app.system_text.get().splitlines()
            self.assertIn('交流驱动未运行；加热7722：未运行；2700未采集', lines)
            self.assertIn('相机：AC 已读全　DC 已读全　已锁定位置：AC、DC', lines)
            self.assertIn('配置已保存', lines)
            self.assertEqual(app.status_center.level, 'status')
            app.update_camera_snapshot(snapshot('error', '读取失败　无法打开摄像头 0　正在重试'))
            self.assertIn('相机：读取失败　无法打开摄像头 0　正在重试', app.system_text.get().splitlines())
            self.assertEqual(app.status_center.level, 'status')
            fault_panel = dict(camera=0, box=[.1, .1, .4, .3], fault=True, power=None)
            fault_data = snapshot('scanned', '', [])
            fault_data['optical'] = dict(locked=['AC'], panels=[fault_panel], faults=['固定 AC 位置面板显示 Interface disconnected'])
            app.update_camera_snapshot(fault_data)
            fault_lines = app.system_text.get().splitlines()
            self.assertEqual(fault_lines[0], '【报警/错误】相机检测到：固定 AC 位置面板显示 Interface disconnected')
            self.assertIn('交流驱动未运行；加热7722：未运行；2700未采集', fault_lines)
            self.assertEqual(app.status_center.level, 'error')
            self.assertEqual(app.system_text.get().count('Interface disconnected'), 1)
        finally:
            app.destroy()

    def test_merged_word_tokens_and_live_ripple_confirmation(self):
        decoded = list(decode_displays([
            (0, 96, [['19.80V', '2.97A', '60.00H?'], ['57.48W-4.04I?', '0.96PF']]),
        ]))
        self.assertEqual(len(decoded), 1)
        _, _, fields, modes = decoded[0]
        self.assertEqual(fields['power_w'], {'57.48'})
        self.assertEqual(fields['voltage_v'], {'19.80'})
        self.assertEqual(modes, {'AC'})
        # Garbled leading character must still be rejected
        garbled = list(decode_displays([(0, 96, [['?9.80V', '0.96PF']])]))
        self.assertNotIn('voltage_v', garbled[0][2])
        # Live ripple confirms while zero remains exact and large jumps stay unconfirmed
        self.assertTrue(values_agree('voltage_v', '19.89', '19.80'))
        self.assertTrue(values_agree('power_w', '57.49', '57.48'))
        self.assertTrue(values_agree('pf', '0.97', '0.96'))
        self.assertFalse(values_agree('power_w', '0.02', '0.00'))
        self.assertFalse(values_agree('voltage_v', '3.10', '3.00'))

    def test_protection_fault_code_and_locked_readings(self):
        from camera_monitor.panel_fault import PROTECTION_PREFIX, protection_fault_code
        for raw, expected in (
            ('DA_OCOVP', 'DA_OCOVP'),
            ('daocovp', 'DA_OCOVP'),
            ('DA_0C0VP', 'DA_OCOVP'),
            ('OVP', 'OVP'),
            ('OCP', 'OCP'),
            ('OPP', 'OPP'),
            ('OTP', 'OTP'),
        ):
            self.assertEqual(protection_fault_code(raw), expected)
        for normal in ('20.0V', 'AC', '0.00W', '3.09A', ''):
            self.assertIsNone(protection_fault_code(normal))

        positions = {}
        key = (0, (640, 480))
        ac_res = panel(10, 'AC', '20.0')
        dc_res = panel(100, 'DC', '1.0')
        locked_readings(positions, key, [ac_res, dc_res], [ac_res[2], dc_res[2]])

        prot_mode = f'{PROTECTION_PREFIX}DA_OCOVP'
        prot_fields = dict(voltage_v=None, current_a=None, power_w=None, pf=None)
        reading = locked_readings(
            positions, key,
            [(ac_res[0], None, (prot_fields, prot_mode)), dc_res],
            [(prot_fields, prot_mode), dc_res[2]],
        )
        self.assertEqual(reading['AC'], dict(dark=False, power=0.0, protection='DA_OCOVP'))
        self.assertTrue(any('DA_OCOVP' in f and '固定 AC 位置' in f for f in reading['faults']))





if __name__ == '__main__':
    unittest.main()
