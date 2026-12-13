"""Collect a bounded power pulse using the session's existing actuator."""
import csv
from datetime import datetime
from dataclasses import asdict
from math import ceil
from statistics import median

from profile.controller import power_tolerance
from profile.simc import fit_pulse, pulse_problem


class SimcTrial:
    PHASES = ('调整基准功率并等待温度趋势', '记录基线', '施加功率扰动', '恢复基准功率')

    def __init__(self, owner, index, base, pulse, target_k, floor_k, window, notify):
        self.owner, self.notify = owner, notify
        self.auto = pulse is None
        self.base, self.pulse = base, pulse
        self.window = 30. if self.auto else window
        self.target_k = target_k
        self.direction = None if self.auto else (1 if pulse>base else -1)
        self.min_power, self.max_power = owner.pid.settings.min_power, owner.pid.settings.max_power
        reference = next(c for c in owner.cfg.channels if c.channel==owner.cfg.reference_channel)
        self.floor_k = floor_k if floor_k is not None else reference.min_temperature+273.15
        self.guard_floor = floor_k is not None
        self.ceiling_k = reference.max_temperature+273.15
        self.search_low, self.search_high = max(.02, self.min_power), self.max_power
        self.settled_points = []
        self.phase = 0
        self.epoch = self.phase_at = owner.now()
        self.drift_since = None
        self.approach_remaining = 1800.
        self.sampling_deadline = None
        self.last_clock = self.epoch
        self.last_status = self.epoch-2.
        self.wait_reason = '等待交流功率和参考温度回读'
        self.baseline_at = self.pulse_at = self.return_at = None
        self.power, self.temperature = [], []
        prefix = ('SIM_' if owner.simulation else '') + datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        self.file = (owner.output_dir / f'{prefix}_row{index+1}_simc.csv').open('x', encoding='utf-8-sig', newline='')
        self.writer = csv.writer(self.file)
        self.writer.writerow(['elapsed_s', 'event', 'phase', 'target_W', 'measured_W', 'temperature_K'])
        self.mark()

    @property
    def target(self):
        return self.pulse if self.phase == 2 else self.base

    def mark(self):
        self.write(self.phase_at, 'phase')
        self.notify(f'SIMC 参数整定 · {self.PHASES[self.phase]} · 功率目标 {self.target:g} W')

    def write(self, at, kind, power='', temperature=''):
        self.writer.writerow([at-self.epoch, kind, self.PHASES[self.phase], self.target, power, temperature])
        self.file.flush()

    def measurement(self, at, watts):
        if at >= self.epoch and (not self.power or at > self.power[-1][0]):
            self.power.append((at, watts))
            self.write(at, 'power', power=watts)

    def set_phase(self, phase, now):
        self.phase, self.phase_at = phase, now
        if phase==1:
            self.sampling_deadline = now + 3*(self.window+self.owner.cfg.pid_power_timeout)
        elif phase==0:
            self.sampling_deadline = None
            self.wait_reason = '温度趋势已改变，重新寻找基准'
        self.mark()

    def update_clock(self, now):
        if self.phase==0:
            self.approach_remaining -= now-self.last_clock
            if self.approach_remaining<=0:
                raise ValueError(f'接近目标和寻找基准累计等待 30 分钟仍未就绪，最后基准 {self.base:g} W')
        elif now>=self.sampling_deadline:
            raise ValueError('正式采样超时，请查看各段功率回读和测温记录')
        self.last_clock = now
        if now-self.last_status<2.:
            return
        self.last_status = now
        temp = f'{self.temperature[-1][1]:.2f} K' if self.temperature else '等待测温'
        power = f'{self.power[-1][1]:.2f} W' if self.power else '等待回读'
        if self.phase==0:
            progress = f'{self.wait_reason} · 等待上限剩余 {ceil(self.approach_remaining)} s'
        else:
            remaining = max(0, ceil(self.window-(now-self.phase_at)))
            progress = (f'本段剩余 {remaining} s' if remaining else '等待确认本段功率和采样')
            progress += f' · 三段采样预计还需 {ceil(remaining+(3-self.phase)*self.window)} s'
        self.owner.emit('simc_progress', f'SIMC {self.PHASES[self.phase]} · 冷头 {temp} · 实测 {power} · {progress}')

    def recent_power(self, start):
        tail = []
        for at, watts in reversed(self.power):
            if at < start:
                break
            tail.append(watts)
        return median(tail) if tail else None

    def trend(self, since):
        samples = [(at, k) for at, k in self.temperature if at >= since]
        if len(samples)<4:
            return None
        newest_at, newest_k = samples[-1]
        older = [sample for sample in samples[:-3] if newest_at-sample[0] >= min(20., self.window/4)]
        if not older:
            return None
        older_at, older_k = older[-1]
        return newest_k, (newest_k-older_k)/(newest_at-older_at)

    def _window_stats(self, since, min_samples=4, min_span=None):
        samples = [(at, k) for at, k in self.temperature if at >= since]
        if len(samples) < min_samples:
            return None
        newest_at, newest_k = samples[-1]
        req_span = min(20., self.window / 4) if min_span is None else min_span
        older = [sample for sample in samples[:-max(2, min_samples - 1)] if newest_at - sample[0] >= req_span]
        if not older:
            return None
        start_at, start_k = samples[0]
        span = newest_at - start_at
        if span < req_span:
            return None
        mid = samples[len(samples) // 2]
        dt1 = mid[0] - start_at
        dt2 = newest_at - mid[0]
        overall = (newest_k - start_k) / span
        early = (mid[1] - start_k) / dt1 if dt1 > 0 else overall
        tail = (newest_k - mid[1]) / dt2 if dt2 > 0 else overall
        return newest_k, overall, early, tail, span

    def adjust_baseline(self, now, newest_k, rate, settled=False):
        error = newest_k - self.target_k
        drift = rate * self.window
        if abs(error) > 5.:
            direction = 1 if error > 0 else -1
            if self.auto and error * drift < 0 and abs(drift) > max(2., abs(error) / 3):
                direction = -direction
        else:
            direction = 1 if drift > 0 else -1

        if self.auto:
            tol = power_tolerance(self.base, self.owner.cfg.pid_power_tolerance_rel)
            span = self.max_power - self.min_power
            # Relax a stale opposite bound if temperature has already crossed target and keeps moving away.
            if direction < 0:
                self.search_high = self.base
                if self.search_low >= self.base - tol * 2.5:
                    self.search_low = max(.02, self.min_power)
                elif error < -0.3 and rate < 0:
                    self.search_low = max(.02, self.min_power, min(self.search_low, self.base - max(6.0, span * 0.16)))
            else:
                self.search_low = self.base
                if self.search_high <= self.base + tol * 2.5:
                    self.search_high = self.max_power
                elif error > 0.3 and rate > 0:
                    self.search_high = min(self.max_power, max(self.search_high, self.base + max(6.0, span * 0.16)))

            step = min(span * .25, max(tol * 2., (self.search_high - self.search_low) / 2))
            if settled and self.settled_points:
                p_prev, r_prev, k_prev = self.settled_points[-1]
                dp = self.base - p_prev
                dr = rate - r_prev
                if abs(dp) >= max(1.0, 2 * tol) and abs(newest_k - k_prev) <= 6.0:
                    slope = dr / dp
                    if -0.15 <= slope <= -0.002:
                        desired_rate = max(-0.6 / self.window, min(0.6 / self.window, -error / max(100., 3. * self.window)))
                        raw = (desired_rate - rate) / slope
                        if raw * direction > 0:
                            step = min(span * .25, max(tol * 2., min(abs(raw), max(step, (self.search_high - self.search_low) * 0.85))))
            if settled:
                self.settled_points.append((self.base, rate, newest_k))
                self.settled_points = self.settled_points[-4:]
        else:
            step = 2. if abs(drift) > 3. else 1.

        base = min(self.max_power, max(.02, self.min_power, self.base + direction * step))
        if abs(base - self.base) < 1e-6:
            self.wait_reason = f'已到允许功率边界 {base:g} W，等待温度趋势变化'
            return False
        self.base = base
        self.drift_since = None
        self.phase_at = now
        self.write(now, 'baseline_adjustment')
        self.notify(f'SIMC 等待合适温度趋势 · 基准功率调整到 {base:g} W · 当前 {newest_k:.2f} K')
        return True

    def prepare_baseline(self, now, measured_power):
        if self.drift_since is None:
            self.drift_since = now
            self.wait_reason = '功率已到位，正在测量温度变化率'
            return
        if self.auto and len(self.temperature) >= 4:
            recent = self.temperature[-16:]
            cadence = median(b[0] - a[0] for a, b in zip(recent, recent[1:]))
            self.window = ceil(max(30., 16 * cadence, 3 * (self.drift_since - self.phase_at)))

        # Fast-cut guard when temperature has already overshot target and is NOT decelerating.
        if self.auto:
            fast = self._window_stats(self.drift_since, min_samples=4, min_span=min(10., self.window / 4))
            if fast is not None:
                fk, _, fearly, ftail, _ = fast
                ferr = fk - self.target_k
                not_decelerating = ftail * fearly > 0 and abs(ftail) >= 0.82 * abs(fearly)
                if not_decelerating and ((ferr < -0.5 and ftail < 0 and abs(ftail * self.window) > 1.5)
                                         or (ferr > 5.0 and ftail > 0 and abs(ftail * self.window) > 1.5)):
                    self.adjust_baseline(now, fk, ftail, settled=True)
                    return

        stats = self._window_stats(self.drift_since, min_samples=4, min_span=min(20., self.window / 4))
        if stats is None:
            return
        newest_k, overall, early, tail, elapsed_span = stats
        if (self.auto and elapsed_span < max(28., 0.75 * self.window)
                and early * tail > 0 and abs(tail) < 0.65 * abs(early) and abs(early * self.window) > 2.0):
            self.wait_reason = '等待上一轮功率调整的热惯性稳定'
            return
        if (self.auto and elapsed_span < max(24., 0.6 * self.window)
                and early * tail < 0 and abs(tail * self.window) > 1.2):
            self.wait_reason = '温度刚出现拐点，继续确认新趋势'
            return

        rate = tail if self.auto else overall
        error = newest_k - self.target_k
        drift = rate * self.window
        overall_drift = overall * self.window
        max_drift = 1.4 if self.auto else 2.0
        if abs(error) <= 5. and abs(drift) <= max_drift and abs(overall_drift) <= 2.0:
            if not self.auto:
                self.check_pulse(measured_power)
            self.baseline_at = now
            self.set_phase(1, now)
            return
        if abs(error) > 5.:
            approaching = error * drift < 0
            too_fast = self.auto and approaching and abs(drift) > max(2., abs(error) / 3)
            if approaching and abs(drift) >= .25 and not too_fast:
                eta = ceil((abs(error) - 5.) / abs(rate))
                self.wait_reason = f'等待进入 {self.target_k-5:g}–{self.target_k+5:g} K，按当前趋势约 {eta} s'
                return
        self.adjust_baseline(now, newest_k, rate, settled=True)

    def check_pulse(self, measured_power):
        tolerance = self.owner.cfg.pid_power_tolerance_rel
        problem = pulse_problem(measured_power, self.pulse, tolerance, self.direction)
        if problem:
            raise ValueError(problem + '，未发出扰动指令')

    def choose_pulse(self, measured, temperature, rate):
        tolerance = self.owner.cfg.pid_power_tolerance_rel
        readings = [w for t, w in self.power if t >= self.baseline_at]
        center = median(readings)
        noise = median(abs(w - center) for w in readings)
        cap = min(5., .20 * measured)
        amplitude = min(cap, max(.15 * measured, 5 * noise, 3 * power_tolerance(measured, tolerance)))
        cooling_margin = temperature - self.floor_k + min(0., rate) * self.window
        warming_margin = self.ceiling_k - temperature - max(0., rate) * self.window
        preferred = -1 if rate <= 0 or cooling_margin < warming_margin else 1
        for direction in (preferred, -preferred):
            if (cooling_margin if direction > 0 else warming_margin) <= 1.:
                continue
            candidate = min(self.max_power, max(.02, self.min_power, measured + direction * amplitude))
            if (abs(candidate - measured) > 4 * noise and
                    all(not pulse_problem(base, candidate, tolerance, direction)
                        for base in (measured, self.power[-1][1], self.base))):
                self.direction, self.pulse = direction, candidate
                self.notify(f'SIMC 自动选定扰动：实测基准 {measured:.3f} W → {candidate:.3f} W，每段 {self.window:g} s')
                return
        raise ValueError('当前实测功率噪声、功率限幅或温度余量不足以进行可辨识的小扰动')

    def tick(self, reference):
        s = self.owner
        now = s.now()
        drive = s.clients['drive']
        new_temp = False
        if reference:
            at, temperature = reference[4], reference[2] + 273.15
            if at >= self.epoch and (not self.temperature or at > self.temperature[-1][0]):
                self.temperature.append((at, temperature))
                self.write(at, 'temperature', temperature=temperature)
                new_temp = True
                if temperature <= self.floor_k:
                    raise ValueError(f'冷头 {temperature:.3f} K 达到整定下限 {self.floor_k:g} K')
                if self.guard_floor and len(self.temperature) > 1:
                    previous_at, previous_k = self.temperature[-2]
                    rate = (temperature - previous_k) / (at - previous_at)
                    if temperature + 10 * min(0., rate) <= self.floor_k:
                        raise ValueError(f'冷头 {temperature:.3f} K 仍在降温，预计 10 秒内达到下限 {self.floor_k:g} K')
        # Abort Phase 1 early and adjust immediately if baseline drifts away instead of waiting full window.
        if self.phase == 1 and new_temp and self.auto and now - self.phase_at >= min(12., self.window / 3):
            stats = self._window_stats(self.baseline_at, min_samples=4, min_span=min(10., self.window / 4))
            if stats is not None:
                curr_k, overall, _, tail, _ = stats
                start_k = next(k for t, k in self.temperature if t >= self.baseline_at)
                if (abs(curr_k - start_k) > 1.8 or abs(curr_k - self.target_k) > 5.2
                        or (overall * tail > 0 and abs(tail * self.window) > 2.4)):
                    self.set_phase(0, now)
                    self.adjust_baseline(now, curr_k, tail, settled=True)
                    self.update_clock(now)
                    return None
        self.update_clock(now)
        if now - self.phase_at < self.window and self.phase > 0:
            return None
        if drive.pending and now - self.phase_at < (self.window if self.phase else 0.) + s.cfg.pid_power_timeout:
            return None
        measured_power = self.recent_power(max(self.phase_at, now - self.window / 4))
        tolerance = self.owner.cfg.pid_power_tolerance_rel
        if (not drive.output_on or drive.pending or not self.power
                or now - self.power[-1][0] > s.cfg.heartbeat_timeout
                or measured_power is None or abs(measured_power - self.target) > power_tolerance(self.target, tolerance)):
            if self.phase == 0 and now - self.phase_at < s.cfg.pid_power_timeout:
                self.wait_reason = f'等待实测功率达到 {self.target:g} W'
                return None
            raise ValueError(f'{self.PHASES[self.phase]}阶段未确认交流实测功率达到 {self.target:g} W')
        if self.phase == 0:
            self.prepare_baseline(now, measured_power)
        elif self.phase == 1:
            stats = self._window_stats(self.baseline_at, min_samples=4, min_span=min(20., self.window / 4))
            max_drift = 1.8 if self.auto else 2.0
            if (stats is None or abs(stats[0] - self.target_k) > 5.
                    or abs(stats[1]) * self.window > 2.0 or abs(stats[3]) * self.window > max_drift):
                self.set_phase(0, now)
                if stats is not None:
                    self.adjust_baseline(now, stats[0], stats[3], settled=True)
                else:
                    self.drift_since = None
                return None
            if self.auto:
                self.choose_pulse(measured_power, stats[0], stats[3])
            self.check_pulse(measured_power)
            self.pulse_at = now
            self.set_phase(2, now)
        elif self.phase == 2:
            self.return_at = now
            self.set_phase(3, now)
        else:
            fit = fit_pulse([(t, w) for t, w in self.power if t >= self.baseline_at],
                            [(t, k) for t, k in self.temperature if t >= self.baseline_at],
                            self.pulse_at, self.return_at, self.window)
            s.logger.log('SIMC_RESULT ' + str(asdict(fit)))
            return fit
        return None

    def close(self):
        self.file.close()
