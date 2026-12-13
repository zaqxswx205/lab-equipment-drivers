"""An application-owned MQTT 3.1.1 broker on the selected lab interface."""
import asyncio
import ipaddress
import os
from pathlib import Path
import secrets
import socket
import tempfile
import threading


USERNAME = 'wps2'


def local_addresses():
    try:
        import psutil
        addresses = [i.address for adapter in psutil.net_if_addrs().values()
                     for i in adapter if i.family == socket.AF_INET]
    except (ImportError, OSError):
        try:
            addresses = socket.gethostbyname_ex(socket.gethostname())[2]
        except OSError:
            addresses = []
    usable = {ip for ip in addresses if not ipaddress.ip_address(ip).is_link_local
              and not ipaddress.ip_address(ip).is_loopback and ip != '0.0.0.0'}
    return sorted(usable, key=lambda ip: (ip != '192.168.137.1', not ipaddress.ip_address(ip).is_private, ip)) + ['127.0.0.1']


def installation_password(path):
    """Publish the complete credential atomically, including on concurrent launches."""
    path = Path(path)
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.mqtt-key-', delete=False) as f:
            temp = Path(f.name)
            f.write(secrets.token_urlsafe(18).encode('ascii'))
        try:
            try:
                os.link(temp, path)
            except FileExistsError:
                pass
        finally:
            temp.unlink()
    value = path.read_text(encoding='ascii').strip()
    if len(value) < 16:
        raise ValueError('本机 MQTT 凭据文件不完整，请检查 ' + path.name)
    return value


class LocalBroker:
    def __init__(self, host, port, password):
        if host not in local_addresses() or not 1 <= port <= 65535:
            raise ValueError('请选择本机已连接的网卡地址和有效端口')
        self.endpoint = (host, port)
        self.ready = threading.Event()
        self.stop_requested = threading.Event()
        self.error = ''
        self.connected_clients = frozenset()
        self.thread = threading.Thread(target=self._run, args=(password,), name='wps2-mqtt-broker', daemon=True)
        self.thread.start()
        if not self.ready.wait(8):
            self.stop_requested.set()
            raise OSError('启动本机 MQTT 服务超时')
        if self.error:
            raise OSError(self.error)

    def _run(self, password):
        try:
            asyncio.run(self._serve(password))
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__
        finally:
            self.ready.set()

    async def _serve(self, password):
        from amqtt.broker import Broker
        from argon2 import PasswordHasher
        host, port = self.endpoint
        with tempfile.TemporaryDirectory(prefix='wps2-broker-') as folder:
            accounts = Path(folder)/'users'
            accounts.write_text(USERNAME + ':' + PasswordHasher().hash(password) + '\n', encoding='utf-8')
            broker = Broker({'listeners': {'default': {'type': 'tcp', 'bind': f'{host}:{port}'}},
                             'plugins': {'amqtt.plugins.authentication.FileAuthPlugin': {'password_file': str(accounts)}}})
            if self.stop_requested.is_set():
                return
            await broker.start()
            self.ready.set()
            try:
                while not self.stop_requested.is_set():
                    self.connected_clients = frozenset(client for client, (session, _) in broker.sessions.items()
                                                       if session.transitions.state == 'connected')
                    await asyncio.sleep(.1)
            finally:
                self.connected_clients = frozenset()
                await broker.shutdown()

    def close(self):
        self.stop_requested.set()
        self.thread.join(timeout=5)
