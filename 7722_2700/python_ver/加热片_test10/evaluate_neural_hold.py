"""Walk-forward prediction and paired local simulations. No instrument I/O."""
import argparse
import csv
from datetime import datetime
from itertools import product
from pathlib import Path

import numpy as np

from profile.neural_hold import NeuralHoldPI, RippleNet
from temperature_pid import PIDSettings


def read_log(path):
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    times = [datetime.fromisoformat(r["timestamp"]) for r in rows]
    t = np.array([(stamp-times[-1]).total_seconds() for stamp in times])
    k, power, target, command = np.array([[float(r[key]) for r in rows] for key in
        ("temperature_K", "ac_power_W", "target_K", "pid_target_W")])
    use = t >= -420
    if abs(target[-1]-100.) > 1e-6 or np.any(np.diff(t[use])>3.4) or np.any(np.diff(t[use])<1.8):
        raise ValueError("本模型仅适用于 100 K，采样间隔需在 1.8 至 3.4 秒之间")
    if (t[0] > -420 or np.ptp(target[use]) != 0 or np.ptp(k[use]) > 1 or
            np.any(np.diff(t[use]) <= 0) or not np.isfinite([k, power, target, command]).all()):
        raise ValueError("需要连续 7 分钟、同一目标温度附近的完整记录")
    return t[use], k[use], power[use], target[-1], command[use]


def forecast_comparison(t, k):
    """Use only labels already available at each time. Always score, even if gated off."""
    net = RippleNet()
    results = []
    for i, temp in enumerate(k):
        net.observe(temp, t[i])
        j = i + net.horizon
        if t[i] < -240 or j >= len(t) or net.prediction is None:
            continue
        # Linear AR baseline with the same 8 increments, training window and horizon.
        ends = np.arange(max(8, i-net.horizon-95), i-net.horizon+1)
        X = np.diff(k[ends[:, None]+np.arange(-8, 1)], axis=1)/net.scale_k
        y = k[ends+net.horizon]-k[ends]
        beta = np.linalg.solve(X.T@X + np.eye(8), X.T@y)
        linear = np.diff(k[i-8:i+1]) @ beta / net.scale_k
        results.append((t[i], t[j], k[j]-temp, net.prediction, linear, int(net.enabled), net.forecast))
    return np.array(results)


def simulate(data, enabled, gain=.00456, delay=1, tau=300.):
    """Incremental replay around the recorded path. Keep the original disturbance.
    This is a local surrogate for the power loop, not a hardware performance test.
    """
    t, observed, power, target, command = data
    k = observed.copy()
    p = power.copy()
    trim = np.zeros_like(t)
    # Gains inferred from the previous run's PI decisions, rounded and fixed.
    settings = PIDSettings(target_k=target, kp=6.45254, ki=.15, min_power=10., max_power=60.)
    ctrl = NeuralHoldPI(settings, command[0], compensate=enabled)
    ctrl.bias = command[0] - settings.kp*(k[0]-target)
    correction = 0.
    for i in range(len(t)-1):
        dt = t[i+1]-t[i]
        requested = ctrl.update(k[i], t[i])
        trim[i] = ctrl.trim_w
        tolerance = max(.02, requested*(ctrl.fine_tolerance if ctrl.fine else .02))
        p[i+1] = requested if abs(requested-p[i]) > tolerance else p[i]
        j = i+1-delay
        dp = p[j]-power[j] if j >= 0 else 0.
        correction = correction*np.exp(-dt/tau) - gain*dt*dp
        k[i+1] += correction
    return k, trim


def metrics(errors):
    return np.array([np.mean(abs(errors)), np.sqrt(np.mean(errors**2)),
                     max(abs(errors)), np.mean(abs(errors) <= 50.)*100])


def evaluate(data):
    t, observed, power, target, command = data
    f = forecast_comparison(t, observed)
    print("Forecasts:", len(f), "median horizon (s):", round(np.median(f[:,1]-f[:,0]),2))
    for name, pred in [("persistence", 0.), ("linear", f[:,4]), ("neural", f[:,3]), ("combined", f[:,6])]:
        print(name, "prediction MAE/RMSE (mK)", metrics((f[:,2]-pred)*1000)[:2].round(3))
    m = t >= -240
    print("Hold last 240 s: MAE, RMSE, worst (mK), % within 50 mK")
    print("Measured", metrics((observed[m]-target)*1000).round(3))
    for enabled in [False, True]:
        k, trim = simulate(data, enabled)
        print("Sim NN", enabled, metrics((k[m]-target)*1000).round(3), "peak trim", max(abs(trim[m])))
    pairs = []
    for g, lag, tau in product([.0025,.00456,.0065], range(4), [120.,300.,1e6]):
        off, on = [metrics((simulate(data, flag, g, lag, tau)[0][m]-target)*1000)
                   for flag in (False, True)]
        pairs.append([g,lag,tau,*off,*on])
    pairs = np.array(pairs)
    print("Paired scenarios with lower RMSE:", sum(pairs[:,8] < pairs[:,4]), "/",len(pairs))
    print("Paired scenarios all samples within band:", sum(pairs[:,5]<=50),sum(pairs[:,9]<=50))
    print("Range of neural worst errors (mK)",np.round(np.percentile(pairs[:,9],[0,50,100]),2))
    return f, pairs


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("detail", type=Path, help="Uninterrupted 100 K functional_detail.csv")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    forecast, pairs = evaluate(read_log(args.detail))
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        np.savetxt(args.out/"forecast.csv", forecast, delimiter=",", comments="",
                   header="origin_s,due_s,actual_delta_K,nn_delta_K,linear_delta_K,enabled,combined_delta_K")
        np.savetxt(args.out/"paired.csv", pairs, delimiter=",", comments="",
                   header="gain,lag_steps,tau_s,pi_mae_mK,pi_rmse_mK,pi_max_mK,pi_pct,nn_mae_mK,nn_rmse_mK,nn_max_mK,nn_pct")
