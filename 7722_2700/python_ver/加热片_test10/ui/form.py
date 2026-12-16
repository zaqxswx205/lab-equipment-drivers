from ui import notices
"""Form fields and channel-editing mixin."""
import tkinter as tk
from tkinter import messagebox, ttk

from core import Channel, Config, available_channels
from communication.multirate import scan_timing
from model.rtd_curves import CURVE_LABELS, CURVE_KEYS, curve_limits
from model.channels import clean_channel_name


DRIVE_LIMIT_FIELDS = (
    ('max_voltage', 'V'),
    ('max_current', 'A'),
    ('max_power', 'W'),
)


FIELDS = [
    ('7722 交流驱动', 'frequency', '交流频率(Hz)'),
    ('7722 交流驱动', 'max_voltage', '最大电压(V)'),
    ('7722 交流驱动', 'max_current', '最大电流(A)'),
    ('7722 交流驱动', 'max_power', '最大功率(W)'),
    ('7722 加热负载', 'heater_power', '目标功率(W)'),
    ('7722 加热负载', 'heater_max_voltage', '保护电压(V)'),
    ('7722 加热负载', 'heater_max_current', '最大电流(A)'),
    ('7722 加热负载', 'heater_max_power', '最大功率(W)'),
    ('2700 采集与保护', 'settle', '采样稳定时间(s)'),
    ('2700 采集与保护', 'interval', '通道采样间隔(s)'),
    ('2700 采集与保护', 'reference_channel', '参考温度通道'),
    ('2700 采集与保护', 'heater_trigger_temperature', '加热触发温度(K)'),
]


class FormMixin:
    def collect(self):
        self.commit_channel_name()
        cfg = Config(pid_power_slew_v_s=self.cfg.pid_power_slew_v_s,
                     interval=self.cfg.interval,
                     multirate=self.cfg.multirate, nplc=self.cfg.nplc,
                     pid_power_tolerance_rel=self.cfg.pid_power_tolerance_rel,
                     pid_power_timeout=self.cfg.pid_power_timeout)
        for key, (var, cls) in self.variables.items():
            try:
                value = var.get() == 'True' if cls is bool else cls(var.get())
            except ValueError:
                if key == 'reference_channel' and cfg.multirate:
                    raise ValueError('请重新选择冷头温度通道') from None
                if key in getattr(self, 'rate_entries', {}):
                    raise ValueError('采集间隔请填写以秒为单位的数字') from None
                raise
            if key == 'heater_control':
                value = {'恒定电压': 'voltage', '恒定功率': 'power'}[value]
            if key == 'heater_trigger_action':
                value = {'到温度开启': 'on', '到温度关闭': 'off'}[value]
            if key == 'heater_trigger_temperature':
                value = round(value-273.15, 10)
            setattr(cfg, key, value)
        cfg.pid_max_power = cfg.max_power
        if cfg.heater_control == 'voltage':
            cfg.heater_voltage = cfg.heater_max_voltage
        cfg.channels = []
        for item in self.table.get_children():
            cfg.channels.append(Channel(int(self.table.set(item, 'channel')), float(self.table.set(item, 'lead')),
                                        round(float(self.table.set(item, 'min_temperature'))-273.15, 10), round(float(self.table.set(item, 'max_temperature'))-273.15, 10),
                                        sensor_type=self.table.set(item, 'sensor_type').lower(),
                                        sensor_curve=CURVE_KEYS[self.table.set(item, 'sensor_curve')],
                                        name=self.channel_names.get(int(self.table.set(item, 'channel')), '')))
        cfg.validate()
        return cfg

    def measurement_settings(self):
        cfg = Config()
        for key in self.measurement_combos:
            setattr(cfg, key, int(self.variables[key][0].get()))
        return cfg

    def update_lead_editor(self, event=None):
        cfg = self.measurement_settings()
        _, wires = cfg.measurement_for(int(self.channel_vars['channel'].get()))
        if wires == 4:
            self.channel_vars['lead_ohm'].set('0')
        self.lead_entry.configure(state='disabled' if wires == 4 else 'normal')

    def refresh_scan_plan(self, *_):
        ids = self.table.get_children()
        if self.variables['reference_channel'][0].get() not in ids:
            self.scan_plan_text.set('请选择冷头温度通道')
            return
        try:
            slow = float(self.variables['slow_interval_s'][0].get())
            fast = float(self.variables['fast_interval_s'][0].get())
        except ValueError:
            self.scan_plan_text.set('请填写慢采和快采间隔')
            return
        count = len(ids) - 1
        try:
            timing = scan_timing(count, slow, fast)
        except ValueError as exc:
            self.scan_plan_text.set(str(exc))
            return
        summary = f'冷头连读 {timing.fast_s:g} s'
        if count:
            summary += (f'  ·  慢采 {count} 路 × {timing.slow_s:g} s\n'
                        f'预计一轮 {timing.period_s:g} s  ·  慢采超时 {timing.timeout_s:g} s')
        else:
            summary += '  ·  无慢采通道'
        self.scan_plan_text.set(summary)

    def refresh_fast_fields(self, *_):
        channel = self.channel_vars['channel'].get()
        enabled = (self.run_finished and not self.cold_head_combo.instate(['disabled'])
                   and channel == self.variables['reference_channel'][0].get()
                   and self.table.exists(channel))
        self.rate_entries['fast_interval_s'].configure(state='normal' if enabled else 'disabled')

    def update_measurement_options(self, event=None):
        if not self.run_finished:
            for key in self.measurement_combos:
                self.variables[key][0].set(str(getattr(self.cfg, key)))
            return
        cfg = self.measurement_settings()
        allowed = cfg.available_channels()
        if hasattr(self, 'cold_head_combo'):
            options = self.table.get_children()
            self.cold_head_combo.configure(values=options)
            if self.cold_head_combo.get() not in options:
                self.cold_head_combo.set('')
            self.refresh_scan_plan()
        self.channel_combo.configure(values=allowed)
        if int(self.channel_vars['channel'].get()) not in allowed:
            self.channel_vars['channel'].set(str(allowed[0]))
        self.update_lead_editor()
        invalid, cleared = [], False
        for item in self.table.get_children():
            channel = int(self.table.set(item, 'channel'))
            module, wires = cfg.measurement_for(channel)
            offset = 10 if module == 7700 else 20
            self.table.set(item, 'module', module)
            self.table.set(item, 'wires', wires)
            if channel not in allowed:
                invalid.append(str(channel))
            self.table.set(item, 'pair', str(channel+offset) if wires == 4 and channel in allowed else '--')
            if wires == 4:
                cleared |= float(self.table.set(item, 'lead')) != 0
                self.table.set(item, 'lead', '0.0')
        hints = []
        for slot in (1, 2):
            module, wires = cfg.measurement_for(slot*100+1)
            last = available_channels(module, wires, slot)[-1]
            hints.append(f'Slot {slot}: {module}/{wires}线 {slot*100+1}–{last}')
        hint = '；'.join(hints)
        if invalid:
            hint += '。请删除不兼容通道：'+ '、'.join(invalid)
        self.measurement_hint.set(hint)
        if event is not None:
            self.status.set('槽位测温设置已修改；'+('四线槽位的两线补偿已清零。' if cleared else '保存或启动后生效。'))
            self.preview_profile()

    def update_heater_mode(self, _event=None):
        voltage_mode = self.variables['heater_control'][0].get() == '恒定电压'
        self.heater_voltage_label.configure(text='设定电压(V)' if voltage_mode else '保护电压(V)')
        for key, entry in self.heater_target_entries.items():
            active = key == 'heater_max_voltage' or not voltage_mode
            entry.configure(state='normal' if active else 'disabled')

    def update_curve_editor(self, _event=None):
        """Keep edited protection limits inside the newly selected curve."""
        curve = CURVE_KEYS[self.channel_vars['sensor_curve'].get()]
        low, high = curve_limits(curve)
        for key, fallback in (('min_temperature', low), ('max_temperature', high)):
            try:
                value = float(self.channel_vars[key].get())
            except ValueError:
                value = float('nan')
            if not low <= value <= high:
                self.channel_vars[key].set(str(fallback))
        if float(self.channel_vars['min_temperature'].get()) >= float(self.channel_vars['max_temperature'].get()):
            self.channel_vars['min_temperature'].set(str(low))
            self.channel_vars['max_temperature'].set(str(high))

    def add_channel(self):
        if not self.idle():
            return
        try:
            self.commit_channel_name()
            v = self.channel_vars
            c = Channel(int(v['channel'].get()), float(v['lead_ohm'].get()),
                        round(float(v['min_temperature'].get())-273.15, 10), round(float(v['max_temperature'].get())-273.15, 10),
                        sensor_type=v['sensor_type'].get().lower(),
                        sensor_curve=CURVE_KEYS[v['sensor_curve'].get()],
                        name=clean_channel_name(v['name'].get()))
            test = self.measurement_settings()
            test.reference_channel = c.channel
            test.channels = [c]
            test.validate()
            module, wires = test.measurement_for(c.channel)
            key = str(c.channel)
            pair = c.channel + (10 if module == 7700 else 20) if wires == 4 else '--'
            self.channel_names[c.channel] = c.name
            values = (c.channel, c.name, c.sensor_type.capitalize(), CURVE_LABELS[c.sensor_curve], module, wires, pair, c.lead_ohm, round(c.min_temperature+273.15, 10), round(c.max_temperature+273.15, 10), '--', '--')
            if self.table.exists(key):
                self.table.item(key, values=values)
            else:
                self.table.insert('', 'end', iid=key, values=values)
            self.update_measurement_options()
            self.preview_profile()
            self.refresh_plot_channels()
        except Exception as exc:
            notices.error(self, '通道无效', str(exc))

    def remove_channel(self):
        if self.idle():
            self.commit_channel_name()
            for item in self.table.selection():
                self.table.delete(item)
                self.channel_names.pop(int(item), None)
            self.load_channel_name()
            self.update_measurement_options()
            self.preview_profile()
            self.refresh_plot_channels()

    def select_channel(self, _=None):
        if self.table.selection():
            item = self.table.selection()[0]
            self.channel_vars['channel'].set(self.table.set(item, 'channel'))
            self.channel_vars['lead_ohm'].set(self.table.set(item, 'lead'))
            self.channel_vars['sensor_type'].set(self.table.set(item, 'sensor_type'))
            self.channel_vars['sensor_curve'].set(self.table.set(item, 'sensor_curve'))
            for key in ('min_temperature', 'max_temperature'):
                self.channel_vars[key].set(self.table.set(item, key))
            self.update_lead_editor()
