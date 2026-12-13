"""Compact pure-NumPy residual MLP for cold-head thermal trajectory refinement.

Plugs directly onto ``ThermalModel`` (Step 1 physics baseline):
    T_hybrid(t + dt_k) = T_phys(t + dt_k) + clip(NN(features)[k], -max_res, +max_res)

All 18 input features are strictly causal (using only measurements <= t_now and
the candidate future power) and shift-invariant in temperature so a single model
generalizes across different target temperatures and cryocooler/Dewar setups.
"""
from __future__ import annotations

import json
from bisect import bisect_right
from pathlib import Path
from typing import Sequence

import numpy as np


DEFAULT_HORIZONS_S = tuple(3. * k for k in range(1, 11))  # +3 s .. +30 s
FEATURE_DIM = 18
DEFAULT_WEIGHTS_PATH = Path(__file__).with_name('thermal_residual_weights.json')


def _interp_at(series: Sequence[tuple[float, float]], target_t: float) -> float:
    """Causal piecewise-linear / zero-order-hold lookup at ``target_t``."""
    if not series:
        return 0.
    if target_t <= series[0][0]:
        return float(series[0][1])
    if target_t >= series[-1][0]:
        return float(series[-1][1])
    times = [item[0] for item in series]
    idx = bisect_right(times, target_t)
    t0, v0 = series[idx - 1]
    t1, v1 = series[idx]
    if t1 <= t0:
        return float(v1)
    frac = (target_t - t0) / (t1 - t0)
    return float(v0 + frac * (v1 - v0))


def extract_features(
    temperature: Sequence[tuple[float, float]],
    power: Sequence[tuple[float, float]],
    future_power: float,
    base_points: Sequence[tuple[float, float]],
    fit,
) -> np.ndarray:
    """Build the 18-dim strictly causal, temperature-shift-invariant feature vector."""
    t_now, k_now = temperature[-1]
    p_now = float(power[-1][1]) if power else float(future_power)

    # 1. Local temperature changes over causal lookback lags (4)
    dT_5 = k_now - _interp_at(temperature, t_now - 5.)
    dT_10 = k_now - _interp_at(temperature, t_now - 10.)
    dT_20 = k_now - _interp_at(temperature, t_now - 20.)
    dT_30 = k_now - _interp_at(temperature, t_now - 30.)

    # 2. Recent slope & cooling curvature / acceleration (2)
    r_recent = dT_10 / 10.
    r_earlier = (_interp_at(temperature, t_now - 10.) - _interp_at(temperature, t_now - 25.)) / 15.
    accel = r_recent - r_earlier

    # 3. Power step & delayed power history (7)
    p_5 = _interp_at(power, t_now - 5.) if power else p_now
    p_10 = _interp_at(power, t_now - 10.) if power else p_now
    p_20 = _interp_at(power, t_now - 20.) if power else p_now
    p_30 = _interp_at(power, t_now - 30.) if power else p_now

    dp_future = float(future_power) - p_now
    dp_5 = p_now - p_5
    dp_10 = p_now - p_10
    dp_20 = p_now - p_20
    dp_30 = p_now - p_30
    p_level = p_now / 50.
    dp_rel = dp_future / max(abs(p_now), 10.)

    # 4. Physics base-model trajectory & identified parameter context (5)
    identified = 1.0 if fit is not None else 0.0
    if len(base_points) >= 2:
        mid_idx = max(1, (len(base_points) - 1) // 2)
        base_mid_dT = float(base_points[mid_idx][1] - k_now)
        base_end_dT = float(base_points[-1][1] - k_now)
    else:
        base_mid_dT = 0.
        base_end_dT = 0.
    slope_gain_scaled = float(fit.slope_gain * 100.) if fit is not None else 0.
    delay_scaled = float(fit.delay_s / 30.) if fit is not None else 0.

    feats = np.array([
        dT_5, dT_10, dT_20, dT_30,
        r_recent, accel,
        dp_future, dp_5, dp_10, dp_20, dp_30, p_level, dp_rel,
        identified, base_mid_dT, base_end_dT, slope_gain_scaled, delay_scaled,
    ], dtype=np.float64)
    return np.nan_to_num(feats, nan=0.0, posinf=0.0, neginf=0.0)


class ResidualThermalNet:
    """2-hidden-layer tanh MLP with saved input normalization and safe residual clamping."""

    def __init__(
        self,
        *,
        in_dim: int = FEATURE_DIM,
        hidden_dim: int = 32,
        horizons_s: Sequence[float] = DEFAULT_HORIZONS_S,
        max_residual_k: float = 3.0,
        seed: int = 42,
    ):
        self.in_dim = int(in_dim)
        self.hidden_dim = int(hidden_dim)
        self.horizons_s = tuple(float(h) for h in horizons_s)
        self.out_dim = len(self.horizons_s)
        self.max_residual_k = float(max_residual_k)
        self.x_mean = np.zeros(self.in_dim, dtype=np.float64)
        self.x_std = np.ones(self.in_dim, dtype=np.float64)
        self.metadata: dict = {}

        rng = np.random.default_rng(seed)
        self.W1 = rng.normal(0., np.sqrt(1. / self.in_dim), (self.in_dim, self.hidden_dim))
        self.b1 = np.zeros(self.hidden_dim, dtype=np.float64)
        self.W2 = rng.normal(0., np.sqrt(1. / self.hidden_dim), (self.hidden_dim, self.hidden_dim))
        self.b2 = np.zeros(self.hidden_dim, dtype=np.float64)
        # Small output init so untrained network starts close to pure physics baseline.
        self.W3 = rng.normal(0., 0.02, (self.hidden_dim, self.out_dim))
        self.b3 = np.zeros(self.out_dim, dtype=np.float64)

    def set_normalization(self, X: np.ndarray):
        self.x_mean = np.mean(X, axis=0)
        std = np.std(X, axis=0)
        self.x_std = np.where(std < 1e-6, 1.0, std)

    def _normalize(self, X: np.ndarray) -> np.ndarray:
        return np.clip((X - self.x_mean) / self.x_std, -8.0, 8.0)

    def forward_batch(self, X: np.ndarray):
        xn = self._normalize(X)
        h1 = np.tanh(xn @ self.W1 + self.b1)
        h2 = np.tanh(h1 @ self.W2 + self.b2)
        out = h2 @ self.W3 + self.b3
        return out, (xn, h1, h2)

    def predict_residuals(self, features: np.ndarray, target_horizons_s: Sequence[float] | None = None) -> np.ndarray:
        x = np.asarray(features, dtype=np.float64).reshape(1, -1)
        out, _ = self.forward_batch(x)
        raw = np.clip(out[0], -self.max_residual_k, self.max_residual_k)
        if target_horizons_s is None:
            return raw
        # Interpolate smoothly to arbitrary requested horizon grids (e.g. 20s or 30s).
        src_t = np.array((0.0, *self.horizons_s), dtype=np.float64)
        src_v = np.array((0.0, *raw), dtype=np.float64)
        return np.interp(np.asarray(target_horizons_s, dtype=np.float64), src_t, src_v)

    def fit(
        self,
        X: np.ndarray,
        Y: np.ndarray,
        *,
        val_X: np.ndarray | None = None,
        val_Y: np.ndarray | None = None,
        epochs: int = 120,
        batch_size: int = 64,
        lr: float = 3e-3,
        weight_decay: float = 1e-3,
        huber_delta: float = 0.35,
        update_norm: bool = True,
        seed: int = 42,
    ) -> dict[str, float]:
        X = np.asarray(X, dtype=np.float64)
        Y = np.asarray(Y, dtype=np.float64)
        if len(X) == 0:
            return {'train_mae': 0.0, 'val_mae': 0.0}
        if update_norm:
            self.set_normalization(X)

        params = [self.W1, self.b1, self.W2, self.b2, self.W3, self.b3]
        m = [np.zeros_like(p) for p in params]
        v = [np.zeros_like(p) for p in params]
        beta1, beta2, eps = 0.9, 0.999, 1e-8
        step = 0
        rng = np.random.default_rng(seed)

        best_val = float('inf')
        best_state = [p.copy() for p in params]

        n = len(X)
        for epoch in range(epochs):
            order = rng.permutation(n)
            # Cosine decay down to 10% of initial LR
            lr_t = lr * (0.1 + 0.9 * 0.5 * (1.0 + np.cos(np.pi * epoch / max(1, epochs))))
            for start in range(0, n, batch_size):
                idx = order[start:start + batch_size]
                xb, yb = X[idx], Y[idx]
                pred, (xn, h1, h2) = self.forward_batch(xb)
                err = pred - yb
                # Huber gradient
                abs_err = np.abs(err)
                d_out = np.where(abs_err <= huber_delta, err, huber_delta * np.sign(err)) / (len(xb) * self.out_dim)

                dW3 = h2.T @ d_out + weight_decay * self.W3
                db3 = np.sum(d_out, axis=0)
                dh2 = (d_out @ self.W3.T) * (1.0 - h2 * h2)
                dW2 = h1.T @ dh2 + weight_decay * self.W2
                db2 = np.sum(dh2, axis=0)
                dh1 = (dh2 @ self.W2.T) * (1.0 - h1 * h1)
                dW1 = xn.T @ dh1 + weight_decay * self.W1
                db1 = np.sum(dh1, axis=0)

                grads = [dW1, db1, dW2, db2, dW3, db3]
                step += 1
                bc1 = 1.0 - beta1 ** step
                bc2 = 1.0 - beta2 ** step
                for i, (p, g) in enumerate(zip(params, grads)):
                    m[i] = beta1 * m[i] + (1.0 - beta1) * g
                    v[i] = beta2 * v[i] + (1.0 - beta2) * (g * g)
                    p -= lr_t * (m[i] / bc1) / (np.sqrt(v[i] / bc2) + eps)

            if val_X is not None and len(val_X) > 0:
                val_pred, _ = self.forward_batch(val_X)
                val_mae = float(np.mean(np.abs(val_pred - val_Y)))
                if val_mae < best_val:
                    best_val = val_mae
                    best_state = [p.copy() for p in params]

        if val_X is not None and len(val_X) > 0:
            for p, saved in zip(params, best_state):
                p[...] = saved
        train_pred, _ = self.forward_batch(X)
        train_mae = float(np.mean(np.abs(train_pred - Y)))
        val_mae = best_val if (val_X is not None and len(val_X) > 0) else train_mae
        return {'train_mae': train_mae, 'val_mae': val_mae}

    def to_dict(self) -> dict:
        return {
            'version': 1,
            'in_dim': self.in_dim,
            'hidden_dim': self.hidden_dim,
            'horizons_s': list(self.horizons_s),
            'max_residual_k': self.max_residual_k,
            'x_mean': self.x_mean.tolist(),
            'x_std': self.x_std.tolist(),
            'W1': self.W1.tolist(),
            'b1': self.b1.tolist(),
            'W2': self.W2.tolist(),
            'b2': self.b2.tolist(),
            'W3': self.W3.tolist(),
            'b3': self.b3.tolist(),
            'metadata': self.metadata,
        }

    def save(self, path: str | Path = DEFAULT_WEIGHTS_PATH):
        path = Path(path)
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding='utf-8')

    @classmethod
    def from_dict(cls, data: dict) -> 'ResidualThermalNet':
        net = cls(
            in_dim=int(data['in_dim']),
            hidden_dim=int(data['hidden_dim']),
            horizons_s=data['horizons_s'],
            max_residual_k=float(data.get('max_residual_k', 3.0)),
        )
        net.x_mean = np.asarray(data['x_mean'], dtype=np.float64)
        net.x_std = np.asarray(data['x_std'], dtype=np.float64)
        net.W1 = np.asarray(data['W1'], dtype=np.float64)
        net.b1 = np.asarray(data['b1'], dtype=np.float64)
        net.W2 = np.asarray(data['W2'], dtype=np.float64)
        net.b2 = np.asarray(data['b2'], dtype=np.float64)
        net.W3 = np.asarray(data['W3'], dtype=np.float64)
        net.b3 = np.asarray(data['b3'], dtype=np.float64)
        net.metadata = dict(data.get('metadata') or {})
        return net

    @classmethod
    def load(cls, path: str | Path = DEFAULT_WEIGHTS_PATH) -> 'ResidualThermalNet | None':
        path = Path(path)
        if not path.exists():
            return None
        try:
            return cls.from_dict(json.loads(path.read_text(encoding='utf-8')))
        except (OSError, ValueError, KeyError, TypeError):
            return None
