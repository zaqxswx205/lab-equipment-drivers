"""CV direct drive; power targets are reached by software voltage feedback."""
from __future__ import annotations

import math


def power_tolerance(target, relative_tolerance):
    return max(.02, target * relative_tolerance)


class DriveController:
    """CV直接执行；功率目标通过测量反馈调压，不冒充电源硬件CP。"""
    def __init__(self, cfg, *, pid_tracking=False):
        self.cfg = cfg
        self.pid_tracking = pid_tracking
        self.slew_v_s = cfg.pid_power_slew_v_s if pid_tracking else cfg.power_slew_v_s
        self.tolerance_rel = cfg.pid_power_tolerance_rel if pid_tracking else cfg.power_tolerance_rel
        self.timeout = cfg.pid_power_timeout if pid_tracking else cfg.power_timeout
        self.voltage = 0.
        self.target = None
        self.outside_since = None
        self.last_measurement_at = None

    def update(self, step, measured_power, dt, now, *, measured_at=None):
        cfg = self.cfg
        target = (step.mode, step.value)
        if target != self.target:
            self.target = target
            if not self.pid_tracking:
                self.outside_since = None
        if step.value == 0:
            self.voltage = 0.
            self.outside_since = None
            self.last_measurement_at = measured_at
            return 0.
        if step.mode == 'voltage':
            self.voltage = step.value
            return self.voltage
        if not math.isfinite(measured_power) or measured_power < 0:
            raise RuntimeError('功率反馈读数无效')
        if self.pid_tracking and measured_at is not None:
            if self.last_measurement_at is not None:
                if measured_at <= self.last_measurement_at:
                    return None
                dt = min(cfg.interval, measured_at-self.last_measurement_at)
            self.last_measurement_at = now = measured_at
        tolerance = power_tolerance(step.value, self.tolerance_rel)
        if measured_power > 0 and abs(measured_power-step.value) <= tolerance:
            self.outside_since = None
            return self.voltage
        if self.outside_since is None:
            self.outside_since = now
        if now-self.outside_since >= self.timeout:
            if self.pid_tracking:
                raise RuntimeError(f'交流PID实测功率持续未跟上目标：实测 {measured_power:.3f} W，目标 {step.value:.3f} W')
            raise RuntimeError('功率目标持续未达到：请检查负载、最大电压/电流及驱动方案')
        step_v = self.slew_v_s*max(0., dt)
        if measured_power < step.value:
            desired = self.voltage*math.sqrt(step.value/measured_power) if measured_power > 1e-6 else self.voltage+step_v
            self.voltage = min(cfg.max_voltage, self.voltage+step_v, desired)
        else:
            # 降压不限升压速率，优先减小超调；该估计不保证制冷机瞬态响应。
            self.voltage = max(0., min(cfg.max_voltage, self.voltage*math.sqrt(step.value/measured_power)))
        return self.voltage
