"""Sim-to-Real training & cross-run evaluation pipeline for cold-head residual NN.

Stage 1 (Sim): Domain-randomized 2-node cryocooler + Dewar physics simulator
generates diverse cooldown, power-cut, SIMC-pulse, and PID-settling runs.
Stage 2 (Real): Fine-tunes the pretrained residual MLP on real CSV logs from
``session/data/`` with simulation replay to prevent forgetting, evaluates
out-of-sample on a held-out real run, and saves weights to
``profile/thermal_residual_weights.json``.

Usage:
    python -m profile.sim_to_real
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Sequence

import numpy as np

from .residual_nn import DEFAULT_HORIZONS_S, DEFAULT_WEIGHTS_PATH, ResidualThermalNet, _interp_at, extract_features
from .thermal_model import ThermalModel


BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = BASE_DIR / 'session' / 'data'


@dataclass(frozen=True)
class ThermalTrace:
    name: str
    source: str  # 'sim' | 'real_simc' | 'real_main'
    power: tuple[tuple[float, float], ...]        # sorted (t_s, watts)
    temperature: tuple[tuple[float, float], ...]  # sorted (t_s, temp_k)


def _parse_float(value: str) -> float | None:
    try:
        v = float(value)
        return v if np.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def load_simc_csv(path: Path) -> ThermalTrace | None:
    """Load a ``*_simc.csv`` trace, sorting power & temperature by ``elapsed_s``."""
    power: list[tuple[float, float]] = []
    temp: list[tuple[float, float]] = []
    with path.open('r', encoding='utf-8-sig', newline='') as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            t = _parse_float(row.get('elapsed_s', ''))
            if t is None:
                continue
            event = (row.get('event') or '').strip()
            if event == 'power':
                w = _parse_float(row.get('measured_W', ''))
                if w is not None:
                    power.append((t, w))
            elif event == 'temperature':
                k = _parse_float(row.get('temperature_K', ''))
                if k is not None and 20. < k < 350.:
                    temp.append((t, k))
    power.sort(key=lambda item: item[0])
    temp.sort(key=lambda item: item[0])
    if len(power) < 10 or len(temp) < 15:
        return None
    return ThermalTrace(path.name, 'real_simc', tuple(power), tuple(temp))


def load_main_csv(path: Path, cold_head_channel: str = '103') -> ThermalTrace | None:
    """Load a main acquisition CSV (``YYYYMMDD_HHMMSS.csv``)."""
    temp_col = f'通道{cold_head_channel}温度(K)'
    power_col = '交流功率(W)'
    power: list[tuple[float, float]] = []
    temp: list[tuple[float, float]] = []
    t0: datetime | None = None
    with path.open('r', encoding='utf-8-sig', newline='') as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames or temp_col not in reader.fieldnames or power_col not in reader.fieldnames:
            return None
        for row in reader:
            raw_ts = (row.get('时间') or '').strip()
            if not raw_ts:
                continue
            try:
                ts = datetime.fromisoformat(raw_ts)
            except ValueError:
                continue
            if t0 is None:
                t0 = ts
            elapsed = (ts - t0).total_seconds()
            k = _parse_float(row.get(temp_col, ''))
            w = _parse_float(row.get(power_col, ''))
            if k is not None and 20. < k < 350.:
                temp.append((elapsed, k))
            if w is not None and w >= 0.:
                power.append((elapsed, w))
    power.sort(key=lambda item: item[0])
    temp.sort(key=lambda item: item[0])
    if len(power) < 10 or len(temp) < 15:
        return None
    return ThermalTrace(path.name, 'real_main', tuple(power), tuple(temp))


def load_real_runs(data_dir: str | Path = DEFAULT_DATA_DIR) -> list[ThermalTrace]:
    """Load all real (non-SIM) traces from ``session/data/``."""
    folder = Path(data_dir)
    if not folder.exists():
        return []
    traces: list[ThermalTrace] = []
    for path in sorted(folder.glob('*.csv')):
        name = path.name
        if name.startswith('SIM_') or '_functional_' in name:
            continue
        if name.endswith('_simc.csv'):
            trace = load_simc_csv(path)
        else:
            trace = load_main_csv(path)
        if trace is not None:
            traces.append(trace)
    return traces


def simulate_cryocooler_run(seed: int, duration_s: float = 420.) -> ThermalTrace:
    """Domain-randomized 2-node cryocooler + Dewar simulator with dead-time & slew.

    State equations:
        C_c * dT_c/dt = -eta(T_c) * P_delayed + G_amb * (T_amb - T_c)
                        + G_cd * (T_d - T_c) + Q_heater
        C_d * dT_d/dt = G_cd * (T_c - T_d) + G_d_amb * (T_amb - T_d)

    The second thermal node (Dewar/load mass T_d), transport dead-time, and
    actuator power lag produce realistic overshoot, rebound, and curvature
    residuals relative to the 1st-order online ``ThermalModel``.
    """
    rng = np.random.default_rng(seed)
    dt = 0.2
    n_steps = int(duration_s / dt)

    T_amb = rng.uniform(292., 302.)
    T_c = rng.uniform(160., 290.)
    T_d = T_c + rng.uniform(-2., 8.)

    # Randomized thermal parameters spanning small to large cryocooler/Dewar setups
    C_c = rng.uniform(80., 260.)         # cold-head effective heat capacity (J/K)
    C_d = C_c * rng.uniform(0.4, 2.2)    # coupled Dewar / sample stage capacity (J/K)
    G_cd = C_c / rng.uniform(18., 65.)   # coupling conductance (W/K)
    G_amb = rng.uniform(0.015, 0.065)    # cold-head heat leak (W/K)
    G_d_amb = rng.uniform(0.005, 0.03)   # Dewar heat leak (W/K)
    eta_0 = rng.uniform(0.18, 0.42)      # effective cooling efficiency at 200 K
    delay_s = rng.uniform(3., 18.)       # transport dead-time (s)
    tau_act = rng.uniform(1.0, 4.0)      # actuator power-tracking time constant (s)
    q_heater = rng.choice([0.0, 0.0, 0.5, 1.0, 2.0])

    # Build a rich piecewise-constant + ramp power command schedule
    p_cmd = np.empty(n_steps, dtype=np.float64)
    t_cursor = 0
    current_p = rng.uniform(35., 60.)
    while t_cursor < n_steps:
        seg_len = int(rng.uniform(30., 95.) / dt)
        end = min(n_steps, t_cursor + seg_len)
        p_cmd[t_cursor:end] = current_p
        # Alternate between cooldown high power, step-down, SIMC pulse, and hold
        choice = rng.random()
        if choice < 0.35:
            current_p = np.clip(current_p - rng.uniform(8., 30.), 8., 60.)
        elif choice < 0.65:
            current_p = np.clip(current_p + rng.uniform(4., 18.), 10., 62.)
        else:
            current_p = rng.uniform(12., 55.)
        t_cursor = end

    # Actuator lag + transport delay buffer
    delay_steps = max(1, int(round(delay_s / dt)))
    p_meas = np.empty(n_steps, dtype=np.float64)
    p_val = p_cmd[0]
    for i in range(n_steps):
        p_val += (p_cmd[i] - p_val) * (dt / tau_act)
        p_meas[i] = p_val

    temp_cadence = rng.uniform(2.2, 3.2)
    power_cadence = rng.uniform(0.5, 0.8)
    next_temp_t = 0.0
    next_power_t = 0.0
    power_samples: list[tuple[float, float]] = []
    temp_samples: list[tuple[float, float]] = []

    for i in range(n_steps):
        t = i * dt
        p_del = p_meas[max(0, i - delay_steps)]
        # COP gently decreases at lower temperature
        eta = eta_0 * np.clip(0.55 + 0.45 * (T_c / 200.), 0.25, 1.25)
        dTc = (-eta * p_del + G_amb * (T_amb - T_c) + G_cd * (T_d - T_c) + q_heater) / C_c
        dTd = (G_cd * (T_c - T_d) + G_d_amb * (T_amb - T_d)) / C_d
        T_c = float(np.clip(T_c + dTc * dt, 40., 320.))
        T_d = float(np.clip(T_d + dTd * dt, 40., 320.))

        if t >= next_power_t:
            power_samples.append((t, float(max(0., p_meas[i] + rng.normal(0., 0.05)))))
            next_power_t += power_cadence * rng.uniform(0.9, 1.1)
        if t >= next_temp_t:
            temp_samples.append((t, float(T_c + rng.normal(0., 0.012))))
            next_temp_t += temp_cadence * rng.uniform(0.92, 1.08)

    return ThermalTrace(f'sim_{seed:03d}', 'sim', tuple(power_samples), tuple(temp_samples))


def build_residual_dataset(
    traces: Sequence[ThermalTrace],
    *,
    horizons_s: Sequence[float] = DEFAULT_HORIZONS_S,
    known_future_power: bool = True,
    min_history_s: float = 20.,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Replay traces causally through Step-1 ``ThermalModel`` to build (X, Y_res, Y_base_err).

    Returns:
        X: (N, FEATURE_DIM) causal feature matrix
        Y_res: (N, H) target residuals ``T_true - T_phys``
        Y_phys: (N, H) baseline physics predictions (for evaluation)
    """
    horizon_s = float(horizons_s[-1])
    step_s = float(horizons_s[0])
    xs: list[np.ndarray] = []
    ys: list[np.ndarray] = []
    base_preds: list[np.ndarray] = []

    for trace in traces:
        if len(trace.temperature) < 8 or len(trace.power) < 8:
            continue
        model = ThermalModel(residual_net=None)
        t_start = trace.temperature[0][0]
        t_end = trace.temperature[-1][0]
        p_idx = 0
        n_power = len(trace.power)

        for t_now, k_now in trace.temperature:
            while p_idx < n_power and trace.power[p_idx][0] <= t_now:
                model.add_power(*trace.power[p_idx])
                p_idx += 1
            model.add_temperature(t_now, k_now)

            if t_now - t_start < min_history_s or t_now + horizon_s > t_end:
                continue

            if known_future_power:
                future_pts = [w for pt, w in trace.power if t_now <= pt <= t_now + horizon_s]
                p_future = float(np.mean(future_pts)) if future_pts else (model.power[-1][1] if model.power else 0.)
            else:
                p_future = model.power[-1][1] if model.power else 0.

            forecast = model.predict(horizon_s=horizon_s, step_s=step_s, future_power=p_future, use_residual=False)
            if forecast is None or len(forecast.points) != len(horizons_s) + 1:
                continue

            feats = extract_features(model.temperature, model.power, p_future, forecast.points, forecast.fit)
            base_curve = np.array([pt[1] for pt in forecast.points[1:]], dtype=np.float64)
            true_curve = np.array([_interp_at(trace.temperature, t_now + h) for h in horizons_s], dtype=np.float64)
            residual = true_curve - base_curve

            # Drop corrupted jump windows (e.g. sensor glitch > 15 K in 30 s)
            if np.max(np.abs(residual)) > 15.0:
                continue
            xs.append(feats)
            ys.append(residual)
            base_preds.append(base_curve)

    if not xs:
        empty_x = np.zeros((0, 18), dtype=np.float64)
        empty_y = np.zeros((0, len(horizons_s)), dtype=np.float64)
        return empty_x, empty_y, empty_y
    return np.vstack(xs), np.vstack(ys), np.vstack(base_preds)


def evaluate_model(net: ResidualThermalNet, X: np.ndarray, Y_res: np.ndarray, Y_phys: np.ndarray) -> dict[str, float]:
    """Compare pure physics baseline vs. hybrid (physics + residual NN)."""
    if len(X) == 0:
        return {}
    pred_res, _ = net.forward_batch(X)
    pred_res = np.clip(pred_res, -net.max_residual_k, net.max_residual_k)
    true_curve = Y_phys + Y_res
    hybrid_curve = Y_phys + pred_res

    base_mae = float(np.mean(np.abs(Y_res)))
    hybrid_mae = float(np.mean(np.abs(true_curve - hybrid_curve)))
    base_rmse = float(np.sqrt(np.mean(Y_res ** 2)))
    hybrid_rmse = float(np.sqrt(np.mean((true_curve - hybrid_curve) ** 2)))

    base_min_mae = float(np.mean(np.abs(np.min(true_curve, axis=1) - np.min(Y_phys, axis=1))))
    hybrid_min_mae = float(np.mean(np.abs(np.min(true_curve, axis=1) - np.min(hybrid_curve, axis=1))))
    return {
        'samples': int(len(X)),
        'base_mae_k': base_mae,
        'hybrid_mae_k': hybrid_mae,
        'base_rmse_k': base_rmse,
        'hybrid_rmse_k': hybrid_rmse,
        'base_min_temp_mae_k': base_min_mae,
        'hybrid_min_temp_mae_k': hybrid_min_mae,
    }


def train_sim_to_real(
    *,
    data_dir: str | Path = DEFAULT_DATA_DIR,
    output_path: str | Path = DEFAULT_WEIGHTS_PATH,
    n_sim_runs: int = 24,
    sim_epochs: int = 80,
    finetune_epochs: int = 45,
    hidden_dim: int = 16,
    max_residual_k: float = 1.5,
    seed: int = 42,
) -> tuple[ResidualThermalNet, dict]:
    """Run full Stage-1 Sim pre-training + Stage-2 Real fine-tuning & cross-run validation."""
    sim_traces = [simulate_cryocooler_run(seed + i) for i in range(n_sim_runs)]
    split_sim = max(1, int(len(sim_traces) * 0.85))
    sim_train_X, sim_train_Y, _ = build_residual_dataset(sim_traces[:split_sim])
    sim_val_X, sim_val_Y, sim_val_phys = build_residual_dataset(sim_traces[split_sim:])

    net = ResidualThermalNet(hidden_dim=hidden_dim, max_residual_k=max_residual_k, seed=seed)
    sim_stats = net.fit(
        sim_train_X, sim_train_Y,
        val_X=sim_val_X, val_Y=sim_val_Y,
        epochs=sim_epochs, batch_size=64, lr=2e-3, weight_decay=1e-2,
        update_norm=True, seed=seed,
    )
    sim_eval = evaluate_model(net, sim_val_X, sim_val_Y, sim_val_phys)

    real_traces = load_real_runs(data_dir)
    cross_run_eval: dict = {}
    real_total = 0

    if real_traces:
        # Group real runs by date/session prefix so cross-run validation never leaks overlapping logs
        # e.g. 20261211_11* (morning run) vs 20261211_15* (afternoon run)
        groups: dict[str, list[ThermalTrace]] = {}
        for tr in real_traces:
            key = tr.name[:11] if len(tr.name) >= 11 else tr.name
            groups.setdefault(key, []).append(tr)
        group_keys = sorted(groups)

        # Cross-run evaluation if >= 2 independent runs exist
        if len(group_keys) >= 2:
            val_traces = groups[group_keys[-1]]
            train_traces = [tr for k in group_keys[:-1] for tr in groups[k]]
            r_tr_X, r_tr_Y, _ = build_residual_dataset(train_traces)
            r_va_X, r_va_Y, r_va_phys = build_residual_dataset(val_traces)
            if len(r_tr_X) > 0 and len(r_va_X) > 0:
                rng = np.random.default_rng(seed + 100)
                replay_n = min(len(sim_train_X), max(len(r_tr_X), 300))
                replay_idx = rng.choice(len(sim_train_X), size=replay_n, replace=False)
                mix_X = np.vstack([r_tr_X, sim_train_X[replay_idx]])
                mix_Y = np.vstack([r_tr_Y, sim_train_Y[replay_idx]])
                cv_net = ResidualThermalNet.from_dict(net.to_dict())
                cv_net.fit(
                    mix_X, mix_Y,
                    val_X=r_va_X, val_Y=r_va_Y,
                    epochs=finetune_epochs, batch_size=32, lr=5e-4, weight_decay=2e-2,
                    update_norm=False, seed=seed + 1,
                )
                cross_run_eval = evaluate_model(cv_net, r_va_X, r_va_Y, r_va_phys)
                cross_run_eval['held_out_group'] = group_keys[-1]

        # Final production fine-tuning on ALL real runs + sim replay
        all_real_X, all_real_Y, all_real_phys = build_residual_dataset(real_traces)
        real_total = len(all_real_X)
        if real_total > 0:
            rng = np.random.default_rng(seed + 200)
            replay_n = min(len(sim_train_X), max(real_total // 2, 300))
            replay_idx = rng.choice(len(sim_train_X), size=replay_n, replace=False)
            mix_X = np.vstack([all_real_X, sim_train_X[replay_idx]])
            mix_Y = np.vstack([all_real_Y, sim_train_Y[replay_idx]])
            net.fit(
                mix_X, mix_Y,
                val_X=all_real_X, val_Y=all_real_Y,
                epochs=finetune_epochs, batch_size=32, lr=5e-4, weight_decay=2e-2,
                update_norm=False, seed=seed + 2,
            )

    report = {
        'trained_at': datetime.now().isoformat(timespec='seconds'),
        'sim_runs': n_sim_runs,
        'sim_train_samples': int(len(sim_train_X)),
        'real_files': [tr.name for tr in real_traces],
        'real_samples': int(real_total),
        'sim_fit': sim_stats,
        'sim_eval': sim_eval,
        'cross_run_real_eval': cross_run_eval,
    }
    net.metadata = report
    net.save(output_path)
    return net, report


if __name__ == '__main__':
    import json
    _, summary = train_sim_to_real()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
