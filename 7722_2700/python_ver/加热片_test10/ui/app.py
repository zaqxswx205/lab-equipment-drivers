from ui import notices
"""Main application window."""
import queue
import threading
import time
from collections import deque
from pathlib import Path

import tkinter as tk
from tkinter import messagebox

from core import Config, load_config, profile_path
from camera_monitor.process import CameraMonitor, snapshot
from camera_monitor.locations import same_location
from profile.settings import settings_from_profile
from runtime import RunControls
from ui.scan import ScanMixin
from ui.actions import ActionsMixin
from ui.constants import BASE
from ui.dialogs import DialogMixin
from ui.events import EventsMixin
from ui.form import FormMixin
from ui.layout import LayoutMixin
from ui.plots import PlotMixin
from ui.recordings import RecordingsMixin
from ui.channel_names import ChannelNamesMixin
from ui.pid import PIDMixin
from ui.outlet import OutletMixin


class App(OutletMixin, ScanMixin, LayoutMixin, FormMixin, ActionsMixin, EventsMixin, PlotMixin, DialogMixin, RecordingsMixin, ChannelNamesMixin, PIDMixin, tk.Tk):
    def __init__(self, start_camera=True, start_mqtt=True, *, no_load_home=None, multirate=False):
        super().__init__()
        self.no_load_test = no_load_home is not None
        self.outlet_home = no_load_home or BASE
        self.title('多速率采集 ｜ 100 K 无负载 ｜ 加热已禁用' if multirate else
                   '100 K 无负载试验 ｜ 加热已禁用' if self.no_load_test else '制冷机交流驱动与温度采集')
        self.geometry('1480x985')
        self.minsize(1320, 950)
        self.scanning = False
        self.scan_roles = {}
        self.worker = None
        self.camera_monitor = None
        self.camera_snapshot = snapshot('idle', '相机监护未启动')
        self.run_finished = True
        self.controls = RunControls()
        self.acquisition_busy = False
        self.drive_busy = False
        self.heater_busy = False
        self.active_profile = None
        self.pending_profile_save = None
        self.drive_limits_pending = False
        self.manual_power_state = None
        self.manual_power_pending = None
        self.manual_power_window = None
        self.last_drive_readings = (None, None, None)
        self.stop_event = threading.Event()
        self.events = queue.Queue()
        self.closing = False
        self.off_failed = False
        self.pid_active = False
        self.pid_starting = False
        self.plot_process = None
        self.plot_session_id = 0
        self.history = {}
        self.power_history = deque(maxlen=600)
        self.temp_forecast = []
        self.temp_forecast_label = ''
        self.variables = {}
        self.path = BASE/('config_multirate.ini' if multirate else
                          'config_no_load.ini' if self.no_load_test else 'config.ini')
        try:
            if self.no_load_test:
                self.cfg = load_config(self.path if self.path.exists() else no_load_home/'config.ini')
                self.cfg.profile_file = 'AI_100K_0W.ini'
                self.cfg.heater_enabled = self.cfg.heater_temperature_enabled = False
                self.cfg.heater_power = self.cfg.heater_voltage = 0.
            else:
                self.cfg = load_config(self.path) if self.path.exists() else Config()
            self.cfg.multirate = multirate
            if multirate and not self.path.exists():
                # A normal-mode configuration can have a different drive tick
                # and meter setup. The scan budget uses these fixed settings.
                self.cfg.interval = self.cfg.settle = .5
                self.cfg.nplc = 1.
        except Exception as exc:
            if self.no_load_test:
                self.destroy()
                raise
            notices.error(self, '配置读取失败，使用默认值', str(exc))
            self.cfg = Config()
        try:
            self.cfg = settings_from_profile(profile_path(self.cfg), self.cfg)
        except Exception as exc:
            self.report_status('方案不可运行：'+str(exc), 'error', source='profile')
        self.channel_names = {c.channel: c.name for c in self.cfg.channels}
        self.build()
        self.init_outlet(start_mqtt)
        self.bind_profile_validation()
        self.refresh_run_buttons()
        self.protocol('WM_DELETE_WINDOW', self.close)
        if start_camera:
            self.open_camera_monitor(show=False)
        if start_camera or start_mqtt:
            self.start_auto_meter_scan()
        self.after(100, self.poll)

    def open_camera_monitor(self, show=True):
        monitor = self.camera_monitor
        if monitor and (not monitor.process.is_alive() or self.camera_snapshot['state'] == 'stale'):
            monitor.close()
            self.camera_monitor = monitor = None
        if monitor is None:
            try:
                self.camera_monitor = monitor = CameraMonitor()
                self.update_camera_snapshot(monitor.latest)
            except Exception as exc:
                self.update_camera_snapshot(snapshot('failed', '无法启动相机监护：' + str(exc)))
                return
        if show:
            monitor.show.set()

    def update_camera_snapshot(self, data):
        """Forward the timestamped optical observations to the session supervisor."""
        self.camera_snapshot = data
        if data['state'] == 'scanned':
            labels = {'missing': '未识别', 'ambiguous': '多台', 'partial': '待读全', 'confirmed': '已读全'}
            optical = data.get('optical', {})
            self.outlet_camera(data)
            fields = []
            for mode in ('AC', 'DC'):
                reading = optical.get(mode, {})
                state = labels[data[mode]['status']]
                if reading.get('protection'):
                    state = f"保护跳闸({reading['protection']})"
                elif reading.get('dark'):
                    state = '固定面板暗屏'
                elif reading.get('power') == 0:
                    state = '固定面板 0 W'
                fields.append(f'{mode} {state}')
            status = '相机：' + '　'.join(fields)
            locked = optical.get('locked', [])
            status += '　已锁定位置：' + '、'.join(locked) if locked else '　等待锁定面板位置'
            if time.monotonic() - data['monotonic'] <= 15:
                faults = self.update_panel_alerts(optical)
                if faults:
                    status = '相机检测到：' + '；'.join(faults)
        else:
            message = data['message']
            status = message if message.startswith(('相机', '摄像头', '正在启动相机', '无法启动相机')) else f'相机：{message}'
        self.controls.camera_snapshot = data
        self.camera_status.set(status)

    def update_panel_alerts(self, optical):
        panels = optical.get('panels', [])
        active = []
        is_fault = lambda p: p.get('fault') or bool(p.get('protection'))
        for location, text in getattr(self, '_camera_panel_alerts', []):
            matches = [p for p in panels if same_location(location, p)]
            if not any(is_fault(p) for p in matches) and (len(matches) != 1 or matches[0]['power'] is None):
                active.append((location, text))
        warnings = [p for p in panels if is_fault(p)]
        active.extend(zip(warnings, optical.get('faults', [])))
        messages = [text for _, text in active]
        if messages != [text for _, text in getattr(self, '_camera_panel_alerts', [])]:
            self.report_status('相机检测到：'+'；'.join(messages) if messages else '',
                               'alarm' if messages else 'status', source='camera_fault', record=bool(messages))
        self._camera_panel_alerts = active
        return messages

    def close(self):
        self.commit_channel_name()
        if self.idle_check is not None:
            self.cancel_waiting_start()
            self.idle_check.open_devices = False
        elif self.scanning:
            job = getattr(self, 'discovery_job', None)
            if job:
                job.cancel()
            self.scanning = False
        if self.off_failed and not getattr(self, 'scan_uncertain', {}) and (not self.worker or not self.worker.is_alive()):
            notices.error(self, '输出状态未确认', '请手动关闭电源并检查通信；输出状态未确认时不能直接退出。')
            return
        self.closing = True
        self.stop()

    def destroy(self):
        self.commit_channel_name()
        job = getattr(self, 'discovery_job', None)
        if job:
            job.cancel()
        for timer in self.tk.call('after', 'info'):
            self.after_cancel(timer)
        viewer = getattr(self, 'plot_process', None)
        if viewer:
            viewer.close()
            self.plot_process = None
        if self.camera_monitor:
            self.camera_monitor.close()
            self.camera_monitor = None
        super().destroy()
