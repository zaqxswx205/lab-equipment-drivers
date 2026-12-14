"""No serial ports: deterministic scan timing, measurement and control tests."""
import csv
from dataclasses import replace
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Timer
from unittest import TestCase
from unittest.mock import Mock, patch

import numpy as np

from app import BASE, App
from communication.multirate import ColdHeadScan, stale_channel
from core import load_config, save_config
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
    def test_user_selected_fast_channel_and_complete_sweeps(self):
        for ids, selected in [([203],203), ([203,211],211),
                              ([203,101,102,104,105,106,107,108],105),
                              ([203,101,102,104,105,106,107,108],203)]:
            cfg = settings()
            cfg.reference_channel = 203
            cfg.fast_channel = selected
            cfg.channels = [replace(cfg.channels[0],channel=ch) for ch in ids]
            cfg.validate()
            plan = ColdHeadScan(cfg)
            times = {ch:[] for ch in ids}
            prev = None
            now = 0.
            for _ in range(450):
                ch = plan.channel.channel
                now += .20 if prev == ch else .88
                times[ch].append(now)
                now = plan.advance(now)
                prev = ch
            self.assertTrue(all(times.values()))
            self.assertLess(max(np.diff(times[203])),3.4)
            for ch in set(ids)-{selected}:
                self.assertGreater(len(times[selected]),len(times[ch]))
            with TemporaryDirectory() as folder:
                path = Path(folder)/'settings.ini'
                save_config(path, cfg)
                self.assertEqual(load_config(path).priority_channel, selected)
        cfg.fast_channel = 109
        with self.assertRaisesRegex(ValueError, '快速采集'):
            cfg.validate()

    def test_non_reference_fast_readings_are_never_sent_to_pid(self):
        cfg = settings()
        cfg.fast_channel = 101
        with TemporaryDirectory() as folder:
            events = []
            sup = Supervisor(cfg, Event(), lambda k,v: events.append((k,v)), simulation=True,
                             output_dir=folder, controls=RunControls(acquisition=True))
            try:
                from datetime import datetime
                dev = Mock(closing=False, failed=False)
                sup.clients['meter'] = dev
                for number, ch in enumerate([102,103,101,101,102,103,101,101], 1):
                    at = number*.4
                    sup.now = lambda: at
                    dev.poll.return_value = [('sample',dict(channel=ch,resistance=100.,temperature=5.,
                                                             stamp=datetime.now(),at=at,last=ch==103))]
                    batch = sup.events()
                    if number == 6:
                        self.assertEqual(batch[0][0].channel, 103)
                        self.assertEqual(len(batch),3)
                    else:
                        self.assertIsNone(batch)
                fast = [v for k,v in events if k=='sample' and 101 in v['temperatures']]
                self.assertEqual(len(fast),4)
                self.assertTrue(all(103 not in v['temperatures'] for v in fast))
            finally:
                sup.logger.close()
                sup.log_file.close()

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
                self.assertEqual(str(app.fast_combo['state']), 'readonly')
                app.fast_choice.set('101')
                self.assertEqual(app.collect().priority_channel, 101)
                self.assertEqual(app.collect().reference_channel, 103)
                app.fast_choice.set('跟随参考')
                app.run_finished = False
                app.refresh_run_buttons()
                self.assertEqual(str(app.fast_combo['state']), 'disabled')
                app.run_finished = True
                app.refresh_run_buttons()
                app.history = {103: [(0.,), (.4,), (2.,)], 101: [(0.,), (4.3,)]}
                app.update_scan_cadence()
                self.assertIn('平均 1.00 s', app.scan_cadence.get())
                self.assertIn('101 4.30 s', app.scan_cadence.get())
                self.assertIn('102 等待中', app.scan_cadence.get())
                app.fast_choice.set('102')
                app.table.delete('102')
                app.update_measurement_options()
                self.assertEqual(app.fast_choice.get(), '跟随参考')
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
