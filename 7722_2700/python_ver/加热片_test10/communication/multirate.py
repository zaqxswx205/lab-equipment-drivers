"""Schedule independent fast, control and monitoring channels on one meter."""

REFERENCE_MAX_AGE = 3.4


class ColdHeadScan:
    """Visit every monitor in order. Give the control input its own slot."""
    def __init__(self, cfg):
        by_id = {c.channel:c for c in cfg.channels}
        self.reference = by_id[cfg.reference_channel]
        self.fast = by_id[cfg.priority_channel]
        self.guards = [c for c in cfg.channels if c not in (self.fast, self.reference)]
        self.timeout = cfg.guard_timeout_s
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
            return at + .10
        self.burst += 1
        next_channel = self.guards[self.index] if self.guards else self.reference
        # Reserve switching and settling time before each deadline. For large
        # acquisition-only scans keep the fast burst useful even when driving
        # is disallowed by the operator's timeout. Never extend that timeout.
        due = self.last_guard.get(next_channel.channel, at) + self.timeout
        feasible = self.timeout >= len(self.guards)*(1.8 if self.fast == self.reference else 2.7)
        guard_ok = not feasible or at + 1.62 < due
        ref_ok = (self.fast == self.reference or not self.guards or
                  at-self.last_reference < REFERENCE_MAX_AGE - 2.28)
        if self.burst < 3 and guard_ok and ref_ok:
            return at + .10
        self.channel = next_channel
        return at


def stale_channel(cfg, readings, now):
    for channel in cfg.channels:
        row = readings.get(channel.channel)
        limit = REFERENCE_MAX_AGE if channel.channel == cfg.reference_channel else cfg.guard_timeout_s
        if row is None or not 0 <= now-row[4] <= limit:
            return channel.channel
    return None
