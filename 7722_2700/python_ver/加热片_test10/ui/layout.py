"""Tk widget layout construction mixin."""
import tkinter as tk
from collections import deque
from tkinter import ttk

from core import Channel, Config, available_channels
from ui.form import DRIVE_LIMIT_FIELDS, FIELDS
from ui.ports import serial_port_list
from model.rtd_curves import CURVE_LABELS
from ui.status_view import StatusView


class LayoutMixin:
    def add_rate_field(self, parent, key, label, width, *, row=None):
        value = getattr(self.cfg, key)
        var = tk.StringVar(value=str(value))
        self.variables[key] = (var, type(value))
        caption = ttk.Label(parent, text=label)
        entry = ttk.Entry(parent, textvariable=var, width=width)
        if row is None:
            caption.pack(side='left', padx=(6, 3))
            entry.pack(side='left')
        else:
            caption.grid(row=row, column=0, sticky='w', padx=(0, 8), pady=2)
            entry.grid(row=row, column=1, sticky='w', pady=2)
        self.rate_entries[key] = entry
        entry.bind('<FocusIn>', lambda _: self.show_sampling_hint(key))
        entry.bind('<FocusOut>', lambda _: self.show_sampling_hint())

    def build(self):
        self.performance_status = tk.StringVar(value='')
        self.performance_stats = tk.StringVar(value='')
        self.status = tk.StringVar(value='')
        self.drive_status = tk.StringVar(value='交流驱动未运行')
        self.acquisition_status = tk.StringVar(value='2700未采集')
        self.scan_status = tk.StringVar(value='')
        self.readout = tk.StringVar(value='实测电压 -- V    实测电流 -- A    实测功率 -- W')
        self.pid_status = tk.StringVar(value='')
        self.pid_tune_status = tk.StringVar(value='')
        self.pid_terms = tk.StringVar(value='温差 -- K；P -- W；I -- W；D -- W')
        self.settings_page = ttk.Frame(self)
        self.settings_page.pack(fill='both', expand=True)
        settings_top = ttk.Frame(self.settings_page)
        settings_top.pack(fill='x', padx=10, pady=(4, 0))
        settings_top.columnconfigure(0, weight=3, minsize=900)
        settings_top.columnconfigure(1, weight=1, minsize=340)
        panels = ttk.LabelFrame(settings_top, text='设备设置', padding=8)
        panels.grid(row=0, column=0, sticky='nsew', padx=(0, 6))
        panels.columnconfigure((0, 1, 2), weight=1)
        control = ttk.LabelFrame(panels, text='7722 交流驱动', padding=8)
        control.grid(row=0, column=0, sticky='nsew', padx=(0, 6))
        heating = ttk.LabelFrame(panels, text='7722 加热负载', padding=8)
        heating.grid(row=0, column=1, sticky='nsew', padx=6)
        tuning = ttk.LabelFrame(panels, text='2700 采集与保护', padding=8)
        tuning.grid(row=0, column=2, sticky='nsew', padx=(6, 0))
        groups = {'7722 交流驱动': control, '7722 加热负载': heating, '2700 采集与保护': tuning}
        self.port_combos = {}
        self.port_desc = {}
        self.port_devs = []
        for frame, key in ((control, 'power_port'), (heating, 'heater_port'), (tuning, 'meter_port')):
            frame.columnconfigure(1, weight=1)
            ttk.Label(frame, text='串口号').grid(row=0, column=0, sticky='w', padx=(0, 8), pady=2)
            var = tk.StringVar(value=getattr(self.cfg, key))
            self.variables[key] = (var, str)
            combo = ttk.Combobox(frame, textvariable=var, width=10)
            combo.grid(row=0, column=1, sticky='w', pady=2)
            combo.bind('<Button-1>', lambda _e: self.refresh_ports())
            self.port_combos[key] = combo
        for key in ('power_baud', 'heater_baud', 'meter_baud', 'meter_flow', 'timeout', 'heartbeat_interval', 'heartbeat_timeout'):
            self.variables[key] = (tk.StringVar(value=str(getattr(self.cfg, key))), type(getattr(self.cfg, key)))
        for key in ('profile_file', 'power_slew_v_s', 'power_tolerance_rel', 'power_timeout'):
            self.variables[key] = (tk.StringVar(value=str(getattr(self.cfg, key))), type(getattr(self.cfg, key)))
        from temperature_pid import PIDSettings
        for key in PIDSettings.__dataclass_fields__:
            self.variables['pid_'+key] = (tk.StringVar(value=str(getattr(self.cfg, 'pid_'+key))), float)
        self.variables['heater_enabled'] = (tk.StringVar(value=str(self.cfg.heater_enabled)), bool)
        self.refresh_ports()
        ttk.Label(heating, text='控制方式（DC）').grid(row=1, column=0, sticky='w', pady=2)
        self.variables['heater_control'] = (tk.StringVar(value='恒定电压' if self.cfg.heater_control == 'voltage' else '恒定功率'), str)
        self.heater_mode_combo = ttk.Combobox(heating, textvariable=self.variables['heater_control'][0],
                                             values=('恒定电压', '恒定功率'), state='readonly', width=10)
        self.heater_mode_combo.grid(row=1, column=1, sticky='w', pady=2)
        self.heater_mode_combo.bind('<<ComboboxSelected>>', self.update_heater_mode)
        self.heater_target_entries = {}
        self.drive_limit_entries = {}
        self.drive_limit_background = ttk.Style(self).lookup('TEntry', 'fieldbackground') or 'white'
        drive_limit_keys = dict(DRIVE_LIMIT_FIELDS)
        counts = dict.fromkeys(groups, 1)
        counts['7722 加热负载'] = 2
        defaults = Config()
        for group, key, label in FIELDS:
            if self.cfg.multirate and key == 'interval':
                # The 0.5 s drive tick remains separate from meter scheduling.
                self.rate_entries = {}
                self.add_rate_field(tuning, 'slow_interval_s', '慢采间隔(s)', 10, row=counts[group])
                self.scan_plan_text = tk.StringVar()
                ttk.Label(tuning, textvariable=self.scan_plan_text, justify='left').grid(
                    row=counts[group]+1, rowspan=2, column=0, columnspan=2, sticky='w', pady=2)
                counts[group] += 3
                continue
            if self.cfg.multirate and key == 'reference_channel':
                label = '冷头温度'
            i = counts[group]
            counts[group] += 1
            frame = groups[group]
            frame.columnconfigure(1, weight=1)
            field_label = ttk.Label(frame, text=label)
            field_label.grid(row=i, column=0, sticky='w', padx=(0, 8), pady=2)
            if key == 'heater_max_voltage':
                self.heater_voltage_label = field_label
            initial = getattr(self.cfg, key)
            if key == 'heater_trigger_temperature':
                initial = round(initial+273.15, 10)
            if key == 'heater_max_voltage' and self.cfg.heater_control == 'voltage':
                initial = self.cfg.heater_voltage
            var = tk.StringVar(value=str(initial))
            self.variables[key] = (var, type(getattr(defaults, key)))
            if key in drive_limit_keys:
                field = ttk.Frame(frame)
                field.grid(row=i, column=1, sticky='w', pady=2)
                widget = tk.Entry(field, textvariable=var, width=10, background=self.drive_limit_background)
                widget.pack(side='left', ipadx=1, ipady=1)
                widget.bind('<Return>', self.apply_drive_limits)
                widget.bind('<FocusOut>', self.apply_drive_limits)
                reading = ttk.Label(field, width=16)
                reading.pack(side='left', padx=(6, 0))
                self.drive_limit_entries[key] = (widget, reading)
            elif self.cfg.multirate and key == 'reference_channel':
                self.cold_head_combo = ttk.Combobox(frame, textvariable=var, width=10, state='readonly')
                self.cold_head_combo.grid(row=i, column=1, sticky='w', pady=2)
            else:
                widget = ttk.Combobox(frame, textvariable=var, values=('AC', 'DC'), width=10, state='readonly') if key == 'mode' else ttk.Entry(frame, textvariable=var, width=10)
                widget.grid(row=i, column=1, sticky='w', pady=2)
            if key in ('heater_max_voltage', 'heater_power'):
                self.heater_target_entries[key] = widget
            if self.cfg.multirate and key == 'settle':
                widget.configure(state='readonly')
        self.variables['max_power'][0].trace_add('write', self.sync_pid_max_power)
        self.sync_pid_max_power()
        self.variables['heater_temperature_enabled'] = (tk.StringVar(value=str(self.cfg.heater_temperature_enabled)), bool)
        self.variables['heater_trigger_action'] = (tk.StringVar(value='到温度开启' if self.cfg.heater_trigger_action == 'on' else '到温度关闭'), str)
        ttk.Checkbutton(tuning, text='温度控制加热', variable=self.variables['heater_temperature_enabled'][0],
                        state='disabled' if getattr(self, 'no_load_test', False) else 'normal',
                        onvalue='True', offvalue='False').grid(row=counts['2700 采集与保护'], column=0, sticky='w', pady=2)
        ttk.Combobox(tuning, textvariable=self.variables['heater_trigger_action'][0], values=('到温度开启', '到温度关闭'),
                     state='readonly', width=10).grid(row=counts['2700 采集与保护'], column=1, sticky='w', pady=2)
        counts['2700 采集与保护'] += 1
        self.update_heater_mode()
        for group, frame in groups.items():
            frame.rowconfigure(tuple(range(counts[group])), weight=int(frame is not control), uniform='settings')
        ttk.Label(heating, text='输出固定 DC；功率模式自动反馈调压。', wraplength=230).grid(row=counts['7722 加热负载'], column=0, columnspan=2, sticky='w')
        counts['7722 加热负载'] += 1
        self.heater_readout = tk.StringVar(value='加热7722：未运行')
        actions = ttk.Frame(panels)
        actions.grid(row=1, column=0, columnspan=3, sticky='ew', pady=(8, 0))
        actions.columnconfigure(1, weight=1)
        actions.rowconfigure((0, 1), weight=1)
        scan_row = ttk.Frame(actions)
        scan_row.grid(row=0, column=0, sticky='ew')
        self.scan_button = ttk.Button(scan_row, text='设备配置', command=self.scan_devices)
        self.scan_button.pack(side='left')
        self.save_button = ttk.Button(scan_row, text='保存配置', command=self.save)
        self.save_button.pack(side='left', padx=(8, 0))
        self.curves_button = ttk.Button(scan_row, text='打开实时曲线', command=self.open_curves)
        self.curves_button.pack(side='left', padx=(8, 0))
        self.camera_button = ttk.Button(scan_row, text='相机监护…', command=self.open_camera_monitor)
        self.camera_button.pack(side='left', padx=(8, 0))
        self.train_nn_button = ttk.Button(scan_row, text='神经网络训练', command=self.train_neural_network)
        self.train_nn_button.pack(side='left', padx=(8, 0))
        self.camera_status = tk.StringVar(value=self.camera_snapshot['message'])
        self.system_text = tk.StringVar(value='')
        self.status_view = StatusView(actions)
        self.status_view.grid(row=0, column=1, rowspan=2, sticky='ew', padx=(16, 0), pady=4)
        self.recording_row = ttk.Frame(actions)
        self.recording_row.grid(row=1, column=0, sticky='ew', pady=(4, 0))
        self.recording_row.columnconfigure(1, weight=1)
        ttk.Label(self.recording_row, text='数据保存地址').grid(row=0, column=0, padx=(0, 8))
        self.variables['data_directory'] = (tk.StringVar(value=self.cfg.data_directory), str)
        self.data_directory_entry = ttk.Entry(self.recording_row, width=16,
                                             textvariable=self.variables['data_directory'][0])
        self.data_directory_entry.grid(row=0, column=1, sticky='ew')
        self.choose_data_directory_button = ttk.Button(self.recording_row, text='选择目录…',
                                                       command=self.choose_data_directory)
        self.choose_data_directory_button.grid(row=0, column=2, padx=(8, 0))
        self.open_data_folder_button = ttk.Button(self.recording_row, text='打开数据文件夹',
                                                 command=self.open_data_folder)
        self.open_data_folder_button.grid(row=0, column=3, padx=(8, 0))
        drive_actions = ttk.Frame(control)
        control.rowconfigure(counts['7722 交流驱动'], weight=1)
        drive_actions.grid(row=counts['7722 交流驱动'], column=0, columnspan=2, sticky='nsw', pady=(8, 0))
        # Share the natural width of the longest label, independent of panel size.
        drive_actions.columnconfigure((0, 2), uniform='drive_buttons')
        drive_actions.columnconfigure(1, minsize=8)
        drive_actions.rowconfigure((0, 1, 2, 3), weight=1)
        self.power_settings_button = ttk.Button(drive_actions, text='功率调节设置…', command=self.power_settings)
        self.power_settings_button.grid(row=0, column=0, sticky='ew')
        ttk.Button(drive_actions, text='交流PID控温…', command=self.pid_settings).grid(
            row=1, column=0, sticky='ew', pady=(4, 0))
        self.pid_stop_button = ttk.Button(drive_actions, text='停止PID控温', command=self.stop_pid, state='disabled')
        self.pid_stop_button.grid(row=2, column=0, sticky='ew', pady=(4, 0))
        self.drive_button = ttk.Button(drive_actions, text='开始驱动', command=self.toggle_drive)
        self.drive_button.grid(row=3, column=0, sticky='ew', pady=(4, 0))
        self.manual_power_button = ttk.Button(drive_actions, text='手动接管功率…', command=self.open_manual_power)
        self.manual_power_button.grid(row=3, column=2, sticky='ew', pady=(4, 0))
        self.drive_readout_table = ttk.Treeview(control, columns=('voltage', 'current', 'power'),
                                               show='headings', height=1, selectmode='none')
        for key, label in (('voltage', '实测电压(V)'), ('current', '实测电流(A)'), ('power', '实测功率(W)')):
            self.drive_readout_table.heading(key, text=label)
            self.drive_readout_table.column(key, width=90, minwidth=75, anchor='center')
        self.drive_readout_table.insert('', 'end', iid='latest', values=('--', '--', '--'))
        self.drive_readout_table.grid(row=counts['7722 交流驱动']+1, column=0, columnspan=2, sticky='ew', pady=(8, 0))
        self.acquisition_button = ttk.Button(tuning, text='开始采集', command=self.toggle_acquisition)
        self.acquisition_button.grid(row=counts['2700 采集与保护'], column=0, columnspan=2, sticky='w', pady=(8, 0))
        self.reference_readout_table = ttk.Treeview(tuning, columns=('reference_channel', 'trigger_temperature', 'temperature'),
                                                   show='headings', height=1, selectmode='none')
        for key, label, width in (('reference_channel', '冷头通道' if self.cfg.multirate else '参考通道', 65),
                                  ('trigger_temperature', '加热触发温度(K)', 125),
                                  ('temperature', '实时温度(K)', 95)):
            self.reference_readout_table.heading(key, text=label)
            self.reference_readout_table.column(key, width=width, minwidth=width-5, anchor='center')
        self.reference_readout_table.insert('', 'end', iid='latest')
        self.reference_readout_table.grid(row=counts['2700 采集与保护']+1, column=0, columnspan=2, sticky='ew', pady=(8, 0))
        self.update_reference_readout()
        self.heater_link = tk.BooleanVar(value=True)
        heater_actions = ttk.Frame(heating)
        heater_actions.grid(row=counts['7722 加热负载'], column=0, columnspan=2, sticky='w', pady=(8, 0))
        self.heater_button = ttk.Button(heater_actions, text='开始加热', command=self.toggle_heater)
        self.heater_button.pack(side='left')
        self.heater_link_button = ttk.Checkbutton(heater_actions, text='加热联动保护', variable=self.heater_link, command=self.update_heater_link)
        self.heater_link_button.pack(side='left', padx=(6, 0))
        self.heater_readout_table = ttk.Treeview(heating, columns=('voltage', 'current', 'power'),
                                                show='headings', height=1, selectmode='none')
        for key, label in (('voltage', '实测电压(V)'), ('current', '实测电流(A)'), ('power', '实测功率(W)')):
            self.heater_readout_table.heading(key, text=label)
            self.heater_readout_table.column(key, width=90, minwidth=75, anchor='center')
        self.heater_readout_table.insert('', 'end', iid='latest', values=('--', '--', '--'))
        self.heater_readout_table.grid(row=counts['7722 加热负载']+1, column=0, columnspan=2, sticky='ew', pady=(8, 0))
        scheme = ttk.LabelFrame(settings_top, text='驱动方案配置文件', padding=6)
        scheme.grid(row=0, column=1, sticky='nsew', padx=(6, 0))
        file_row = ttk.Frame(scheme)
        file_row.pack(fill='x')
        ttk.Entry(file_row, textvariable=self.variables['profile_file'][0], state='readonly').pack(side='left', fill='x', expand=True)
        scheme_buttons = ttk.Frame(scheme)
        scheme_buttons.pack(fill='x', pady=(6, 0))
        ttk.Button(scheme_buttons, text='选择方案…', command=self.choose_profile).pack(side='left')
        ttk.Button(scheme_buttons, text='编辑方案…', command=self.edit_profile).pack(side='left', padx=5)
        ttk.Button(scheme_buttons, text='刷新预览', command=self.reload_profile).pack(side='left')
        stage_buttons = ttk.Frame(scheme)
        stage_buttons.pack(fill='x', pady=(4, 4))
        self.run_profile_button = ttk.Button(stage_buttons, text='运行驱动方案', command=self.toggle_profile)
        self.run_profile_button.pack(side='left')
        ttk.Button(stage_buttons, text='下一阶段', command=self.next_stage).pack(side='left', padx=(5, 0))
        self.rollback_button=ttk.Button(stage_buttons,text='回退到所选阶段',command=self.rollback_stage,state='disabled')
        self.rollback_button.pack(side='left',padx=(5,0))
        self.profile_summary = tk.StringVar()
        preview = ttk.Frame(scheme)
        preview.pack(fill='both', expand=True)
        if getattr(self, 'no_load_test', False):
            def live_label(variable, **style):
                label = ttk.Label(scheme, textvariable=variable, wraplength=330, **style)
                def sync(*_):
                    if variable.get() and not label.winfo_manager():
                        label.pack(before=preview, fill='x', pady=(0, 4))
                    elif not variable.get() and label.winfo_manager():
                        label.pack_forget()
                variable.trace_add('write', sync)
            if self.cfg.multirate:
                self.scan_cadence = tk.StringVar()
                live_label(self.scan_cadence)
            live_label(self.performance_stats, foreground='#105a78')
        self.profile_table = ttk.Treeview(preview, columns=('stage', 'trigger', 'mode', 'value'), show='headings', height=3)
        for key, label, width in zip(self.profile_table['columns'], ('阶段', '触发条件', '驱动方式', '设定值'), (45, 145, 95, 75)):
            self.profile_table.heading(key, text=label)
            self.profile_table.column(key, width=width, anchor='center')
        self.profile_table.pack(side='left', fill='both', expand=True)
        scroll = ttk.Scrollbar(preview, orient='vertical', command=self.profile_table.yview)
        scroll.pack(side='right', fill='y')
        self.profile_table.configure(yscrollcommand=scroll.set)
        channel_frame = ttk.LabelFrame(self.settings_page, text='测温通道', padding=6)
        channel_frame.pack(fill='both', expand=True, padx=10, pady=(8, 0))
        shared = ttk.Frame(channel_frame)
        shared.pack(fill='x', pady=(0, 4))
        self.measurement_combos = {}
        for slot in (1, 2):
            for suffix, label, values in (('module', f'Slot {slot}（{slot}xx）', (7700, 7702)),
                                          ('wires', '线制', (2, 4))):
                key = f'slot{slot}_{suffix}'
                ttk.Label(shared, text=label).pack(side='left', padx=4)
                var = tk.StringVar(value=str(getattr(self.cfg, key)))
                self.variables[key] = (var, int)
                combo = ttk.Combobox(shared, textvariable=var, values=values,
                                     width=6 if suffix == 'module' else 3, state='readonly')
                combo.pack(side='left', padx=(0, 12))
                combo.bind('<<ComboboxSelected>>', self.update_measurement_options)
                self.measurement_combos[key] = combo
        self.measurement_hint = tk.StringVar()
        ttk.Label(shared, textvariable=self.measurement_hint, justify='left').pack(side='left', padx=4)
        edit = ttk.Frame(channel_frame)
        edit.pack(fill='x')
        fields = edit
        if self.cfg.multirate:
            inputs, limits = ttk.Frame(edit), ttk.Frame(edit)
            inputs.grid(row=0, column=0, sticky='w')
            limits.grid(row=0, column=1, sticky='w')
            fields = inputs
            # Keep both action buttons reachable on narrow or high-DPI displays.
            def arrange_editor(event):
                wrap = event.width < inputs.winfo_reqwidth() + limits.winfo_reqwidth()
                limits.grid_configure(row=int(wrap), column=int(not wrap))
            edit.bind('<Configure>', arrange_editor)
        self.channel_vars = {}
        for key, label, values, default in [
            ('channel', '通道', self.cfg.available_channels(), 101),
            ('name', '名称', None, ''),
            ('sensor_type', '传感器类型', ('Pt100', 'Pt1000'), 'Pt100'),
            ('sensor_curve', '换算曲线', tuple(CURVE_LABELS.values()), CURVE_LABELS['user_table']),
            ('lead_ohm', '两线总引线补偿(Ω)', None, 0),
            ('min_temperature', '保护下限(K)', None, 35.15),
            ('max_temperature', '保护上限(K)', None, 308.15)]:
            if self.cfg.multirate and key == 'lead_ohm':
                fields = limits
            ttk.Label(fields, text=label).pack(side='left', padx=3)
            var = tk.StringVar(value=str(default))
            self.channel_vars[key] = var
            w = ttk.Combobox(fields, textvariable=var, values=values,
                             width=22 if key == 'sensor_curve' else 4 if key == 'channel' else 7,
                             state='readonly') if values else ttk.Entry(fields, textvariable=var, width=9 if key == 'name' else 7)
            w.pack(side='left')
            if key == 'channel':
                self.channel_combo = w
                w.bind('<<ComboboxSelected>>', self.update_lead_editor)
            elif key == 'lead_ohm':
                self.lead_entry = w
            elif key == 'name':
                self.channel_name_entry = w
            elif key == 'sensor_curve':
                w.bind('<<ComboboxSelected>>', self.update_curve_editor)
        if self.cfg.multirate:
            self.add_rate_field(fields, 'fast_interval_s', '快采间隔(s)', 6)
        ttk.Button(fields, text='添加/更新', command=self.add_channel).pack(side='left', padx=6)
        ttk.Button(fields, text='删除所选', command=self.remove_channel).pack(side='left')
        self.table = ttk.Treeview(channel_frame, columns=('channel', 'name', 'sensor_type', 'sensor_curve', 'module', 'wires', 'pair', 'lead', 'min_temperature', 'max_temperature', 'resistance', 'temp'), show='headings', height=3)
        for key, label in zip(self.table['columns'], ('测温通道', '通道名称', '传感器类型', '换算曲线', '所属槽位模块', '接线制（线）', '四线感测配对通道', '两线补偿电阻(Ω)', '保护下限(K)', '保护上限(K)', '实时阻值(Ω)', '实时温度(K)')):
            self.table.heading(key, text=label)
            self.table.column(key, width=200 if key == 'sensor_curve' else 110,
                              minwidth=180 if key == 'sensor_curve' else 70, anchor='center')
        self.table.pack(fill='both', expand=True, pady=5)
        self.table.bind('<<TreeviewSelect>>', self.select_channel)
        for c in self.cfg.channels:
            module, wires = self.cfg.measurement_for(c.channel)
            self.table.insert('', 'end', iid=str(c.channel), values=(c.channel, c.name, c.sensor_type.capitalize(), CURVE_LABELS[c.sensor_curve], module, wires, '--', c.lead_ohm, round(c.min_temperature+273.15, 10), round(c.max_temperature+273.15, 10), '--', '--'))
        self.update_measurement_options()
        if self.cfg.multirate:
            for key in ('slow_interval_s', 'fast_interval_s', 'reference_channel'):
                self.variables[key][0].trace_add('write', self.refresh_scan_plan)
            self.channel_vars['channel'].trace_add('write', self.refresh_fast_fields)
            self.variables['reference_channel'][0].trace_add('write', self.refresh_fast_fields)
            self.refresh_fast_fields()
        self.bind_channel_name_editor()
        self.preview_profile()
        self.messages = deque(maxlen=600)
        self.bind_status_center()
        if getattr(self, 'no_load_test', False):
            self.show_sampling_hint()
        self.refresh_plot_channels()
