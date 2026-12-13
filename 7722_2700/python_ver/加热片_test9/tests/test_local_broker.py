import json
import queue
import socket
import subprocess
import sys
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread

from paho.mqtt import client as mqtt

from communication.local_broker import LocalBroker, USERNAME, installation_password
from communication.broker_service import BrokerService
from communication.mqtt_outlet import Settings, connection, device_topics, discover, wait_for_outlets


class LocalBrokerTests(unittest.TestCase):
    def test_service_survives_launcher_exit_and_reuses_the_device_connection(self):
        with TemporaryDirectory() as tmp, ExitStack() as cleanup:
            key = Path(tmp)/'key'
            password = installation_password(key)
            host = '127.0.0.1'
            with socket.socket() as free:
                free.bind((host, 0))
                port = free.getsockname()[1]
            script = ('from communication.broker_service import BrokerService\n'
                      'import sys\n'
                      'service = BrokerService.start(sys.argv[1], int(sys.argv[2]), sys.argv[3])\n'
                      'print(service.instance, flush=True)\n'
                      'sys.stdin.readline()')
            with subprocess.Popen([sys.executable, '-c', script, host, str(port), str(key)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as launcher:
                first = launcher.stdout.readline().strip()
                try:
                    self.assertTrue(first)
                    handle = BrokerService(host, port, key)
                    handle.instance = first
                    cleanup.callback(handle.close)
                    device = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id='WPS2_FFFFFF',
                                         reconnect_on_failure=False)
                    device.username_pw_set(USERNAME, password)
                    device.connect(host, port)
                    device.loop_start()
                    cleanup.callback(device.loop_stop)
                    cleanup.callback(device.disconnect)
                    deadline = time.monotonic()+3
                    while 'WPS2_FFFFFF' not in handle.connected_clients and time.monotonic() < deadline:
                        time.sleep(.05)
                    self.assertIn('WPS2_FFFFFF', handle.connected_clients)
                finally:
                    launcher.communicate('\n', timeout=5)
            reopened = BrokerService.start(host, port, key)
            cleanup.callback(reopened.close)
            self.assertEqual(first, reopened.instance)
            self.assertTrue(device.is_connected())
            self.assertIn('WPS2_FFFFFF', reopened.connected_clients)
            reopened.close()
            self.assertFalse(handle.is_running())
            with self.assertRaises(OSError):
                socket.create_connection((host, port), timeout=.5)

    def test_three_plugs_on_application_broker_and_port_release(self):
        ids = ('A00001', 'A00002', 'A00003')
        states = dict.fromkeys(ids, 0)
        commands = queue.Queue()
        with TemporaryDirectory() as tmp, ExitStack() as cleanup:
            path = Path(tmp)/'key'
            password = installation_password(path)
            self.assertEqual(password, installation_password(path))
            with socket.socket() as free:
                free.bind(('127.0.0.1', 0))
                port = free.getsockname()[1]
            config = Settings(host='127.0.0.1', port=port, username=USERNAME, managed=True)
            broker = LocalBroker(config.host, port, password)
            cleanup.callback(broker.close)
            for device in ids:
                client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id='test-'+device)
                command, response = device_topics(device)
                subscribed = Event()
                client.username_pw_set(USERNAME, password)
                def on_connect(c, userdata, flags, reason, props, topic=command):
                    c.subscribe([(topic, 0), ('v3/pub/HA/WPS2/all', 0)])
                def on_message(c, userdata, msg, d=device, topic=response):
                    payload = json.loads(msg.payload)
                    if 'power1' in payload:
                        states[d] = payload['power1']
                        commands.put(d)
                    elif 'status' in payload:
                        c.publish(topic, json.dumps({'status': {'device_id': d, 'power1': states[d]}}))
                client.on_connect = on_connect
                client.on_message = on_message
                client.on_subscribe = lambda *_, event=subscribed: event.set()
                client.connect(config.host, port)
                client.loop_start()
                cleanup.callback(client.loop_stop)
                cleanup.callback(client.disconnect)
                self.assertTrue(subscribed.wait(3))
            self.assertEqual(discover(config, password, duration=.5), states)
            self.assertIn('test-'+ids[0], broker.connected_clients)
            late = 'A00004'
            reports = queue.Queue()
            stop = Event()
            watcher = Thread(target=wait_for_outlets, args=(config, password, [late], stop,
                             lambda device, power: reports.put((device, power))), daemon=True)
            topic = device_topics(late)[1]
            def publish_status(power, retained):
                payload = json.dumps({'status': {'device_id': late, 'power1': power}})
                client.publish(topic, payload, qos=1, retain=retained).wait_for_publish(timeout=2)
            publish_status(0, True)
            watcher.start()
            cleanup.callback(stop.set)
            with self.assertRaises(queue.Empty):
                reports.get(timeout=.6)
            publish_status(1, False)
            self.assertEqual(reports.get(timeout=3), (late, 1))
            watcher.join(timeout=2)
            self.assertFalse(watcher.is_alive())
            self.assertTrue(commands.empty())
            with connection(config, password, ids[1]) as (plug, state):
                self.assertEqual(state, 0)
                plug.switch(1)
            self.assertEqual(commands.get(timeout=1), ids[1])
            self.assertTrue(commands.empty())
            self.assertEqual(list(states.values()), [0, 1, 0])
            with self.assertRaises((OSError, TimeoutError)):
                discover(config, 'incorrect-password', duration=.1)
        with self.assertRaises(OSError):
            socket.create_connection(('127.0.0.1', port), timeout=.5)
        again = LocalBroker('127.0.0.1', port, password)
        again.close()
