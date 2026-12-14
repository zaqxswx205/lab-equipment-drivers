"""No serial ports: deterministic scan timing, measurement and control tests."""
import csv
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Timer
from unittest import TestCase
from unittest.mock import Mock, patch

import numpy as np

from app import BASE, App
from communication.multirate import ColdHeadScan, stale_channel
from core import load_config
from instruments.meter2700 import Meter
from profile.predictive_control import TemperatureMPCPI
from session.controls import RunControls
from session.supervisor import Supervisor, run
from temperature_pid import PIDSettings


def settings():
    cfg = load_config(BASE/'config.ini')
    cfg.heater_enabled = cfg.heater_temperature_enabled = False
    cfg.multirate = True
    cfg.profile_file = 'AI_100K_0W.ini'
    cfg.validate()
    return cfg


def scan_times():
    plan = ColdHeadScan(settings())
    now, previous = 0., None
    for i in range(950):
        ch = plan.channel.channel
        # Switching includes 0.5 s settling. No relay change on repeated 103.
        now += (.22 if previous == ch else {101:.87, 102:.85, 103:.93}[ch])
        now += .01 * math.sin(i)
        yield ch, now
        previous = ch
        now = plan.advance(now)


class MultirateTests(TestCase):
    def test_cadence_and_guard_priority(self):
        stamps = list(scan_times())
        self.assertEqual([c for c,t in stamps[:3]], [101,102,103])
        for channel in (101,102,103):
            gaps = np.diff([t for c,t in stamps if c == channel])
            self.assertLess(max(gaps), 3.4 if channel == 103 else 5.)
            if channel == 103:
                self.assertLess(gaps.mean(), 1.05)
        scan = ColdHeadScan(settings())
        scan.advance(1.)
        scan.advance(2.)
        self.assertEqual(scan.advance(4.5), 4.5)
        self.assertEqual(scan.channel.channel, 101)

    def test_repeated_reference_reuses_only_checked_selection(self):
        meter = Meter.__new__(Meter)
        meter.cfg = settings()
        meter.input_check, meter.select_channel, meter.errors = Mock(), Mock(), Mock()
        meter.query = Mock(side_effect=['296,103', '296,103', '296,101', '296,103', '108,101'])
        ref = next(c for c in meter.cfg.channels if c.channel == 103)
        for _ in range(2):
            meter.read(ref, Event())
        self.assertEqual(meter.select_channel.call_count, 1)
        with self.assertRaisesRegex(RuntimeError, '通道不匹配'):
            meter.read(ref, Event())
        meter.read(ref, Event())
        meter.read(next(c for c in meter.cfg.channels if c.channel == 101), Event())
        self.assertEqual(meter.select_channel.call_count, 3)
        self.assertEqual(meter.input_check.call_count, 5)
        self.assertEqual(meter.errors.call_count, 4)

    def test_age_expiry_stops_drive_even_between_samples(self):
        cfg = settings()
        with TemporaryDirectory() as folder:
            sup = Supervisor(cfg, Event(), Mock(), simulation=True, output_dir=folder,
                             controls=RunControls(True, True))
            try:
                sup.clients['drive'] = Mock()
                sup.now = lambda: 10.
                sup.samples = {i: (None,None,None,None,9.) for i in (101,102,103)}
                self.assertIsNone(stale_channel(cfg, sup.samples, 10.))
                sup.samples[103] = (None,None,None,None,6.)
                self.assertEqual(stale_channel(cfg, sup.samples, 10.), 103)
                sup.samples[101] = (None,None,None,None,4.9)
                sup.check_scan_age()
                self.assertTrue(sup.shutdown.drive)
                self.assertFalse(sup.controls.drive.is_set())
                self.assertFalse(sup.samples)
            finally:
                sup.logger.close()
                sup.log_file.close()

    def test_irregular_hold_trains_on_seconds_and_resets_on_gap(self):
        ctrl = TemperatureMPCPI(PIDSettings(target_k=100.,kp=6.45,ki=.15,min_power=10.,max_power=60.),
                                24., None, control_mode='neural_pi', multirate=True)
        for ch, at in scan_times():
            if ch != 103:
                continue
            value = 100. if at < 15 else 100.+.033*math.sin(2*math.pi*at/22.4)
            ctrl.update(value, at)
        self.assertTrue(ctrl.pi.net.enabled)
        self.assertAlmostEqual(ctrl.pi.net.period_s,22.4,delta=.2)
        self.assertTrue(np.allclose(np.diff([t for t,k in ctrl.pi.net.history]), 2.65))
        ctrl.update(100.,ctrl.last_at+4.)
        self.assertFalse(ctrl.pi.net.enabled)
        self.assertFalse(ctrl.pi.raw)

    def test_multirate_window_and_config(self):
        with TemporaryDirectory() as folder:
            with patch('ui.app.BASE', Path(folder)):
                app = App(start_camera=False, start_mqtt=False, no_load_home=BASE, multirate=True)
            try:
                app.withdraw()
                self.assertTrue(app.collect().multirate)
                self.assertEqual(app.path.name, 'config_multirate.ini')
                self.assertEqual(len(app.profile_table.get_children()), 4)
                self.assertEqual(str(app.heater_button['state']), 'disabled')
                app.history = {103: [(0.,), (.4,), (2.,)], 101: [(0.,), (4.3,)]}
                app.update_scan_cadence()
                self.assertIn('平均 1.00 s', app.scan_cadence.get())
                self.assertIn('101 4.30 s', app.scan_cadence.get())
                self.assertIn('102 等待中', app.scan_cadence.get())
                cfg = app.collect()
                cfg.heater_enabled = True
                with self.assertRaisesRegex(ValueError,'禁止加热'):
                    cfg.validate()
            finally:
                app.destroy()

    def test_simulated_meter_does_not_duplicate_guard_samples(self):
        events = []
        with TemporaryDirectory() as folder:
            stop = Event()
            timer = Timer(12., stop.set)
            timer.start()
            try:
                run(settings(), stop, lambda k,v: events.append((k,v)), simulation=True, max_cycles=8,
                    output_dir=folder, controls=RunControls(acquisition=True))
            finally:
                timer.cancel()
            self.assertFalse([v for k,v in events if k == 'alarm'])
            with next(Path(folder).glob('*.csv')).open(encoding='utf-8-sig') as f:
                rows = list(csv.DictReader(f))
            self.assertGreaterEqual(len(rows), 8)
            self.assertTrue(all(r['通道103采样时间'] for r in rows))
            for ch in [101,102]:
                stamps = [r[f'通道{ch}采样时间'] for r in rows if r[f'通道{ch}温度(K)']]
                self.assertEqual(len(stamps), len(set(stamps)))
                self.assertTrue(1 < len(stamps) < len(rows))
