from ui import notices
"""Background identity discovery; all widget updates stay on the Tk thread."""
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from communication.discovery import DiscoveryJob, bounded_call
from ui.outlet_binding import BindingMixin
from ui.ports import _port_sort_key


def selected_device_description(record, key):
    port, role, identity, profile = record
    purpose = {'power_port': '7722交流驱动（AC）', 'heater_port': '7722加热负载（DC）',
               'meter_port': '2700采集'}.get(key, key)
    baud = f"；{profile['baud']} baud" if profile and 'baud' in profile else ''
    return f'{port} → {purpose}；设备身份：{identity}（{role}）{baud}'


class ScanMixin(BindingMixin):
    def scan_devices(self):
        check = getattr(self, 'idle_check', None)
        if check and not self.closing:
            if check.start:
                self.status.set('已有启动请求，请先取消等待启动。')
            else:
                check.open_devices = True
                self.status.set('巡检结束后打开设备配置。')
            return
        if (self.scanning or self.closing or getattr(self, 'outlet_busy', False)
                or not self.run_finished or (self.worker and self.worker.is_alive())):
            return
        if self.scan_window_open():
            self.scan_window.lift()
            self.auto_serial_after_outlet = True
            self.scan_outlets()
            return
        win = tk.Toplevel(self)
        win.title('设备配置')
        self.build_scan_window(win)
        self.scan_known = {}
        self.scan_retry_ports = set()
        if not hasattr(self, 'scan_panel_retries'):
            self.scan_panel_retries = {}
            self.scan_uncertain = {}
        self.auto_serial_after_outlet = True
        self.scan_outlets()

    def apply_scan_selection(self, key):
        if self.scanning or self.closing or self.off_failed or getattr(self, 'outlet_busy', False) or not self.run_finished or not self.idle():
            return
        selected = self.scan_table.selection()
        if not selected:
            return
        record = self.scan_results.get(selected[0])
        if not record:
            self.set_scan_hint('该行尚未识别到串口设备；如设备已通电请点击“刷新串口”（若接在智能插座上可先点击“上电”）。')
            return
        target = self.bound_device(record[0])
        if not target and any(row.get('key') == key for row in self.bindings.values()):
            self.set_scan_hint('该用途已有插座绑定，请先解除旧绑定再分配给其他串口。')
            return
        if target:
            try:
                self.check_pair(target, record, key)
            except ValueError as exc:
                self.set_scan_hint(str(exc))
                return
        expected = '采集设备' if key == 'meter_port' else '7722电源'
        if record[1] != expected:
            notices.warning(self, '设备类型不匹配', selected_device_description(record,key)+'；请选择'+expected+'。')
            return
        if key == 'meter_port':
            if target:
                try:
                    self.commit_pair(target, key, record)
                except (ValueError, OSError) as exc:
                    self.set_scan_hint(str(exc))
                    return
            self.apply_scan_record(key, record)
            self.scan_status.set(selected_device_description(record,key)+'；已填入，请保存配置。')
            return
        try:
            timeout = float(self.variables['timeout'][0].get())
            import math
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError('通信超时须为有限正数')
        except ValueError as exc:
            notices.error(self, '通信参数错误', selected_device_description(record,key)+'；'+str(exc))
            return
        mode = 'AC' if key == 'power_port' else 'DC'
        self.scanning = True
        self.refresh_run_buttons()
        self.scan_status.set(selected_device_description(record,key)+'；正在关闭输出并确认用途…')
        self.scan_pending_bind = (target, key, record[0]) if target else None
        self.start_panel_job(key, record, mode, timeout)

    def start_panel_job(self, key, record, mode, timeout):
        self.scan_panel_timeout = timeout
        self.discovery_job = DiscoveryJob('panel', lambda k,v: self.events.put((k,v)),
                                         key=key, record=record, mode=mode, timeout=timeout)
        self.discovery_job.start()

    def retry_discovery(self):
        """Retry only while serial ports cannot be owned by a running session."""
        if (self.closing or self.scanning or not self.run_finished or getattr(self, '_starting_session', False) or
                getattr(self, 'outlet_busy', False) or getattr(self, 'outlet_probe', None) or
                (self.worker and self.worker.is_alive()) or
                time.monotonic() < getattr(self, 'scan_retry_at', float('inf'))):
            return
        if (getattr(self, 'scan_boot_until', 0) and self.scan_window_open()
                and not getattr(self, 'scan_panel_retries', {})):
            if time.monotonic() >= self.scan_boot_retry:
                self.start_serial_scan()
            return
        pending = getattr(self, 'scan_panel_retries', {})
        ports = getattr(self, 'scan_retry_ports', set())
        if not pending and not ports:
            return
        self.scanning = True
        self.refresh_run_buttons()
        if pending:
            key, record, mode = next(iter(pending.values()))
            self.start_panel_job(key, record, mode, getattr(self, 'scan_panel_timeout', 3.))
        else:
            self.discovery_job = DiscoveryJob('scan', lambda k,v: self.events.put((k,v)),
                                  profiles=self.scan_profiles, only_ports=ports.copy())
            self.discovery_job.start()

    def meter_discovery_profiles(self):
        profiles = []
        variables = getattr(self, 'variables', {})
        try:
            baud = int(variables['meter_baud'][0].get())
            flow = 'xon' if variables['meter_flow'][0].get() == 'True' else 'none'
            if baud > 0:
                profiles.append(dict(baud=baud, bits=8, parity='N', stop=1, flow=flow))
        except (KeyError, ValueError):
            pass
        default_profile = dict(baud=9600, bits=8, parity='N', stop=1, flow='none')
        if default_profile not in profiles:
            profiles.append(default_profile)
        return profiles

    def probe_meter_candidates(self, cancel_event):
        profiles = self.meter_discovery_profiles()
        enumeration = bounded_call('ports', {}, 5., cancel_event)
        if not enumeration['ok']:
            return ('error', [], enumeration.get('error', '串口枚举失败'))
        attached = sorted({p[0] for p in enumeration['value']}, key=_port_sort_key)
        bound_other = {
            row['port'].upper() for row in getattr(self, 'bindings', {}).values()
            if row.get('key') != 'meter_port' and row.get('port')
        }
        candidates = [p for p in attached if p.upper() not in bound_other]
        variables = getattr(self, 'variables', {})
        current_meter = variables.get('meter_port', (None,))[0]
        meter_port = current_meter.get().strip() if current_meter is not None else ''
        power_ports = set()
        for key in ('power_port', 'heater_port'):
            var = variables.get(key, (None,))[0]
            if var is not None and var.get().strip():
                power_ports.add(var.get().strip().upper())
        budget = max(5., len(profiles) * 3. + 2.)
        probed = set()
        if meter_port:
            match = next((p for p in candidates if p.upper() == meter_port.upper()), None)
            if match and match.upper() not in power_ports:
                probed.add(match.upper())
                res = bounded_call('probe', dict(port=match, profiles=profiles), budget, cancel_event)
                if res['ok'] and res['value'][1] == '采集设备':
                    return ('verified', [res['value']], '')
        ordered = ([p for p in candidates if p.upper() not in probed and p.upper() not in power_ports] +
                   [p for p in candidates if p.upper() not in probed and p.upper() in power_ports])
        meters = []
        for port in ordered:
            if cancel_event.is_set():
                return ('cancelled', [], '')
            res = bounded_call('probe', dict(port=port, profiles=profiles), budget, cancel_event)
            if res['ok'] and res['value'][1] == '采集设备':
                meters.append(res['value'])
        return ('found', meters, '')

    def start_auto_meter_scan(self):
        if (self.scanning or self.closing or getattr(self, 'outlet_busy', False)
                or not self.run_finished or (self.worker and self.worker.is_alive())):
            return
        if any(row.get('key') == 'meter_port' for row in getattr(self, 'bindings', {}).values()):
            return
        cancel_event = threading.Event()

        class _AutoMeterJob:
            only_ports = None
            def cancel(self_job):
                cancel_event.set()

        self.discovery_job = _AutoMeterJob()
        self.scanning = True
        self.refresh_run_buttons()

        def worker():
            try:
                outcome = self.probe_meter_candidates(cancel_event)
            except Exception as exc:
                outcome = ('error', [], str(exc))
            self.events.put(('scan_auto_meter', outcome))

        threading.Thread(target=worker, name='auto-meter-scan', daemon=True).start()

    def ensure_meter_port(self, *, required=True):
        if any(row.get('key') == 'meter_port' for row in getattr(self, 'bindings', {}).values()):
            return
        self.refresh_ports()
        meter = self.variables['meter_port'][0].get().strip().upper()
        power = self.variables['power_port'][0].get().strip().upper()
        heater_used = (self.variables['heater_enabled'][0].get() == 'True'
                       or self.variables['heater_temperature_enabled'][0].get() == 'True')
        heater = self.variables['heater_port'][0].get().strip().upper() if heater_used else ''
        conflict = bool(meter and (meter == power or (heater and meter == heater)))
        missing = not meter or (required and meter not in getattr(self, 'port_desc', {}))
        if not missing and not conflict:
            return
        status, meters, error = self.probe_meter_candidates(threading.Event())
        if len(meters) == 1:
            self.apply_scan_record('meter_port', meters[0])
            self.status.set(f'已自动识别 2700 采集串口：{meters[0][0]}')
            new_meter = meters[0][0].strip().upper()
            if new_meter == power:
                raise ValueError(f'已自动识别 2700 采集串口为 {meters[0][0]}，与当前填写的交流驱动串口冲突，请先修改交流驱动串口')
            if heater and new_meter == heater:
                raise ValueError(f'已自动识别 2700 采集串口为 {meters[0][0]}，与当前填写的加热负载串口冲突，请先修改加热负载串口')
            return
        if len(meters) > 1:
            ports = '、'.join(row[0] for row in meters)
            raise ValueError(f'检测到多台 2700 采集设备（{ports}），请在串口下拉框或“设备配置”中选择要使用的串口')
        if required or not meter:
            detail = f'（{error}）' if status == 'error' and error else ''
            raise ValueError('未检测到 Keithley 2700 采集设备，请确认 2700 已开机并连接串口线' + detail)

    def apply_scan_record(self, key, record):
        name, _, identity, profile = record
        self.variables[key][0].set(name)
        self.variables[key.replace('_port', '_baud')][0].set(str(profile['baud']))
        if key == 'meter_port':
            self.variables['meter_flow'][0].set(str(profile['flow'] == 'xon'))
        self.scan_roles = {port: assigned for port, assigned in self.scan_roles.items() if assigned[1] != key}
        self.scan_roles[name] = (identity, key)
        self.render_scan_table()

    def handle_scan_event(self, kind, value):
        retry_ports = getattr(getattr(self, 'discovery_job', None), 'only_ports', None)
        if kind == 'scan_progress':
            if retry_ports is None and self.scan_window_open():
                self.scan_hint.set(value)
            return
        if kind == 'scan_record':
            name, role, identity, profile = value
            if hasattr(self, 'scan_seen') and retry_ports is None:
                self.scan_seen.add(name)
            if not hasattr(self, 'scan_known'):
                self.scan_known, self.scan_retry_ports = {}, set()
            self.scan_known[name] = value
            if hasattr(self, 'outlet_fault'):
                if getattr(identity, 'communication', False):
                    device = self.bound_device(name)
                    booting = (device == getattr(self, 'scan_target', None)
                               and time.monotonic() < getattr(self, 'scan_boot_until', 0))
                    if device and not booting and self.outlet_states.get(device) != 0:
                        self.outlet_fault(name, '串口识别无响应')
                elif role in ('7722电源', '采集设备'):
                    self.outlet_serial_healthy(name, identity)
            if role == '未识别':
                self.scan_retry_ports.add(name)
            else:
                self.scan_retry_ports.discard(name)
            if self.scan_window_open():
                self.render_scan_table()
                if retry_ports is None:
                    self.scan_hint.set(f'已扫描 {name}：{role}')
        else:
            self.scanning = False
            self.scan_retry_at = time.monotonic()+2.
            if kind == 'scan_panel_done':
                key, record, mode = value
                getattr(self, 'scan_panel_retries', {}).pop(record[0], None)
                uncertain = getattr(self, 'scan_uncertain', {})
                if record[0] in uncertain:
                    uncertain.pop(record[0])
                    if not uncertain:
                        self.off_failed = getattr(self, 'scan_prior_off_failed', False)
                binding = self.scan_pending_bind
                if binding and binding[1:] == (key, record[0]):
                    self.scan_pending_bind = None
                    try:
                        self.commit_pair(binding[0], key, record)
                    except (ValueError, OSError) as exc:
                        self.set_scan_hint('面板用途已切换，插座绑定保存失败：' + str(exc))
                        self.refresh_run_buttons()
                        return
                self.apply_scan_record(key, record)
                if not self.bound_device(record[0]) and key in ('power_port', 'heater_port'):
                    panel_locations = getattr(self, 'panel_locations', {})
                    saved = panel_locations.get(key)
                    if saved and saved.get('port') != record[0].upper():
                        updated = dict(panel_locations)
                        updated.pop(key, None)
                        try:
                            self.save_outlet(self.outlet, self.bindings, updated)
                        except OSError:
                            pass
                    if hasattr(self, 'position_candidates'):
                        self.position_candidates.pop(key, None)
                    if hasattr(self, 'position_since'):
                        self.position_since[key] = time.monotonic()
                    self.render_scan_table()
                if hasattr(self, 'outlet_assigned'):
                    self.outlet_assigned(record[0], key, record[2], record[3]['baud'])
                text = selected_device_description(record,key)+f'；已设为{mode}，输出已确认关闭；请查看面板并保存配置。'
                self.set_scan_hint(text)
                self.append(text)
                self.report_status('', source='panel-'+record[0], record=False)
                if not getattr(self, 'scan_panel_retries', {}):
                    self.report_status('', source='discovery', record=False)
            elif kind == 'scan_panel_error':
                error, uncertain = value['error'], value['uncertain']
                record, key = value['record'], value['key']
                if value.get('communication') and hasattr(self, 'outlet_fault'):
                    self.outlet_fault(record[0], '指定电源用途时通信失败')
                if not hasattr(self, 'scan_panel_retries'):
                    self.scan_panel_retries, self.scan_uncertain = {}, {}
                self.scan_panel_retries[record[0]] = (key, record, value['mode'])
                if uncertain:
                    if not self.scan_uncertain:
                        self.scan_prior_off_failed = self.off_failed
                    self.scan_uncertain[record[0]] = record
                self.off_failed = self.off_failed or uncertain
                context = selected_device_description(record,key)
                text = context+'；用途指定失败：'+error
                if uncertain:
                    text += f'；{record[0]}输出关闭未确认，请手动关闭这台电源并检查通信。'
                else:
                    text += f'；{record[0]}输出已确认关闭，未应用本次用途指定。'
                if self.scan_window_open():
                    self.scan_hint.set(text)
                self.report_status(text, 'error', source='panel-'+record[0])
            elif kind == 'scan_done':
                if retry_ports is None and hasattr(self, 'scan_seen'):
                    self.scan_known = {p:r for p,r in self.scan_known.items() if p in self.scan_seen}
                    self.render_scan_table()
                known = list(getattr(self, 'scan_known', {}).values()) or value
                self.refresh_ports(found=[(row[0], row[2]) for row in known], announce=False)
                meters = [row for row in known if row[1] == '采集设备']
                meter_bound = any(row.get('key') == 'meter_port' for row in getattr(self, 'bindings', {}).values())
                if len(meters) == 1 and not meter_bound and not getattr(self, 'scan_target', None) and (retry_ports is None or meters[0][0] in retry_ports):
                    self.apply_scan_record('meter_port', meters[0])
                missing = getattr(self, 'scan_retry_ports', set())
                recovered = sorted(retry_ports - missing) if retry_ports else []
                if retry_ports is None or recovered or self.scan_status.get().startswith('扫描失败：'):
                    parts = ['串口已恢复：'+'、'.join(recovered)] if recovered else []
                    if missing:
                        parts.append('离线串口：'+'、'.join(sorted(missing))+'；空闲时自动重试，可关闭窗口。')
                    elif not recovered:
                        parts.append(f'识别完成：共{len(known)}个串口；7722可指定用途。')
                    text = '；'.join(parts)
                    if self.scan_window_open() and not recovered and not missing:
                        self.scan_hint.set(text)
                    else:
                        self.scan_status.set(text)
                if not missing:
                    self.report_status('', source='discovery', record=False)
                if retry_ports is None:
                    self.finish_binding_scan()
            elif kind == 'scan_auto_meter':
                status, meters, _ = value
                meter_bound = any(row.get('key') == 'meter_port' for row in getattr(self, 'bindings', {}).values())
                if (status in ('verified', 'found') and len(meters) == 1 and not meter_bound
                        and self.run_finished and not self.closing):
                    previous = self.variables['meter_port'][0].get().strip().upper()
                    self.apply_scan_record('meter_port', meters[0])
                    if previous != meters[0][0].strip().upper():
                        self.status.set(f'已自动识别 2700 采集串口：{meters[0][0]}')
            elif kind == 'scan_cancelled':
                self.scan_status.set('已取消串口识别。')
            else:
                message = '扫描失败：'+value
                if self.scan_status.get() != message:
                    self.scan_status.set(message)
            self.refresh_run_buttons()
