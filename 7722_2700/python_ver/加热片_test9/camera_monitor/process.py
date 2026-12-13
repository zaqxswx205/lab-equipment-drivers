"""Read-only camera feed. Only the spawned process imports OpenCV and opens USB."""
import multiprocessing as mp
import queue
import time


def snapshot(state, message, readings=()):
    """One scan burst after confirmation. Units are V, A, W and dimensionless PF.

    AC and DC are keyed by observed mode, never by position. A missing or
    ambiguous role has no selected reading. The panels list retains all results
    (including dark screens and unknown modes) in top-to-bottom order.
    """
    panels = []
    for fields, mode in readings:
        values = {key: float(value) if value is not None else None
                  for key, value in fields.items()}
        panels.append(dict(mode=mode, **values))
    roles = {}
    for mode in ('AC', 'DC'):
        matches = [panel for panel in panels if panel['mode'] == mode]
        reading = matches[0] if len(matches) == 1 else None
        if reading is None:
            status = 'ambiguous' if matches else 'missing'
        else:
            required = ('voltage_v', 'current_a', 'power_w') + (('pf',) if mode == 'AC' else ())
            status = 'confirmed' if all(reading[key] is not None for key in required) else 'partial'
        roles[mode] = dict(status=status, reading=reading)
    return dict(state=state, message=message, timestamp=time.time(), monotonic=time.monotonic(),
                panels=panels, **roles)


def run_monitor(updates, stop, show):
    pending = None

    def flush():
        nonlocal pending
        if pending is not None:
            try:
                updates.put_nowait(pending)
            except queue.Full:
                return
            pending = None

    def publish(state, message, readings=(), optical=None):
        nonlocal pending
        pending = snapshot(state, message, readings)
        pending['optical'] = optical or {}
        flush()

    try:
        import tkinter as tk
        from .display_gui import Reader
        from .paddle_display import PaddleDisplay

        root = tk.Tk()
        root.withdraw()
        reader = Reader(root, PaddleDisplay(), "独立相机监护", publish=publish)
        # Hiding the preview keeps acquisition and recognition running.
        root.protocol("WM_DELETE_WINDOW", root.withdraw)

        def service():
            flush()
            if stop.is_set() or not mp.parent_process().is_alive():
                reader.close()
                return
            if show.is_set():
                show.clear()
                root.deiconify()
                root.lift()
            root.after(100, service)

        service()
        root.mainloop()
    except Exception as exc:
        publish('failed', '相机监护启动或运行失败：' + str(exc))


class CameraMonitor:
    """poll() yields a fresh snapshot on change, including process loss / stale data."""

    def __init__(self):
        ctx = mp.get_context('spawn')
        self.updates = ctx.Queue(maxsize=2)
        self.stop = ctx.Event()
        self.show = ctx.Event()
        self.process = ctx.Process(name='camera-monitor', target=run_monitor,
                                   args=(self.updates, self.stop, self.show), daemon=True)
        self.latest = snapshot('starting', '正在启动相机监护')
        try:
            self.process.start()
        except Exception:
            self.updates.close()
            self.process.close()
            raise

    def poll(self):
        update = None
        alive = self.process.is_alive()
        while True:
            try:
                update = self.updates.get_nowait()
            except queue.Empty:
                break
        if update is not None:
            self.latest = update
        if not alive and self.latest['state'] != 'failed':
            update = snapshot('failed', '相机监护进程已退出')
        elif (self.latest['state'] in ('starting', 'connecting', 'scanned', 'error')
              and time.monotonic() - self.latest['monotonic'] > 15):
            update = snapshot('stale', '相机监护超过 15 秒未更新')
        if update is not None:
            self.latest = update
        return update

    def close(self):
        self.stop.set()
        self.process.join(timeout=.5)
        if self.process.is_alive():
            # A USB backend can block in read(). This child owns only the camera.
            self.process.terminate()
            self.process.join()
        self.process.close()
        self.updates.close()
