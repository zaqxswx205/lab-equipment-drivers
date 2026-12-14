"""Schedule three channels on one switched meter. Times are monotonic seconds."""

REFERENCE_MAX_AGE = 3.4
GUARD_MAX_AGE = 5.


class ColdHeadScan:
    """Start with both guards. Alternate them between short reference bursts."""
    def __init__(self, cfg):
        self.reference, *self.guards = sorted(cfg.channels, key=lambda c: c.channel != cfg.reference_channel)
        self.channel = self.guards[0]
        self.last_guard = {}
        self.burst = 0

    def advance(self, at):
        """Return earliest next start. Reserve time for switching to the older guard."""
        if self.channel != self.reference:
            self.last_guard[self.channel.channel] = at
            self.channel = self.guards[1] if len(self.last_guard) == 1 else self.reference
            self.burst = 0
            return at
        self.burst += 1
        oldest = min(self.guards, key=lambda c: self.last_guard[c.channel])
        # Budget for repeat + switch + full settling + serial jitter. Drop
        # repeats first. The supervisor checks actual age independently.
        if self.burst < 3 and at-self.last_guard[oldest.channel] < GUARD_MAX_AGE - 1.62:
            return at + .10
        self.channel = oldest
        return at


def stale_channel(cfg, readings, now):
    for channel in cfg.channels:
        row = readings.get(channel.channel)
        limit = REFERENCE_MAX_AGE if channel.channel == cfg.reference_channel else GUARD_MAX_AGE
        if row is None or not 0 <= now-row[4] <= limit:
            return channel.channel
    return None
