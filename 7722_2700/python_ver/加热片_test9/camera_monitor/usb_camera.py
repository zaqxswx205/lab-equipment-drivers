"""Capture frames from a local camera using OpenCV."""

import sys
from threading import Condition

import cv2
from PIL import Image


# DirectShow index of the external USB Camera on this workstation.
DEFAULT_CAMERA = 0


class UsbCamera:
    def __init__(self, index=DEFAULT_CAMERA):
        if not 0 <= index <= 99:
            raise ValueError("摄像头编号必须是 0 到 99 之间的整数")
        self.index = index
        self.capture = None

    def read(self):
        if self.capture is None:
            backend = cv2.CAP_DSHOW if sys.platform == "win32" else cv2.CAP_ANY
            self.capture = cv2.VideoCapture(self.index, backend)
            if not self.capture.isOpened():
                self.close()
                raise OSError(f"无法打开摄像头 {self.index}，请检查 USB 连接及摄像头是否被占用")
            self.capture.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            self.capture.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
            self.capture.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
        ok, frame = self.capture.read()
        if not ok or frame is None or frame.size == 0:
            self.close()
            raise OSError(f"摄像头 {self.index} 未返回画面")
        return Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))

    def close(self):
        if self.capture is not None:
            self.capture.release()
            self.capture = None


class FrameStream:
    """One USB reader, with a latest-frame preview and a fresh-frame OCR reader."""

    def __init__(self, camera):
        self.camera = camera
        self.index = camera.index
        self.changed = Condition()
        self.frame = None
        self.sequence = self.last_read = 0
        self.stopped = False
        self.error = None

    def capture(self):
        try:
            while True:
                with self.changed:
                    if self.stopped:
                        return
                frame = self.camera.read()
                with self.changed:
                    if self.stopped:
                        return
                    self.frame = frame
                    self.sequence += 1
                    self.changed.notify_all()
        except Exception as exc:
            with self.changed:
                self.error = str(exc) or type(exc).__name__
        finally:
            self.stop()
            self.camera.close()

    def latest(self):
        with self.changed:
            return self.sequence, self.frame, self.error

    def read(self):
        # Only the OCR worker consumes this cursor. Previewing never advances it.
        with self.changed:
            ready = self.changed.wait_for(
                lambda: self.stopped or self.sequence != self.last_read, timeout=5)
            if self.stopped or not ready:
                raise OSError(self.error or ("取景已停止" if self.stopped else "等待新画面超时"))
            self.last_read = self.sequence
            return self.frame

    def stop(self):
        with self.changed:
            self.stopped = True
            self.frame = None
            self.changed.notify_all()
