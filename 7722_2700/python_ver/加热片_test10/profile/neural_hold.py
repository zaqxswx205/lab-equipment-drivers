"""Causal three-sample cold-head predictor for small, repeatable thermal disturbances."""
from collections import deque
import math
import numpy as np

from temperature_pid import TemperaturePID


class RippleNet:
    """8 temperature increments -> 24 frozen tanh units -> online ridge readout.

    Score each pending prediction BEFORE adding its label to the training set.
    All state is local to this hold. No pretrained weights or future power required.
    """
    horizon = 3
    scale_k = .025

    @property
    def predicted_ripple(self):
        """Forecast relative to the last nine readings (~one 22.5 s cycle)."""
        if self.forecast is None:
            return None
        return self.forecast + (self.samples[-1] - math.fsum(self.samples)/len(self.samples))

    def __init__(self):
        rng = np.random.default_rng(103)
        self.weights = rng.normal(0., .32, (8, 24))
        self.bias = rng.normal(0., .25, 24)
        self.samples = deque(maxlen=9)
        self.pending = deque()
        self.training = deque(maxlen=96)
        self.errors = deque(maxlen=24)
        self.prediction = None
        self.enabled = False
        self.rmse = self.baseline = self.mean_rmse = None
        self.history = deque(maxlen=48)
        self.period_s = self.forecast = self.forecast_rmse = None

    def periodic_delta(self):
        """Estimate the repeatable part of a three-sample change, excluding drift."""
        self.period_s = None
        if len(self.history) < self.history.maxlen:
            return None
        t, y = np.asarray(self.history).T
        t = t - t[-1]
        trend = np.column_stack((np.ones_like(t), t))
        y = y - y.mean()
        residual = y - trend @ np.linalg.lstsq(trend, y, rcond=None)[0]
        variance = np.mean(residual**2)
        if variance < .005**2:
            return None
        # Search around the observed ~22 s ripple using actual sample timestamps.
        periods = np.arange(17., 27.01, .25)
        phase = 2 * np.pi * t[None, :] / periods[:, None]
        design = np.concatenate((np.broadcast_to(trend, (*phase.shape, 2)),
                                 np.sin(phase)[..., None], np.cos(phase)[..., None]), axis=2)
        coeff = np.linalg.pinv(design) @ y
        errors = np.mean((np.einsum('pij,pj->pi', design, coeff) - y)**2, axis=1)
        best = int(np.argmin(errors))
        if errors[best] > .35 * variance or best in (0, len(periods)-1):
            return None
        self.period_s = float(periods[best])
        angle = 2 * math.pi * self.horizon * np.median(np.diff(t)) / self.period_s
        return coeff[best, 2]*math.sin(angle) + coeff[best, 3]*(math.cos(angle)-1)

    def observe(self, temperature, at=None):
        if at is not None:
            self.history.append((at, temperature))
        self.samples.append(temperature)
        if len(self.samples) < self.samples.maxlen:
            return
        if len(self.pending) == self.horizon:
            features, origin, predicted, average, forecast = self.pending.popleft()
            actual = temperature - origin
            if predicted is not None:
                self.errors.append(((actual - predicted)**2, actual**2, (temperature-average)**2,
                                    (actual - forecast)**2))
            self.training.append((features, actual))

        increments = np.diff(self.samples) / self.scale_k
        hidden = np.tanh(increments @ self.weights + self.bias)
        if len(self.training) >= 20:
            inputs, labels = zip(*self.training)
            X = np.asarray(inputs)
            beta = np.linalg.solve(X.T @ X + np.eye(X.shape[1]), X.T @ labels)
            self.prediction = float(hidden @ beta)
            if not math.isfinite(self.prediction):
                raise FloatingPointError('non-finite neural prediction')
            periodic = self.periodic_delta()
            self.forecast = (self.prediction if periodic is None else
                             .65 * self.prediction + .35 * periodic)
        self.pending.append((hidden, temperature, self.prediction, float(np.mean(self.samples)), self.forecast))
        if len(self.errors) == self.errors.maxlen:
            self.rmse, self.baseline, self.mean_rmse, self.forecast_rmse = map(
                float, np.sqrt(np.mean(self.errors, axis=0)))
            limit = min(.025, .8 * self.baseline, .8 * self.mean_rmse)
            self.enabled = (.008 <= self.baseline <= .065 and max(self.rmse, self.forecast_rmse) < limit
                            and abs(self.prediction) <= .09 and abs(self.forecast) <= .09)


class NeuralHoldPI(TemperaturePID):
    """Steady-state PI plus a bounded forecast correction. Positive power cools."""
    fine_tolerance = .003

    grid_s = 2.65

    def __init__(self, settings, initial_power, *, compensate=True, multirate=False):
        super().__init__(settings, initial_power)
        self.multirate = multirate
        self.compensate = compensate  # Offline ablation keeps PI and all limits identical.
        self.reset_history()

    def reset_history(self):
        self.net = RippleNet()
        self.recent = deque(maxlen=5)
        self.raw = deque()
        self.next_grid = None
        self.trim_w = 0.
        self.base_w = self.output
        self.fine = False

    def retune(self, settings):
        super().retune(settings)
        self.reset_history()

    def multirate_inputs(self, temperature_k, at):
        """PI uses every fresh reading. NN gets fixed spacing, without lookahead."""
        self.raw.append((at, temperature_k))
        while len(self.raw) > 1 and self.raw[1][0] <= at - 4*self.grid_s:
            self.raw.popleft()
        times, values = zip(*self.raw)
        # Anchor the same five-point PI filter to the newest observation.
        taps = [at-i*self.grid_s for i in range(5) if at-i*self.grid_s >= times[0]]
        filtered = float(np.mean(np.interp(taps, times, values)))
        if self.next_grid is None:
            self.next_grid = at
        while self.next_grid <= at:
            self.net.observe(float(np.interp(self.next_grid, times, values)), self.next_grid)
            self.next_grid += self.grid_s
        return filtered

    def update(self, temperature_k, at):
        if not math.isfinite(temperature_k) or not math.isfinite(at):
            raise ValueError('神经稳温温度或采样时间无效')
        if self.last_at is not None and at <= self.last_at:
            return self.output
        dt = None if self.last_at is None else at - self.last_at
        # This hold is designed for the measured ~2.65 s cadence. Clear learned
        # phase on pauses, large disturbances, or a change in sampling regime.
        if (dt is None or dt > 3.4 or (not self.multirate and dt < 1.8) or
                abs(temperature_k - self.settings.target_k) > .4):
            self.reset_history()
            if dt is not None and dt > 3.4:
                self.last_at = None
            self.base_w = super().update(temperature_k, at)
            return self.output

        self.fine = True
        try:
            if self.multirate:
                filtered = self.multirate_inputs(temperature_k, at)
            else:
                self.recent.append(temperature_k)
                filtered = math.fsum(self.recent) / len(self.recent)
                self.net.observe(temperature_k, at)
        except (FloatingPointError, np.linalg.LinAlgError, OverflowError):
            self.net = RippleNet()
            self.next_grid = None
            filtered = temperature_k
        self.base_w = super().update(filtered, at)
        if self.compensate and self.net.enabled:
            desired = max(-.25, min(.25, 4. * self.net.predicted_ripple))
            limit = .18 * min(1., dt/self.grid_s) if self.multirate else .18
            trim = max(self.trim_w - limit, min(self.trim_w + limit, desired))
            self.output = self.clamp(self.base_w + trim)
        self.trim_w = self.output - self.base_w
        return self.output
