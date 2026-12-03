"""IT-M7722 live USB camera reader. Run: python display_gui.py"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import time
import tkinter as tk
from tkinter import ttk

from PIL import Image, ImageTk

from panel_locator import PanelLocator
from read_itech_display import POWER_OFF, confirm_panels, read_auto_displays
from usb_camera import DEFAULT_CAMERA, UsbCamera


ROI_COLOR = "#40c5fc"
FIELDS = (("voltage_v", "电压", "V"), ("current_a", "电流", "A"),
          ("power_w", "功率", "W"), ("pf", "PF", ""))


class Reader:
    def __init__(self, root, recognizer=None, recognition_mode=None, camera_index=DEFAULT_CAMERA):
        self.root = root
        self.recognizer = recognizer
        title = "IT-M7722 电源读数"
        root.title(f"{title} · {recognition_mode}" if recognition_mode else title)
        root.geometry("1120x720")
        root.minsize(850, 620)
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.frame = self.camera = self.job = None
        self.locator = PanelLocator()
        self.scan_cache = []
        self.previous_results = []
        self.generation = 0
        self.next_run = float("inf")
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
        self.previous_results = []

    def reset(self):
        self.invalidate()
        if self.camera is not None:
            # Device release and capture share the same worker.
            self.pool.submit(self.camera.close)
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
        self.camera = camera
        self.status.set(f"正在打开 USB 摄像头 {camera.index}…")

    def disconnect(self):
        if self.camera is not None:
            self.reset()
            self.status.set("摄像头已断开")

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
        for number, (quad, _, _) in enumerate(self.previous_results, start=1):
            points = [(self.origin[0] + x*self.scale[0], self.origin[1] + y*self.scale[1])
                      for x, y in quad]
            c.create_polygon(*[v for point in points for v in point], fill="", outline=ROI_COLOR, width=2)
            c.create_text(*points[0], anchor="sw", text=f"显示区 {number}", fill=ROI_COLOR)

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
            row = ["关机" if mode == POWER_OFF else mode or "待确认"]
            for key, _, unit in FIELDS:
                value = values.get(key)
                if value is not None:
                    row.append(f"{value} {unit}".strip())
                else:
                    row.append("不适用" if key == "pf" and mode == "DC" else "—")
            self.table.insert("", "end", values=row)

    def tick(self):
        if self.job and self.job.done():
            if self.job_generation == self.generation:
                self.finish()
            self.job = None
        if self.job is None and self.camera is not None and time.monotonic() >= self.next_run:
            self.job_generation = self.generation
            self.job = self.pool.submit(
                read_auto_displays, self.camera, self.locator, self.scan_cache, self.recognizer,
            )
            self.next_run = float("inf")
        self.timer = self.root.after(60, self.tick)

    def finish(self):
        try:
            frame, results = self.job.result()
        except Exception as error:
            self.scan_cache.clear()
            self.previous_results = []
            self.paint()
            self.refresh_results([])
            self.source.configure(text="")
            self.status.set(f"读取失败　{error}　正在重试")
            self.next_run = time.monotonic() + 2
            return
        if self.frame is not None and frame.size != self.frame.size:
            self.previous_results = []
        self.frame = frame
        self.source.configure(text=f"USB {self.camera.index}　{frame.width} × {frame.height}")
        confirmed = confirm_panels(self.previous_results, results)
        self.previous_results = results
        self.paint()
        self.refresh_results(confirmed)
        if results:
            confirmed_count = sum(value is not None for fields, _ in confirmed for value in fields.values())
            off_count = sum(mode == POWER_OFF for _, mode in confirmed)
            self.status.set(f"{time.strftime('%H:%M:%S')}　定位 {len(results)} 台　关机 {off_count} 台　已确认 {confirmed_count} 项")
        else:
            self.status.set("正在查找 IT-M7722 前面板，请让显示屏、标志和附近的按键入镜。")
        self.next_run = time.monotonic() + 0.15

    def close(self):
        self.root.after_cancel(self.timer)
        if self.camera is not None:
            self.pool.submit(self.camera.close)
        self.pool.shutdown(wait=False)
        self.root.destroy()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--camera", type=int, default=DEFAULT_CAMERA, help="USB camera index")
    # Keep accepting the switch used before PaddleOCR became the default.
    parser.add_argument("--paddle-ocr", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    from paddle_display import PaddleDisplay
    try:
        recognizer = PaddleDisplay()
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    window = tk.Tk()
    app = Reader(window, recognizer, "PaddleOCR 补读", args.camera)
    window.mainloop()
