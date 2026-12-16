from ui import notices
"""Event-polling and event-handling mixin."""
import math
import queue
import time
from collections import deque
from dataclasses import replace
from tkinter import messagebox
from ui.form import DRIVE_LIMIT_FIELDS
from ui.manual_drive import ManualPowerWindow


# Device discovery shares the scan_ prefix with acquisition statistics.
DISCOVERY_EVENTS = frozenset({
    'scan_progress', 'scan_record', 'scan_done', 'scan_cancelled', 'scan_error',
    'scan_auto_meter', 'scan_panel_done', 'scan_panel_error',
})


class EventsMixin:
    def update_reference_readout(self, temperature=None, status='--'):
        """Use the session configuration and the reference channel's latest Celsius sample."""
        latest = f'{temperature+273.15:.2f}' if temperature is not None and math.isfinite(temperature) else status
        self.reference_readout_table.item('latest', values=(self.cfg.reference_channel,
            f'{self.cfg.heater_trigger_temperature+273.15:.3f}', latest))

    def update_heater_readout(self, voltage=None, current=None, power=None):
        """Replace the heater's single latest-reading row with its own readings."""
        values = tuple(f'{value:.2f}' if value is not None else '--' for value in (voltage, current, power))
        self.heater_readout_table.item('latest', values=values)

    def update_drive_readout(self, voltage=None, current=None, power=None):
        """Replace the single latest-reading row; retain text for the curve window."""
        self.last_drive_readings = (voltage, current, power)
        if self.manual_power_window is not None:
            self.manual_power_window.update_actual(power)
        values = tuple(f'{value:.2f}' if value is not None else '--' for value in (voltage, current, power))
        self.drive_readout_table.item('latest', values=values)
        self.readout.set(f'实测电压 {values[0]} V    实测电流 {values[1]} A    实测功率 {values[2]} W')
        for (key, unit), actual in zip(DRIVE_LIMIT_FIELDS, (voltage, current, power)):
            limit = getattr(self.cfg, key)
            background = self.drive_limit_background
            hint = ''
            if actual is not None and math.isfinite(actual) and actual >= limit * .90:
                background = '#F8B4B4' if actual >= limit * .98 else '#FFE08A'
                hint = f'{actual:.4g} / {limit:g} {unit}'
            entry, reading = self.drive_limit_entries[key]
            entry.configure(background=background, readonlybackground=background)
            reading.configure(text=hint)

    def handle_manual_power(self, state):
        request = self.manual_power_pending
        self.manual_power_pending = None
        self.manual_power_state = state
        message = state['message'] if state else ''
        self.report_status(message, 'warning' if state and state['error'] else 'status', source='manual_power')
        if state and state['target'] is not None:
            if self.manual_power_window is not None:
                self.manual_power_window.update_state(state)
            elif request == 'start' and not state['error'] and self.can_adjust_manual_power():
                self.manual_power_window = ManualPowerWindow(self, state)
        elif self.manual_power_window is not None:
            self.manual_power_window.destroy()

    def report_status(self, text, level='status', source='notice', record=True):
        from ui.notices import StatusCenter
        if not hasattr(self, 'status_center'):
            self.status_center = StatusCenter()
        if level == 'status' and source != 'camera' and any(word in str(text) for word in ('失败','错误','异常','越限','无效','失效','故障','未确认')):
            level = 'error'
        rendered = self.status_center.update(source,text,level)
        if hasattr(self, 'system_text'):
            self.system_text.set(rendered)
        if hasattr(self, 'status_view'):
            self.status_view.display(rendered, alert_line_count=len(self.status_center.alert_lines))
        if record and hasattr(self, 'messages') and text and (not self.messages or self.messages[-1] != str(text)):
            self.messages.append(str(text))

    def bind_status_center(self):
        sources = ((self.status,'notice'), (self.scan_status,'scan'),
                   (self.drive_status,'drive'), (self.acquisition_status,'acquisition'),
                   (self.heater_readout,'heater'), (self.performance_status,'performance'))
        for variable, source in sources:
            variable.trace_add('write',lambda *_, v=variable, name=source:
                               self.report_status(v.get(),source=name))
        # Keep an early configuration error if it happened before widgets existed.
        for variable, source in sources:
            if variable.get():
                self.report_status(variable.get(),source=source)
        self.camera_status.trace_add('write', lambda *_: self.report_status(
            self.camera_status.get(), source='camera', record=False))
        if self.camera_status.get():
            self.report_status(self.camera_status.get(), source='camera', record=False)

    def append(self, text):
        if not self.messages or self.messages[-1] != text:
            self.messages.append(text)
        if any(word in str(text) for word in ('失败','错误','越限','无效','失效','故障','未确认')):
            self.report_status(text,'error')

    def show_sampling_hint(self, field=None):
        if not self.run_finished:
            return
        if self.cfg.multirate:
            if field == 'scan_period_s':
                text = ('采样周期是相邻两轮开始的目标间隔。每轮按顺序读取普通通道，最多连读两路就返回冷头，'
                        '余时连续快采。周期过短时按界面提示自动延长。')
            else:
                text = '多速率试验 · 加热已禁用。每轮先巡检普通通道，余时连续读取冷头。可先点“开始采集”检查实测周期。'
        else:
            text = '无负载试验 · 加热已禁用。点击“运行驱动方案”开始采集和驱动，稳温后显示近10分钟峰峰值。'
        self.report_status(text, source='sampling_hint', record=False)

    def update_scan_cadence(self):
        def intervals(channel):
            times = [p[0] for p in list(self.history.get(channel, ()))[-31:]]
            return [b-a for a,b in zip(times,times[1:])]

        fast = self.cfg.reference_channel
        ref = intervals(fast)
        cycle = self.last_scan_cycle
        if not ref and not cycle:
            self.scan_cadence.set('')
            self.report_status(f'多速率采集中，等待通道 {fast} 的第 2 次读数…', source='sampling_hint', record=False)
            return
        if not self.scan_cadence.get():
            self.report_status('多速率试验 · 加热已禁用。驱动期间任一通道超时将停机。', source='sampling_hint', record=False)
        others = [c.channel for c in self.cfg.channels if c.channel != fast]
        gaps = [(max(intervals(c), default=0.), c) for c in others]
        if len(gaps) <= 2:
            detail = '  '.join(f'{c} {d:.2f} s' if d else f'{c} 等待中' for d,c in gaps)
        else:
            longest, channel = max(gaps)
            detail = f'最慢 {channel}  {longest:.2f} s  待测 {sum(d==0 for d,c in gaps)} 路'
        if cycle:
            header = f"上轮 {cycle['period_s']:.2f} s  冷头 {fast} 共 {cycle['count']} 次"
            stats = (f"间隔平均 {cycle['mean_gap']:.2f} s  最长 {cycle['max_gap']:.2f} s"
                     if 'mean_gap' in cycle else '等待下一次冷头读数')
        else:
            header = '首轮采集中' if others else '仅冷头连续采集'
            stats = f'快采 {fast}  平均 {sum(ref)/len(ref):.2f} s  最长 {max(ref):.2f} s'
        self.scan_cadence.set(header + '\n' + stats
                              + (f'\n近30次最长间隔  {detail}' if detail else ''))

    def poll(self):
        self.controls.ui_heartbeat = time.monotonic()
        if self.camera_monitor:
            update = self.camera_monitor.poll()
            if update is not None:
                self.update_camera_snapshot(update)
        try:
            for _ in range(200):
                kind, value = self.events.get_nowait()
                if kind.startswith('outlet_'):
                    self.outlet_event(kind, value)
                elif kind == 'channel_name_error':
                    self.report_status('记录通道名称更新失败：'+value, 'error', source='channel_names')
                elif kind == 'pid_status':
                    previous_pid = getattr(self, 'pid_snapshot', None)
                    self.pid_snapshot = value
                    self.pid_active = value['active']
                    self.pid_starting = value.get('starting', False)
                    configuration_result = value.get('configuration_result')
                    if configuration_result is True:
                        settings = value['settings']
                        context = '当前控温已应用' if value['active'] else '启动参数已更新'
                        self.pid_tune_status.set(f"{context}  Kp {settings['kp']:g}  Ki {settings['ki']:g}  Kd {settings['kd']:g}\n"
                                                 f"功率范围 {settings['min_power']:g}–{settings['max_power']:g} W  微分滤波 {settings['derivative_filter_s']:g} s")
                    elif configuration_result is False:
                        self.pid_tune_status.set(value['message'])
                    text = value['message']
                    if value['active'] and '请求未执行' not in text:
                        mode_name = {'pid': '交流PID', 'mpc': '预测控温(MPC)', 'mpc_pi': '预测+PI', 'fine_pi': '精细PI', 'neural_pi': '神经+PI'}.get(
                            value.get('control_mode', 'pid'), '交流PID'
                        )
                        phase = value.get('phase')
                        if phase:
                            mode_name += f'({phase})'
                        text = (f"{mode_name}：目标 {value['settings']['target_k']:g} K；"
                                f"当前 {value['temperature_k']:.3f} K；功率目标 {value['output_w']:.3f} W")
                    if value.get('neural_trim_w') is not None and '请求未执行' not in text:
                        text += f"；NN {value['neural_trim_w']:+.3f} W"
                    self.pid_status.set(text)
                    if value['active']:
                        if '请求未执行' not in value['message']:
                            for key, setting in value['settings'].items():
                                variable = self.variables['pid_'+key][0]
                                if variable.get() != str(setting):
                                    variable.set(str(setting))
                            target_var = getattr(self, 'pid_dialog_values', {}).get('target_k')
                            if target_var is not None and (not previous_pid or previous_pid['settings']['target_k'] != value['settings']['target_k']):
                                target_var.set(str(value['settings']['target_k']))
                            max_var = getattr(self, 'pid_dialog_values', {}).get('max_power')
                            if max_var is not None and max_var.get() != str(value['settings']['max_power']):
                                max_var.set(str(value['settings']['max_power']))
                        error = value['temperature_k']-value['settings']['target_k']
                        self.pid_terms.set(f"温差 {error:+.4f} K；P {value['p']:+.4f} W；"
                                           f"I {value['i']:+.4f} W；D {value['d']:+.4f} W")
                    else:
                        self.pid_terms.set('温差 -- K；P -- W；I -- W；D -- W')
                    if '请求未执行' in value['message']:
                        self.report_status(value['message'], 'warning', source='pid')
                    elif configuration_result is True or not value['active']:
                        self.report_status(value['message'], source='pid')
                elif kind in ('data_folder_opened', 'data_folder_open_failed'):
                    self.open_data_folder_button.configure(state='normal')
                    self.report_status(value, 'error' if kind == 'data_folder_open_failed' else 'status',
                                       source='recording')
                elif kind in ('nn_train_done', 'nn_train_failed'):
                    self.train_nn_button.configure(state='normal', text='神经网络训练')
                    if kind == 'nn_train_failed':
                        self.report_status(value, 'error', source='nn_train')
                        notices.error(self, '神经网络训练失败', value)
                    else:
                        real_files = len(value.get('real_files', ()))
                        real_n = value.get('real_samples', 0)
                        sim_n = value.get('sim_train_samples', 0)
                        cv = value.get('cross_run_real_eval') or {}
                        sim_ev = value.get('sim_eval') or {}
                        summary = f'神经网络训练完成：仿真 {sim_n} 样本，实测 {real_files} 个文件（{real_n} 样本），权重已更新。'
                        detail_lines = [summary]
                        if cv:
                            detail_lines.append(
                                f"跨趟留出验证（{cv.get('held_out_group', '')}，{cv['samples']} 窗口）："
                                f"30s MAE {cv['base_mae_k']:.4f} K → {cv['hybrid_mae_k']:.4f} K；"
                                f"最低温 MAE {cv['base_min_temp_mae_k']:.4f} K → {cv['hybrid_min_temp_mae_k']:.4f} K。"
                            )
                        elif sim_ev:
                            detail_lines.append(
                                f"仿真留出验证（{sim_ev['samples']} 窗口）："
                                f"30s MAE {sim_ev['base_mae_k']:.4f} K → {sim_ev['hybrid_mae_k']:.4f} K。"
                            )
                        if self.session_active():
                            self.controls.requests.put({'kind': 'reload_thermal_model'})
                            detail_lines.append('当前运行中的预测器已热加载新权重。')
                        self.report_status(summary, source='nn_train')
                        notices.info(self, '神经网络训练完成', '\n'.join(detail_lines))
                elif kind in DISCOVERY_EVENTS:
                    self.handle_scan_event(kind, value)
                elif kind == 'manager_started':
                    self.manager_pid = value['pid']
                elif kind == 'manager_failed':
                    self.pid_active = False
                    self.pid_starting = False
                    self.pid_status.set('管理进程失联，PID输出状态未确认')
                    self.pid_tune_status.set('')
                    self.off_failed = True
                    self.controls.drive_ready.clear()
                    self.drive_limits_pending = False
                    self.handle_manual_power(None)
                    self.update_drive_readout()
                    self.report_status(value, 'alarm')
                elif kind == 'manager_state':
                    self.manager_pid = value['pid']
                    self.rollback_pending=value.get('rollback_pending',False)
                elif kind == 'rollback_status':
                    self.report_status(value,source='runtime')
                elif kind == 'drive_clock':
                    from session.timing import DriveClock
                    if not hasattr(self, 'drive_clock'):
                        self.drive_clock = DriveClock()
                    self.drive_clock.update(value)
                elif kind == 'performance_aborted':
                    performance = getattr(self.controls,'performance',None)
                    if performance:
                        performance.phase='aborted'
                        performance.ready.clear()
                    self.performance_status.set(value)
                    self.append(value)
                elif kind == 'performance_stats':
                    if hasattr(self, 'performance_stats'):
                        first = not self.performance_stats.get()
                        self.performance_stats.set(value)
                        if first and getattr(self, 'no_load_test', False) and not self.cfg.multirate:
                            self.report_status('无负载试验 · 加热已禁用。', source='sampling_hint', record=False)
                elif kind == 'program_test_ready':
                    self.controls.program_test_ready=value['ready']
                    self.controls.program_index=value['index']
                elif kind in ('performance_status','simc_progress'):
                    if hasattr(self, 'performance_status'):
                        self.performance_status.set(value)
                    self.status.set(value)
                    if kind=='performance_status':
                        self.append(value)
                elif kind == 'recovery_status':
                    self.status.set(value)
                    self.acquisition_status.set(value)
                    self.append(value)
                    if '2700通信中断' in value:
                        self.update_reference_readout(status='通信中断')
                        for item in self.table.get_children():
                            self.table.set(item, 'temp', '通信中断')
                            self.table.set(item, 'resistance', '通信中断')
                elif kind == 'measurement_fault':
                    self.update_reference_readout(status='采集失效')
                    self.report_status(value,'alarm')
                    self.acquisition_status.set('采集失效：'+value)
                    if self.drive_busy:
                        self.drive_status.set('测温故障保护：正在关断电源…')
                    for item in self.table.get_children():
                        self.table.set(item, 'temp', '采集失效')
                        self.table.set(item, 'resistance', '采集失效')
                    self.status.set(value)
                    self.append(value)
                elif kind == 'connection_recovered':
                    previous = value.get('previous')
                    if previous and hasattr(self, 'status_center'):
                        for source, (text, _) in list(self.status_center.alerts.items()):
                            if text == previous:
                                self.status_center.alerts.pop(source)
                    variable = {'drive':self.drive_status, 'heater':self.heater_readout,
                                'meter':self.acquisition_status}[value['role']]
                    variable.set(value['text'])
                    self.status.set(value['text'])
                    self.append(value['text'])
                elif kind == 'shutdown_pending':
                    self.off_failed = True
                    self.report_status(value, 'alarm', source='shutdown')
                elif kind == 'shutdown_confirmed':
                    self.report_status('', source='shutdown', record=False)
                    self.drive_status.set(value)
                    if self.heater_busy:
                        self.heater_readout.set('加热7722：输出已确认关闭')
                    self.off_failed = False
                    self.status.set(value)
                    self.append(value)
                elif kind == 'acquisition_starting':
                    self.update_reference_readout()
                    self.acquisition_busy = True
                    self.acquisition_status.set(value)
                    self.append(value)
                elif kind == 'heater_starting':
                    self.heater_busy = True
                    self.update_heater_readout()
                    self.heater_readout.set(value)
                    self.append(value)
                elif kind == 'heater_status':
                    self.heater_readout.set(value)
                    self.append(value)
                elif kind in ('status', 'alarm'):
                    if kind == 'alarm':
                        self.report_status(value,'alarm')
                    if self.heater_busy and (kind == 'alarm' or '加热' in value):
                        self.heater_readout.set(value)
                    if '2700' in value or '采集' in value or '通道' in value:
                        self.acquisition_status.set(value)
                    if '7722' in value or '驱动' in value or '电源' in value or kind == 'alarm' and self.drive_busy:
                        self.drive_status.set(value)
                    self.status.set(value)
                    self.append(value)
                elif kind == 'heater_sample':
                    self.update_heater_readout(value['voltage'], value['current'], value['power'])
                    state = '已达标' if value['reached'] else '调节中'
                    unit = 'V' if value['control'] == 'voltage' else 'W'
                    self.heater_readout.set(f"DC 目标 {value['target']:g} {unit}，{state}（{value['voltage']:.3f} V / {value['current']:.4f} A / {value['power']:.3f} W）")
                elif kind == 'drive_sample':
                    self.update_drive_readout(value.get('voltage'), value.get('current'), value.get('power'))
                elif kind == 'manual_power':
                    self.handle_manual_power(value)
                elif kind == 'drive_limits_result':
                    self.drive_limits_pending = False
                    if 'limits' in value:
                        limits = value['limits']
                        if 'max_power' in limits:
                            self.cfg = replace(self.cfg, **limits, pid_max_power=limits['max_power'])
                            self.variables['pid_max_power'][0].set(str(limits['max_power']))
                            max_var = getattr(self, 'pid_dialog_values', {}).get('max_power')
                            if max_var is not None and getattr(self, 'pid_window', None) is not None and self.pid_window.winfo_exists():
                                max_var.set(str(limits['max_power']))
                        else:
                            self.cfg = replace(self.cfg, **limits)
                        self.update_drive_readout(*self.last_drive_readings)
                        self.report_status('7722已确认新的交流保护上限。', source='drive_limits')
                    else:
                        self.report_status('保护上限未应用：'+value['error'], 'warning', source='drive_limits')
                elif kind == 'scan_cycle':
                    self.last_scan_cycle = value
                    if value is None:
                        self.scan_cadence.set('')
                    elif self.controls.acquisition.is_set():
                        self.update_scan_cadence()
                elif kind == 'sample':
                    reference = self.cfg.reference_channel
                    if reference in value['temperatures']:
                        self.update_reference_readout(value['temperatures'][reference], status='无效/超范围')
                    for c, t in value['temperatures'].items():
                        r = value['resistances'][c]
                        if self.table.exists(str(c)):
                            self.table.set(str(c), 'temp', f'{t+273.15:.3f}' if t is not None else '无效/超范围')
                            self.table.set(str(c), 'resistance', (f'{r:.4f}' if math.isfinite(r) and abs(r) < 1e30 else str(r)) if isinstance(r, (int, float)) else str(r))
                        valid_r = r if isinstance(r, (int, float)) and math.isfinite(r) and abs(r) < 1e30 else None
                        self.history.setdefault(c, deque(maxlen=600)).append((value['sample_elapsed_s'][c], t+273.15 if t is not None else None, valid_r))
                    if value['power'] is not None:
                        self.power_history.append((value['elapsed_min']*60, value['power']))
                    if 'forecast' in value:
                        self.temp_forecast = value['forecast']
                        self.temp_forecast_label = value.get('forecast_label', '')
                    self.draw()
                    if not self.stop_event.is_set():
                        acq_text = '2700采集中' if self.controls.acquisition.is_set() else '2700未采集'
                        if hasattr(self, 'scan_cadence') and self.controls.acquisition.is_set():
                            self.update_scan_cadence()
                        if self.controls.acquisition.is_set() and self.heater_busy:
                            acq_text += '（加热中，停止采集已锁定）'
                        if value['power'] is not None and value['drive_target'] is not None and self.controls.drive.is_set():
                            unit = 'V' if value['drive_mode'] == 'voltage' else 'W'
                            drive_text = f"7722驱动 阶段{value['stage']}，{value['drive_target']:g}{unit}"
                        else:
                            drive_text = '7722未驱动'
                        errors = value.get('measurement_errors', {})
                        warning = '；'+'、'.join(f'{ch}: {msg}' for ch, msg in errors.items()) if errors else ''
                        if self.controls.acquisition.is_set():
                            self.acquisition_status.set(acq_text+warning)
                        if self.controls.drive.is_set():
                            self.drive_status.set(drive_text)
                elif kind == 'drive_done':
                    self.drive_limits_pending = False
                    self.handle_manual_power(None)
                    self.drive_source = None
                    self.pid_starting = False
                    self.drive_status.set(value['error'] or ('交流驱动已停止，输出已关闭' if value['off_ok'] else '输出未确认关闭'))
                    self.drive_busy = False
                    self.active_profile = None
                    self.off_failed = self.off_failed or not value['off_ok']
                    self.update_drive_readout()
                    self.append(value['error'] or '驱动已停止，电源输出已关闭。')
                elif kind == 'heater_done':
                    self.heater_busy = False
                    self.update_heater_readout()
                    self.off_failed = self.off_failed or not value['off_ok']
                    self.heater_readout.set(value['error'] or ('加热已停止，DC输出已关闭' if value['off_ok'] else '加热关断未确认'))
                    self.append(self.heater_readout.get())
                elif kind == 'acquisition_done':
                    if hasattr(self, 'scan_cadence'):
                        self.last_scan_cycle = None
                        self.scan_cadence.set('')
                    self.update_reference_readout()
                    stopped = '多速率采集已停止' if hasattr(self, 'scan_cadence') else '2700采集已停止'
                    self.acquisition_status.set(value['error'] or stopped)
                    self.acquisition_busy = False
                    self.append(value['error'] or stopped+'。')
                elif kind == 'done':
                    self.drive_limits_pending = False
                    self.handle_manual_power(None)
                    self.pid_active = False
                    self.pid_starting = False
                    self.pid_status.set('')
                    self.pid_tune_status.set('')
                    self.update_reference_readout()
                    self.update_drive_readout()
                    if getattr(self.controls, 'performance', None) and hasattr(self, 'performance_status'):
                        self.performance_status.set(value['error'] or '性能点测试已结束。')
                    self.run_finished = True
                    if getattr(self, 'no_load_test', False):
                        if hasattr(self, 'scan_cadence'):
                            self.scan_cadence.set('')
                        self.show_sampling_hint()
                    self.acquisition_busy = self.drive_busy = self.heater_busy = False
                    self.active_profile = None
                    self.off_failed = self.off_failed or not value['off_ok']
                    self.status.set(value['error'] or '采集与驱动均已停止。')
                    self.append(self.status.get())
        except queue.Empty:
            pass
        if 'session_busy' in self.status_center.alerts and not self.session_active():
            self.report_status('', source='session_busy', record=False)
        if self.pending_profile_save and not self.closing and not self.session_active() and not self.off_failed:
            self.pending_profile_save()
        if hasattr(self, 'drive_clock'):
            clock_text = self.drive_clock.text()
            if getattr(self,'drive_source',None)=='manual':
                clock_text = clock_text.replace('方案运行时间','手动驱动时间')
            if clock_text != getattr(self, '_clock_text', None):
                self._clock_text = clock_text
                self.report_status(clock_text,source='runtime',record=False)
        self.refresh_run_buttons()
        self.poll_curves()
        self.retry_outlet_probe()
        self.retry_discovery()
        if self.closing and self.idle_check is None and not self.outlet_busy and (not self.worker or not self.worker.is_alive()):
            if self.off_failed and not getattr(self, 'scan_uncertain', {}):
                self.closing = False
                notices.error(self, '输出状态未确认', '请手动关闭电源并检查通信；窗口保留报警。')
            else:
                self.destroy()
                return
        self.after(100, self.poll)
