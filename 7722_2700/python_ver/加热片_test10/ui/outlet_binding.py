"""The discovery table pairs a powered outlet with a user-selected serial instrument."""
import threading
import time
import tkinter as tk
from dataclasses import replace
from tkinter import messagebox, ttk

from camera_monitor.locations import describe, region, same_location
from communication.discovery import DiscoveryJob
from communication.mqtt_outlet import connection, watch_outlets
from ui.outlet import MODES, ROLES, Recovery


def role_options(record):
    if not record or not record[3]:
        return ()
    return {'7722电源': ('power_port', 'heater_port'), '采集设备': ('meter_port',)}.get(record[1], ())


class BindingMixin:
    def scan_window_open(self):
        win = getattr(self, 'scan_window', None)
        return bool(win and win.winfo_exists())

    def build_scan_window(self, win):
        self.scan_window = win
        win.bind('<Destroy>', lambda event: self.stop_outlet_watch() if event.widget is win else None, add='+')
        win.geometry('1090x430')
        columns = [('device','插座 Device ID',115), ('state','插座供电',145), ('port','串口',70), ('role','设备用途',115),
                   ('identity','设备身份 / 未识别原因',285), ('profile','通信参数',105), ('position','电源空间位置',215)]
        self.scan_table = ttk.Treeview(win, columns=[c[0] for c in columns], show='headings', selectmode='browse')
        for key, label, width in columns:
            self.scan_table.heading(key, text=label)
            self.scan_table.column(key, width=width)
        self.scan_table.pack(fill='both', expand=True, padx=8, pady=(8, 4))
        self.role_menu = tk.Menu(self.scan_table, tearoff=False)
        self.scan_table.bind('<ButtonRelease-1>', self.click_scan_cell)
        self.scan_table.bind('<<TreeviewSelect>>', self.select_outlet_row)
        bar = ttk.Frame(win, padding=(8, 4))
        bar.pack(fill='x')
        for label, action in [('刷新插座', self.scan_outlets), ('刷新串口', self.start_serial_scan)]:
            ttk.Button(bar, text=label, command=action).pack(side='left', padx=3)
        self.scan_advanced_button = ttk.Button(bar, text='高级设置…', command=self.connection_settings)
        self.scan_advanced_button.pack(side='left', padx=3)
        ttk.Button(bar, text='MQTT 配置…', command=self.outlet_settings).pack(side='left', padx=3)
        mqtt_info = ttk.Frame(bar)
        mqtt_info.pack(side='left', padx=8, fill='x', expand=True)
        self.scan_mqtt_hint = tk.StringVar(win)
        self.outlet_watch_error = ''
        ttk.Label(mqtt_info, textvariable=self.scan_mqtt_hint, wraplength=580, justify='left').pack(anchor='w')
        pair = ttk.Frame(win, padding=(8, 4))
        pair.pack(fill='x')
        ttk.Label(pair, text='要绑定的插座').pack(side='left')
        self.pair_device = tk.StringVar(win)
        self.pair_combo = ttk.Combobox(pair, state='readonly', width=12, textvariable=self.pair_device)
        self.pair_combo.pack(side='left', padx=6)
        self.pair_combo.bind('<<ComboboxSelected>>', self.select_pair_device)
        self.pair_button = ttk.Button(pair, text='绑定所选串口', command=self.bind_selected_port, state='disabled')
        self.pair_button.pack(side='left', padx=(0, 3))
        self.relay_buttons = {}
        for action, label in [('on', '上电'), ('restart', '重启（断电 10 秒）'), ('off', '关闭插座')]:
            button = ttk.Button(pair, text=label, state='disabled', command=lambda a=action: self.switch_selected_outlet(a))
            button.pack(side='left', padx=3)
            self.relay_buttons[action] = button
        for label, action in [('解除插座绑定', self.unbind_selected), ('相机设备定位', self.edit_position)]:
            ttk.Button(pair, text=label, command=action).pack(side='left', padx=3)
        self.scan_hint = tk.StringVar(win)
        ttk.Label(win, textvariable=self.scan_hint, padding=(8, 2, 8, 8), anchor='w', justify='left', wraplength=1050).pack(fill='x')
        self.scan_target = None
        self.scan_pending_bind = None
        self.scan_boot_until = 0
        self.scan_boot_retry = 0
        self.scan_baseline = set()
        self.scan_results = {}
        self.refreshed_outlets.clear()

    def select_pair_device(self, _event):
        if self.scan_target != self.pair_device.get():
            self.scan_target = None
            self.scan_boot_until = 0
        self.update_bind_button()

    def select_outlet_row(self, _event):
        selection = self.scan_table.selection()
        if selection and selection[0].startswith('plug-'):
            self.pair_device.set(selection[0][5:])
        self.update_bind_button()

    def update_bind_button(self):
        selected = self.scan_table.selection()
        record = self.scan_results.get(selected[0]) if selected else None
        device = self.pair_device.get()
        valid = device and record and record[3] and record[1] in ('7722电源', '采集设备')
        bound = bool(valid and self.bound_device(record[0]) == device)
        confirmed = bound and self.recoveries.get(device, Recovery()).confirmed_binding
        label = '绑定所选串口'
        if valid:
            label = ('本次已确认 ' if confirmed else '确认本次绑定 ' if bound else '绑定 ') + f'{device} → {record[0]}'
        can_bind = valid and not confirmed and device in self.refreshed_outlets and self.outlet_states.get(device) == 1
        conflict = ''
        if can_bind:
            try:
                self.check_pair(device, record, self.bindings.get(device, {}).get('key'))
            except ValueError as exc:
                can_bind = False
                label = '绑定冲突'
                conflict = str(exc)
        if getattr(self, 'outlet_watch', None) and hasattr(self, 'scan_mqtt_hint'):
            hint = conflict or self.outlet_discovery_hint(device, record)
            if self.scan_mqtt_hint.get() != hint:
                self.scan_mqtt_hint.set(hint)
        self.pair_button.configure(text=label, state='normal' if can_bind and self.scan_available() else 'disabled')
        target = self.selected_outlet()
        for action, button in self.relay_buttons.items():
            ready = target and self.relay_controls_available() and (action == 'on' or self.outlet_states.get(target) == 1)
            button.configure(state='normal' if ready else 'disabled')

    def bind_selected_port(self):
        if not self.scan_available():
            return
        selected = self.scan_table.selection()
        record = self.scan_results.get(selected[0]) if selected else None
        device = self.pair_device.get()
        if (device not in self.refreshed_outlets or self.outlet_states.get(device) != 1 or
                not record or not record[3] or record[1] not in ('7722电源', '采集设备')):
            self.set_scan_hint('请选择插座和已识别的设备串口。')
            return
        try:
            self.commit_pair(device, self.bindings.get(device, {}).get('key'), record, confirm=True)
        except (ValueError, OSError) as exc:
            self.set_scan_hint(str(exc))

    def scan_available(self):
        return self.relay_controls_available() and not self.off_failed

    def relay_controls_available(self):
        return (self.scan_window_open() and not self.closing and not self.scanning and not self.session_active()
                and not self.outlet_busy and not self.outlet_probe)

    def selected_outlet(self):
        selected = self.scan_table.selection()
        if selected and selected[0].startswith('plug-') and selected[0][5:] in self.refreshed_outlets:
            return selected[0][5:]

    def set_scan_hint(self, message):
        if self.scan_window_open():
            self.scan_hint.set(message)
        else:
            self.scan_status.set(message)

    def unbound_port_role(self, port, record=None):
        port_upper = port.upper()
        confirmed = getattr(self, 'scan_roles', {}).get(port)
        if confirmed and (record is None or confirmed[0] == record[2]):
            return confirmed[1]
        variables = getattr(self, 'variables', None)
        bound_roles = {row.get('key') for row in self.bindings.values() if row.get('key')}
        if variables:
            for key in ROLES:
                if key not in bound_roles and key in variables and variables[key][0].get().strip().upper() == port_upper:
                    return key
        return None

    def render_scan_table(self):
        if not self.scan_window_open():
            return
        rows = {}
        self.scan_results.clear()
        devices = sorted(self.outlet_states.keys() | self.bindings.keys())
        self.pair_combo.configure(values=['', *devices])
        if self.pair_device.get() not in devices:
            self.pair_device.set('')
        for device in devices:
            row = self.bindings.get(device, {})
            port = row.get('port','')
            record = self.scan_known.get(port)
            state = self.outlet_states.get(device)
            label = {1:'已供电', 0:'已关闭'}.get(state, '待MQTT回报')
            if state is None and getattr(self, 'outlet_online', None) is not None:
                label = '已连接待回报' if device in self.outlet_online else '未连接'
            if row and not self.recoveries.get(device, Recovery()).confirmed_binding:
                label += ' · 待核对'
            candidate = self.position_candidates.get(device)
            if row.get('location'):
                position = describe(row['location'])+' 已确认'
            elif candidate:
                position = describe(candidate)+' 待确认'
            elif row.get('key') in MODES:
                position = row.get('panel') or '等待相机识别'
            else:
                position = '—'
            item = 'plug-'+device
            rows[item] = (device, label, port, ROLES.get(row.get('key'), '待分配'), record[2] if record else row.get('identity',''),
                          str(row.get('baud','')), position)
            if record:
                self.scan_results[item] = record
        panel_locations = getattr(self, 'panel_locations', {})
        for port, record in sorted(self.scan_known.items()):
            if self.bound_device(port):
                continue
            item = 'port-'+port
            self.scan_results[item] = record
            profile = record[3]
            role_key = self.unbound_port_role(port, record)
            purpose = ROLES[role_key] if role_key else record[1]
            saved = panel_locations.get(role_key) if role_key in MODES else None
            candidate = self.position_candidates.get(role_key) if role_key in MODES else None
            if saved and saved.get('port') == port.upper() and saved.get('location'):
                position = describe(saved['location'])+' 已确认'
            elif candidate:
                position = describe(candidate)+' 待确认'
            elif role_key in MODES:
                position = '等待相机识别'
            else:
                position = '—' if role_key else ''
            rows[item] = ('', '', port, purpose, record[2], str(profile['baud']) if profile else '', position)
        for item in self.scan_table.get_children():
            if item not in rows:
                self.scan_table.delete(item)
        for item, values in rows.items():
            if role_options(self.scan_results.get(item)):
                values = (*values[:3], values[3]+'  ▾', *values[4:])
            if self.scan_table.exists(item):
                self.scan_table.item(item, values=values)
            else:
                self.scan_table.insert('', 'end', iid=item, values=values)

    def scan_outlets(self):
        if not self.relay_controls_available():
            return
        self.stop_outlet_watch()
        self.refreshed_outlets.clear()
        self.outlet_states = dict.fromkeys(self.bindings.keys() | self.outlet_states.keys())
        self.outlet_online = None
        self.outlet_watch_error = ''
        self.scan_target = None
        self.scan_boot_until = 0
        self.render_scan_table()
        auto = getattr(self, 'auto_serial_after_outlet', False)
        self.auto_serial_after_outlet = False
        if not self.broker_available() or not self.outlet.host:
            self.scan_mqtt_hint.set(self.broker_status() if self.outlet.host else '请先配置 MQTT 服务器。')
        else:
            self.scan_mqtt_hint.set('正在连接 MQTT 并查询插座…')
            watch = self.outlet_watch = threading.Event()

            def report(device, power):
                self.events.put(('outlet_late_status', (watch, device, power)))

            def health(error, online):
                self.events.put(('outlet_watch_status', (watch, error, online)))

            threading.Thread(target=watch_outlets, name='wps2-status', daemon=True,
                             args=(self.outlet, self.outlet_password, tuple(self.outlet_states),
                                   watch, report, health, self.local_broker)).start()
        # Serial discovery is independent of the MQTT handshake and its retries.
        if auto:
            self.start_serial_scan()

    def stop_outlet_watch(self):
        watch = getattr(self, 'outlet_watch', None)
        if watch is not None:
            watch.set()
            self.outlet_watch = None

    def outlet_discovery_hint(self, device='', record=None):
        error = getattr(self, 'outlet_watch_error', '')
        if error:
            return f'MQTT 连接失败，5 秒后重试。{error}'
        online = getattr(self, 'outlet_online', None)
        ready = len(self.refreshed_outlets)
        pending = len(self.outlet_states) - ready
        if not ready and online == set():
            return '本机 MQTT 未见 WPS2 连接。请核对插座网络、服务器地址和账号密码。每 5 秒重查。'
        if device:
            if device not in self.refreshed_outlets:
                if online is not None and device not in online:
                    return f'{device} 未连接本机 MQTT，请检查插座网络及 MQTT 配置。每 5 秒重查。'
                return f'{device} 等待实时供电回报，每 5 秒自动查询。'
            if self.outlet_states.get(device) == 0:
                return f'{device} 当前已关闭，供电并识别串口后才可绑定。'
            if not role_options(record):
                return f'{device} 已供电，请选中对应的已识别串口行。找不到设备时请刷新串口。'
            if self.scanning:
                return f'{device} 已供电，正在识别串口，完成后可绑定。'
            if self.off_failed:
                return '电源输出关闭状态未确认，暂时无法绑定。'
        if not ready and not pending:
            return 'MQTT 已连接，未发现插座，每 5 秒重查。'
        return f'MQTT 已回报 {ready} 台，等待 {pending} 台。每 5 秒重查，供电后可选串口绑定。'

    def click_scan_cell(self, event):
        tree = self.scan_table
        item = tree.identify_row(event.y)
        if not item or tree.identify_region(event.x, event.y) != 'cell' or not self.scan_available():
            return
        column = tree.identify_column(event.x)
        if column == '#4':
            record = self.scan_results.get(item)
            options = role_options(record)
            if not options:
                self.set_scan_hint('请先确保设备已通电并点击“刷新串口”，识别出设备后再选择用途。')
                return
            tree.selection_set(item)
            target = self.bound_device(record[0])
            def choose(key):
                if (self.scan_available() and self.scan_results.get(item) == record
                        and self.bound_device(record[0]) == target):
                    tree.selection_set(item)
                    self.apply_scan_selection(key)
            self.role_menu.delete(0, 'end')
            for key in options:
                self.role_menu.add_command(label=ROLES[key], command=lambda k=key: choose(k))
            x, y, _, height = tree.bbox(item, 'role')
            self.role_menu.tk_popup(tree.winfo_rootx()+x, tree.winfo_rooty()+y+height)
            return

    def switch_selected_outlet(self, action):
        device = self.selected_outlet()
        if (not device or action not in ('on', 'off', 'restart') or not self.relay_controls_available()
                or (action != 'on' and self.outlet_states.get(device) != 1)):
            return
        if not self.broker_available():
            self.set_scan_hint(self.broker_status())
            return
        if not self.outlet.host:
            self.set_scan_hint('请先填写 MQTT 配置，再刷新插座。')
            return
        if action in ('off', 'restart'):
            safe, why = self.heater_safe_for_ac_cut(device)
            if not safe:
                self.set_scan_hint(why)
                self.report_status(f'{device} 加热联动保护阻止断电：{why}', 'alarm', source='outlet')
                return
        self.scan_target = None
        self.scan_boot_until = 0
        self.scan_baseline = {(r[0],r[2]) for r in self.scan_known.values() if r[3]}
        recovery = self.recoveries.setdefault(device, Recovery())
        recovery.busy = True
        recovery.expected_relay = None
        if action == 'restart':
            self.set_scan_hint(f'正在重启所选插座 {device}，断电 10 秒后恢复供电。')
            self.start_outlet_cycle(device, '', '手动重启')
            return
        if action == 'off':
            recovery.confirmed_binding = False
            if device in self.bindings:
                self.scan_known.pop(self.bindings[device]['port'], None)
        desired = int(action == 'on')
        self.set_scan_hint(f'正在操作所选插座 {device} 并核对供电状态…')
        settings, password, win = self.outlet, self.outlet_password, self.scan_window
        def run():
            try:
                with connection(settings, password, device) as (plug, state):
                    if state != desired:
                        plug.switch(desired)
                error = ''
            except Exception as exc:
                error = str(exc)
            self.events.put(('outlet_switched', (win, device, desired, error)))
        threading.Thread(target=run, name='switch-'+device, daemon=False).start()

    def handle_outlet_scan(self, kind, value):
        if kind in ('outlet_late_status', 'outlet_watch_status'):
            watch = value[0]
            if watch is not self.outlet_watch or self.closing or not self.scan_window_open():
                return
            if kind == 'outlet_watch_status':
                _, error, online = value
                self.outlet_watch_error = error
                self.outlet_online = online if self.outlet.managed and not error else None
            else:
                _, device, power = value
                recovery = self.recoveries.get(device)
                if recovery and recovery.busy:
                    return
                if power is None:
                    self.outlet_states[device] = None
                    self.refreshed_outlets.discard(device)
                else:
                    self.apply_outlet_readback(device, power)
            self.render_scan_table()
            self.update_bind_button()
            return
        if kind == 'outlet_switched':
            win, device, desired, error = value
            self.recoveries[device].busy = False
            self.outlet_states[device] = None if error else desired
            if error:
                self.recoveries[device].expected_relay = desired
                self.refreshed_outlets.discard(device)
                self.report_status(f'{device} 插座操作失败：{error}', 'error', source='relay-'+device)
            else:
                self.clear_outlet_alert('relay', device)
            self.render_scan_table()
            if self.closing or win != self.scan_window or not self.scan_window_open():
                return
            if error or not desired:
                self.set_scan_hint(f'{device} 操作未确认，请刷新插座。' if error else f'{device} 已确认关闭。')
                return
            self.scan_target = device
            self.pair_device.set(device)
            self.scan_boot_until = time.monotonic() + 60
            self.start_serial_scan()
            return

    def apply_outlet_readback(self, device, power):
        self.outlet_states[device] = power
        self.refreshed_outlets.add(device)
        recovery = self.recoveries.get(device)
        if recovery:
            if power == 0:
                recovery.confirmed_binding = False
            if recovery.expected_relay == power:
                recovery.expected_relay = None
                self.clear_outlet_alert('relay', device)

    def start_serial_scan(self):
        if not self.scan_available():
            return
        try:
            self.scan_profiles = [dict(baud=int(self.variables[key][0].get()), bits=8, parity='N', stop=1,
                                       flow='xon' if key == 'meter_baud' and self.variables['meter_flow'][0].get() == 'True' else 'none')
                                  for key in ('meter_baud', 'power_baud', 'heater_baud')]
            if any(profile['baud'] <= 0 for profile in self.scan_profiles):
                raise ValueError('波特率须为正整数')
        except ValueError as exc:
            self.scan_boot_until = 0
            self.set_scan_hint('请在高级设置中检查串口参数：' + str(exc))
            return
        self.scan_seen = set()
        self.scan_retry_ports.clear()
        self.render_scan_table()
        self.scanning = True
        prefix = f'{self.scan_target} 已供电，' if self.scan_target else ''
        if not self.outlet.host:
            prefix = '如需发现插座，请先填写“MQTT 配置”。'
        self.set_scan_hint(prefix+'正在读取串口设备身份…')
        self.discovery_job = DiscoveryJob('scan', lambda k,v: self.events.put((k,v)), profiles=self.scan_profiles)
        self.discovery_job.start()

    def finish_binding_scan(self):
        if not self.scan_window_open() or not self.scan_target:
            return
        target = self.scan_target
        ids = [iid for iid, r in self.scan_results.items() if r[3] and
               (iid == 'plug-'+target or not self.bound_device(r[0]) and (r[0], r[2]) not in self.scan_baseline)]
        if len(ids) == 1 and not self.scan_table.selection():
            self.scan_table.selection_set(ids[0])
            self.scan_table.see(ids[0])
        if time.monotonic() >= self.scan_boot_until or target in self.bindings and 'plug-'+target in ids:
            self.scan_boot_until = 0
            self.scan_target = None
        self.scan_boot_retry = time.monotonic()+5
        self.set_scan_hint(f'{target} 已供电。如需绑定，请在“要绑定的插座”选择 {target} 并选中对应串口行点击绑定按钮。'+
                           (' 开机期间会继续查找新上线的串口。' if self.scan_boot_until else ''))

    def check_pair(self, device, record, key):
        owner = self.bound_device(record[0])
        if owner and owner != device:
            raise ValueError(f'{record[0]} 已绑定 {owner}，请先解除旧绑定。')
        for other, row in self.bindings.items():
            if other != device and (row.get('identity') == record[2] or (key and row.get('key') == key)):
                raise ValueError(f'该设备或用途已绑定 {other}，请先解除旧绑定。')
        existing = self.bindings.get(device, {})
        if existing and (existing['port'] != record[0] or existing.get('identity',record[2]) != record[2]):
            raise ValueError('该插座已有其他设备记录，请核对后解除旧绑定。')

    def commit_pair(self, device, key, record, confirm=False):
        self.check_pair(device, record, key)
        row = dict(self.bindings.get(device, {}))
        if row.get('key') != key:
            row.pop('location', None)
            row.pop('panel', None)
        panel_locations = dict(getattr(self, 'panel_locations', {}))
        if key in MODES and not row.get('location'):
            saved_panel = panel_locations.get(key)
            if saved_panel and saved_panel.get('port') == record[0].upper() and saved_panel.get('location'):
                row['location'] = saved_panel['location']
        if key in panel_locations:
            panel_locations.pop(key, None)
        row.update(port=record[0], key=key, identity=record[2], baud=record[3]['baud'], flow=record[3]['flow'])
        settings = replace(self.outlet, enabled=True) if confirm and not self.outlet.enabled else self.outlet
        self.save_outlet(settings, dict(self.bindings, **{device:row}), panel_locations)
        if confirm:
            self.recoveries.setdefault(device, Recovery()).confirmed_binding = device in self.refreshed_outlets
        self.scan_boot_until = 0
        self.scan_target = None
        self.position_candidates.pop(device, None)
        if key:
            self.position_candidates.pop(key, None)
        self.position_since[device] = time.monotonic()
        self.render_scan_table()
        if self.scan_window_open():
            self.scan_table.selection_set('plug-'+device)
            self.set_scan_hint(f'{device} → {record[0]} 已绑定。' + (f'用途：{ROLES[key]}。' if key else '请选择设备用途。') +
                               (' 请在最后一列核对相机位置。' if key in MODES else ''))

    def set_position_candidate(self, target, panel):
        loc = region(panel)
        panel_locations = getattr(self, 'panel_locations', {})
        if any(other != target and same_location(loc, row.get('location')) for other, row in self.bindings.items()):
            return
        if any(other != target and same_location(loc, entry.get('location')) for other, entry in panel_locations.items()):
            return
        if not same_location(loc, self.position_candidates.get(target)):
            self.position_candidates[target] = loc
            self.render_scan_table()

    def selected_binding(self):
        items = self.scan_table.selection()
        if items and items[0].startswith('plug-') and items[0][5:] in self.bindings:
            return items[0][5:]
        if items and items[0].startswith('port-'):
            self.set_scan_hint('所选串口未绑定 MQTT 插座，无需解除绑定。')
        else:
            self.set_scan_hint('请先选中已绑定串口的插座行。')

    def unbind_selected(self):
        if not self.scan_available():
            return
        device = self.selected_binding()
        if not device:
            return
        try:
            self.save_outlet(self.outlet, {k:v for k,v in self.bindings.items() if k!=device})
        except OSError as exc:
            self.set_scan_hint('解除绑定失败：'+str(exc))
            return
        self.recoveries.pop(device, None)
        self.clear_outlet_alert('serial', device)
        self.position_candidates.pop(device, None)
        self.scan_target = None
        self.scan_boot_until = 0
        self.render_scan_table()
        self.set_scan_hint(f'{device} 已解除与串口的绑定。')

    def selected_position_target(self):
        items = self.scan_table.selection()
        if not items:
            self.set_scan_hint('请先选中已指定为交流驱动 AC 或加热 DC 的 7722 电源行。')
            return None
        item = items[0]
        if item.startswith('plug-'):
            device = item[5:]
            row = self.bindings.get(device)
            if row and row.get('key') in MODES:
                return ('plug', device, row['port'], row['key'], row.get('location'))
            self.set_scan_hint('只有已指定为交流驱动 AC 或加热 DC 的 7722 电源需要确认相机面板位置。')
            return None
        if item.startswith('port-'):
            port = item[5:]
            record = self.scan_results.get(item)
            key = self.unbound_port_role(port, record)
            if key in MODES:
                saved = getattr(self, 'panel_locations', {}).get(key, {})
                loc = saved.get('location') if saved.get('port') == port.upper() else None
                return ('port', key, port.upper(), key, loc)
            self.set_scan_hint('请先在“设备用途”列将这台 7722 指定为交流驱动 AC 或加热 DC，再确认相机位置。')
            return None
        return None

    def edit_position(self):
        if not self.scan_available():
            return
        selected = self.selected_position_target()
        if not selected:
            return
        kind, target_id, port, key, current_loc = selected
        snapshot_row = dict(self.bindings[target_id]) if kind == 'plug' else dict(getattr(self, 'panel_locations', {}).get(key, {}))
        options = []
        snap = self.camera_snapshot
        if snap.get('state') == 'scanned' and time.monotonic()-snap['monotonic'] <= 15:
            options.extend(region(p) for p in snap.get('optical',{}).get('panels', []))
        preferred = current_loc or self.position_candidates.get(target_id)
        if preferred and not any(same_location(preferred, loc) for loc in options):
            options.insert(0, preferred)
        for other in self.bindings.values():
            loc = other.get('location')
            if loc and not any(same_location(loc, item) for item in options):
                options.append(loc)
        for entry in getattr(self, 'panel_locations', {}).values():
            loc = entry.get('location')
            if loc and not any(same_location(loc, item) for item in options):
                options.append(loc)
        if not options:
            self.set_scan_hint('相机尚未定位面板。请使面板入镜，识别后再确认位置。')
            return
        title_label = f'{target_id}（{port}）' if kind == 'plug' else f'{port}（{ROLES[key]}）'
        win = tk.Toplevel(self.scan_window)
        win.title(f'{title_label} · 确认或修改电源相机位置')
        ttk.Label(win, text='选择这台 7722 电源在摄像头实时画面中的实际位置', padding=8).pack()
        combo = ttk.Combobox(win, state='readonly', width=36, values=[describe(loc) for loc in options])
        combo.pack(padx=10)
        combo.current(next((i for i, loc in enumerate(options) if same_location(loc, preferred)),0))
        note = tk.StringVar(win)
        ttk.Label(win, textvariable=note, wraplength=300).pack()
        def confirm():
            current_state = self.bindings.get(target_id) if kind == 'plug' else getattr(self, 'panel_locations', {}).get(key, {})
            if not self.scan_available() or (kind == 'plug' and current_state != snapshot_row) or (
                    kind == 'port' and (current_state != snapshot_row or self.unbound_port_role(port) != key)):
                note.set('设备配置状态有变化，请重新选择。')
                return
            loc = options[combo.current()]
            updated_bindings = self.bindings.copy()
            updated_panels = dict(getattr(self, 'panel_locations', {}))
            for other, r in self.bindings.items():
                if not (kind == 'plug' and other == target_id) and same_location(loc, r.get('location')):
                    if not messagebox.askyesno('位置已被使用',
                            f'{other} 当前使用此位置。要把它与 {title_label} 的位置交换吗？未确认的位置将重新识别。', parent=win):
                        return
                    updated_bindings[other] = dict(r, location=current_loc, panel='')
            for other_key, entry in getattr(self, 'panel_locations', {}).items():
                if not (kind == 'port' and other_key == key) and same_location(loc, entry.get('location')):
                    other_name = f"{entry.get('port', '')}（{ROLES.get(other_key, other_key)}）"
                    if not messagebox.askyesno('位置已被使用',
                            f'{other_name} 当前使用此位置。要把它与 {title_label} 的位置交换吗？未确认的位置将重新识别。', parent=win):
                        return
                    if current_loc:
                        updated_panels[other_key] = dict(entry, location=current_loc)
                    else:
                        updated_panels.pop(other_key, None)
            if kind == 'plug':
                updated_bindings[target_id] = dict(snapshot_row, location=loc, panel='')
            else:
                updated_panels[key] = dict(port=port, location=loc)
            try:
                self.save_outlet(self.outlet, updated_bindings, updated_panels)
            except OSError as exc:
                note.set(str(exc))
                return
            self.render_scan_table()
            self.set_scan_hint(f'{title_label} 已确认相机位置：{describe(loc)}')
            win.destroy()
        ttk.Button(win, text='确认位置', command=confirm).pack(pady=8)

