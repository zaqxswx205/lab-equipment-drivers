"""Keep the application's MQTT listener alive between GUI sessions."""
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

from filelock import FileLock, Timeout

from communication.local_broker import LocalBroker, local_addresses


class BrokerService:
    def __init__(self, host, port, key_path):
        self.endpoint = host, port
        self.key_path = Path(key_path).resolve()
        self.directory = self.key_path.parent / '.mqtt-services' / f'{socket.inet_ntoa(socket.inet_aton(host))}_{port}'
        self.directory.mkdir(parents=True, exist_ok=True)
        self.status_file = self.directory / 'status.json'
        self.lock = FileLock(str(self.directory / 'running.lock'), timeout=0)
        self.instance = None
        self.started_here = False

    def status(self):
        try:
            return json.loads(self.status_file.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}

    def occupied(self):
        try:
            with self.lock:
                return False
        except Timeout:
            return True

    def is_running(self):
        return self.occupied() and self.status().get('instance') == self.instance

    @property
    def connected_clients(self):
        return self.status().get('clients', ())

    @classmethod
    def start(cls, host, port, key_path):
        if host not in local_addresses() or not 1 <= port <= 65535:
            raise ValueError('请选择本机已连接的网卡地址和有效端口')
        service = cls(host, port, key_path)
        with FileLock(str(service.directory / 'startup.lock'), timeout=12):
            if service.occupied():
                service.instance = service.status().get('instance')
                if service.instance and not service.status().get('error'):
                    return service
                raise OSError('本机 MQTT 后台服务仍在启动，请稍后重试')
            with socket.socket() as probe:
                probe.settimeout(.4)
                if probe.connect_ex(service.endpoint) == 0:
                    raise OSError('该端口已由其他程序监听；如旧版软件仍在运行，请在实验结束后退出旧版')
            service.instance = uuid.uuid4().hex
            service.status_file.unlink(missing_ok=True)
            command = [sys.executable, '-m', 'communication.broker_service', host, str(port),
                       str(service.key_path), service.instance]
            process = subprocess.Popen(command, cwd=Path(__file__).resolve().parents[1],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
                                       start_new_session=os.name != 'nt')
            deadline = time.monotonic()+10
            while time.monotonic() < deadline:
                status = service.status()
                if status.get('instance') == service.instance:
                    if status.get('error'):
                        raise OSError(status['error'])
                    if service.occupied():
                        service.started_here = True
                        return service
                if process.poll() is not None:
                    raise OSError('本机 MQTT 后台进程启动失败，请检查 Python 环境与端口')
                time.sleep(.1)
            service.stop_file.touch()
            raise OSError('启动本机 MQTT 后台进程超时')

    @property
    def stop_file(self):
        return self.directory / (self.instance+'.stop')

    def close(self):
        """Stop this instance only when the user changes the MQTT configuration."""
        if self.is_running():
            self.stop_file.touch()
            deadline = time.monotonic()+6
            while self.is_running() and time.monotonic() < deadline:
                time.sleep(.1)
            if self.is_running():
                raise OSError('MQTT 后台服务尚未停止')

    def publish_status(self, **values):
        temp = self.directory / (self.instance+'.tmp')
        temp.write_text(json.dumps(dict(instance=self.instance, **values)), encoding='utf-8')
        temp.replace(self.status_file)

    def serve(self):
        with self.lock:
            try:
                password = self.key_path.read_text(encoding='ascii').strip()
                broker = LocalBroker(*self.endpoint, password)
                try:
                    previous = None
                    while broker.thread.is_alive() and not self.stop_file.exists():
                        clients = sorted(c for c in broker.connected_clients if c.startswith('WPS2_'))
                        if clients != previous:
                            try:
                                self.publish_status(clients=clients)
                                previous = clients
                            except PermissionError:
                                # A Windows reader may briefly prevent atomic replacement.
                                pass
                        time.sleep(.2)
                finally:
                    broker.close()
            except Exception as exc:
                self.publish_status(error=str(exc))
                raise
            finally:
                self.stop_file.unlink(missing_ok=True)


if __name__ == '__main__':
    host, port, key_path, instance = sys.argv[1:]
    service = BrokerService(host, int(port), key_path)
    service.instance = instance
    service.serve()
