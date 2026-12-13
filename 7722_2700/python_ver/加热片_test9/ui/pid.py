"""Editable AC temperature PID settings and explicit start/stop actions."""
from dataclasses import asdict
import math
import tkinter as tk
from tkinter import ttk

from temperature_pid import PIDSettings
from ui import notices


PID_FIELDS = (
    ('target_k', '目标温度 (K)'), ('kp', 'Kp 比例 (W/K)'),
    ('ki', 'Ki 积分 (W/(K·s))'), ('kd', 'Kd 微分 (W·s/K)'),
    ('min_power', '交流目标功率下限 (W)'), ('max_power', '交流目标功率上限 (W)'),
    ('derivative_filter_s', '微分滤波时间 (s)'),
)


class PIDMixin:
    def synced_pid_max_power(self):
        if getattr(self, 'drive_busy', False):
            return float(self.cfg.max_power)
        try:
            value = float(self.variables['max_power'][0].get())
        except (KeyError, TypeError, ValueError):
            return float(self.cfg.max_power)
        return value if math.isfinite(value) and value > 0 else float(self.cfg.max_power)

    def sync_pid_max_power(self, *_):
        if getattr(self, 'drive_busy', False):
            return
        raw = self.variables['max_power'][0].get().strip()
        try:
            value = float(raw)
        except ValueError:
            return
        if not math.isfinite(value) or value <= 0:
            return
        if self.variables['pid_max_power'][0].get() != raw:
            self.variables['pid_max_power'][0].set(raw)
        dialog = getattr(self, 'pid_window', None)
        max_var = getattr(self, 'pid_dialog_values', {}).get('max_power')
        if max_var is not None and dialog is not None and dialog.winfo_exists() and max_var.get() != raw:
            max_var.set(raw)

    def pid_values(self):
        values = {key: float(self.variables['pid_'+key][0].get()) for key, _ in PID_FIELDS if key != 'max_power'}
        values['max_power'] = self.synced_pid_max_power()
        return values

    def start_pid(self, settings=None):
        try:
            values = self.pid_values() if settings is None else settings
            pid_settings = PIDSettings(**values)
            zero_drive = (self.drive_busy and self.drive_source == 'manual' and self.active_profile and
                          self.active_profile.holds_zero_output and self.controls.drive.is_set())
            if not self.drive_busy or zero_drive:
                self.start_part('drive', pid_settings=pid_settings)
                return
            pid_settings.validate(self.cfg)
            if (not self.controls.drive.is_set() or not self.controls.drive_ready.is_set() or
                    self.off_failed or self.closing):
                raise ValueError('请等待当前交流驱动启动或停止完成，再启动PID')
            self.controls.pid_command('start', values)
            self.pid_starting = True
            self.pid_status.set('等待2700完成一轮有效测温后启动交流PID…')
            self.refresh_pid_toggle()
        except ValueError as exc:
            notices.error(self, '无法启动交流PID', str(exc))

    def stop_pid(self):
        if self.drive_busy and self.active_profile and self.active_profile.manual_pid_settings is not None:
            self.stop_drive()
        else:
            self.controls.pid_command('stop')

    def refresh_pid_toggle(self):
        button = getattr(self, 'pid_toggle_button', None)
        if button is None or not button.winfo_exists():
            return
        if self.pid_active:
            text = '停止交流PID'
        elif self.pid_starting:
            text = '取消启动PID'
        else:
            text = '启动交流PID'
        button.configure(text=text)

    def pid_settings(self):
        existing = getattr(self, 'pid_window', None)
        if existing is not None and existing.winfo_exists():
            existing.lift()
            return
        dialog = self.pid_window = tk.Toplevel(self)
        dialog.title('交流电源 PID控温')
        dialog.transient(self)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill='both', expand=True)
        ttk.Label(body, text=f'参考通道：{self.cfg.reference_channel}。软件自动跟踪 PID 给出的交流功率目标。\n'
                  '温度高于目标时增加制冷功率；方案按各行的执行条件和测试判定推进。').grid(
                      row=0, column=0, columnspan=2, sticky='w', pady=(0, 10))
        ttk.Label(body, text='手动启动 PID 使用上方目标并自动开启 2700 采集。交流未启动或手动设为零时，复核保护参数后从 PID 功率下限起步。\n'
                  '新版驱动方案由操作行启动 PID，并在这里显示该行的目标。\n'
                  '方案测试中请保留方案目标，修改目标会导致整次应用被拒绝。PID 正在运行且当前没有进行测试时，可在这里临时改目标。',
                  wraplength=510, justify='left').grid(row=2, column=0, columnspan=2, sticky='w', pady=(0, 8))
        values = {}
        for row, (key, label) in enumerate(PID_FIELDS, 1):
            if key != 'target_k':
                row += 1
            ttk.Label(body, text=label).grid(row=row, column=0, sticky='w', pady=5, padx=(0, 16))
            if key == 'max_power':
                values[key] = tk.StringVar(value=str(self.synced_pid_max_power()))
                ttk.Entry(body, textvariable=values[key], width=20, state='readonly').grid(row=row, column=1, pady=5)
            else:
                values[key] = tk.StringVar(value=self.variables['pid_'+key][0].get())
                ttk.Entry(body, textvariable=values[key], width=20).grid(row=row, column=1, pady=5)
        self.pid_dialog_values = values
        ttk.Label(body, text='功率上限自动与主界面「最大功率(W)」保持一致。\n'
                  '运行中修改后点“应用参数”。参数立即生效，功率平滑衔接。测试中应用后会重新判稳。\n'
                  '由 PID 启动的交流输出会随 PID 停止。接管已有手动驱动时，停止 PID 会恢复原驱动。\n'
                  '方案控温时点击“停止交流PID”会终止方案并顺序关断。',
                  wraplength=510, justify='left').grid(row=9, column=0, columnspan=2, sticky='w', pady=10)
        ttk.Label(body, textvariable=self.pid_status, wraplength=470).grid(
            row=10, column=0, columnspan=2, sticky='w', pady=(0, 10))
        ttk.Label(body, textvariable=self.pid_terms).grid(row=11, column=0, columnspan=2, sticky='w', pady=(0, 10))
        ttk.Label(body, textvariable=self.pid_tune_status, wraplength=510, justify='left').grid(
            row=12, column=0, columnspan=2, sticky='w', pady=(0, 10))

        def apply(start=False):
            try:
                if self.run_finished:
                    cfg = self.collect()
                elif not self.drive_busy:
                    cfg = self.collect_stopped_device_cfg(include_drive=True, include_heater=False)
                else:
                    cfg = self.cfg
                values['max_power'].set(str(cfg.max_power))
                settings = PIDSettings(**{
                    key: (cfg.max_power if key == 'max_power' else float(var.get()))
                    for key, var in values.items()
                })
                settings.validate(cfg)
                for key, value in asdict(settings).items():
                    self.variables['pid_'+key][0].set(str(value))
                if start:
                    self.start_pid(asdict(settings))
                elif self.drive_busy:
                    self.controls.pid_command('configure', asdict(settings))
                    self.pid_tune_status.set('正在等待控制器确认参数…')
                elif not self.run_finished:
                    updated_cfg = self.collect_stopped_device_cfg(include_drive=True, include_heater=False)
                    self.cfg = updated_cfg
                    self.controls.set_config(updated_cfg)
                    self.pid_status.set('PID参数已更新；启动交流驱动或点击“保存配置”生效。')
                else:
                    self.pid_status.set('PID参数已设置；点击“保存配置”可保存，启动驱动不会自动开启PID。')
            except ValueError as exc:
                notices.error(self, 'PID参数无效', str(exc), parent=dialog)

        buttons = ttk.Frame(body)
        buttons.grid(row=13, column=0, columnspan=2, sticky='e')
        ttk.Button(buttons, text='调参说明', command=self.pid_help).pack(side='left', padx=4)
        ttk.Button(buttons, text='应用参数', command=apply).pack(side='left', padx=4)
        def toggle():
            if self.pid_active or self.pid_starting:
                self.stop_pid()
            else:
                apply(True)

        self.pid_toggle_button = ttk.Button(buttons, command=toggle)
        self.pid_toggle_button.pack(side='left', padx=4)
        self.refresh_pid_toggle()
        ttk.Button(buttons, text='关闭', command=dialog.destroy).pack(side='left', padx=4)

    def pid_help(self):
        text = (
            '1. 先核对参考通道是否就是要控温的探头，并设置适合负载的功率范围。\n\n'
            '2. 可先设Ki=0、Kd=0，只观察Kp的作用。温度高于目标时，交流功率应增加；'
            '每次小幅调整，等待温度趋势充分响应后再判断。响应过强或反复振荡时减小Kp。\n\n'
            '3. 温度接近目标但长期有偏差时，逐步加入Ki；积分过强会增加超调和振荡。'
            '建议先使用PI，Kd保持0；微分对噪声敏感，需要时再配合滤波调整。\n\n'
            '4. 用实时曲线观察温差和交流功率。持续达到功率上限可能表示当前负载超出制冷能力，'
            '不能仅凭温度误差不断增大增益。\n\n'
            '5. 程序初始值只是调试起点，未针对你的设备整定。不同热容需要分别验证。'
            '负载测试中每次应用参数都会重新判稳；结束本轮后点击保存配置保留参数。')
        dialog = tk.Toplevel(self)
        dialog.title('交流PID调参说明')
        dialog.transient(self)
        ttk.Label(dialog, text=text, wraplength=600, padding=20, justify='left').pack(fill='both', expand=True)
        ttk.Button(dialog, text='关闭', command=dialog.destroy).pack(pady=(0, 15))
