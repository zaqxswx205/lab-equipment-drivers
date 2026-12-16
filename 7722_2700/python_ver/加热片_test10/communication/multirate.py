"""Compute a single 2700 scan plan for the scheduler, UI and drive protection."""
from dataclasses import dataclass

REFERENCE_MAX_AGE = 3.4
# Seconds on the lab 2700 at 1 NPLC and 0.5 s settling. A slow measurement
# requires switching away from the cold head and switching back again.
SWITCH_READ_S = .90
REPEAT_READ_S = .17
MIN_FAST_S = .20
MAX_FAST_S = round(REFERENCE_MAX_AGE - .45, 2)


@dataclass(frozen=True)
class ScanTiming:
    fast_s: float
    slow_s: float
    period_s: float
    timeout_s: float


def scan_timing(slow_count, slow_s, fast_s):
    """slow_s separates successive slow inputs, not two complete sweeps."""
    if not 0 < fast_s <= MAX_FAST_S:
        raise ValueError(f'快采间隔须大于 0 且不超过 {MAX_FAST_S:g} 秒')
    if not 0 < slow_s <= 3600:
        raise ValueError('慢采间隔须大于 0 且不超过 3600 秒')
    fast = max(MIN_FAST_S, fast_s)
    if not slow_count:
        return ScanTiming(fast, 0., 0., 0.)
    # Allow one repeat per slot. Spend spare time on further cold-head reads.
    slot = max(slow_s, 2 * SWITCH_READ_S + fast)
    period = slow_count * slot
    # Budget serial/OS jitter once per sweep. Never extend a deadline because
    # the meter has fallen behind or stopped returning readings.
    timeout = period + max(.6, .10 * period)
    return ScanTiming(fast, slot, period, timeout)


def timing_for(cfg):
    return scan_timing(len(cfg.channels) - 1, cfg.slow_interval_s, cfg.fast_interval_s)


class ColdHeadScan:
    """Round-robin slow inputs with timed cold-head reads between them."""
    def __init__(self, cfg):
        self.reference = next(c for c in cfg.channels if c.channel == cfg.reference_channel)
        self.guards = [c for c in cfg.channels if c != self.reference]
        self.timing = timing_for(cfg)
        self.channel = self.guards[0] if self.guards else self.reference
        self.index = 0
        self.next_guard_at = None
        self.repeating = False

    def advance(self, at, started_at=None):
        """Return the next start time on the same monotonic clock as the worker."""
        if self.channel != self.reference:
            start = started_at if started_at is not None else at - SWITCH_READ_S
            self.next_guard_at = start + self.timing.slow_s
            self.index = (self.index + 1) % len(self.guards)
            self.channel = self.reference
            self.repeating = False
            return at

        # On reselecting the cold head the first read includes switching.
        # Subsequent repeats use the actual start, avoiding an extra read delay.
        start = started_at if self.repeating and started_at is not None else at - REPEAT_READ_S
        repeat_at = max(at, start + self.timing.fast_s)
        if self.guards:
            remaining = self.next_guard_at - at
            # Leave room for both switches under the independent 3.4 s limit.
            idle_budget = REFERENCE_MAX_AGE - 2 * SWITCH_READ_S - .45
            # A repeat finishing exactly on the boundary fits. Allow a
            # microsecond for subtraction of monotonic timestamps.
            fits = repeat_at + REPEAT_READ_S <= self.next_guard_at + 1e-6
            if not fits and remaining <= idle_budget:
                self.channel = self.guards[self.index]
                return max(at, self.next_guard_at)
            repeat_at = min(repeat_at, self.next_guard_at - REPEAT_READ_S)
        self.repeating = True
        return max(at, repeat_at)


def stale_channel(cfg, readings, now):
    timeout = timing_for(cfg).timeout_s
    for channel in cfg.channels:
        row = readings.get(channel.channel)
        limit = REFERENCE_MAX_AGE if channel.channel == cfg.reference_channel else timeout
        if row is None or not 0 <= now-row[4] <= limit:
            return channel.channel
    return None
