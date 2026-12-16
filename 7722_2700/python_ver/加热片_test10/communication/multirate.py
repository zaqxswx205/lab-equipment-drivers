"""Schedule one complete 2700 sweep per period, filling spare time with cold-head reads."""
from dataclasses import dataclass
import math

REFERENCE_MAX_AGE = 3.4
SWITCH_READ_S = .90  # Includes 0.5 s settling at 1 NPLC.
REPEAT_READ_S = .13
MAX_GUARDS = 2
JITTER_S = .45


@dataclass(frozen=True)
class ScanTiming:
    minimum_s: float
    period_s: float
    timeout_s: float


def scan_timing(slow_count, period_s):
    if not 0 < period_s <= 3600:
        raise ValueError('采样周期须大于 0 且不超过 3600 秒')
    if not slow_count:
        return ScanTiming(0., 0., 0.)
    # Each group needs a return to the cold head. Allow 50 ms per switch
    # for serial checks and one extra repeat at the end of the sweep.
    groups = (slow_count + MAX_GUARDS - 1) // MAX_GUARDS
    minimum = round((slow_count + groups) * (SWITCH_READ_S + .05) + .2, 2)
    period = max(period_s, minimum)
    # Do not move the safety deadline when a real measurement runs late.
    return ScanTiming(minimum, period, period + max(.6, .10 * period))


def timing_for(cfg):
    return scan_timing(len(cfg.channels) - 1, cfg.scan_period_s)


class ColdHeadScan:
    """Select a channel just before I/O, accounting for any intervening probes."""

    def __init__(self, cfg):
        self.reference = next(c for c in cfg.channels if c.channel == cfg.reference_channel)
        self.guards = [c for c in cfg.channels if c != self.reference]
        self.timing = timing_for(cfg)
        self.started = self.deadline = self.last_reference = None
        self.index = self.group_size = self.count = 0
        self.channel = None
        self.gap_sum = self.max_gap = 0.
        self.gap_count = 0
        self.last_done = {}
        self.last_started = self.last_duration = self.last_decision = None

    def _reference_deadline(self):
        anchor = self.started if self.last_reference is None else self.last_reference
        return None if anchor is None else anchor + REFERENCE_MAX_AGE

    def _guard_deadline(self, channel_id):
        last = self.last_done.get(channel_id)
        return None if last is None else last + self.timing.timeout_s

    def _remaining_guard_slack(self, t, index, group_size):
        worst = math.inf
        for k in range(index, len(self.guards)):
            if group_size >= MAX_GUARDS:
                t += SWITCH_READ_S
                group_size = 0
            t += SWITCH_READ_S
            group_size += 1
            deadline = self._guard_deadline(self.guards[k].channel)
            if deadline is not None:
                worst = min(worst, deadline - t)
        return worst

    def _repeat_guard_margin(self):
        return min(JITTER_S, .5 * (self.timing.timeout_s - self.timing.period_s))

    def _record_decision(self, channel_id, reason, now, ref_margin=None,
                         guard_margin=None, alt_margin=None, conflict=False):
        def finite(value):
            return value if value is not None and math.isfinite(value) else None

        self.last_decision = dict(
            channel=channel_id,
            reason=reason,
            at=now,
            ref_margin=finite(ref_margin),
            guard_margin=finite(guard_margin),
            alt_margin=finite(alt_margin),
            conflict=conflict,
        )

    def start_read(self, now):
        """Return the selected channel and, on a boundary, the completed sweep."""
        self.last_started = now
        summary = None
        if not self.guards:
            self.channel = self.reference
            ref_dl = self._reference_deadline()
            ref_margin = None if ref_dl is None else ref_dl - (now + REPEAT_READ_S)
            self._record_decision(self.channel.channel, 'reference_only', now, ref_margin=ref_margin)
            return self.channel, None

        boundary_reason = None
        # Finish every guard and return to the cold head even if a sweep overruns.
        if self.started is None or (self.index == len(self.guards) and not self.group_size):
            was_init = self.started is None
            if not was_init:
                repeat_guard_slack = self._remaining_guard_slack(now + REPEAT_READ_S, 0, 0)
                start_guard_slack = self._remaining_guard_slack(now, 0, 0)
                early_guard = now < self.deadline and repeat_guard_slack < self._repeat_guard_margin()
            else:
                early_guard = False
            if was_init or now >= self.deadline or early_guard:
                if not was_init:
                    summary = dict(period_s=now-self.started, count=self.count)
                    if self.gap_count:
                        summary.update(mean_gap=self.gap_sum/self.gap_count, max_gap=self.max_gap)
                self.gap_sum = self.max_gap = 0.
                self.gap_count = 0
                self.started = now
                self.index = self.count = 0
                period = self.timing.period_s
                # Absorb normal repeat-read overshoot without cumulative drift.
                # After a stall or early guard rescue, never try to catch up missed sweeps.
                if self.deadline is None or abs(now-self.deadline) > .3:
                    self.deadline = now + period
                else:
                    self.deadline += period
                boundary_reason = 'init' if was_init else ('guard_deadline' if early_guard else 'sweep_period')
            else:
                self.channel = self.reference
                ref_dl = self._reference_deadline()
                ref_margin = math.inf if ref_dl is None else ref_dl - (now + REPEAT_READ_S)
                self._record_decision(
                    self.channel.channel, 'reference_repeat', now,
                    ref_margin=ref_margin, guard_margin=repeat_guard_slack,
                    alt_margin=start_guard_slack,
                )
                return self.channel, None

        if self.index >= len(self.guards):
            cost = REPEAT_READ_S if self.channel == self.reference else SWITCH_READ_S
            self.channel = self.reference
            ref_dl = self._reference_deadline()
            ref_margin = math.inf if ref_dl is None else ref_dl - (now + cost)
            self._record_decision(self.channel.channel, 'sweep_complete', now, ref_margin=ref_margin)
            return self.channel, summary

        if self.group_size >= MAX_GUARDS:
            self.channel = self.reference
            ref_dl = self._reference_deadline()
            ref_margin = math.inf if ref_dl is None else ref_dl - (now + SWITCH_READ_S)
            guard_margin = self._remaining_guard_slack(now + SWITCH_READ_S, self.index, 0)
            self._record_decision(
                self.channel.channel, 'group_limit', now,
                ref_margin=ref_margin, guard_margin=guard_margin,
            )
            return self.channel, summary

        # Compare continuing the guard group (guard -> cold head) against returning
        # to the cold head first (cold head -> guard) using actual deadlines.
        guard = self.guards[self.index]
        ref_dl = self._reference_deadline()
        to_ref = REPEAT_READ_S if self.channel == self.reference else SWITCH_READ_S

        ref_slack_a = math.inf if ref_dl is None else ref_dl - (now + 2 * SWITCH_READ_S)
        guard_slack_a = self._remaining_guard_slack(now, self.index, self.group_size)
        min_slack_a = min(ref_slack_a, guard_slack_a)

        ref_slack_b = math.inf if ref_dl is None else ref_dl - (now + to_ref)
        guard_slack_b = self._remaining_guard_slack(now + to_ref, self.index, 0)
        min_slack_b = min(ref_slack_b, guard_slack_b)

        if ref_slack_a >= JITTER_S:
            self.channel = guard
            reason = boundary_reason or ('guard_first' if not self.group_size else 'guard_sequence')
            conflict = guard_slack_a < 0
            self._record_decision(
                self.channel.channel, reason, now,
                ref_margin=ref_slack_a, guard_margin=guard_slack_a,
                alt_margin=min_slack_b, conflict=conflict,
            )
        elif min_slack_a >= min_slack_b:
            self.channel = guard
            conflict = min_slack_a < 0
            reason = 'deadline_conflict' if conflict else 'guard_deadline'
            self._record_decision(
                self.channel.channel, reason, now,
                ref_margin=ref_slack_a, guard_margin=guard_slack_a,
                alt_margin=min_slack_b, conflict=conflict,
            )
        else:
            self.channel = self.reference
            conflict = min_slack_b < 0
            reason = 'deadline_conflict' if conflict else 'reference_early'
            self._record_decision(
                self.channel.channel, reason, now,
                ref_margin=ref_slack_b, guard_margin=guard_slack_b,
                alt_margin=min_slack_a, conflict=conflict,
            )
        return self.channel, summary

    def finish_read(self, at):
        self.last_done[self.channel.channel] = at
        self.last_duration = None if self.last_started is None else at - self.last_started
        if self.channel == self.reference:
            # The gap across the guard group belongs to the new sweep.
            if self.guards and self.last_reference is not None:
                gap = at-self.last_reference
                self.gap_sum += gap
                self.max_gap = max(self.max_gap, gap)
                self.gap_count += 1
            self.last_reference = at
            self.group_size = 0
            self.count += 1
        else:
            self.index += 1
            self.group_size += 1


def stale_channel(cfg, readings, now):
    timeout = timing_for(cfg).timeout_s
    for channel in cfg.channels:
        row = readings.get(channel.channel)
        limit = REFERENCE_MAX_AGE if channel.channel == cfg.reference_channel else timeout
        if row is None or not 0 <= now-row[4] <= limit:
            return channel.channel
    return None
