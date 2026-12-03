"""Accelerated SIMC regression cases; no instrument or GUI access."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from model.config import Config
from session.simc import SimcTrial
from temperature_pid import PIDSettings


class AutomaticTuningTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.clock = 0.
        self.status = []
        cfg = Config(pid_min_power=10., pid_max_power=60.)
        self.owner = SimpleNamespace(
            cfg=cfg, pid=SimpleNamespace(settings=PIDSettings.from_config(cfg)),
            now=lambda: self.clock, output_dir=Path(folder.name), simulation=True,
            clients={'drive': SimpleNamespace(output_on=True, pending={})},
            emit=lambda kind, text: self.status.append((kind, text)),
            logger=SimpleNamespace(log=lambda text: None))

    def trial(self, base):
        trial = SimcTrial(self.owner, 3, base, None, 200., 185., None, lambda text: None)
        self.addCleanup(trial.close)
        return trial

    def test_slow_approach_leaves_full_sampling_windows(self):
        trial = self.trial(22.)
        temperature = 216.
        previous_power = 22.
        for second in range(1200):
            self.clock = second
            watts = trial.target
            temperature -= .020 + .016*(previous_power-22.)
            previous_power = watts
            trial.measurement(second, watts)
            reference = (None, 0., temperature-273.15, None, second) if second%3==0 else None
            fit = trial.tick(reference)
            if fit:
                break
        self.assertIsNotNone(fit)
        self.assertGreater(trial.baseline_at, 480)
        self.assertGreaterEqual(trial.pulse_at-trial.baseline_at, trial.window)
        self.assertGreaterEqual(trial.return_at-trial.pulse_at, trial.window)
        self.assertGreaterEqual(self.clock-trial.return_at, trial.window)
        self.assertTrue(17.6 <= trial.pulse < 22.)
        self.assertTrue(any('按当前趋势约' in text for _, text in self.status))
        self.assertTrue(any('本段剩余' in text for _, text in self.status))

    def test_fast_cooling_reduces_base_and_uses_new_measured_power(self):
        trial = self.trial(55.)
        temperature = 215.
        delayed_power = 55.
        for second in range(1200):
            self.clock = second
            watts = trial.target
            delayed_power += .25*(watts-delayed_power)
            temperature -= .008*(delayed_power-22.) + .0015*(temperature-200.)
            trial.measurement(second, watts)
            reference = (None, 0., temperature-273.15, None, second) if second%3==0 else None
            fit = trial.tick(reference)
            if fit:
                break
        self.assertIsNotNone(fit)
        self.assertLess(trial.base, 50.)
        self.assertLess(trial.pulse, trial.base)
        self.assertLessEqual(trial.base-trial.pulse, min(5., trial.base*.2))
