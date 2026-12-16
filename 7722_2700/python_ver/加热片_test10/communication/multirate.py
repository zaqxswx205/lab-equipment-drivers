"""Schedule one complete 2700 sweep per period, filling spare time with cold-head reads."""
from dataclasses import dataclass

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

    def start_read(self, now):
        """Return the selected channel and, on a boundary, the completed sweep."""
        summary = None
        if not self.guards:
            self.channel = self.reference
            return self.channel, None

        # Finish every guard and return to the cold head even if a sweep overruns.
        if self.started is None or (self.index == len(self.guards) and
                                    not self.group_size and now >= self.deadline):
            if self.started is not None:
                summary = dict(period_s=now-self.started, count=self.count)
                if self.gap_count:
                    summary.update(mean_gap=self.gap_sum/self.gap_count, max_gap=self.max_gap)
            self.gap_sum = self.max_gap = 0.
            self.gap_count = 0
            self.started = now
            self.index = self.count = 0
            period = self.timing.period_s
            # Absorb normal repeat-read overshoot without cumulative drift.
            # After a stall restart here, never try to catch up missed sweeps.
            if self.deadline is None or now-self.deadline > .3:
                self.deadline = now + period
            else:
                self.deadline += period

        # Recheck elapsed time after the first switch. An unusually long
        # read or probe may leave too little time for a second guard.
        anchor = self.started if self.last_reference is None else self.last_reference
        room = now-anchor + 2*SWITCH_READ_S + JITTER_S <= REFERENCE_MAX_AGE
        if (self.index < len(self.guards) and self.group_size < MAX_GUARDS
                and (not self.group_size or room)):
            self.channel = self.guards[self.index]
        else:
            self.channel = self.reference
        return self.channel, summary

    def finish_read(self, at):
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
