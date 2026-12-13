import json
import queue
import threading
import time
import tkinter as tk
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from camera_monitor.locations import region, same_location
from communication.mqtt_outlet import DEVICE, Settings, device_topics, discover
from ui.outlet import OutletMixin, Recovery, read_bindings, read_panel_locations
from ui.outlet_binding import BindingMixin
from ui.scan import ScanMixin


class Harness(OutletMixin, BindingMixin):
    def __init__(self, folder):
        self.outlet_path = Path(folder)/'mqtt_outlet.json'
        self.outlet = Settings(True, 'broker')
        self.outlet_password = ''
        self.bindings = {}
        self.position_candidates = {}
        self.position_since = {}
        self.outlet_states = {}
        self.refreshed_outlets = set()
        self.recoveries = {}
        self.closing = False
        self.events = queue.Queue()
        self.report_status = Mock()
        self.session_active = Mock(return_value=True)


class BindingTests(unittest.TestCase):
    def test_late_reply_enables_only_current_device_without_confirming_binding(self):
        with TemporaryDirectory() as tmp:
            ui = Harness(tmp)
            ui.outlet_watch, ui.scan_window = Mock(), Mock()
            ui.local_broker = SimpleNamespace(connected_clients=frozenset())
            ui.render_scan_table, ui.update_bind_button, ui.set_scan_hint = Mock(), Mock(), Mock()
            ui.outlet_states = {DEVICE: None, '111AAA': None}
            ui.recoveries[DEVICE] = Recovery()
            ui.outlet_event('outlet_late_status', (Mock(), DEVICE, 1))
            self.assertFalse(ui.refreshed_outlets)
            ui.outlet_event('outlet_late_status', (ui.outlet_watch, DEVICE, 1))
            self.assertEqual(ui.refreshed_outlets, {DEVICE})
            self.assertEqual(ui.outlet_states, {DEVICE:1, '111AAA':None})
            self.assertFalse(ui.recoveries[DEVICE].confirmed_binding)
            ui.update_bind_button.assert_called_once()

    def test_saved_binding_and_fresh_discovery_do_not_authorize_fault_recovery(self):
        with TemporaryDirectory() as tmp:
            ui = Harness(tmp)
            record = ('COM6', '7722电源', 'id-A', dict(baud=9600, flow='none'))
            ui.commit_pair(DEVICE, 'power_port', record)
            ui.outlet, ui.bindings = read_bindings(json.loads(ui.outlet_path.read_text()))
            ui.refreshed_outlets.add(DEVICE)
            ui.start_outlet_cycle = Mock()
            ui.configuration_countdown = Mock()
            for running in (True, False):
                ui.session_active.return_value = running
                ui.outlet_fault('COM6', 'timeout')
                ui.outlet_fault('COM6', 'Interface disconnected', 'camera')
            ui.start_outlet_cycle.assert_not_called()
            ui.configuration_countdown.assert_not_called()
            ui.outlet_serial_healthy('COM6', 'id-A')
            self.assertFalse(ui.recoveries[DEVICE].confirmed_binding)
            ui.commit_pair(DEVICE, 'power_port', record, confirm=True)
            self.assertTrue(ui.recoveries[DEVICE].confirmed_binding)
            ui.outlet_serial_healthy('COM6', 'id-B')
            self.assertFalse(ui.recoveries[DEVICE].confirmed_binding)

    def test_manual_relay_uses_selected_fresh_id_even_when_unbound(self):
        with TemporaryDirectory() as tmp:
            ui = Harness(tmp)
            ui.scan_window, ui.scan_table, ui.pair_device = Mock(), Mock(), Mock()
            ui.scan_known = {}
            ui.bindings = {DEVICE: dict(port='COM6')}
            ui.scan_table.selection.return_value = ('plug-111AAA',)
            ui.session_active.return_value = False
            ui.render_scan_table, ui.set_scan_hint = Mock(), Mock()
            ui.scanning = False
            ui.off_failed = True
            ui.outlet_states = {DEVICE: 1, '111AAA': 1}
            plug = Mock()
            @contextmanager
            def open_plug(settings, credential, target):
                self.assertEqual(target, '111AAA')
                yield plug, 1
            with patch('ui.outlet_binding.connection', side_effect=open_plug), patch('ui.outlet_binding.threading.Thread') as worker:
                ui.switch_selected_outlet('off')
                worker.assert_not_called()
                ui.refreshed_outlets.add('111AAA')
                ui.switch_selected_outlet('off')
                worker.call_args.kwargs['target']()
                ui.outlet_event(*ui.events.get_nowait())
                plug.switch.assert_called_once_with(0)
                self.assertEqual(ui.outlet_states, {DEVICE: 1, '111AAA': 0})
                self.assertFalse(ui.outlet_busy)
                self.assertTrue(ui.off_failed)
                ui.outlet_states['111AAA'] = 1
                ui.start_outlet_cycle = Mock()
                ui.switch_selected_outlet('restart')
                ui.start_outlet_cycle.assert_called_once_with('111AAA', '', '手动重启')

    def test_configuration_fault_countdown(self):
        for outcome in ('expire', 'cancel', 'recovered', 'window_closed', 'experiment_started', 'broker_lost'):
            with self.subTest(outcome=outcome), TemporaryDirectory() as tmp:
                ui = Harness(tmp)
                ui.outlet = Settings(host='broker', enabled=False)
                ui.session_active.return_value = False
                ui.scan_window = Mock()
                ui.bindings[DEVICE] = dict(port='COM6', key='power_port', identity='power-A')
                ui.recoveries[DEVICE] = Recovery(confirmed_binding=True)
                ui.start_outlet_cycle = Mock()
                ui.after, ui.after_cancel = Mock(), Mock()
                with (patch('ui.outlet.tk.Toplevel') as window, patch('ui.outlet.ttk.Frame'),
                      patch('ui.outlet.ttk.Label'), patch('ui.outlet.ttk.Button') as button,
                      patch('ui.outlet.tk.StringVar') as remaining, patch('ui.outlet.time.monotonic') as clock):
                    clock.return_value = 100
                    ui.outlet_fault('COM6', '串口无响应')
                    if outcome != 'recovered':
                        ui.outlet_fault('COM6', '面板显示 Interface disconnected', 'camera')
                    window.assert_called_once()
                    tick = ui.after.call_args.args[1]
                    for elapsed in range(5):
                        clock.return_value = 100 + elapsed
                        tick()
                        self.assertTrue(remaining.return_value.set.call_args.args[0].startswith(f'{5-elapsed} 秒'))
                        ui.start_outlet_cycle.assert_not_called()
                    if outcome == 'cancel':
                        button.call_args.kwargs['command']()
                        ui.outlet_fault('COM6', '串口仍无响应')
                        window.assert_called_once()
                    else:
                        if outcome == 'recovered':
                            ui.outlet_serial_healthy('COM6', 'power-A')
                        elif outcome == 'window_closed':
                            ui.scan_window.winfo_exists.return_value = False
                        elif outcome == 'experiment_started':
                            ui.session_active.return_value = True
                        elif outcome == 'broker_lost':
                            ui.broker_available = Mock(return_value=False)
                        clock.return_value = 105
                        tick()
                    if outcome == 'expire':
                        ui.start_outlet_cycle.assert_called_once_with(DEVICE, 'COM6', '串口无响应')
                    else:
                        ui.start_outlet_cycle.assert_not_called()
                    self.assertEqual(ui.outlet_busy, outcome == 'expire')
                    self.assertFalse(ui.recoveries[DEVICE].counting_down)

    def test_bind_serial_before_assigning_purpose(self):
        with TemporaryDirectory() as tmp:
            ui = Harness(tmp)
            profile = dict(baud=9600, flow='none')
            a = ('COM6', '7722电源', 'serial-A', profile)
            b = ('COM7', '7722电源', 'serial-B', profile)
            ui.commit_pair(DEVICE, None, a)
            ui.commit_pair('111AAA', None, b)
            restored = read_bindings(json.loads(ui.outlet_path.read_text()))[1]
            self.assertEqual(restored[DEVICE]['port'], 'COM6')
            self.assertIsNone(restored[DEVICE]['key'])
            with self.assertRaises(ValueError):
                ui.commit_pair('111AAA', None, a)
            ui.commit_pair(DEVICE, 'heater_port', a)
            self.assertEqual(ui.bindings[DEVICE]['key'], 'heater_port')
            self.assertIsNone(ui.bindings['111AAA']['key'])

    def test_hotspot_identity_is_listed_without_claiming_mqtt_or_relay_state(self):
        plug = Mock()
        with patch('communication.mqtt_outlet.Wps2', return_value=plug), patch(
                'communication.mqtt_outlet.hotspot_devices', return_value={DEVICE}):
            found = discover(Settings(host='192.168.137.1', managed=True), '', duration=0)
        self.assertEqual(found, {DEVICE: None})
        self.assertEqual(plug.command_topic, device_topics(DEVICE)[1])
        self.assertTrue(all(call.args == ({'status': {}},) for call in plug.send.call_args_list))

    def test_discovery_only_sends_status_and_matches_topics(self):
        plug = Mock()
        def receive(*_):
            for device, state in [(DEVICE,0), ('111AAA',1), ('222BBB',0)]:
                payload = json.dumps(dict(status=dict(device_id=device, power1=state))).encode()
                callback = plug.client.on_message
                callback(None, None, SimpleNamespace(payload=payload, topic=device_topics(device)[0], retain=False))
                callback(None, None, SimpleNamespace(payload=payload, topic=device_topics('333CCC')[1], retain=False))
        plug.wait.side_effect = receive
        with patch('communication.mqtt_outlet.Wps2', return_value=plug):
            self.assertEqual(discover(Settings(host='broker'), '', [DEVICE], duration=0),
                             {DEVICE:0,'111AAA':1,'222BBB':0})
        self.assertTrue(all(c.args == ({'status':{}},) for c in plug.send.call_args_list))
        plug.client.disconnect.assert_called_once()

    def test_three_distinct_bindings_round_trip_and_reject_collisions(self):
        with TemporaryDirectory() as tmp:
            ui = Harness(tmp)
            for i,(dev,key) in enumerate([(DEVICE,'power_port'), ('111AAA','heater_port'), ('222BBB','meter_port')]):
                record = ('COM'+str(5+i), '设备', 'id'+str(i), dict(baud=9600,flow='none'))
                ui.commit_pair(dev, key, record)
            self.assertEqual(read_bindings(json.loads(ui.outlet_path.read_text()))[1], ui.bindings)
            for port, identity, role in [('COM6','new','meter_port'), ('COM7','id0','meter_port'), ('COM7','id2','power_port')]:
                with self.assertRaises(ValueError):
                    ui.check_pair('222BBB', (port, '', identity, {}), role)

    def test_old_binding_migrates_and_independent_faults_keep_own_id(self):
        settings, bindings = read_bindings(dict(settings=dict(host='broker', enabled=True, serial_port='COM5',panel='下'),
                               assignments={'COM5':dict(key='heater_port', identity='original', baud=9600)}))
        self.assertEqual(bindings[DEVICE]['panel'], '下')
        with TemporaryDirectory() as tmp:
            ui = Harness(tmp)
            ui.outlet, ui.bindings = settings, bindings
            ui.bindings['111AAA'] = dict(port='COM6', key='power_port', identity='second', baud=9600)
            ui.recoveries = {device: Recovery(confirmed_binding=True) for device in ui.bindings}
            with patch('ui.outlet.threading.Thread') as workers, patch('ui.outlet.connection') as connect:
                with patch('ui.outlet.power_cycle', side_effect=lambda get_connection, _: get_connection()):
                    ui.outlet_fault('COM5', 'timeout')
                    ui.outlet_fault('COM6', 'timeout')
                    ui.outlet_fault('COM5', 'timeout')
                    self.assertEqual(workers.call_count, 2)
                    for work in workers.call_args_list:
                        work.kwargs['target']()
            self.assertEqual([c.args[-1] for c in connect.call_args_list], [DEVICE,'111AAA'])

    def test_first_panel_suggested_then_only_confirmed_region_controls(self):
        with TemporaryDirectory() as tmp:
            ui = Harness(tmp)
            ui.bindings = {DEVICE:dict(port='COM5', key='power_port')}
            ui.outlet_fault = Mock()
            now = time.monotonic()
            ui.position_since[DEVICE] = now-1
            top = dict(camera=0, box=[.1,.1,.5,.3], mode='AC', power=0, dark=False, fault=False)
            bottom = dict(top, box=[.2,.6,.6,.8])
            def observe(panels, since=now):
                optical = dict(since=since, panels=panels)
                ui.outlet_camera(dict(monotonic=now, optical=optical))
                return optical
            observe([top], now-2)
            self.assertFalse(ui.position_candidates)
            observe([top, bottom])
            self.assertFalse(ui.position_candidates)
            observe([top])
            self.assertTrue(same_location(ui.position_candidates[DEVICE],top))
            ui.bindings[DEVICE]['location'] = region(bottom)
            warning = dict(top, mode=None, fault=True, power=None)
            observe([warning])
            ui.outlet_fault.assert_not_called()
            reading = observe([warning,bottom])
            self.assertEqual(reading['AC'], dict(power=0,dark=False))
            observe([dict(bottom,mode=None,fault=True,power=None)])
            ui.outlet_fault.assert_called_once()

    def test_scan_window_layout_groups_controls_and_moves_mqtt_button(self):
        with TemporaryDirectory() as tmp:
            ui = Harness(tmp)
            ui.connection_settings = Mock()
            root = tk.Tk()
            root.withdraw()
            try:
                win = tk.Toplevel(root)
                win.withdraw()
                ui.build_scan_window(win)
                win.update_idletasks()
                rows = win.pack_slaves()
                self.assertEqual(len(rows), 4)
                self.assertIs(rows[0], ui.scan_table)
                tools_row, pair_row, hint_label = rows[1], rows[2], rows[3]
                self.assertEqual(str(hint_label.cget('textvariable')), str(ui.scan_hint))
                pair_children = pair_row.pack_slaves()
                tools_children = tools_row.pack_slaves()
                pair_texts = [str(w.cget('text')) for w in pair_children if 'text' in w.keys()]
                tools_texts = [str(w.cget('text')) for w in tools_children if 'text' in w.keys()]
                self.assertFalse(any('刷新插座后选中一行' in t for t in pair_texts + tools_texts))
                self.assertIn(ui.pair_combo, pair_children)
                self.assertIn(ui.pair_button, pair_children)
                for button in ui.relay_buttons.values():
                    self.assertIn(button, pair_children)
                self.assertEqual(pair_texts, [
                    '要绑定的插座', '绑定所选串口', '上电', '重启（断电 10 秒）', '关闭插座',
                    '解除插座绑定', '相机设备定位',
                ])
                self.assertEqual(tools_texts, [
                    '刷新插座', '刷新串口', '高级设置…', 'MQTT 配置…',
                ])
                ui.pair_button.configure(text='确认本次绑定 F2C274 → COM10')
                win.update_idletasks()
                initial_width = int(win.geometry().split('x')[0])
                self.assertLessEqual(pair_row.winfo_reqwidth(), initial_width)
                self.assertLessEqual(tools_row.winfo_reqwidth(), initial_width)
            finally:
                root.destroy()

    def test_outlet_less_devices_assign_roles_and_camera_positions_without_forcing_outlet(self):
        class ScanHarness(OutletMixin, ScanMixin):
            def __init__(self, folder):
                self.outlet_path = Path(folder) / 'mqtt_outlet.json'
                self.outlet = Settings(True, 'broker')
                self.outlet_password = ''
                self.bindings = {DEVICE: dict(port='COM6', key='power_port', identity='id-ac', baud=9600, flow='none')}
                self.panel_locations = {}
                self.position_candidates = {}
                self.position_since = {}
                self.outlet_states = {DEVICE: 1}
                self.refreshed_outlets = {DEVICE}
                self.recoveries = {DEVICE: Recovery(confirmed_binding=True)}
                self.closing = False
                self.scanning = False
                self.off_failed = False
                self.run_finished = True
                self.worker = None
                self.events = queue.Queue()
                self.report_status = Mock()
                self.session_active = Mock(return_value=False)
                self.idle = Mock(return_value=True)
                self.refresh_run_buttons = Mock()
                self.connection_settings = Mock()
                self.outlet_settings = Mock()
                self.scan_roles = {}
                self.scan_known = {
                    'COM6': ('COM6', '7722电源', 'id-ac', dict(baud=9600, flow='none')),
                    'COM5': ('COM5', '7722电源', 'id-dc', dict(baud=9600, flow='none')),
                    'COM4': ('COM4', '采集设备', 'id-2700', dict(baud=9600, flow='none')),
                }

        with TemporaryDirectory() as tmp:
            root = tk.Tk()
            root.withdraw()
            try:
                ui = ScanHarness(tmp)
                ui.variables = {
                    'power_port': (tk.StringVar(root, 'COM6'), str),
                    'power_baud': (tk.StringVar(root, '9600'), int),
                    'heater_port': (tk.StringVar(root, ''), str),
                    'heater_baud': (tk.StringVar(root, '9600'), int),
                    'meter_port': (tk.StringVar(root, ''), str),
                    'meter_baud': (tk.StringVar(root, '9600'), int),
                    'meter_flow': (tk.StringVar(root, 'False'), bool),
                    'timeout': (tk.StringVar(root, '5.0'), float),
                }
                ui.scan_status = tk.StringVar(root, '')
                win = tk.Toplevel(root)
                win.withdraw()
                ui.build_scan_window(win)
                ui.render_scan_table()
                # Even with 1 outlet discovered, pair_device is NOT force-selected
                self.assertEqual(ui.pair_device.get(), '')
                self.assertEqual(ui.pair_combo.cget('values')[0], '')

                # Simulate lingering scan_target from earlier outlet power-on: assigning meter_port
                # or heater_port to unbound COM4/COM5 must NOT collide with or bind to F2C274!
                ui.scan_target = DEVICE
                ui.scan_table.selection_set('port-COM4')
                ui.apply_scan_selection('meter_port')
                self.assertEqual(ui.variables['meter_port'][0].get(), 'COM4')
                self.assertEqual(list(ui.bindings.keys()), [DEVICE])
                self.assertEqual(ui.bindings[DEVICE]['port'], 'COM6')

                ui.start_panel_job = Mock()
                ui.scan_table.selection_set('port-COM5')
                ui.apply_scan_selection('heater_port')
                self.assertIsNone(ui.scan_pending_bind)
                ui.start_panel_job.assert_called_once()
                ui.apply_scan_record('heater_port', ui.scan_known['COM5'])

                # Camera candidate & confirmed panel_locations work for outlet-less COM5 (DC)
                now = time.monotonic()
                dc_panel = dict(camera=0, box=[.2, .6, .6, .8], mode='DC', power=1.0, dark=False, fault=False)
                ui.outlet_camera(dict(monotonic=now, optical=dict(since=now, panels=[dc_panel])))
                self.assertTrue(same_location(ui.position_candidates['heater_port'], dc_panel))

                ui.save_outlet(ui.outlet, ui.bindings, {'heater_port': dict(port='COM5', location=region(dc_panel))})
                saved_raw = json.loads(ui.outlet_path.read_text(encoding='utf-8'))
                self.assertEqual(read_panel_locations(saved_raw, ui.bindings)['heater_port']['port'], 'COM5')
                ui.render_scan_table()
                self.assertIn('已确认', ui.scan_table.item('port-COM5', 'values')[-1])

                # Fault on outlet-less COM5 DC panel labels COM5 without triggering MQTT outlet_fault
                ui.outlet_fault = Mock()
                fault_dc = dict(dc_panel, mode=None, power=None, fault=True)
                optical = dict(since=now, panels=[fault_dc])
                ui.outlet_camera(dict(monotonic=now, optical=optical))
                ui.outlet_fault.assert_not_called()
                self.assertIn('COM5 · 加热 DC', optical['faults'][0])
            finally:
                root.destroy()

    def test_fault_prompt_dialog_when_auto_recovery_not_active(self):
        for outcome in ('confirm', 'dismiss', 'recovered', 'broker_lost'):
            with self.subTest(outcome=outcome), TemporaryDirectory() as tmp:
                ui = Harness(tmp)
                ui.outlet = Settings(host='192.168.137.1', enabled=False, managed=True)
                ui.session_active.return_value = True
                ui.scan_window = None
                ui.bindings[DEVICE] = dict(port='COM6', key='power_port', identity='power-A')
                ui.recoveries[DEVICE] = Recovery(confirmed_binding=False)
                ui.start_outlet_cycle = Mock()
                ui.broker_available = Mock(return_value=outcome != 'broker_lost')
                ui.broker_status = Mock(return_value='本机 MQTT 服务未启动')
                ui.after, ui.after_cancel = Mock(return_value='timer-1'), Mock()
                buttons = {}

                def make_button(_parent, text='', command=None, **_kwargs):
                    buttons[text] = command
                    return Mock()

                with (patch('ui.outlet.tk.Toplevel') as window, patch('ui.outlet.ttk.Frame'),
                      patch('ui.outlet.ttk.Label'), patch('ui.outlet.ttk.Button', side_effect=make_button),
                      patch('ui.outlet.tk.StringVar') as note):
                    ui.outlet_fault('COM6', '面板显示 Interface disconnected', 'camera')
                    ui.outlet_fault('COM6', 'drive通信调用超时：initialize', 'serial')
                    window.assert_called_once()
                    ui.start_outlet_cycle.assert_not_called()
                    self.assertTrue(ui.recoveries[DEVICE].prompting)
                    self.assertEqual(ui.recoveries[DEVICE].sources, {'camera', 'serial'})

                    if outcome == 'confirm':
                        buttons['重启对应设备（断电 10 秒）']()
                        ui.start_outlet_cycle.assert_called_once_with(DEVICE, 'COM6', '面板显示 Interface disconnected')
                        self.assertTrue(ui.recoveries[DEVICE].busy)
                        self.assertFalse(ui.recoveries[DEVICE].prompting)
                    elif outcome == 'dismiss':
                        buttons['暂不重启']()
                        ui.start_outlet_cycle.assert_not_called()
                        self.assertFalse(ui.recoveries[DEVICE].prompting)
                        ui.outlet_fault('COM6', '串口仍无响应', 'serial')
                        window.assert_called_once()
                    elif outcome == 'recovered':
                        ui.recoveries[DEVICE].sources.clear()
                        tick = ui.after.call_args.args[1]
                        tick()
                        ui.start_outlet_cycle.assert_not_called()
                        self.assertFalse(ui.recoveries[DEVICE].prompting)
                    elif outcome == 'broker_lost':
                        buttons['重启对应设备（断电 10 秒）']()
                        ui.start_outlet_cycle.assert_not_called()
                        self.assertTrue(ui.recoveries[DEVICE].prompting)
                        note.return_value.set.assert_called_with('本机 MQTT 服务未启动')

    def test_runtime_countdown_and_heater_interlock_with_camera_closed_loop(self):
        self.assertTrue(Settings().enabled)
        with TemporaryDirectory() as tmp:
            ui = Harness(tmp)
            ui.outlet = Settings(host='192.168.137.1', enabled=True, managed=True)
            ui.session_active.return_value = True
            ui.scan_window = None
            ui.bindings[DEVICE] = dict(port='COM6', key='power_port', identity='power-A')
            ui.recoveries[DEVICE] = Recovery(confirmed_binding=True)
            ui.heater_link = SimpleNamespace(get=lambda: True)
            ui.heater_busy = True
            ui.controls = SimpleNamespace(heater=threading.Event())
            ui.controls.heater.set()
            ui.camera_snapshot = dict(state='scanned', monotonic=100., optical=dict(DC=dict(power=1.0, dark=False)))
            ui.start_outlet_cycle = Mock()
            ui.broker_available = Mock(return_value=True)
            ui.after, ui.after_cancel = Mock(return_value='timer-1'), Mock()

            with (patch('ui.outlet.tk.Toplevel') as window, patch('ui.outlet.ttk.Frame'),
                  patch('ui.outlet.ttk.Label'), patch('ui.outlet.ttk.Button'),
                  patch('ui.outlet.tk.StringVar') as remaining, patch('ui.outlet.time.monotonic') as clock):
                clock.return_value = 100.
                ui.outlet_fault('COM6', 'drive通信调用超时：initialize', 'serial')
                window.assert_called_once()
                self.assertTrue(ui.recoveries[DEVICE].counting_down)
                tick = ui.after.call_args.args[1]

                # Countdown expires, but DC camera still shows 1.0 W -> AC cut blocked & heater stop requested
                clock.return_value = 105.
                tick()
                ui.start_outlet_cycle.assert_not_called()
                self.assertFalse(ui.controls.heater.is_set())
                self.assertIn('加热联动保护', remaining.return_value.set.call_args.args[0])

                # Camera confirms DC panel is now 0 W -> AC cut is released
                ui.camera_snapshot = dict(state='scanned', monotonic=106., optical=dict(DC=dict(power=0.0, dark=False)))
                clock.return_value = 106.
                tick()
                ui.start_outlet_cycle.assert_called_once_with(DEVICE, 'COM6', 'drive通信调用超时：initialize')
                self.assertFalse(ui.recoveries[DEVICE].counting_down)

    def test_camera_protection_triggers_auto_countdown_and_heater_interlock(self):
        with TemporaryDirectory() as tmp:
            ui = Harness(tmp)
            ui.outlet = Settings(host='192.168.137.1', enabled=True, managed=True)
            ui.session_active.return_value = True
            ui.scan_window = None
            loc = dict(camera=0, box=[0.1, 0.2, 0.6, 0.4])
            ui.bindings[DEVICE] = dict(port='COM6', key='power_port', identity='power-A', location=loc)
            ui.recoveries[DEVICE] = Recovery(confirmed_binding=True)
            ui.heater_link = SimpleNamespace(get=lambda: True)
            ui.heater_busy = True
            ui.controls = SimpleNamespace(heater=threading.Event())
            ui.controls.heater.set()
            ui.start_outlet_cycle = Mock()
            ui.broker_available = Mock(return_value=True)
            ui.after, ui.after_cancel = Mock(return_value='timer-1'), Mock()

            now = 100.0
            prot_panel = dict(camera=0, box=[0.1, 0.2, 0.6, 0.4], mode='PROTECTION:DA_OCOVP',
                              dark=False, fault=False, protection='DA_OCOVP', power=0.0)
            optical = dict(since=now, panels=[prot_panel])
            with (patch('ui.outlet.tk.Toplevel') as window, patch('ui.outlet.ttk.Frame'),
                  patch('ui.outlet.ttk.Label'), patch('ui.outlet.ttk.Button'),
                  patch('ui.outlet.tk.StringVar') as remaining, patch('ui.outlet.time.monotonic') as clock):
                clock.return_value = 100.0
                ui.outlet_camera(dict(monotonic=now, optical=optical))
                window.assert_called_once_with(ui)
                window.return_value.title.assert_called_with('电源硬件保护')
                self.assertTrue(ui.recoveries[DEVICE].counting_down)
                self.assertFalse(ui.recoveries[DEVICE].prompting)
                self.assertEqual(optical['AC'], dict(dark=False, power=0.0, protection='DA_OCOVP'))
                self.assertIn('DA_OCOVP', optical['faults'][0])
                tick = ui.after.call_args.args[1]

                # Countdown expires, but heater is still active without camera DC OFF -> waits and requests heater off.
                ui.camera_snapshot = dict(state='scanned', monotonic=105.0,
                                          optical=dict(AC=optical['AC'], DC=dict(power=1.2, dark=False)))
                clock.return_value = 105.0
                tick()
                ui.start_outlet_cycle.assert_not_called()
                self.assertFalse(ui.controls.heater.is_set())
                self.assertIn('加热联动保护', remaining.return_value.set.call_args.args[0])

                # Camera confirms DC is off -> AC outlet cycle is triggered.
                ui.camera_snapshot = dict(state='scanned', monotonic=106.0,
                                          optical=dict(AC=optical['AC'], DC=dict(power=0.0, dark=False)))
                clock.return_value = 106.0
                tick()
                ui.start_outlet_cycle.assert_called_once()
                self.assertEqual(ui.start_outlet_cycle.call_args.args[:2], (DEVICE, 'COM6'))
                self.assertIn('DA_OCOVP', ui.start_outlet_cycle.call_args.args[2])
                self.assertFalse(ui.recoveries[DEVICE].counting_down)

    def test_camera_protection_falls_back_to_manual_prompt_when_unconfirmed(self):
        with TemporaryDirectory() as tmp:
            ui = Harness(tmp)
            ui.outlet = Settings(host='192.168.137.1', enabled=True, managed=True)
            ui.session_active.return_value = True
            ui.scan_window = None
            loc = dict(camera=0, box=[0.1, 0.2, 0.6, 0.4])
            ui.bindings[DEVICE] = dict(port='COM6', key='power_port', identity='power-A', location=loc)
            ui.recoveries[DEVICE] = Recovery(confirmed_binding=False)
            ui.configuration_countdown = Mock()
            ui.start_outlet_cycle = Mock()
            ui.after, ui.after_cancel = Mock(return_value='timer-1'), Mock()

            now = time.monotonic()
            prot_panel = dict(camera=0, box=[0.1, 0.2, 0.6, 0.4], mode='PROTECTION:DA_OCOVP',
                              dark=False, fault=False, protection='DA_OCOVP', power=0.0)
            optical = dict(since=now, panels=[prot_panel])
            with (patch('ui.outlet.tk.Toplevel') as window, patch('ui.outlet.ttk.Frame'),
                  patch('ui.outlet.ttk.Label'), patch('ui.outlet.ttk.Button'),
                  patch('ui.outlet.tk.StringVar')):
                ui.outlet_camera(dict(monotonic=now, optical=optical))
                window.assert_called_once_with(ui)
                window.return_value.title.assert_called_with('电源硬件保护')
                ui.configuration_countdown.assert_not_called()
                ui.start_outlet_cycle.assert_not_called()
                self.assertTrue(ui.recoveries[DEVICE].prompting)





