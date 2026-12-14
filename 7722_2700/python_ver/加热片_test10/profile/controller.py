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
        self.fine_tolerance_rel = None
        self.slew_v_s = cfg.pid_power_slew_v_s if pid_tracking else cfg.power_slew_v_s
        self.tolerance_rel = cfg.pid_power_tolerance_rel if pid_tracking else cfg.power_tolerance_rel
        self.timeout = cfg.pid_power_timeout if pid_tracking else cfg.power_timeout
        self.voltage = 0.
        self.target = None
        self.outside_since = None
        self.last_measurement_at = None

    def update(self, step, measured_power, dt, now, *, measured_at=None, measured_voltage=None, measured_current=None):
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
        safe_ceiling = max(0., cfg.max_power * 0.96)
        control_target = min(step.value, safe_ceiling)
        lower_bound = control_target - tolerance if self.pid_tracking else min(control_target, step.value - tolerance)
        has_v_meas = (measured_voltage is not None and math.isfinite(measured_voltage) and measured_voltage > 0.5)
        v_ref = measured_voltage if has_v_meas else self.voltage
        has_i_meas = (measured_current is not None and math.isfinite(measured_current) and measured_current > 0.)
        apparent_power = (v_ref * measured_current) if (has_v_meas and has_i_meas) else 0.
        bound_power = max(measured_power, apparent_power)
        if v_ref > 0.5 and self.voltage > v_ref:
            ratio_sq = (self.voltage / v_ref) ** 2
            predicted_bound = bound_power * ratio_sq if bound_power > 1e-6 else 0.
        else:
            predicted_bound = bound_power
        v_cap = (v_ref * math.sqrt(safe_ceiling / bound_power)
                 if bound_power > 1e-6 and v_ref > 0.5 else cfg.max_voltage)
        if bound_power > safe_ceiling or (predicted_bound > safe_ceiling and bound_power > 1e-6 and v_ref > 0.5):
            if not (control_target < safe_ceiling and measured_power > control_target + tolerance):
                self.outside_since = None
                if bound_power > 1e-6 and v_ref > 0.5:
                    self.voltage = max(0., min(cfg.max_voltage, v_cap))
                return self.voltage
        at_ceiling = (step.value >= safe_ceiling - tolerance and bound_power >= max(0., safe_ceiling - tolerance))
        within = measured_power > 0 and (lower_bound <= measured_power <= control_target + tolerance or at_ceiling)
        if within:
            self.outside_since = None
            # Use a finer adjustment threshold only. The configured fault timeout
            # and the power/voltage/current limits still use the original criteria.
            if self.fine_tolerance_rel is None or at_ceiling:
                return self.voltage
            if abs(measured_power-control_target) <= power_tolerance(control_target, self.fine_tolerance_rel):
                return self.voltage
        elif self.outside_since is None:
            self.outside_since = now
        if self.outside_since is not None and now-self.outside_since >= self.timeout:
            if self.pid_tracking:
                raise RuntimeError(f'交流PID实测功率持续未跟上目标：实测 {measured_power:.3f} W，目标 {step.value:.3f} W')
            raise RuntimeError('功率目标持续未达到：请检查负载、最大电压/电流及驱动方案')
        step_v = self.slew_v_s*max(0., dt)
        # In steady hold the first voltage readback after a set can still be
        # from the previous command, while the power already reflects the new
        # command. Refer small corrections to the command, not that stale pair.
        # Keep startup, large disturbances and near-limit handling unchanged.
        if (self.pid_tracking and self.fine_tolerance_rel is not None and self.voltage > .5
                and has_v_meas and abs(measured_power - control_target) <= .10 * control_target
                and 0. < control_target < .8 * safe_ceiling
                and max(bound_power, predicted_bound) < .8 * safe_ceiling):
            correction = .35 * self.voltage * (math.sqrt(control_target / measured_power) - 1.)
            if correction > 0 and self.voltage - v_ref > .15:
                return self.voltage
            delta = max(-.05, min(.05, step_v, correction))
            self.voltage = max(0., min(cfg.max_voltage, v_cap, self.voltage + delta))
            return self.voltage
        if measured_power < control_target:
            # 靠近功率/视在功率上限时等待 7722 实测电压追上设定值，避免叠加步进冲过 OPP。
            if has_v_meas and self.voltage - v_ref > 0.15 and predicted_bound >= safe_ceiling * 0.80:
                return self.voltage
            if measured_power > 1e-6 and v_ref > 0.5:
                desired = v_ref * math.sqrt(control_target / measured_power)
                if bound_power > 1e-6:
                    v_ceiling = v_ref * math.sqrt(safe_ceiling / bound_power)
                    desired = min(desired, v_ceiling)
                else:
                    v_ceiling = cfg.max_voltage
                if predicted_bound >= cfg.max_power * 0.80 or control_target >= cfg.max_power * 0.85:
                    if desired > self.voltage:
                        desired = self.voltage + 0.45 * (desired - self.voltage)
                    desired = min(desired, v_ceiling)
            else:
                desired = self.voltage + step_v
            self.voltage = min(cfg.max_voltage, self.voltage + step_v, desired)
        else:
            # 降压不限升压速率，优先减小超调；若实测电压尚未追上已下发的降压指令，避免用滞后读数来回反跳或过度双降。
            if measured_power > 1e-6 and v_ref > 0.5:
                if has_v_meas and v_ref - self.voltage > 0.15:
                    predicted_down = measured_power * (self.voltage / v_ref) ** 2
                    if predicted_down <= control_target + tolerance:
                        self.voltage = max(0., min(cfg.max_voltage, v_cap, self.voltage))
                        return self.voltage
                    desired = min(self.voltage, v_ref * math.sqrt(control_target / measured_power))
                else:
                    desired = v_ref * math.sqrt(control_target / measured_power)
                self.voltage = max(0., min(cfg.max_voltage, v_cap, desired))
            else:
                self.voltage = max(0., self.voltage - step_v)
        return self.voltage
