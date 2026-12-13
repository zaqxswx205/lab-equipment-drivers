"""Regression tests for WPS2 discovery. No physical outlets or serial ports."""
import json
import queue
import socket
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from paho.mqtt import client as mqtt

from communication.local_broker import LocalBroker, USERNAME
from communication.mqtt_outlet import Settings, Wps2, device_topics, discover, watch_outlets
from ui.outlet import OutletMixin
from ui.outlet_binding import BindingMixin


DEVICE = 'ABC123'
TOPICS = device_topics(DEVICE)


def status(power=1, retained=False, topic=TOPICS[1]):
    body = json.dumps({'status': {'device_id': DEVICE, 'power1': power}})
    return SimpleNamespace(payload=body.encode(), topic=topic, retain=retained)


class WatchTests(unittest.TestCase):
    def test_silent_binding_remains_a_candidate(self):
        with patch('communication.mqtt_outlet.Wps2'):
            found = discover(Settings(host='broker'), '', [DEVICE], duration=0)
        self.assertEqual(found, {DEVICE: None})

    def test_lost_first_status_retries_only_query(self):
        plug = Wps2(Settings(host='broker'), device=DEVICE)
        plug.response_topic = TOPICS[1]
        plug.send = Mock()
        plug.wait = Mock(side_effect=[TimeoutError(), None])
        def send(payload):
            if plug.send.call_count == 2:
                plug.on_message(None, None, status(0))
        plug.send.side_effect = send
        self.assertEqual(plug.status(), 0)
        self.assertEqual([c.args[0] for c in plug.send.call_args_list], [{'status': {}}] * 2)

    def test_empty_first_round_disconnect_reconnect_and_stale(self):
        stop = threading.Event()
        reports, errors = [], []
        first, second = Mock(), Mock()
        first.wait.side_effect = ConnectionError('lost')
        clock = [10.]
        rounds = []
        def pump(*args):
            rounds.append(clock[0])
            if len(rounds) == 1:
                receive = second.client.on_message
                receive(None, None, status(retained=True))
                receive(None, None, status(topic=device_topics('222222')[0]))
                self.assertEqual(reports, [])
                receive(None, None, status(0))
                clock[0] += 16
            else:
                stop.set()
        second.wait.side_effect = pump
        with (patch('communication.mqtt_outlet.Wps2', side_effect=[first, second]),
              patch('communication.mqtt_outlet.time.monotonic', side_effect=lambda: clock[0]),
              patch.object(stop, 'wait', return_value=False)):
            watch_outlets(Settings(host='broker'), '', [], stop,
                          lambda *args: reports.append(args), lambda err, ids: errors.append(err))
        self.assertEqual(reports, [(DEVICE, 0), (DEVICE, None)])
        self.assertEqual(errors, ['', 'lost', '', ''])
        for plug in (first, second):
            plug.client.disconnect.assert_called_once()
            self.assertTrue(all(c.args[0] == {'status': {}} for c in plug.send.call_args_list))

    def test_real_loopback_late_unbound_plug_ignores_broadcast_and_first_query(self):
        host = '127.0.0.1'
        with socket.socket() as free:
            free.bind((host, 0))
            port = free.getsockname()[1]
        settings = Settings(host=host, port=port, username=USERNAME, managed=True)
        with ExitStack() as cleanup:
            password = 'loopback-test-only'
            broker = LocalBroker(host, port, password)
            cleanup.callback(broker.close)
            ready, stop = threading.Event(), threading.Event()
            replies, commands = queue.Queue(), []
            worker = threading.Thread(target=watch_outlets, daemon=True,
                args=(settings, password, [], stop, lambda *r: replies.put(r),
                      lambda error, online: ready.set() if not error else None, broker),
                kwargs={'interval': .25})
            worker.start()
            cleanup.callback(worker.join, 3)
            cleanup.callback(stop.set)
            self.assertTrue(ready.wait(4))
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id='WPS2_' + DEVICE)
            client.username_pw_set(USERNAME, password)
            client.on_connect = lambda c, *args: c.subscribe(TOPICS[0])
            def respond(c, userdata, message):
                commands.append(json.loads(message.payload))
                if len(commands) == 2:
                    c.publish(TOPICS[1], status().payload)
            client.on_message = respond
            client.connect(host, port)
            client.loop_start()
            cleanup.callback(client.loop_stop)
            cleanup.callback(client.disconnect)
            self.assertEqual(replies.get(timeout=4), (DEVICE, None))
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                if replies.get(timeout=2) == (DEVICE, 1):
                    break
            else:
                self.fail('No live reply')
            stop.set()
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertGreaterEqual(len(commands), 2)
            self.assertTrue(all(cmd == {'status': {}} for cmd in commands))

    def test_refresh_replaces_watch_and_keeps_serial_scan_independent(self):
        class UI(OutletMixin, BindingMixin):
            pass
        ui = UI()
        ui.outlet = Settings(host='broker')
        ui.outlet_password, ui.local_broker = '', None
        ui.bindings, ui.outlet_states = {DEVICE: dict(port='COM6')}, {}
        ui.events = queue.Queue()
        ui.refreshed_outlets = set()
        ui.recoveries = {}
        ui.scan_window, ui.scan_mqtt_hint = Mock(), Mock()
        ui.relay_controls_available = Mock(return_value=True)
        ui.render_scan_table, ui.start_serial_scan, ui.update_bind_button = Mock(), Mock(), Mock()
        ui.closing = False
        ui.auto_serial_after_outlet = True
        with patch('ui.outlet_binding.threading.Thread') as worker:
            ui.scan_outlets()
            old = ui.outlet_watch
            args = worker.call_args.kwargs['args']
            self.assertEqual(args[2], (DEVICE,))
            ui.start_serial_scan.assert_called_once()
            ui.scan_outlets()
            self.assertTrue(old.is_set())
            args[4](DEVICE, 1)
            ui.outlet_event(*ui.events.get_nowait())
            self.assertFalse(ui.refreshed_outlets)
            new_args = worker.call_args.kwargs['args']
            new_args[4](DEVICE, 1)
            ui.outlet_event(*ui.events.get_nowait())
            self.assertEqual(ui.refreshed_outlets, {DEVICE})
            ui.stop_outlet_watch()
            self.assertTrue(new_args[3].is_set())

    def test_binding_requires_live_power_and_identified_port_after_refresh(self):
        class UI(OutletMixin, BindingMixin):
            pass
        with TemporaryDirectory() as tmp:
            ui = UI()
            ui.outlet_path = Path(tmp) / 'settings.json'
            ui.outlet = Settings(host='broker')
            ui.outlet_watch = threading.Event()
            ui.outlet_states, ui.bindings, ui.recoveries = {}, {}, {}
            ui.refreshed_outlets = set()
            ui.position_candidates, ui.position_since = {}, {}
            ui.scan_window = ui.scan_table = Mock()
            ui.scan_table.selection.return_value = ('port-COM7',)
            ui.scan_results = {'port-COM7': ('COM7', '7722电源', 'id-7', dict(baud=9600, flow='none'))}
            ui.pair_device, ui.pair_button = Mock(), Mock()
            ui.pair_device.get.return_value = DEVICE
            ui.relay_buttons = {}
            ui.session_active = Mock(return_value=False)
            ui.closing = ui.scanning = ui.off_failed = False
            ui.set_scan_hint = ui.render_scan_table = Mock()
            def report(power):
                ui.outlet_event('outlet_late_status', (ui.outlet_watch, DEVICE, power))
                return ui.pair_button.configure.call_args.kwargs['state']
            self.assertEqual(report(0), 'disabled')
            self.assertEqual(report(1), 'normal')
            self.assertEqual(report(None), 'disabled')
            ui.bind_selected_port()
            self.assertEqual(ui.bindings, {})
            self.assertEqual(report(1), 'normal')
            ui.bind_selected_port()
            self.assertTrue(ui.recoveries[DEVICE].confirmed_binding)
            self.assertEqual(ui.bindings[DEVICE]['port'], 'COM7')
            self.assertEqual(report(0), 'disabled')
            self.assertFalse(ui.recoveries[DEVICE].confirmed_binding)
