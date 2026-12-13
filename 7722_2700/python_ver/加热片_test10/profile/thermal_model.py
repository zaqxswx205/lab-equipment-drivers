"""Online low-order thermal model for cryocooler + Dewar prediction and control.

Models the cold head locally as a delayed integrating thermal balance:
    dT/dt = a + b * P_eff(t - tau),   with b = -eta / C < 0,  P_eq = -a / b

Because (b, P_eq, tau) are identified online from recent (T, P) data with
exponential forgetting, the model automatically adapts across different
cryocoolers, Dewar thermal capacities, and temperature zones without offline
retraining. A residual neural network (Step 2) can plug directly onto the
predicted trajectory.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import deque
from dataclasses import dataclass
from math import exp, fsum, isfinite, sqrt


DELAY_GRID_S = (0., 2., 4., 6., 9., 12., 16., 20., 25., 30.)
_UNSET = object()


@dataclass(frozen=True)
class ThermalFit:
    slope_gain: float        # b < 0, (K/s)/W
    equilibrium_w: float     # P_eq = -a / b, W
    delay_s: float           # thermal lag tau, s
    r2: float                # weighted variance explained in [0, 1]
    intercept: float         # a = -b * P_eq, K/s


@dataclass(frozen=True)
class ThermalForecast:
    points: tuple[tuple[float, float], ...]  # (elapsed_s, temp_k)
    min_temp_k: float
    min_at_s: float
    time_to_target_s: float | None
    identified: bool
    fit: ThermalFit | None
    label: str


class ThermalModel:
    """Sliding-window online thermal balance estimator & multi-step predictor."""

    def __init__(self, history_s: float = 240., forget_s: float = 90., residual_net='auto'):
        self.history_s = float(history_s)
        self.forget_s = float(forget_s)
        self.power: deque[tuple[float, float]] = deque()
        self.temperature: deque[tuple[float, float]] = deque()
        self.last_fit: ThermalFit | None = None
        self._last_fit_temp_k: float | None = None
        if residual_net == 'auto':
            from .residual_nn import ResidualThermalNet
            self.residual_net = ResidualThermalNet.load()
        else:
            self.residual_net = residual_net

    def reset(self):
        self.power.clear()
        self.temperature.clear()
        self.last_fit = None
        self._last_fit_temp_k = None

    def _trim(self, now: float):
        cutoff = now - self.history_s
        while len(self.power) > 2 and self.power[1][0] < cutoff:
            self.power.popleft()
        while len(self.temperature) > 2 and self.temperature[1][0] < cutoff:
            self.temperature.popleft()

    def add_power(self, at: float, watts: float):
        if not (isfinite(at) and isfinite(watts)):
            return
        if self.power and at <= self.power[-1][0]:
            return
        self.power.append((at, float(watts)))
        self._trim(at)

    def add_temperature(self, at: float, temp_k: float):
        if not (isfinite(at) and isfinite(temp_k)):
            return
        if self.temperature and at <= self.temperature[-1][0]:
            return
        self.temperature.append((at, float(temp_k)))
        self._trim(at)

    def _power_integral(self):
        times = [t for t, _ in self.power]
        watts = [w for _, w in self.power]
        integral = [0.]
        for i in range(len(times) - 1):
            integral.append(integral[-1] + watts[i] * (times[i + 1] - times[i]))

        def integral_at(t: float) -> float:
            if t <= times[0]:
                return watts[0] * (t - times[0])
            i = bisect_right(times, t) - 1
            return integral[i] + watts[i] * (t - times[i])

        return integral_at

    def _recent_slope(self, min_span: float = 8., max_span: float = 25.) -> float | None:
        if len(self.temperature) < 2:
            return None
        newest_at, newest_k = self.temperature[-1]
        anchor = self.temperature[0]
        for at, k in reversed(self.temperature):
            span = newest_at - at
            if span >= min_span:
                anchor = (at, k)
                if span <= max_span:
                    break
        dt = newest_at - anchor[0]
        if dt <= 0:
            return None
        return (newest_k - anchor[1]) / dt

    def _reanchor_fit(self, intervals, integral_at, slope_gain: float, delay_s: float, r2: float) -> ThermalFit | None:
        if not isfinite(slope_gain) or abs(slope_gain) <= 1e-12:
            return None
        w_sum = fsum(item[4] for item in intervals)
        if w_sum <= 0.:
            return None
        y_mean = fsum(w * rate for _, _, _, rate, w in intervals) / w_sum
        x_mean = fsum(
            w * ((integral_at(t1 - delay_s) - integral_at(t0 - delay_s)) / dt)
            for t0, t1, dt, _, w in intervals
        ) / w_sum
        a = y_mean - slope_gain * x_mean
        eq_w = -a / slope_gain
        if not (isfinite(eq_w) and -50. <= eq_w <= 600.):
            return None
        return ThermalFit(slope_gain=slope_gain, equilibrium_w=eq_w, delay_s=delay_s, r2=r2, intercept=a)

    def fit(self) -> ThermalFit | None:
        prev_fit = self.last_fit
        prev_temp = self._last_fit_temp_k
        if len(self.temperature) < 5 or len(self.power) < 4:
            self.last_fit = None
            self._last_fit_temp_k = None
            return None
        temps = list(self.temperature)
        t_now, k_now = temps[-1]
        can_reuse = (prev_fit is not None and prev_temp is not None and abs(k_now - prev_temp) <= 30.0)
        intervals = []
        for (t0, k0), (t1, k1) in zip(temps, temps[1:]):
            dt = t1 - t0
            if dt <= 0.2 or dt > 30.:
                continue
            rate = (k1 - k0) / dt
            w = exp(-(t_now - 0.5 * (t0 + t1)) / self.forget_s)
            intervals.append((t0, t1, dt, rate, w))
        if len(intervals) < 4:
            if can_reuse:
                self.last_fit = prev_fit
                return prev_fit
            self.last_fit = None
            self._last_fit_temp_k = None
            return None

        integral_at = self._power_integral()

        def _retain_or_clear():
            if can_reuse:
                reanchored = self._reanchor_fit(
                    intervals, integral_at, prev_fit.slope_gain, prev_fit.delay_s, prev_fit.r2
                )
                self.last_fit = reanchored if reanchored is not None else prev_fit
                return self.last_fit
            self.last_fit = None
            self._last_fit_temp_k = None
            return None

        w_sum = fsum(item[4] for item in intervals)
        y_mean = fsum(item[4] * item[3] for item in intervals) / w_sum
        sst = fsum(item[4] * (item[3] - y_mean) ** 2 for item in intervals)
        if sst <= 1e-10:
            return _retain_or_clear()

        best = None
        for delay in DELAY_GRID_S:
            xs = [(integral_at(t1 - delay) - integral_at(t0 - delay)) / dt for t0, t1, dt, _, _ in intervals]
            x_mean = fsum(item[4] * x for item, x in zip(intervals, xs)) / w_sum
            sxx = fsum(item[4] * (x - x_mean) ** 2 for item, x in zip(intervals, xs))
            if sxx / w_sum < 2.25:  # need >= 1.5 W std in effective power to separate gain from leak
                continue
            sxy = fsum(item[4] * (x - x_mean) * (item[3] - y_mean) for item, x in zip(intervals, xs))
            b = sxy / sxx
            if not (-0.5 <= b <= -5e-4):
                continue
            a = y_mean - b * x_mean
            sse = fsum(item[4] * (item[3] - (a + b * x)) ** 2 for item, x in zip(intervals, xs))
            r2 = max(0., 1. - sse / sst)
            if best is None or sse < best[0]:
                best = (sse, delay, a, b, r2)

        if best is None or best[4] < 0.45:
            return _retain_or_clear()
        _, delay, a, b, r2 = best
        if can_reuse and abs(k_now - prev_temp) <= 20.0:
            b_clamped = max(prev_fit.slope_gain * 1.6, min(prev_fit.slope_gain * 0.6, b))
            b_smooth = 0.7 * prev_fit.slope_gain + 0.3 * b_clamped
            smoothed = self._reanchor_fit(intervals, integral_at, b_smooth, delay, r2)
            if smoothed is None:
                return _retain_or_clear()
            fit = smoothed
        else:
            eq_w = -a / b
            if not (isfinite(eq_w) and -50. <= eq_w <= 600.):
                return _retain_or_clear()
            fit = ThermalFit(slope_gain=b, equilibrium_w=eq_w, delay_s=delay, r2=r2, intercept=a)
        self.last_fit = fit
        self._last_fit_temp_k = k_now
        return self.last_fit

    def predict(self, *, horizon_s: float = 30., step_s: float = 3., future_power: float | None = None,
                target_k: float | None = None, epoch: float = 0., use_residual: bool = True,
                fit_override=_UNSET) -> ThermalForecast | None:
        if len(self.temperature) < 2:
            return None
        t_now, k_now = self.temperature[-1]
        fit = self.fit() if fit_override is _UNSET else fit_override
        steps = max(1, int(round(horizon_s / step_s)))
        points: list[tuple[float, float]] = [(t_now - epoch, k_now)]
        p_future = (self.power[-1][1] if self.power else 0.) if future_power is None else float(future_power)

        if fit is not None and self.power:
            integral_at = self._power_integral()
            p_last_t, p_last_w = self.power[-1]

            def future_integral_at(t: float) -> float:
                if t <= t_now:
                    return integral_at(t)
                # Bridge any gap between last power measurement and t_now using p_last_w,
                # then apply p_future after t_now.
                return integral_at(p_last_t) + p_last_w * (t_now - p_last_t) + p_future * (t - t_now)

            # Offset-free IMC disturbance correction: exponentially weighted causal residual
            # over recent intervals (tau=6s) with damping and horizon decay to avoid noise pumping.
            offset = 0.
            temps = list(self.temperature)
            w_off = s_off = 0.
            for (t0_o, k0_o), (t1_o, k1_o) in zip(temps[-10:], temps[-9:]):
                obs_dt = t1_o - t0_o
                if 0.5 <= obs_dt <= 15.:
                    w = exp(-(t_now - t1_o) / 6.0)
                    obs_rate = (k1_o - k0_o) / obs_dt
                    obs_p_bar = (integral_at(t1_o - fit.delay_s) - integral_at(t0_o - fit.delay_s)) / obs_dt
                    s_off += w * (obs_rate - (fit.intercept + fit.slope_gain * obs_p_bar))
                    w_off += w
            if w_off > 0.:
                max_off = max(0.02, abs(fit.slope_gain) * 10.0)
                offset = max(-max_off, min(max_off, 0.6 * (s_off / w_off)))

            temp = k_now
            for idx in range(1, steps + 1):
                t0 = t_now + (idx - 1) * step_s
                t1 = t_now + idx * step_s
                p_bar = (future_integral_at(t1 - fit.delay_s) - future_integral_at(t0 - fit.delay_s)) / step_s
                decay = exp(-((idx - 0.5) * step_s) / 18.0)
                rate = fit.intercept + offset * decay + fit.slope_gain * p_bar
                temp = temp + rate * step_s
                points.append((t1 - epoch, temp))
            identified = True
            kind_label = '热模型'
        else:
            slope = self._recent_slope()
            if slope is None:
                return None
            for idx in range(1, steps + 1):
                t1 = t_now + idx * step_s
                points.append((t1 - epoch, k_now + slope * (idx * step_s)))
            identified = False
            fit = None
            kind_label = '趋势'

        if use_residual and self.residual_net is not None:
            from .residual_nn import extract_features
            feats = extract_features(self.temperature, self.power, p_future, points, fit)
            horizons = [idx * step_s for idx in range(1, steps + 1)]
            residuals = self.residual_net.predict_residuals(feats, target_horizons_s=horizons)
            for idx in range(1, steps + 1):
                points[idx] = (points[idx][0], points[idx][1] + float(residuals[idx - 1]))
            kind_label += '+残差NN'

        min_temp = k_now
        min_at = 0.
        time_to_target = None
        for idx in range(1, steps + 1):
            prev_temp = points[idx - 1][1]
            temp = points[idx][1]
            if temp < min_temp:
                min_temp = temp
                min_at = idx * step_s
            if target_k is not None and time_to_target is None:
                if (prev_temp > target_k >= temp) or (prev_temp < target_k <= temp):
                    frac = (target_k - prev_temp) / (temp - prev_temp) if temp != prev_temp else 0.
                    time_to_target = (idx - 1 + frac) * step_s

        label = f'冷头预测(+{int(round(horizon_s))}s · {kind_label})'
        return ThermalForecast(tuple(points), min_temp, min_at, time_to_target, identified, fit, label)
