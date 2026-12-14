"""Schedule independent fast, control and monitoring channels on one meter."""

REFERENCE_MAX_AGE = 3.4


class ColdHeadScan:
    """Visit every monitor in order. Give the control input its own slot."""
    def __init__(self, cfg):
        by_id = {c.channel:c for c in cfg.channels}
        self.reference = by_id[cfg.reference_channel]
        self.fast = by_id[cfg.priority_channel]
        self.guards = [c for c in cfg.channels if c not in (self.fast, self.reference)]
        self.wait = cfg.fast_wait_s
        self.burst_limit = cfg.fast_burst
        self.period = min(cfg.guard_period_s, cfg.guard_timeout_s)
        self.oversized = (self.fast != self.reference and self.period == cfg.guard_timeout_s
                          and cfg.guard_timeout_s < len(self.guards)*2.7)
        self.channel = self.guards[0] if self.guards else self.reference
        self.last_guard = {}
        self.last_reference = None
        self.burst = 0
        self.index = 0

    def advance(self, at):
        """Return earliest next start. Reserve time for switching to the older guard."""
        if self.channel == self.reference:
            self.last_reference = at
        if self.channel in self.guards:
            self.last_guard[self.channel.channel] = at
            self.index = (self.index + 1) % len(self.guards)
            # Preserve the initial full scan of the original three-channel rig.
            prime = self.fast == self.reference and len(self.guards) == 2 and len(self.last_guard) == 1
            self.channel = self.guards[self.index] if prime else self.reference
            self.burst = 0
            return at
        if self.channel != self.fast:
            self.channel = self.fast
            self.burst = 0
            return at
        if self.fast == self.reference and not self.guards:
            return at + self.wait
        self.burst += 1
        next_channel = self.guards[self.index] if self.guards else self.reference
        # Wait is added AFTER a successful read. Budget the next read, switching
        # and settling separately, even when the user requests a long burst.
        repeat_at = at + self.wait
        due = self.last_guard.get(next_channel.channel, at) + self.period
        guard_ok = not self.guards or repeat_at + 1.52 < due
        # During oversized acquisition-only scans allow one repeat for a
        # separate fast input. This never changes the supervisor's age limit.
        if self.oversized and self.burst == 1:
            guard_ok = True
        ref_reserve = (2.18 if self.guards else 1.28) if self.fast != self.reference else .45
        ref_ok = repeat_at + ref_reserve < self.last_reference + REFERENCE_MAX_AGE
        if self.burst < self.burst_limit and guard_ok and ref_ok:
            return repeat_at
        self.channel = next_channel
        return at


def stale_channel(cfg, readings, now):
    for channel in cfg.channels:
        row = readings.get(channel.channel)
        limit = REFERENCE_MAX_AGE if channel.channel == cfg.reference_channel else cfg.guard_timeout_s
        if row is None or not 0 <= now-row[4] <= limit:
            return channel.channel
    return None
