"""IT-M7722 live USB camera reader. Run: python -m camera_monitor.display_gui"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import time
import tkinter as tk
from tkinter import ttk

from PIL import Image, ImageTk

from .panel_locator import PanelLocator
from .panel_fault import INTERFACE_DISCONNECTED, is_protection_mode, protection_code
from .read_itech_display import POWER_OFF, confirm_panels, read_auto_displays, same_panel
from .usb_camera import DEFAULT_CAMERA, FrameStream, UsbCamera


ROI_COLOR = "#40c5fc"
FIELDS = (("voltage_v", "电压", "V"), ("current_a", "电流", "A"),
          ("power_w", "功率", "W"), ("pf", "PF", ""))


class Reader:
    def __init__(self, root, recognizer=None, recognition_mode=None, camera_index=DEFAULT_CAMERA,
                 publish=None):
        self.root = root
        self.publish = publish
        self.recognizer = recognizer
        title = "IT-M7722 电源读数"
        root.title(f"{title} · {recognition_mode}" if recognition_mode else title)
        root.geometry("1120x720")
        root.minsize(850, 620)
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.capture_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="usb-capture")
        self.frame = self.camera = self.job = None
        self.locator = PanelLocator()
        self.scan_cache = []
        self.recent_faults = []
        self.previous_results = []
        self.generation = 0
        self.next_run = float("inf")
        self.retry_camera = None
        self.scan_size = None
        self.panel_positions = {}
        self.previous_scan_at = None
        self.preview_sequence = self.preview_count = 0
        self.fps_since = time.monotonic()
        self.camera_index = tk.StringVar(value=str(camera_index))
        self.status = tk.StringVar()
        bar = ttk.Frame(root, padding=10)
        bar.pack(fill="x")
        ttk.Label(bar, text="USB 摄像头编号").pack(side="left", padx=(0, 5))
        entry = ttk.Spinbox(bar, from_=0, to=99, textvariable=self.camera_index, width=5)
        entry.pack(side="left")
        entry.bind("<Return>", lambda _: self.connect())
        ttk.Button(bar, text="打开摄像头", command=self.connect).pack(side="left", padx=6)
        ttk.Button(bar, text="断开", command=self.disconnect).pack(side="left")
        self.source = ttk.Label(bar)
        self.source.pack(side="right")

        body = ttk.Frame(root, padding=(10, 0, 10, 0))
        body.pack(fill="both", expand=True)
        side = ttk.Frame(body, padding=(12, 0, 0, 0))
        side.pack(side="right", fill="y")
        self.canvas = tk.Canvas(body, bg="#17212c", highlightthickness=0, cursor="arrow")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.bind("<Configure>", self.paint)
        roi_box = ttk.LabelFrame(side, text="自动定位的显示区", padding=8)
        roi_box.pack(fill="x", pady=(0, 8))
        self.coords = ttk.Label(roi_box, text="正在查找前面板")
        self.coords.pack(anchor="w")
        self.preview = tk.Canvas(roi_box, width=346, height=122, bg="#17212c", highlightthickness=0)
        self.preview.pack(pady=(5, 0))

        columns = ("mode", *(key for key, _, _ in FIELDS))
        style = ttk.Style(root)
        style.configure("Readings.Treeview", rowheight=28, font=("Microsoft YaHei UI", 10))
        self.table = ttk.Treeview(side, columns=columns, show="headings", height=2,
                                  selectmode="none", style="Readings.Treeview")
        self.table.heading("mode", text="模式 / 状态")
        self.table.column("mode", width=78, anchor="center")
        for key, title, _ in FIELDS:
            self.table.heading(key, text=title)
            self.table.column(key, width=76 if key != "pf" else 56, anchor="center")
        self.table.pack(fill="x")
        ttk.Label(root, textvariable=self.status, padding=8).pack(anchor="w")
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.connect()
        self.timer = root.after(50, self.tick)

    def invalidate(self):
        self.generation += 1
        self.next_run = 0
        self.scan_cache = []
        self.recent_faults = []
        self.previous_results = []

    def reset(self):
        self.invalidate()
        self.retry_camera = self.scan_size = None
        self.previous_scan_at = None
        self.preview_sequence = self.preview_count = 0
        self.fps_since = time.monotonic()
        if self.camera is not None:
            self.camera.stop()
        self.frame = self.camera = None
        self.source.configure(text="")
        self.paint()
        self.refresh_results([])

    def connect(self):
        try:
            camera = UsbCamera(int(self.camera_index.get()))
        except ValueError:
            self.status.set("摄像头编号必须是 0 到 99 之间的整数")
            return
        self.reset()
        self.start_capture(camera)

    def start_capture(self, camera):
        self.camera = FrameStream(camera)
        self.capture_pool.submit(self.camera.capture)
        self.status.set(f"正在打开 USB 摄像头 {camera.index}…")
        self.report("connecting")

    def disconnect(self):
        if self.camera is not None or self.retry_camera:
            self.reset()
            self.status.set("摄像头已断开")
            self.report("disconnected")

    def report(self, state, readings=(), optical=None):
        if self.publish:
            self.publish(state, self.status.get(), readings, optical)

    def paint(self, _event=None):
        c = self.canvas
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        if self.frame is None or min(w, h) < 2:
            c.create_text(w / 2, h / 2, text="等待画面", fill="white")
            return
        ratio = min(w / self.frame.width, h / self.frame.height)
        size = max(1, round(self.frame.width * ratio)), max(1, round(self.frame.height * ratio))
        self.origin = ((w - size[0]) // 2, (h - size[1]) // 2)
        self.scale = size[0] / self.frame.width, size[1] / self.frame.height
        self.picture = ImageTk.PhotoImage(self.frame.resize(size, Image.Resampling.BILINEAR))
        c.create_image(*self.origin, anchor="nw", image=self.picture)
        if self.frame.size != self.scan_size:
            return
        for number, (quad, _, _) in enumerate(self.previous_results, start=1):
            points = [(self.origin[0] + x*self.scale[0], self.origin[1] + y*self.scale[1])
                      for x, y in quad]
            c.create_polygon(*[v for point in points for v in point], fill="", outline=ROI_COLOR, width=2)
            c.create_text(*points[0], anchor="sw", text=f"最近识别 {number}", fill=ROI_COLOR)

    def refresh_results(self, results):
        panels = self.previous_results
        self.coords.configure(text=f"已定位 {len(panels)} 个显示区" if panels else "正在查找前面板")
        self.preview.delete("all")
        self.preview.images = []
        for i, (_, crop, _) in enumerate(panels):
            slot = 122 / len(panels)
            thumb = crop.copy()
            thumb.thumbnail((346, max(1, int(slot))))
            photo = ImageTk.PhotoImage(thumb)
            self.preview.images.append(photo)
            self.preview.create_image(173, (i + 0.5) * slot, image=photo)
        self.table.delete(*self.table.get_children())
        for values, mode in results:
            label = (
                "通信故障" if mode == INTERFACE_DISCONNECTED
                else "暗屏" if mode == POWER_OFF
                else f"保护({protection_code(mode)})" if is_protection_mode(mode)
                else mode or "待确认"
            )
            row = [label]
            for key, _, unit in FIELDS:
                value = values.get(key)
                if value is not None:
                    row.append(f"{value} {unit}".strip())
                else:
                    row.append("不适用" if key == "pf" and mode == "DC" else "—")
            self.table.insert("", "end", values=row)

    def update_preview(self, now):
        sequence, frame, error = self.camera.latest()
        if error:
            index = self.camera.index
            self.reset()
            self.retry_camera = (now + 2, index)
            self.status.set(f"读取失败　{error}　正在重试")
            self.report("error")
            return
        if frame is None or not self.canvas.winfo_ismapped():
            self.preview_count = 0
            self.fps_since = now
            return
        if sequence != self.preview_sequence:
            self.preview_sequence = sequence
            self.frame = frame
            self.paint()
            self.preview_count += 1
        elapsed = now - self.fps_since
        if elapsed >= 1:
            fps = self.preview_count / elapsed
            self.source.configure(text=f"USB {self.camera.index}　{frame.width} × {frame.height}　预览 {fps:.1f} FPS")
            self.preview_count = 0
            self.fps_since = now

    def tick(self):
        now = time.monotonic()
        if self.retry_camera and now >= self.retry_camera[0]:
            _, index = self.retry_camera
            self.retry_camera = None
            self.start_capture(UsbCamera(index))
        if self.camera is not None:
            self.update_preview(now)
        if self.job and self.job.done():
            if self.job_generation == self.generation:
                self.finish()
            self.job = None
        if self.job is None and self.camera is not None and time.monotonic() >= self.next_run:
            self.job_generation = self.generation
            self.scan_at = time.monotonic()
            self.job = self.pool.submit(
                read_auto_displays, self.camera, self.locator, self.scan_cache, self.recognizer, self.recent_faults,
            )
            self.next_run = float("inf")
        interval = 33 if self.canvas.winfo_ismapped() else 100
        self.timer = self.root.after(max(1, interval - int((time.monotonic() - now) * 1000)), self.tick)

    def finish(self):
        try:
            frame, results = self.job.result()
        except Exception as error:
            self.scan_cache.clear()
            self.previous_results = []
            self.refresh_results([])
            self.status.set(f"读取失败　{error}　正在重试")
            self.report("error")
            self.next_run = time.monotonic() + 2
            return
        if frame.size != self.scan_size:
            self.previous_results = []
        self.scan_size = frame.size
        confirmed = confirm_panels(self.previous_results, results)
        key = (self.camera.index, frame.size)
        optical = locked_readings(self.panel_positions, key, results, confirmed)
        width, height = frame.size
        def location(quad):
            return dict(camera=self.camera.index, box=[float(quad[:, 0].min()/width), float(quad[:, 1].min()/height),
                                                      float(quad[:, 0].max()/width), float(quad[:, 1].max()/height)])
        optical['anchors'] = {mode: location(quad) for mode, quad in self.panel_positions[key].items()}
        optical['panels'] = [
            dict(**location(quad),
                 mode=mode, dark=mode == POWER_OFF, fault=mode == INTERFACE_DISCONNECTED,
                 protection=protection_code(mode),
                 power=0.0 if is_protection_mode(mode) else (float(values['power_w']) if values['power_w'] is not None else None))
            for (quad, *_), (values, mode) in zip(results, confirmed)]
        optical['since'] = self.previous_scan_at
        self.previous_scan_at = self.scan_at
        self.previous_results = results
        self.refresh_results(confirmed)
        if optical.get('faults'):
            self.status.set('；'.join(optical['faults']))
        elif results:
            confirmed_count = sum(value is not None for fields, _ in confirmed for value in fields.values())
            off_count = sum(mode == POWER_OFF for _, mode in confirmed)
            self.status.set(f"{time.strftime('%H:%M:%S')}　定位 {len(results)} 台　暗屏 {off_count} 台　已确认 {confirmed_count} 项")
        else:
            self.status.set("正在查找 IT-M7722 前面板，请让显示屏、标志和附近的按键入镜。")
        self.report("scanned", confirmed, optical)
        self.next_run = time.monotonic() + 0.15

    def close(self):
        self.root.after_cancel(self.timer)
        if self.camera is not None:
            self.camera.stop()
        self.capture_pool.shutdown(wait=False)
        self.pool.shutdown(wait=False)
        self.root.destroy()


def locked_readings(positions, key, results, confirmed):
    observed = [(result[0], mode, values['power_w'])
                for result, (values, mode) in zip(results, confirmed)]
    anchors = positions.setdefault(key, {})
    for role in ('AC', 'DC'):
        matches = [(q, w) for q, mode, w in observed if mode == role]
        if (role not in anchors and len(matches) == 1 and matches[0][1] is not None
                and not any(same_panel(matches[0][0], other) for other in anchors.values())):
            anchors[role] = matches[0][0].copy()
    readings = {}
    for role, anchor in positions.get(key, {}).items():
        matches = [(mode, power) for quad, mode, power in observed if same_panel(quad, anchor)
                   and sum(same_panel(quad, other) for other in anchors.values()) == 1]
        if len(matches) == 1:
            mode, power = matches[0]
            if is_protection_mode(mode):
                readings[role] = dict(dark=False, power=0.0, protection=protection_code(mode))
            elif mode == POWER_OFF or mode in (None, role) and power is not None:
                readings[role] = dict(dark=mode == POWER_OFF, power=None if power is None else float(power))
    readings['locked'] = sorted(anchors)
    faults = []
    # The rank of a visible rectangle can change when the other screen disappears.
    # Label physical positions only when both original anchors are vertically distinct.
    slots = {}
    if len(anchors) == 2:
        top, bottom = sorted(anchors, key=lambda role: anchors[role][:, 1].mean())
        if anchors[top][:, 1].max() < anchors[bottom][:, 1].min():
            slots = {top: '上', bottom: '下'}
    readings['fault_slots'] = []
    readings['healthy_slots'] = [slots[role] for role in slots if readings.get(role, {}).get('power') is not None]
    for number, (quad, mode, _) in enumerate(observed, 1):
        if mode == INTERFACE_DISCONNECTED or is_protection_mode(mode):
            roles = [role for role, anchor in anchors.items() if same_panel(quad, anchor)]
            if len(roles) == 1 and roles[0] in slots:
                readings['fault_slots'].append(slots[roles[0]])
            label = f'显示区 {number}' + (f'（固定 {roles[0]} 位置）' if len(roles) == 1 else '')
            if mode == INTERFACE_DISCONNECTED:
                faults.append(f'{label} 电源接口通信故障：{INTERFACE_DISCONNECTED}')
            else:
                faults.append(f'{label} 电源硬件保护：{protection_code(mode)}（输出已断开）')
    readings['faults'] = faults
    return readings


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--camera", type=int, default=DEFAULT_CAMERA, help="USB camera index")
    # Keep accepting the switch used before PaddleOCR became the default.
    parser.add_argument("--paddle-ocr", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    from .paddle_display import PaddleDisplay
    try:
        recognizer = PaddleDisplay()
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    window = tk.Tk()
    app = Reader(window, recognizer, "PaddleOCR 补读", args.camera)
    window.mainloop()
