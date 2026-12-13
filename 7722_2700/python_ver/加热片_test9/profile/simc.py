"""SIMC-PI for a local integrating process with delay."""
from bisect import bisect_right
from dataclasses import dataclass
from math import fsum, isfinite, sqrt
from statistics import median

from .controller import power_tolerance


def save_gains(profile, pid_index, fit):
    """Persist only the two PI gains on the PID row associated with this trial."""
    from pathlib import Path
    from tempfile import NamedTemporaryFile
    import configparser
    import re
    from .functional import rows_from_text
    path = Path(profile.source_file)
    raw = path.read_bytes()
    text = raw.decode('utf-8-sig')
    try:
        rows = rows_from_text(text)
    except configparser.Error as exc:
        raise ValueError('磁盘上的驱动方案格式已变化') from exc
    def settings(row):
        return {k: v for k, v in row.items() if k not in ('simc_kp', 'simc_ki')}
    if [settings(r) for r in rows] != [settings(s.actions) for s in profile.steps]:
        raise ValueError('运行期间方案已修改')
    header = re.search(rf'(?m)^\[Step {pid_index+1}\][^\n]*(?:\n|$)', text)
    if not header or rows[pid_index]['mode'] != 'pid':
        raise ValueError('未找到对应的 PID 行')
    tail = text[header.end():]
    end = re.search(r'(?m)^\[', tail)
    body = tail[:end.start()] if end else tail
    kept = re.sub(r'(?im)^\s*simc_k[pi]\s*[=:][^\n]*(?:\n|$)', '', body)
    nl = '\r\n' if '\r\n' in text else '\n'
    additions = f'simc_kp = {fit.kp!r}{nl}simc_ki = {fit.ki!r}{nl}'
    updated = text[:header.end()] + additions + kept + tail[len(body):]
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        staging = Path(temp.name)
    try:
        staging.write_bytes(updated.encode('utf-8-sig' if raw.startswith(b'\xef\xbb\xbf') else 'utf-8'))
        if path.read_bytes() != raw:
            raise ValueError('写入前方案已修改')
        staging.replace(path)
    finally:
        staging.unlink(missing_ok=True)


def pulse_problem(base, pulse, tolerance, direction=None):
    delta = pulse-base
    if direction is not None and delta*direction<=0:
        return f'实测基准 {base:g} W → {pulse:g} W 会改变原扰动方向'
    if abs(delta)<=power_tolerance(base,tolerance)+power_tolerance(pulse,tolerance):
        return '扰动功率差值须大于基准和扰动目标的跟踪容差之和'
    if abs(delta)>min(5., .20*base):
        return f'基准 {base:g} W → {pulse:g} W 的扰动过大，功率变化须同时不超过 5 W 和基准的 20%'
    return ''


@dataclass(frozen=True)
class SimcFit:
    slope_gain: float
    thermal_delay_s: float
    effective_delay_s: float
    closed_loop_s: float
    kp: float
    ki: float
    residual_k: float
    fit_improvement: float


def detrend(times, values):
    mean_t = fsum(times) / len(times)
    centered = [t - mean_t for t in times]
    mean_y = fsum(values) / len(values)
    slope = fsum(t * (y - mean_y) for t, y in zip(centered, values)) / fsum(t * t for t in centered)
    return [y - mean_y - slope * t for t, y in zip(centered, values)]


def fit_pulse(power, temperature, pulse_at, return_at, window):
    """Fit temperature drift plus delayed integral of measured power."""
    segments = [[t for t, _ in temperature if low <= t < high] for low, high in
                ((pulse_at-window, pulse_at), (pulse_at, return_at), (return_at, float('inf')))]
    if min(map(len, segments)) < 4 or len(power) < 4:
        raise ValueError('基线、扰动或恢复段的有效采样不足，请延长整定时长')
    times, readings = zip(*temperature)
    power_times, watts = zip(*power)
    sample_interval = median(b-a for a, b in zip(times, times[1:]))
    if sample_interval <= 0 or max(b-a for a, b in zip(times, times[1:])) > 3*sample_interval:
        raise ValueError('整定期间测温时间间隔不连续')
    pre = [w for t, w in power if t < pulse_at]
    if not pre or max(b-a for a, b in zip(power_times, power_times[1:])) > 3*median(
            b-a for a, b in zip(power_times, power_times[1:])):
        raise ValueError('整定期间交流实测功率不连续')
    base = median(pre)
    final_pulse = [w for t, w in power if return_at-window/4 <= t < return_at]
    if not final_pulse:
        raise ValueError('扰动段末尾缺少交流实测功率')
    half_pulse = (median(final_pulse) - base) / 2
    if half_pulse == 0:
        raise ValueError('交流实测功率未形成有效扰动')
    half_at = next((t for t, w in power if pulse_at <= t < return_at and (w-base)/half_pulse >= 1), None)
    if half_at is None:
        raise ValueError('未能定位实测功率变化时刻')

    integral = [0.]
    for i, elapsed in enumerate(b-a for a, b in zip(power_times, power_times[1:])):
        integral.append(integral[-1] + (watts[i]-base)*elapsed)

    def integral_at(t):
        i = bisect_right(power_times, t) - 1
        return integral[i] + (watts[i]-base)*(t-power_times[i]) if i >= 0 else 0.

    response = detrend(times, readings)
    baseline_error = fsum(y*y for y in response)
    if not baseline_error:
        raise ValueError('参考温度没有可分辨的变化')
    candidates = []
    for i in range(41):
        delay = window * .8 * i / 40
        excitation = detrend(times, [integral_at(t-delay) for t in times])
        scale = fsum(x*x for x in excitation)
        if scale:
            gain = fsum(x*y for x, y in zip(excitation, response)) / scale
            error = fsum((y-gain*x)**2 for x, y in zip(excitation, response))
            candidates.append((error, delay, gain))
    if not candidates:
        raise ValueError('功率变化不足以辨识温度响应')
    error, delay, gain = min(candidates)
    improvement = 1 - error/baseline_error
    if gain >= 0 or improvement < .75 or delay >= window*.8:
        raise ValueError('温度响应方向、延迟或拟合质量不满足 SIMC 整定条件')
    # The effective delay includes power tracking and a full measurement cycle.
    effective_delay = delay + (half_at-pulse_at) + sample_interval
    closed_loop = max(3*effective_delay, window)
    horizon = closed_loop + effective_delay
    kp = -1 / (gain*horizon)  # Project convention is error = T - Tset.
    ki = kp / (4*horizon)
    if not all(isfinite(value) and value > 0 for value in (kp, ki)):
        raise ValueError('无法计算有限的 SIMC 增益')
    return SimcFit(gain, delay, effective_delay, closed_loop, kp, ki, sqrt(error/len(times)), improvement)
