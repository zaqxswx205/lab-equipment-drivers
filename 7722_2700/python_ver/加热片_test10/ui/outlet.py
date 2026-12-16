"""MQTT broker settings, physical bindings and independent per-outlet recovery."""
from __future__ import annotations
import json
import math
import os
import threading
import time
import tkinter as tk
from dataclasses import asdict, dataclass, field, replace
from tkinter import ttk

from camera_monitor.locations import same_location
from communication.identity_probe import probe_identity
from communication.local_broker import USERNAME, installation_password, local_addresses
from communication.broker_service import BrokerService
from communication.mqtt_outlet import DEVICE, Settings, broker_devices, connection, device_topics, discover, power_cycle
from model.config import Config
from ui.constants import BASE

ROLES = {'power_port': '交流驱动 AC', 'heater_port': '加热 DC', 'meter_port': '2700 采集'}
MODES = {'power_port': 'AC', 'heater_port': 'DC'}


@dataclass
class IdleCheck:
    """Pending UI work belongs to one read-only port check only."""
    device: str
    port: str
    save_cfg: Config | None = None
    start: tuple | None = None
    open_devices: bool = False


@dataclass
class Recovery:
    confirmed_binding: bool = False
    expected_relay: int | None = None
    busy: bool = False
    counting_down: bool = False
    prompting: bool = False
    sources: set = field(default_factory=set)
    probe: dict | None = None
    normal_since: float | None = None
    check_at: float = 0
    misses: int = 0


def read_bindings(saved):
    raw = saved['settings'].copy()
    port, panel = raw.pop('serial_port', '').upper(), raw.pop('panel', '')
    if 'managed' not in raw:
        raw['managed'] = not raw.get('host')
    settings = Settings(**raw)
    bindings = saved.get('bindings', {}).copy()
    if 'bindings' not in saved and port:
        bindings[DEVICE] = dict(saved.get('assignments', {}).get(port, {}), port=port, panel=panel)
    used_ports, used_roles, identities, locations = set(), set(), set(), []
    for device, row in bindings.items():
        device_topics(device)
        port, key, identity = row['port'].upper(), row.get('key'), row.get('identity')
        if not port or port in used_ports or key and (key not in ROLES or key in used_roles) or identity and identity in identities:
            raise ValueError('插座绑定有重复的串口、用途或设备身份')
        if key and (not identity or int(row.get('baud', 0)) <= 0):
            raise ValueError('设备身份或波特率不完整')
        loc = row.get('location')
        if loc and (len(loc['box']) != 4 or any(same_location(loc, other) for other in locations)):
            raise ValueError('面板位置无效或重复')
        row['port'] = port
        used_ports.add(port)
        used_roles.add(key)
        identities.add(identity)
        locations.append(loc)
    return settings, bindings


def read_panel_locations(saved, bindings=None):
    bindings = bindings or {}
    bound_ports = {row['port'].upper() for row in bindings.values() if row.get('port')}
    bound_roles = {row.get('key') for row in bindings.values() if row.get('key')}
    locations = [row['location'] for row in bindings.values() if row.get('location')]
    result = {}
    for key, entry in (saved.get('panel_locations') or {}).items():
        if key not in MODES or key in bound_roles or not isinstance(entry, dict):
            continue
        port = str(entry.get('port', '')).strip().upper()
        loc = entry.get('location')
        if not port or port in bound_ports or not isinstance(loc, dict) or len(loc.get('box', ())) != 4:
            continue
        if any(same_location(loc, other) for other in locations):
            continue
        result[key] = dict(port=port, location=loc)
        locations.append(loc)
    return result


class OutletMixin:
    idle_check = None

    def init_outlet(self, start_mqtt=True):
        self.local_broker = None
        self.broker_error = ''
        self.outlet = Settings(managed=True)
        self.outlet_path = getattr(self, 'outlet_home', BASE) / 'mqtt_outlet.json'
        self.outlet_password = os.getenv('WPS2_MQTT_PASSWORD', '')
        self.bindings = {}
        self.panel_locations = {}
        self.recoveries = {}
        self.outlet_states = {}
        self.refreshed_outlets = set()
        self.outlet_watch = None
        self.position_candidates = {}
        self.position_since = {}
        if self.outlet_path.exists():
            try:
                saved = json.loads(self.outlet_path.read_text(encoding='utf-8-sig'))
                self.outlet, self.bindings = read_bindings(saved)
                self.panel_locations = read_panel_locations(saved, self.bindings)
                for row in self.bindings.values():
                    if row.get('key'):
                        self.apply_scan_record(row['key'], (row['port'], '', row['identity'],
                                               dict(baud=row['baud'], flow=row.get('flow', 'none'))))
            except (OSError, KeyError, TypeError, ValueError) as exc:
                self.outlet, self.bindings, self.panel_locations = Settings(managed=True), {}, {}
                self.report_status('插座配置读取失败：' + str(exc), 'error', source='outlet')
        if self.outlet.managed:
            self.outlet = replace(self.outlet, host=self.outlet.host or local_addresses()[0], username=USERNAME)
            if start_mqtt:
                try:
                    self.outlet_password = self.local_password()
                    self.local_broker = BrokerService.start(self.outlet.host, self.outlet.port,
                                                          self.outlet_path.with_name('.mqtt_broker_key'))
                except (OSError, ValueError) as exc:
                    self.broker_error = str(exc)
                    self.report_status(self.broker_status(), 'error', source='outlet')

    def local_password(self):
        return installation_password(self.outlet_path.with_name('.mqtt_broker_key'))

    def broker_available(self):
        if not self.outlet.managed:
            return True
        broker = self.local_broker
        return bool(broker and broker.endpoint == (self.outlet.host, self.outlet.port) and broker.is_running())

    def broker_status(self):
        if not self.outlet.managed:
            return f'外部 MQTT 服务器 {self.outlet.host}:{self.outlet.port}'
        if self.broker_available():
            if self.outlet.host == '127.0.0.1':
                return '本机 MQTT 服务仅监听回环地址；请连接插座所在网络并选择该网卡地址。'
            return f'本机 MQTT 服务已启动，监听 {self.outlet.host}:{self.outlet.port}'
        return '本机 MQTT 服务未启动：' + (self.broker_error or '请在 MQTT 配置中检查网卡和端口，保存后重试')

    @property
    def outlet_busy(self):
        return any(state.busy for state in getattr(self, 'recoveries', {}).values())

    @property
    def outlet_probe(self):
        return any(state.probe is not None for state in getattr(self, 'recoveries', {}).values())

    def save_outlet(self, settings, bindings, panel_locations=None):
        raw_panels = getattr(self, 'panel_locations', {}) if panel_locations is None else panel_locations
        bound_ports = {row['port'].upper() for row in bindings.values() if row.get('port')}
        bound_roles = {row.get('key') for row in bindings.values() if row.get('key')}
        cleaned_panels = {
            key: dict(port=entry['port'].upper(), location=entry['location'])
            for key, entry in raw_panels.items()
            if key in MODES and key not in bound_roles and entry.get('port', '').upper() not in bound_ports and entry.get('location')
        }
        payload = dict(settings=asdict(settings), bindings=bindings)
        if cleaned_panels:
            payload['panel_locations'] = cleaned_panels
        tmp = self.outlet_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(self.outlet_path)
        self.outlet, self.bindings, self.panel_locations = settings, bindings, cleaned_panels

    def apply_mqtt_settings(self, settings, credential):
        settings.validate()
        if self.scanning or self.outlet_busy or self.outlet_probe:
            raise ValueError('请等待设备识别或恢复完成后再保存')
        if settings.managed and not credential:
            raise ValueError('本机 MQTT 密码不可用')
        old = self.local_broker
        endpoint = settings.host, settings.port
        running = old and old.is_running() and old.endpoint == endpoint
        changed = (settings.managed != self.outlet.managed or endpoint != (self.outlet.host, self.outlet.port)
                   or settings.username != self.outlet.username or credential != self.outlet_password)
        if changed and self.session_active():
            raise ValueError('请在实验停止后切换 MQTT 连接')
        if running and not settings.managed:
            raise ValueError('该地址正在运行本机服务器，请填写外部服务器地址')
        replacement = old if running and settings.managed else None
        if settings.managed and not running:
            replacement = BrokerService.start(*endpoint, self.outlet_path.with_name('.mqtt_broker_key'))
        try:
            self.save_outlet(settings, self.bindings)
        except OSError:
            if replacement and replacement is not old and replacement.started_here:
                replacement.close()
            raise
        self.local_broker = replacement
        self.outlet_password = credential
        if old and old is not replacement:
            old.close()
        self.broker_error = ''
        if changed:
            self.stop_outlet_watch()
            self.outlet_states.clear()
            self.refreshed_outlets.clear()
            self.recoveries.clear()
            self.scan_target = None
            self.render_scan_table()
        self.report_status(self.broker_status(), source='outlet')

    def outlet_settings(self):
        old = getattr(self, 'outlet_window', None)
        if old and old.winfo_exists():
            old.lift()
            return
        win = self.outlet_window = tk.Toplevel(self)
        win.title('MQTT 配置')
        body = ttk.Frame(win, padding=14)
        body.pack()
        server_status = tk.StringVar(win, self.broker_status())
        ttk.Label(body, textvariable=server_status, wraplength=430).grid(row=0, columnspan=3, sticky='w')
        managed = tk.BooleanVar(win, self.outlet.managed)
        ttk.Checkbutton(body, text='由本软件启动 MQTT 服务器，关闭主窗口后继续运行', variable=managed, command=lambda: switch_mode()).grid(row=1, columnspan=3, sticky='w', pady=4)
        addresses = local_addresses()
        host = tk.StringVar(win)
        port = tk.StringVar(win, str(self.outlet.port))
        ttk.Label(body, text='服务器地址').grid(row=2, column=0, sticky='w')
        host_box = ttk.Combobox(body, textvariable=host, values=addresses, width=28)
        host_box.grid(row=2, column=1)
        ttk.Label(body, text='端口').grid(row=3, column=0, sticky='w')
        ttk.Entry(body, textvariable=port, width=30).grid(row=3, column=1, pady=3)
        user, password = tk.StringVar(win), tk.StringVar(win)
        auth_entries = []
        for i, (name, var) in enumerate((('用户名', user), ('密码', password)), 4):
            ttk.Label(body, text=name).grid(row=i, column=0, sticky='w', pady=3)
            entry = ttk.Entry(body, textvariable=var, width=30, show='*' if name == '密码' else '')
            entry.grid(row=i, column=1)
            auth_entries.append(entry)
        enabled = tk.BooleanVar(win, self.outlet.enabled)
        config_enabled = tk.BooleanVar(win, self.outlet.configuration_recovery)
        ttk.Checkbutton(body, text='设备配置期间通信故障：倒计时 5 秒后断电 10 秒再上电',
                        variable=config_enabled).grid(row=6, columnspan=3, sticky='w')
        ttk.Checkbutton(body, text='其他时段通信故障或硬件保护时重启对应插座（倒计时 5 秒，断电 10 秒）',
                        variable=enabled).grid(row=7, columnspan=3, sticky='w')
        note = tk.StringVar(win)
        def switch_mode():
            local = managed.get()
            current = self.outlet if self.outlet.managed == local else Settings()
            host.set((current.host if current.host in addresses else addresses[0]) if local else current.host)
            port.set(str(current.port))
            host_box.configure(state='readonly' if local else 'normal')
            for entry in auth_entries:
                entry.configure(state='readonly' if local else 'normal')
            user.set(USERNAME if local else current.username)
            try:
                password.set(self.local_password() if local else (self.outlet_password if not self.outlet.managed else ''))
            except (OSError, ValueError) as exc:
                password.set('')
                note.set(str(exc))
                return
            note.set('在三台插座上填写这里的地址、端口、用户名和密码，协议选 MQTT 3.1.1。' if local else '填写外部服务器的连接信息。')
        switch_mode()
        def copy_password():
            win.clipboard_clear()
            win.clipboard_append(password.get())
            note.set('密码已复制，可粘贴到插座配置页。')
        ttk.Button(body, text='复制密码', command=copy_password).grid(row=5, column=2, padx=4)
        ttk.Label(body, textvariable=note, wraplength=430).grid(row=8, columnspan=3, sticky='w', pady=7)

        def apply(test=False):
            try:
                settings = Settings(enabled.get(), host.get().strip(), int(port.get()), user.get().strip(),
                                    managed.get(), configuration_recovery=config_enabled.get())
                settings.validate()
                if settings.managed and settings.host == '127.0.0.1':
                    raise ValueError('插座无法访问回环地址，请选择插座所在网卡的 IPv4 地址')
                credential = password.get()
                if test:
                    if settings.managed and not (self.local_broker and self.local_broker.is_running()
                            and self.local_broker.endpoint == (settings.host, settings.port)):
                        raise ValueError('请先保存以启动此地址的本机 MQTT 服务，再测试连接。')
                    test_button.configure(state='disabled')
                    note.set('正在查询 MQTT 插座…')
                    known = set(self.bindings)
                    if settings.managed:
                        known.update(broker_devices(self.local_broker))
                    def check():
                        try:
                            ids = discover(settings, credential, known)
                            text = '服务器已连接。' + ('；'.join(
                                f'{d}（'+{0:'已关闭', 1:'已供电'}.get(ids[d], '待MQTT回报')+'）'
                                for d in sorted(ids)) or '暂无插座回报')
                        except Exception as exc:
                            text = '查询失败：' + str(exc)
                        self.events.put(('outlet_test', (win, test_button, note, text)))
                    threading.Thread(target=check, daemon=True).start()
                    return
                self.apply_mqtt_settings(settings, credential)
                win.destroy()
                if self.scan_window_open():
                    self.scan_outlets()
            except (OSError, ValueError) as exc:
                note.set(str(exc))
        test_button = ttk.Button(body, text='只读连接测试', command=lambda: apply(True))
        test_button.grid(row=9, column=0, sticky='w')
        ttk.Button(body, text='保存', command=apply).grid(row=9, column=1, sticky='e')
        def stop_server():
            if self.session_active() or self.scanning or self.outlet_busy or self.outlet_probe:
                note.set('请在实验、设备识别和插座恢复结束后停止服务。')
                return
            if self.local_broker:
                try:
                    self.local_broker.close()
                except OSError as exc:
                    note.set(str(exc))
                    return
                self.local_broker = None
                self.stop_outlet_watch()
                self.refreshed_outlets.clear()
                self.outlet_states.clear()
                for recovery in self.recoveries.values():
                    recovery.confirmed_binding = False
                self.render_scan_table()
                self.broker_error = '服务已手动停止，保存 MQTT 配置可重新启动'
                if self.scan_window_open():
                    self.scan_mqtt_hint.set(self.broker_error)
                server_status.set(self.broker_status())
                note.set(self.broker_error)
                stop_button.configure(state='disabled')
        stop_button = ttk.Button(body, text='停止本机 MQTT 服务', command=stop_server,
                                 state='normal' if self.local_broker else 'disabled')
        stop_button.grid(row=9, column=2, padx=4)

    def bound_device(self, port):
        return next((d for d, r in self.bindings.items() if r['port'] == port.upper()), None)

    def clear_outlet_alert(self, kind, device):
        source = kind+'-'+device
        center = getattr(self, 'status_center', None)
        if center and source in center.alerts:
            self.report_status('', source=source, record=False)

    def outlet_assigned(self, port, key, identity, baud):
        device = self.bound_device(port)
        if (device and identity and not self.bindings[device].get('key') and not self.bindings[device].get('identity')
                and not any(row.get('key') == key or row.get('identity') == identity for row in self.bindings.values())):
            row = dict(self.bindings[device], key=key, identity=identity, baud=baud)
            try:
                self.save_outlet(self.outlet, dict(self.bindings, **{device: row}))
            except OSError as exc:
                self.report_status('插座用途保存失败：'+str(exc), 'error', source='outlet')
        self.outlet_serial_healthy(port, identity)

    def unbound_mode_ports(self):
        panel_locations = getattr(self, 'panel_locations', {})
        variables = getattr(self, 'variables', None)
        bound_roles = {row.get('key') for row in self.bindings.values() if row.get('key')}
        active = {}
        for key in MODES:
            if key in bound_roles:
                continue
            port = ''
            if variables and key in variables:
                port = variables[key][0].get().strip().upper()
            elif key in panel_locations:
                port = panel_locations[key].get('port', '').upper()
            if port and not self.bound_device(port):
                active[key] = port
        return active

    def outlet_camera(self, data):
        optical = data.get('optical', {})
        if time.monotonic()-data['monotonic'] > 15:
            return
        panels = optical.get('panels', [])
        slots = set(optical.get('locked', ()))
        panel_locations = getattr(self, 'panel_locations', {})
        unbound_ports = self.unbound_mode_ports()
        confirmed_regions = [(MODES.get(row.get('key')), row.get('location')) for row in self.bindings.values() if row.get('location')]
        for key, port in unbound_ports.items():
            saved = panel_locations.get(key)
            if saved and saved.get('port') == port and saved.get('location'):
                confirmed_regions.append((MODES[key], saved['location']))
        for mode, anchor in optical.get('anchors', {}).items():
            if any(region_mode != mode and same_location(loc, anchor) for region_mode, loc in confirmed_regions):
                optical.pop(mode, None)
                slots.discard(mode)
        for device, row in self.bindings.items():
            mode = MODES.get(row.get('key'))
            if not mode:
                continue
            loc = row.get('location')
            if not loc and data['monotonic'] >= self.position_since.get(device, 0):
                matches = [p for p in panels if p.get('mode') == mode]
                since = optical.get('since')
                if len(matches) == 1 and since is not None and since >= self.position_since.get(device, 0):
                    self.set_position_candidate(device, matches[0])
            state = self.recoveries.setdefault(device, Recovery())
            reading = None
            protection = ''
            if loc:
                slots.discard(mode)
                matches = [p for p in panels if same_location(loc, p)]
                optical.pop(mode, None)
                if len(matches) == 1 and sum(same_location(other_loc, matches[0])
                                             for _, other_loc in confirmed_regions) == 1:
                    panel = matches[0]
                    fault = panel['fault']
                    protection = panel.get('protection') or ''
                    if protection:
                        reading = optical[mode] = dict(dark=False, power=0.0, protection=protection)
                    elif not fault and (panel['dark'] or panel['mode'] in (None, mode) and panel['power'] is not None):
                        reading = optical[mode] = dict(dark=panel['dark'], power=panel['power'])
                    slots.add(mode)
                else:
                    fault = False
            else:
                # Preserve explicitly confirmed upper/lower positions from older configurations.
                legacy = row.get('panel')
                if not legacy:
                    optical.pop(mode, None)
                    slots.discard(mode)
                fault = legacy and legacy in optical.get('fault_slots', [])
                if legacy and legacy in optical.get('healthy_slots', []):
                    reading = optical.get(mode)
            if fault:
                state.normal_since = None
                self.outlet_fault(row['port'], '面板显示 Interface disconnected', 'camera')
            elif protection:
                state.normal_since = None
                self.outlet_fault(
                    row['port'],
                    f'面板显示硬件保护 {protection}（输出已断开，将通过插座断电 10 秒再上电清除保护）',
                    'camera_protection',
                )
            elif reading and reading['power'] is not None and not state.busy:
                if state.normal_since is None:
                    state.normal_since = time.monotonic()
                if time.monotonic()-state.normal_since >= 10:
                    state.sources.discard('camera')
                    state.sources.discard('camera_protection')
            else:
                state.normal_since = None
        for key, port in unbound_ports.items():
            mode = MODES[key]
            saved = panel_locations.get(key)
            loc = saved['location'] if saved and saved.get('port') == port else None
            if not loc and data['monotonic'] >= self.position_since.get(key, 0):
                matches = [p for p in panels if p.get('mode') == mode]
                since = optical.get('since')
                if len(matches) == 1 and since is not None and since >= self.position_since.get(key, 0):
                    self.set_position_candidate(key, matches[0])
            if loc:
                slots.discard(mode)
                matches = [p for p in panels if same_location(loc, p)]
                optical.pop(mode, None)
                if len(matches) == 1 and sum(same_location(other_loc, matches[0])
                                             for _, other_loc in confirmed_regions) == 1:
                    panel = matches[0]
                    if panel.get('protection'):
                        optical[mode] = dict(dark=False, power=0.0, protection=panel['protection'])
                    elif not panel['fault'] and (panel['dark'] or panel['mode'] in (None, mode) and panel['power'] is not None):
                        optical[mode] = dict(dark=panel['dark'], power=panel['power'])
                    slots.add(mode)
        optical['locked'] = sorted(slots)
        if panels and confirmed_regions:
            faults = []
            for index, panel in enumerate(panels, 1):
                if panel['fault'] or panel.get('protection'):
                    owners = [f"{device} · {row['port']} · {ROLES[row['key']]}"
                              for device, row in self.bindings.items()
                              if row.get('key') in ROLES and same_location(row.get('location'), panel)]
                    for key, port in unbound_ports.items():
                        saved = panel_locations.get(key)
                        if saved and saved.get('port') == port and same_location(saved.get('location'), panel):
                            owners.append(f"{port} · {ROLES[key]}")
                    label = f'显示区 {index}'
                    if len(owners) == 1:
                        label += f'（{owners[0]}）'
                    if panel['fault']:
                        faults.append(label+' 电源接口通信故障：Interface disconnected')
                    else:
                        faults.append(f"{label} 电源硬件保护：{panel['protection']}（输出已断开）")
            optical['faults'] = faults

    def outlet_serial_healthy(self, port, identity):
        device = self.bound_device(port)
        if device and identity and identity != self.bindings[device].get('identity'):
            self.recoveries.setdefault(device, Recovery()).confirmed_binding = False
        if device and identity and identity == self.bindings[device].get('identity'):
            state = self.recoveries.setdefault(device, Recovery())
            self.clear_outlet_alert('serial', device)
            if (not state.busy or state.counting_down) and not state.probe:
                state.misses = 0
                state.sources.discard('serial')

    def camera_panel_reading(self, mode):
        snap = getattr(self, 'camera_snapshot', None)
        if snap and snap.get('state') == 'scanned' and 0 <= time.monotonic() - snap.get('monotonic', -1e9) <= 15:
            return snap.get('optical', {}).get(mode)
        return None

    def heater_safe_for_ac_cut(self, device):
        if self.bindings.get(device, {}).get('key') != 'power_port':
            return True, ''
        heater_link = getattr(self, 'heater_link', None)
        if heater_link is None or not heater_link.get():
            return True, ''
        dc = self.camera_panel_reading('DC')
        camera_dc_off = bool(dc and (dc.get('dark') or dc.get('power') == 0))
        camera_dc_on = bool(dc and not dc.get('dark') and dc.get('power') is not None and dc.get('power') > 0)
        if camera_dc_on:
            return False, f"相机检测到加热 DC 仍有输出（{dc['power']:.2f} W），加热联动保护禁止断开交流驱动插座"
        controls = getattr(self, 'controls', None)
        heater_requested = bool(controls and controls.heater.is_set())
        heater_busy = bool(getattr(self, 'heater_busy', False)) or heater_requested
        if heater_busy:
            if camera_dc_off and not heater_requested:
                return True, ''
            return False, '加热电源尚未确认关闭，等待加热关闭或相机确认 DC 面板零功率/暗屏'
        readout_var = getattr(self, 'heater_readout', None)
        readout_text = readout_var.get() if readout_var is not None else ''
        if ('未确认' in readout_text or '异常' in readout_text) and not camera_dc_off:
            return False, '加热电源输出状态未确认，需串口或相机确认 DC 面板零功率/暗屏后才可断开交流驱动'
        return True, ''

    def request_heater_off_for_ac_cut(self):
        controls = getattr(self, 'controls', None)
        if controls and controls.heater.is_set():
            controls.heater.clear()
            if hasattr(self, 'heater_readout'):
                self.heater_readout.set('加热联动保护：正在关闭加热电源，等待确认…')

    def outlet_fault(self, port, reason, source='serial', *, manual_only=False):
        device = self.bound_device(port)
        if not device or self.closing:
            return
        state = self.recoveries.setdefault(device, Recovery())
        if source == 'serial':
            key, text = 'serial-'+device, f'{port} 通信故障：{reason}'
            center = getattr(self, 'status_center', None)
            if center is None or center.alerts.get(key) != (text, 'alarm'):
                self.report_status(text, 'alarm', source=key)
        configuring = not self.session_active() and self.scan_window_open()
        auto_allowed = (not manual_only) and state.confirmed_binding and (
            self.outlet.configuration_recovery if configuring else self.outlet.enabled
        )
        if not auto_allowed:
            if not self.outlet.host:
                return
            if state.busy or state.probe or state.prompting:
                if state.prompting:
                    state.sources.add(source)
                return
            already = bool(state.sources)
            state.sources.add(source)
            if already:
                return
            self.prompt_outlet_restart(
                device, port, reason, state,
                manual_only=manual_only,
                protection=(source == 'camera_protection'),
            )
            return
        if not configuring and not self.broker_available():
            self.report_status(self.broker_status(), 'error', source='outlet')
            return
        if state.busy or state.probe:
            if state.counting_down:
                state.sources.add(source)
            return
        already = bool(state.sources)
        state.sources.add(source)
        if already:
            return
        state.busy = True
        if configuring or isinstance(self, tk.Misc) or hasattr(self, 'after'):
            state.counting_down = True
            self.configuration_countdown(
                device, port, reason, state,
                configuring=configuring,
                protection=(source == 'camera_protection'),
            )
        else:
            self.start_outlet_cycle(device, port, reason)

    def prompt_outlet_restart(self, device, port, reason, state, *, manual_only=False, protection=False):
        if not (isinstance(self, tk.Misc) or hasattr(self, 'after')):
            return
        state.prompting = True
        owner = self.scan_window if self.scan_window_open() else self
        win = tk.Toplevel(self)
        win.title('电源硬件保护' if (manual_only or protection) else '设备通信故障')
        win.transient(owner)
        body = ttk.Frame(win, padding=16)
        body.pack()
        role = ROLES.get(self.bindings[device].get('key'), '用途待确认')
        hint = (f'检测到硬件保护报警，不会自动断电。请先核查负载与电源安全，确认后可点击下方按钮通过插座 {device} 断电 10 秒再上电清除保护。'
                if manual_only else
                f'本次启动尚未核对插座绑定，未自动断电。请确认该设备对应插座 {device} 后选择是否重启。'
                if not state.confirmed_binding else
                f'当前未开启自动重启，请确认后选择是否通过插座 {device} 断电 10 秒再上电。')
        ttk.Label(body, text=f'{port} · {role} · 插座 {device}\n{reason}', wraplength=430).pack(anchor='w')
        ttk.Label(body, text=hint, wraplength=430, padding=(0, 8)).pack(anchor='w')
        note = tk.StringVar(win)
        ttk.Label(body, textvariable=note, wraplength=430).pack(anchor='w', pady=(0, 8))
        timer = None
        waiting_heater = False

        def close(message='', restart=False):
            nonlocal timer
            if not state.prompting:
                return
            state.prompting = False
            if timer is not None:
                self.after_cancel(timer)
                timer = None
            win.destroy()
            if restart:
                state.busy = True
                self.start_outlet_cycle(device, port, reason)
            elif message:
                self.report_status(f'{port} · {device} {message}', source='outlet')

        def confirm_restart():
            nonlocal waiting_heater
            if self.closing or self.bound_device(port) != device:
                close('绑定已变更，已取消重启')
                return
            if not self.broker_available():
                status = self.broker_status()
                note.set(status)
                self.report_status(status, 'error', source='outlet')
                return
            safe, why = self.heater_safe_for_ac_cut(device)
            if not safe:
                self.request_heater_off_for_ac_cut()
                waiting_heater = True
                note.set(f'加热联动保护：{why}')
                self.report_status(f'{port} · {device} {why}', 'alarm', source='outlet')
                return
            close(restart=True)

        def dismiss():
            close('已暂不重启')

        actions = ttk.Frame(body)
        actions.pack(fill='x')
        ttk.Button(actions, text='重启对应设备（断电 10 秒）', command=confirm_restart).pack(side='left')
        ttk.Button(actions, text='暂不重启', command=dismiss).pack(side='right')
        win.protocol('WM_DELETE_WINDOW', dismiss)
        win.lift()

        def tick():
            nonlocal timer
            timer = None
            if not state.prompting:
                return
            if self.closing or self.bound_device(port) != device or state.busy or state.probe:
                close()
                return
            if not state.sources:
                close('保护状态已恢复，已关闭重启提示' if protection else '通信已恢复，已关闭重启提示')
                return
            if waiting_heater:
                safe, why = self.heater_safe_for_ac_cut(device)
                if safe:
                    close(restart=True)
                    return
                note.set(f'加热联动保护：{why}')
            timer = self.after(500, tick)

        timer = self.after(500, tick)

    def configuration_countdown(self, device, port, reason, state, configuring=True, protection=False):
        owner = self.scan_window if configuring else self
        win = tk.Toplevel(self)
        win.title('电源硬件保护' if protection else '设备通信故障')
        win.transient(owner)
        body = ttk.Frame(win, padding=16)
        body.pack()
        role = ROLES.get(self.bindings[device].get('key'), '用途待确认')
        ttk.Label(body, text=f'{port} · {role} · 插座 {device}\n{reason}', wraplength=430).pack(anchor='w')
        remaining = tk.StringVar(win)
        ttk.Label(body, textvariable=remaining, padding=(0, 10)).pack(anchor='w')
        timer = None
        heater_wait_deadline = None

        def finish(message=''):
            nonlocal timer
            if not state.counting_down:
                return
            state.counting_down = False
            if timer is not None:
                self.after_cancel(timer)
                timer = None
            win.destroy()
            if message:
                state.busy = False
                self.report_status(f'{port} · {device} {message}', source='outlet')
            else:
                self.start_outlet_cycle(device, port, reason)

        def cancel():
            finish('已取消本次重启')

        ttk.Button(body, text='取消本次重启', command=cancel).pack(anchor='e')
        win.protocol('WM_DELETE_WINDOW', cancel)
        win.lift()
        deadline = time.monotonic() + 5

        def tick():
            nonlocal timer, heater_wait_deadline
            timer = None
            if configuring:
                invalid = (self.closing or not owner.winfo_exists() or self.session_active()
                           or self.bound_device(port) != device or not state.confirmed_binding
                           or not self.outlet.configuration_recovery)
            else:
                invalid = (self.closing or self.bound_device(port) != device
                           or not state.confirmed_binding or not self.outlet.enabled)
            if invalid:
                finish('设备配置已变更或结束，已取消本次重启')
                return
            if not state.sources:
                finish('保护状态已恢复，已取消本次重启' if protection else '通信已恢复，已取消本次重启')
                return
            now = time.monotonic()
            seconds = math.ceil(deadline - now)
            if seconds <= 0:
                if not self.broker_available():
                    finish('MQTT 服务不可用，已取消本次重启')
                    return
                safe, why = self.heater_safe_for_ac_cut(device)
                if not safe:
                    if heater_wait_deadline is None:
                        self.request_heater_off_for_ac_cut()
                        heater_wait_deadline = now + 15
                    if now >= heater_wait_deadline:
                        finish(f'加热联动保护超时，已取消本次重启：{why}')
                        return
                    remaining.set(f'加热联动保护：{why}（等待确认中…）')
                    timer = self.after(200, tick)
                    return
                finish('')
                return
            remaining.set(f'{seconds} 秒后将尝试关闭此插座，断电 10 秒后恢复供电。')
            timer = self.after(200, tick)

        tick()

    def start_outlet_cycle(self, device, port, reason):
        safe, why = self.heater_safe_for_ac_cut(device)
        if not safe:
            state = self.recoveries.get(device)
            if state:
                state.busy = False
            self.report_status(f'{port} · {device} 加热联动保护阻止断电：{why}', 'alarm', source='outlet')
            return
        settings, password = self.outlet, self.outlet_password
        self.report_status(f'{port} 正在查询插座 {device}，准备重启', source='outlet')
        def run():
            try:
                power_cycle(lambda: connection(settings, password, device),
                            lambda text: self.events.put(('outlet_progress', f'{device} {text}')))
                error = ''
            except Exception as exc:
                error = str(exc)
            self.events.put(('outlet_done', (device, error)))
        threading.Thread(target=run, name='wps2-'+device, daemon=False).start()

    def outlet_event(self, kind, value):
        if kind == 'outlet_test':
            win, button, note, message = value
            if win.winfo_exists():
                button.configure(state='normal')
                note.set(message)
        elif kind in ('outlet_watch_status', 'outlet_switched', 'outlet_late_status'):
            self.handle_outlet_scan(kind, value)
        elif kind == 'outlet_assigned':
            self.outlet_assigned(*value)
        elif kind == 'outlet_link_fault':
            port, reason, key, _ = value
            device = self.bound_device(port)
            if device and self.bindings[device].get('key') in (None, key):
                self.outlet_fault(port, reason)
        elif kind == 'outlet_progress':
            self.report_status(value, source='outlet')
        elif kind == 'outlet_done':
            device, error = value
            state = self.recoveries[device]
            state.busy = False
            if error:
                self.closing = False
                message = f'{device} 插座重启未完成：{error}'
                self.report_status(message, 'error', source='relay-'+device)
                if self.scan_window_open():
                    self.scan_hint.set(message)
                self.outlet_states[device] = None
                self.refreshed_outlets.discard(device)
                self.render_scan_table()
                return
            self.outlet_states[device] = 1
            state.expected_relay = None
            self.clear_outlet_alert('relay', device)
            self.render_scan_table()
            row = self.bindings.get(device)
            if row and self.current_assignment(row):
                state.probe = dict(deadline=time.monotonic()+65, next=time.monotonic()+1)
                message = f"{device} 已恢复供电，等待 {row['port']} 开机并核对身份"
            else:
                message = f'{device} 已恢复供电，尚无已确认用途'
            self.report_status(message, source='outlet')
            if self.scan_window_open():
                self.scan_hint.set(message)
        elif kind in ('outlet_idle_check', 'outlet_probe_result', 'outlet_idle_probe_result'):
            port, identity, error = value
            check = self.idle_check if kind == 'outlet_idle_check' else None
            if check is not None:
                if check.port != port:
                    return
                # Keep serial ownership through this event batch. Resume outside
                # poll() so a modal confirmation can run the regular Tk loop.
                self.after_idle(self.finish_idle_check, check, identity, error)
            elif kind != 'outlet_probe_result':
                self.scanning = False
            device = self.bound_device(port)
            if not device:
                return
            row = self.bindings[device]
            state = self.recoveries.setdefault(device, Recovery())
            if identity and identity != row.get('identity'):
                state.confirmed_binding = False
            if kind == 'outlet_idle_check':
                if identity == row.get('identity') and not error:
                    self.outlet_serial_healthy(port, identity)
                elif getattr(error, 'communication', False):
                    state.misses += 1
                    if state.misses >= 2:
                        self.outlet_fault(port, '连续两次身份查询无响应')
                else:
                    state.misses = 0
            elif state.probe:
                if identity and identity == row.get('identity') and not error:
                    state.probe = None
                    self.outlet_serial_healthy(port, identity)
                    message = f'{device} · {port} 通信已恢复，设备身份已核对：{identity}'
                    if callable(getattr(self, 'session_active', None)) and self.session_active() and not getattr(self, 'drive_busy', False):
                        message += '（2700 采集中，可直接修改电源参数并重新启动；如需打开“设备配置”请先停止采集）'
                    self.report_status(message, source='outlet')
                    if self.scan_window_open():
                        self.scan_hint.set(message)
                else:
                    state.probe.update(next=time.monotonic()+2, error=error or '串口设备身份不匹配')

    def current_assignment(self, row):
        return row.get('key') and self.variables[row['key']][0].get().strip().upper() == row['port']

    def retry_outlet_probe(self):
        if self.closing or self.scanning or (not self.session_active() and getattr(self, '_starting_session', False)):
            return
        monitoring = (self.outlet.configuration_recovery if not self.session_active() and self.scan_window_open()
                      else self.outlet.enabled)
        now = time.monotonic()
        for device, row in self.bindings.items():
            state = self.recoveries.setdefault(device, Recovery())
            if not self.current_assignment(row):
                state.probe = None
                continue
            if state.busy:
                continue
            job, port = state.probe, row['port']
            if job and now >= job['deadline']:
                state.probe = None
                self.report_status(f'{device} · {port} 供电已恢复，通信未确认：'+job.get('error','身份查询超时'), 'error', source='serial-'+device)
                continue
            if job:
                if now < job['next']:
                    continue
                job['next'] = now + 7
                if self.session_active():
                    self.controls.requests.put(dict(kind='outlet_probe', port=port, baud=row['baud'], identity=row['identity'],
                                                    key=row['key'], flow=row.get('flow','none')))
                    continue
            elif ((not monitoring and 'serial-'+device not in self.status_center.alerts)
                  or self.outlet_states.get(device) == 0 or state.check_at > now or self.session_active() or
                  self.scan_window_open() and getattr(self, 'scan_target', None)):
                continue
            state.check_at = now + 10
            event = 'outlet_idle_probe_result' if job else 'outlet_idle_check'
            self.scanning = True
            if not job:
                self.idle_check = IdleCheck(device, port)
            try:
                probe_identity(port, row['baud'], row['identity'], lambda identity, error, p=port, e=event:
                               self.events.put((e, (p, identity, error))), key=row['key'], flow=row.get('flow', 'none'))
            except Exception as exc:
                self.events.put((event, (port, '', str(exc))))
            return

