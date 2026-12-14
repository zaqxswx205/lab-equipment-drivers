"""Model-predictive (MPC) and hybrid MPC->PI AC power temperature controllers.

Both controllers share the TemperaturePID interface (``settings``, ``output``,
``last_temperature``, ``p``, ``integral``, ``d``, ``update(T, t)``, ``retune``)
and run directly atop the online ``ThermalModel`` + ``ResidualThermalNet``.
"""
from __future__ import annotations

from dataclasses import replace
import math

from temperature_pid import PIDSettings, TemperaturePID
from .functional import FINE_MODES


def simc_pi_from_fit(fit, fallback_settings: PIDSettings) -> tuple[float, float, float, bool]:
    """Compute SIMC-PI gains directly from an online ThermalFit without pulsing."""
    if fit is not None and fit.slope_gain < -5e-4 and fit.r2 >= 0.45:
        eff_delay = max(4.0, fit.delay_s + 4.0)
        closed_loop = max(3.0 * eff_delay, 30.0)
        horizon = closed_loop + eff_delay
        kp = min(8.0, max(0.2, -1.0 / (fit.slope_gain * horizon)))
        ki = min(0.15, max(0.002, kp / (2.5 * horizon)))
        return kp, ki, 0.0, True
    return max(0.5, fallback_settings.kp), max(0.005, fallback_settings.ki), 0.0, False


class TemperatureMPC:
    """Rolling-horizon MPC over ThermalModel + ResidualNN with 0.2-0.5 K undershoot tolerance."""

    def __init__(
        self,
        settings: PIDSettings,
        initial_power: float,
        thermal_model,
        *,
        allow_undershoot_k: float = 0.35,
        horizon_s: float = 30.0,
        step_s: float = 3.0,
    ):
        self.settings = settings
        self.thermal_model = thermal_model
        self.allow_undershoot_k = float(allow_undershoot_k)
        self.horizon_s = float(horizon_s)
        self.step_s = float(step_s)
        self.output = self.clamp(initial_power)
        self.last_at: float | None = None
        self.last_temperature: float | None = None
        self.p = 0.0
        self.integral = 0.0
        self._target_integral_k = 0.0
        self.d = 0.0
        self.control_mode = 'mpc'
        self.phase_label = 'MPC启动'

    def clamp(self, value: float) -> float:
        return min(self.settings.max_power, max(self.settings.min_power, float(value)))

    def retune(self, settings: PIDSettings):
        target_shifted = abs(settings.target_k - self.settings.target_k) > 3.0
        self.settings = settings
        self.output = self.clamp(self.output)
        span = max(0.0, settings.max_power - settings.min_power)
        if target_shifted:
            self._target_integral_k = 0.0
            self.integral = 0.0
        else:
            self._target_integral_k = max(-0.5, min(0.5, self._target_integral_k))
            self.integral = max(-0.4 * span, min(0.4 * span, self.integral))

    def _cost(self, cand: float, fit, error: float, target_eff: float | None = None) -> tuple[float, object] | None:
        fc = self.thermal_model.predict(
            horizon_s=self.horizon_s,
            step_s=self.step_s,
            future_power=cand,
            use_residual=True,
            fit_override=fit,
        )
        if fc is None or len(fc.points) < 2:
            return None
        pts = fc.points[1:]
        n_pts = len(pts)
        target_k = self.settings.target_k
        track_target = target_k if target_eff is None else target_eff
        under_floor = target_k - self.allow_undershoot_k
        total = 0.0
        for idx, (_, tk) in enumerate(pts, 1):
            w_k = 0.5 + 1.5 * (idx / n_pts)
            track_pen = (tk - track_target) ** 2
            under_pen = 12.0 * max(0.0, under_floor - tk) ** 2
            total += w_k * (track_pen + under_pen)
        move_w = 0.003 if abs(error) > 2.5 else (0.015 if abs(error) > 1.0 else 0.025)
        cost = total / n_pts + move_w * (cand - self.output) ** 2
        return cost, fc

    def update(self, temperature_k: float, at: float) -> float:
        if not math.isfinite(temperature_k) or not math.isfinite(at):
            raise ValueError('预测控温温度或采样时间无效')
        if self.last_at is not None and at <= self.last_at:
            return self.output

        s = self.settings
        error = temperature_k - s.target_k
        dt = 0.0 if self.last_at is None else at - self.last_at
        span = max(0.0, s.max_power - s.min_power)
        fit = self.thermal_model.fit() if self.thermal_model is not None else None

        # Offset-free target-temperature integral trim near target for zero steady-state bias
        # without bypassing MPC move-suppression or step bounds.
        if dt > 0.0:
            if abs(error) <= 2.0:
                delta_ik = 0.004 * error * dt
                if (s.min_power < self.output < s.max_power
                        or (self.output >= s.max_power and delta_ik < 0.0)
                        or (self.output <= s.min_power and delta_ik > 0.0)):
                    self._target_integral_k = max(-0.5, min(0.5, self._target_integral_k + delta_ik))
            elif abs(error) > 5.0:
                self._target_integral_k *= 0.9
        if fit is not None and fit.slope_gain < -1e-4:
            eq_i = -self._target_integral_k / fit.slope_gain
        else:
            eq_i = self._target_integral_k * 10.0
        self.integral = max(-0.4 * span, min(0.4 * span, eq_i))

        if abs(error) > 2.0:
            max_step = max(4.0, min(18.0, 0.35 * span))
        elif abs(error) > 0.8:
            max_step = max(2.0, min(6.0, 0.12 * span))
        else:
            max_step = max(0.8, min(2.0, 0.04 * span))
        low = max(s.min_power, self.output - max_step)
        high = min(s.max_power, self.output + max_step)
        target_eff = s.target_k - self._target_integral_k

        if fit is not None and self.thermal_model is not None and self.thermal_model.power:
            cands = {low, high, min(high, max(low, self.output))}
            for i in range(17):
                cands.add(low + (high - low) * (i / 16.0))
            if low <= fit.equilibrium_w <= high:
                cands.add(fit.equilibrium_w)

            best = None
            for cand in sorted(cands):
                evaluated = self._cost(cand, fit, error, target_eff)
                if evaluated is None:
                    continue
                cost, fc = evaluated
                if best is None or cost < best[0]:
                    best = (cost, cand, fc)

            if best is not None:
                _, coarse_p, _ = best
                fine_span = max(0.25, (high - low) / 8.0)
                f_low = max(low, coarse_p - fine_span)
                f_high = min(high, coarse_p + fine_span)
                for i in range(7):
                    cand = f_low + (f_high - f_low) * (i / 6.0)
                    evaluated = self._cost(cand, fit, error, target_eff)
                    if evaluated is not None and evaluated[0] < best[0]:
                        best = (evaluated[0], cand, evaluated[1])

            if best is not None:
                _, best_p, best_fc = best
                cmd = self.clamp(best_p)
                self.p = best_p - fit.equilibrium_w
                self.d = best_fc.points[-1][1] - temperature_k
                self.phase_label = 'MPC预测'
                self.output = cmd
                self.last_at, self.last_temperature = at, temperature_k
                return self.output

        # Startup / constant-power cooldown fallback before ThermalModel re-identifies (b, P_eq, tau).
        slope = (self.thermal_model._recent_slope() if self.thermal_model is not None else None) or 0.0
        proj = temperature_k + slope * 28.0
        if error > 0.3 and slope < -0.03 and proj <= s.target_k - self.allow_undershoot_k:
            # Predicted to cross target within lookahead: brake toward min_power,
            # which also excites ThermalModel.fit() so full MPC takes over.
            desired = s.min_power
            cmd = self.clamp(self.output + max(-max_step, min(max_step, desired - self.output)))
        elif error > 2.5:
            desired = s.max_power
            cmd = self.clamp(self.output + max(-max_step, min(max_step, desired - self.output)))
        else:
            kp_fb = max(1.2, s.kp)
            kd_fb = max(12.0, s.kd)
            delta = max(-max_step, min(max_step, kp_fb * error * 0.4 + kd_fb * slope * 0.4))
            cmd = self.clamp(self.output + delta)
        self.p = cmd - self.output
        self.d = slope * 30.0
        self.phase_label = 'MPC启动'
        self.output = cmd
        self.last_at, self.last_temperature = at, temperature_k
        return self.output


class TemperatureMPCPI:
    """Two-stage hybrid controller: MPC approach/braking -> model-seeded bumpless PI hold."""

    def __init__(
        self,
        settings: PIDSettings,
        initial_power: float,
        thermal_model,
        *,
        allow_undershoot_k: float = 0.35,
        control_mode: str = 'mpc_pi',
        multirate: bool = False,
    ):
        self.multirate = multirate
        self.settings = settings
        self.thermal_model = thermal_model
        self.mpc = TemperatureMPC(
            settings, initial_power, thermal_model, allow_undershoot_k=allow_undershoot_k
        )
        self.pi: TemperaturePID | None = None
        self.phase = 'mpc'
        self.settled_count = 0
        self.pi_gains: tuple[float, float, float, bool] | None = None
        self.output = self.mpc.output
        self.last_at: float | None = None
        self.last_temperature: float | None = None
        self.p = 0.0
        self.integral = 0.0
        self.d = 0.0
        if control_mode not in ('mpc_pi', *FINE_MODES):
            raise ValueError('未知稳温模式')
        self.control_mode = control_mode
        self.phase_label = 'MPC接近'

    def retune(self, settings: PIDSettings):
        target_shifted = abs(settings.target_k - self.settings.target_k) > 3.0
        self.settings = settings
        self.mpc.retune(settings)
        if self.pi is not None:
            if target_shifted:
                self.phase = 'mpc'
                self.pi = None
                self.settled_count = 0
                self.mpc.output = self.output
                self.phase_label = 'MPC接近'
            else:
                pi_settings = replace(
                    settings,
                    kp=self.pi.settings.kp,
                    ki=self.pi.settings.ki,
                    kd=self.pi.settings.kd,
                )
                self.pi.retune(pi_settings)
        self.output = self.mpc.clamp(self.output)

    def update(self, temperature_k: float, at: float) -> float:
        if not math.isfinite(temperature_k) or not math.isfinite(at):
            raise ValueError('预测+PI控温温度或采样时间无效')
        if self.last_at is None:
            self.mpc.last_at = None
            if self.pi is not None:
                self.pi.last_at = None
        elif at <= self.last_at:
            return self.output

        error = temperature_k - self.settings.target_k
        if self.phase == 'pi' and abs(error) > 3.0:
            self.phase = 'mpc'
            self.pi = None
            self.settled_count = 0
            self.mpc.output = self.output
            self.mpc.integral = 0.0
            self.mpc._target_integral_k = 0.0
            self.mpc.last_at = self.last_at
            self.mpc.last_temperature = self.last_temperature

        if self.phase == 'mpc':
            # Preserve the time scale of the MPC step limits and handoff tests
            # even when multiple fast readings arrive on the same relay.
            if self.multirate and self.mpc.last_at is not None and at-self.mpc.last_at < 2.:
                return self.output
            prev_out = self.output
            out = self.mpc.update(temperature_k, at)
            slope = self.thermal_model._recent_slope() if self.thermal_model is not None else None
            if abs(error) <= 0.45 and abs(out - prev_out) < 0.45 and (slope is None or abs(slope) <= 0.012):
                self.settled_count += 1
            else:
                self.settled_count = 0
            if self.settled_count >= 3:
                fit = self.thermal_model.last_fit if self.thermal_model is not None else None
                kp, ki, kd, from_model = simc_pi_from_fit(fit, self.settings)
                if self.control_mode in FINE_MODES and from_model:
                    ki = min(.15, 2 * ki)
                pi_settings = replace(self.settings, kp=kp, ki=ki, kd=kd)
                if self.control_mode in FINE_MODES:
                    from .neural_hold import NeuralHoldPI
                    pi = NeuralHoldPI(pi_settings, out, compensate=self.control_mode == 'neural_pi',
                                      multirate=self.multirate)
                else:
                    pi = TemperaturePID(pi_settings, out)
                pi.bias = out - kp * error
                pi.integral = 0.0
                pi.p = kp * error
                pi.d = 0.0
                pi.last_at = at
                pi.last_temperature = temperature_k
                pi.output = out
                self.pi = pi
                self.pi_gains = (kp, ki, kd, from_model)
                self.phase = 'pi'
                self.phase_label = 'PI稳温(模型参数)' if from_model else 'PI稳温'
                self.p, self.integral, self.d = pi.p, pi.integral, pi.d
            else:
                self.phase_label = 'MPC接近'
                self.p, self.integral, self.d = self.mpc.p, self.mpc.integral, self.mpc.d
            self.output = out
        else:
            out = self.pi.update(temperature_k, at)
            if self.control_mode == 'fine_pi':
                self.phase_label = '精细PI对照' if self.pi.fine else 'PI回退'
            elif self.control_mode == 'neural_pi':
                self.phase_label = ('NN+周期补偿' if self.pi.net.enabled and self.pi.net.period_s else
                                    'NN补偿' if self.pi.net.enabled else
                                    'PI回退' if not self.pi.fine else
                                    'NN学习' if self.pi.net.rmse is None else 'PI观测')
            self.output = out
            self.p, self.integral, self.d = self.pi.p, self.pi.integral, self.pi.d

        self.last_at, self.last_temperature = at, temperature_k
        return self.output
