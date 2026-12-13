"""WPS2 v3 single-device MQTT control. All calls run outside the Tk thread."""
import json
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from communication.outlet_neighbors import hotspot_devices


DEVICE = 'F2C274'
def device_topics(device):
    if not isinstance(device, str) or not re.fullmatch(r'[0-9A-Fa-f]{6}', device):
        raise ValueError('WPS2 Device ID 应为六位十六进制数')
    return tuple(f'v3/{direction}/HA/WPS2/{device}' for direction in ('pub', 'sub'))


TOPICS = device_topics(DEVICE)


def device_status(message):
    try:
        status = json.loads(message.payload)['status']
        device, power = status['device_id'], status['power1']
        if message.topic in device_topics(device) and type(power) is int and power in (0, 1):
            return device, power
    except (TypeError, ValueError, KeyError):
        pass


@dataclass(frozen=True)
class Settings:
    enabled: bool = True
    host: str = ''
    port: int = 1883
    username: str = ''
    managed: bool = False
    configuration_recovery: bool = True

    def validate(self):
        if not self.host or '://' in self.host or not 1 <= self.port <= 65535:
            raise ValueError('请填写 MQTT 服务器主机名或 IP 和有效端口。')


class Wps2:
    def __init__(self, settings, password='', device=DEVICE):
        from paho.mqtt import client as mqtt
        settings.validate()
        self.settings = settings
        self.device = device
        self.topics = device_topics(device)
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, reconnect_on_failure=False)
        self.client.connect_timeout = 4
        if settings.username:
            self.client.username_pw_set(settings.username, password)
        self.connected = self.subscribed = False
        self.reply = self.error = self.command_topic = self.response_topic = None
        self.client.on_connect = self.on_connect
        self.client.on_subscribe = self.on_subscribe
        self.client.on_message = self.on_message

    def on_connect(self, client, userdata, flags, reason, properties):
        if reason.is_failure:
            self.error = str(reason)
        else:
            self.connected = True

    def on_subscribe(self, client, userdata, mid, reasons, properties):
        if any(r.is_failure for r in reasons):
            self.error = '服务器拒绝订阅设备主题'
        else:
            self.subscribed = True

    def on_message(self, client, userdata, message):
        if message.retain or message.topic != self.response_topic:
            return
        reading = device_status(message)
        if reading and reading[0] == self.device:
            self.reply = reading[1]

    def wait(self, done, timeout=4):
        deadline = time.monotonic() + timeout
        while not done():
            if self.error:
                raise ConnectionError(self.error)
            if time.monotonic() >= deadline:
                raise TimeoutError('等待 MQTT 设备响应超时')
            if self.client.loop(timeout=.15) != 0:
                raise ConnectionError('MQTT 连接已中断')

    def send(self, payload):
        # No retained or queued commands for an offline relay.
        result = self.client.publish(self.command_topic, json.dumps(payload), qos=0, retain=False)
        if result.rc:
            raise ConnectionError('MQTT 指令发送失败')
        self.wait(result.is_published)

    def status(self):
        self.reply = None
        self.send({'status': {}})
        self.wait(lambda: self.reply is not None)
        return self.reply

    def subscribe(self, topics):
        self.client.connect(self.settings.host, self.settings.port, keepalive=30)
        self.wait(lambda: self.connected)
        rc, _ = self.client.subscribe([(topic, 0) for topic in topics])
        if rc:
            raise ConnectionError('订阅设备主题失败')
        self.wait(lambda: self.subscribed)

    def open(self):
        self.subscribe(self.topics)
        # Verify the direction and identity with a read-only exchange on every connection.
        for command, response in (self.topics, self.topics[::-1]):
            self.command_topic, self.response_topic = command, response
            try:
                return self.status()
            except TimeoutError:
                continue
        raise TimeoutError(f'两条设备专属主题上均未收到 {self.device} 的状态，请检查插座 MQTT 配置')

    def switch(self, value):
        self.send({'power1': value})
        for _ in range(5):
            if self.status() == value:
                return
            time.sleep(.2)
        raise RuntimeError('插座继电器回读未达到请求状态')


@contextmanager
def connection(settings, password, device=DEVICE):
    plug = Wps2(settings, password, device)
    try:
        yield plug, plug.open()
    finally:
        plug.client.disconnect()


def discover(settings, password, known=(), duration=4):
    """Solicit read-only status on the WPS2 group and listen for per-device replies."""
    plug = Wps2(settings, password)
    nearby = hotspot_devices(settings.host) if settings.managed else set()
    found = dict.fromkeys(nearby)
    def receive(client, userdata, message):
        reading = device_status(message)
        if reading:
            device, power = reading
            if message.retain:
                found.setdefault(device, None)
            else:
                found[device] = power
    plug.client.on_message = receive
    try:
        topics = [f'v3/{direction}/HA/WPS2' for direction in ('pub', 'sub')]
        plug.subscribe([topic + '/+' for topic in topics])
        deadline = time.monotonic() + duration
        while True:
            for suffix in ('all', *sorted(set(known) | nearby)):
                for prefix in topics:
                    plug.command_topic = prefix + '/' + suffix
                    plug.send({'status': {}})
            until = min(deadline, time.monotonic()+2)
            plug.wait(lambda: time.monotonic() >= until, 3)
            if time.monotonic() >= deadline:
                break
        return found
    finally:
        plug.client.disconnect()


def wait_for_outlets(settings, password, devices, stop, report):
    """Keep listening for late replies while the configuration window is open."""
    pending = set(devices)
    def receive(client, userdata, message):
        reading = device_status(message)
        if not stop.is_set() and not message.retain and reading and reading[0] in pending:
            pending.remove(reading[0])
            report(*reading)

    while pending and not stop.is_set():
        plug = Wps2(settings, password)
        plug.client.on_message = receive
        try:
            plug.subscribe([topic for device in pending for topic in device_topics(device)])
            while pending and not stop.is_set():
                for device in sorted(pending):
                    for topic in device_topics(device):
                        plug.command_topic = topic
                        plug.send({'status': {}})
                until = time.monotonic() + 5
                plug.wait(lambda: not pending or stop.is_set() or time.monotonic() >= until, 6)
        except (OSError, ValueError):
            stop.wait(5)
        finally:
            plug.client.disconnect()


def power_cycle(connect, report, sleep=time.sleep):
    off_attempted = False
    off_error = None
    try:
        with connect() as (plug, initial):
            if initial == 0:
                raise RuntimeError('插座原先已断电，保持关闭')
            off_attempted = True
            try:
                plug.switch(0)
            except Exception as exc:
                off_error = exc
            report('插座断电已确认，等待 10 秒' if off_error is None else '断电回读失败，等待 10 秒后检查并恢复原供电')
            sleep(10)
            plug.switch(1)
    except Exception:
        if not off_attempted:
            raise
        # Once OFF was sent, retry restoration on fresh connections, never another OFF.
        for attempt in range(3):
            try:
                with connect() as (plug, state):
                    if state == 0:
                        plug.switch(1)
                break
            except Exception as exc:
                if attempt == 2:
                    raise RuntimeError(f'插座恢复供电未确认，请检查现场。{exc}') from exc
                sleep(2)
    if off_error:
        report(f'插座已确认供电，本次断电回读未确认。{off_error}')
