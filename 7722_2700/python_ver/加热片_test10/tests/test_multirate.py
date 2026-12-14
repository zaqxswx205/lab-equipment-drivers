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
    def test_adjustable_burst_and_monitor_deadlines(self):
        def primed(**options):
            scan = ColdHeadScan(replace(settings(), **options))
            scan.advance(.85)
            scan.advance(1.7)
            self.assertEqual(scan.channel.channel, 103)
            return scan

        scan = primed(fast_wait_s=.25, fast_burst=2)
        self.assertEqual(scan.advance(2.6), 2.85)
        self.assertEqual(scan.channel.channel, 103)
        self.assertEqual(scan.advance(3.1), 3.1)
        self.assertEqual(scan.channel.channel, 101)
        for options in [dict(fast_burst=1), dict(guard_period_s=3.),
                        dict(guard_period_s=10., guard_timeout_s=3.), dict(fast_wait_s=2.)]:
            scan = primed(**options)
            self.assertEqual(scan.advance(2.6), 2.6)
            self.assertEqual(scan.channel.channel, 101)
        for options in [dict(fast_wait_s=-.1), dict(fast_wait_s=3.4),
                        dict(fast_burst=0), dict(fast_burst=1.5), dict(guard_period_s=0.),
                        dict(guard_period_s=math.nan), dict(guard_timeout_s=0.)]:
            with self.assertRaises(ValueError):
                replace(settings(), **options).validate()

    def test_only_cold_head_repeats_and_all_channels_are_scanned(self):
        for ids, selected in [([203],203), ([203,211],211),
                              ([203,101,102,104,105,106,107,108],105),
                              ([203,101,102,104,105,106,107,108],203)]:
            cfg = settings()
            cfg.reference_channel = selected
            cfg.channels = [replace(cfg.channels[0],channel=ch) for ch in ids]
            cfg.validate()
            plan = ColdHeadScan(cfg)
            times = {ch:[] for ch in ids}
            prev = None
            now = 0.
            for _ in range(450):
                ch = plan.channel.channel
                if ch == prev:
                    self.assertEqual(ch, selected)
                now += .20 if prev == ch else .88
                times[ch].append(now)
                now = plan.advance(now)
                prev = ch
            self.assertTrue(all(times.values()))
            self.assertLess(max(np.diff(times[selected])),3.4)
            for ch in set(ids)-{selected}:
                self.assertGreater(len(times[selected]),len(times[ch]))
            with TemporaryDirectory() as folder:
                path = Path(folder)/'settings.ini'
                save_config(path, cfg)
                self.assertEqual(load_config(path).reference_channel, selected)

    def test_legacy_fast_channel_cannot_override_cold_head(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)/'legacy.ini'
            save_config(path, settings())
            text = path.read_text(encoding='utf-8')
            path.write_text(text.replace('[Settings]', '[Settings]\nfast_channel = 101'), encoding='utf-8')
            cfg = load_config(path)
            scan = ColdHeadScan(cfg)
            scan.advance(.85)
            scan.advance(1.7)
            self.assertEqual(scan.channel.channel, 103)
            self.assertAlmostEqual(scan.advance(2.6), 2.7)
            self.assertEqual(scan.channel.channel, 103)
            save_config(path, cfg)
            self.assertNotIn('fast_channel', path.read_text(encoding='utf-8'))

    def test_only_cold_head_samples_trigger_pid(self):
        cfg = settings()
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

    def test_fast_fields_follow_any_cold_head_across_both_slots(self):
        with TemporaryDirectory() as folder:
            with patch('ui.app.BASE', Path(folder)):
                app = App(start_camera=False, start_mqtt=False, no_load_home=BASE, multirate=True)
            try:
                app.withdraw()
                for channel in ('104', '112', '120', '201', '205', '210'):
                    app.channel_combo.set(channel)
                    app.add_channel()
                    self.assertTrue(app.table.exists(channel))
                for cold_head in ('103', '205', '112'):
                    app.cold_head_combo.set(cold_head)
                    for channel in app.cfg.available_channels():
                        app.channel_combo.set(str(channel))
                        app.refresh_run_buttons()
                        for key in ('fast_wait_s', 'fast_burst'):
                            self.assertEqual(app.rate_entries[key].instate(['disabled']),
                                             str(channel) != cold_head, (key, cold_head, channel))
                    self.assertEqual(app.collect().reference_channel, int(cold_head))
            finally:
                app.destroy()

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
                self.assertFalse(hasattr(app, 'fast_combo'))
                self.assertEqual(str(app.cold_head_combo['state']), 'readonly')
                self.assertEqual(app.cold_head_combo.get(), '103')
                tuning = app.cold_head_combo.master
                self.assertEqual(tuning.cget('text'), '2700 采集与保护')
                for key in ('guard_period_s', 'guard_timeout_s'):
                    self.assertIs(app.rate_entries[key].master, tuning)
                row = app.lead_entry.master.pack_slaves()
                upper = next(i for i, w in enumerate(row)
                             if str(w.cget('textvariable')) == str(app.channel_vars['max_temperature']))
                self.assertIs(row[upper+2], app.rate_entries['fast_wait_s'])
                self.assertIs(row[upper+4], app.rate_entries['fast_burst'])
                self.assertEqual(row[upper+5].cget('text'), '添加/更新')
                def check_fast(state):
                    for key in ('fast_wait_s', 'fast_burst'):
                        entry = app.rate_entries[key]
                        self.assertEqual(str(entry['state']), state)
                app.channel_combo.set('101')
                check_fast('disabled')
                app.table.selection_set('103')
                app.select_channel()
                check_fast('normal')
                self.assertIn('可先点', app.system_text.get())
                self.assertEqual(app.scan_cadence.get(), '')
                self.assertEqual(app.performance_stats.get(), '')
                app.show_sampling_hint('fast_wait_s')
                self.assertIn('实际间隔', app.system_text.get())
                self.assertEqual(app.collect().fast_wait_s, .1)
                app.variables['fast_burst'][0].set('1.5')
                with self.assertRaisesRegex(ValueError, '正整数'):
                    app.collect()
                values = dict(fast_wait_s=.27, fast_burst=2, guard_period_s=3.9)
                for name, value in values.items():
                    entry = app.rate_entries[name]
                    entry.delete(0, 'end')
                    entry.insert(0, str(value))
                app.save()
                self.assertIn('配置已保存', app.system_text.get())
                saved = load_config(app.path)
                for name, value in values.items():
                    self.assertEqual(getattr(saved, name), value)
                self.assertEqual(saved.guard_timeout_s, 5.)
                app.channel_combo.set('102')
                check_fast('disabled')
                app.refresh_run_buttons()
                check_fast('disabled')
                app.cold_head_combo.set('102')
                check_fast('normal')
                self.assertEqual(app.collect().reference_channel, 102)
                self.assertEqual(app.collect().fast_wait_s, .27)
                app.cold_head_combo.set('103')
                check_fast('disabled')
                app.channel_combo.set('103')
                check_fast('normal')
                app.run_finished = False
                app.refresh_run_buttons()
                self.assertEqual(str(app.cold_head_combo['state']), 'disabled')
                app.channel_combo.set('101')
                app.channel_combo.set('103')
                check_fast('disabled')
                self.assertTrue(all(str(e['state']) == 'disabled' for e in app.rate_entries.values()))
                app.run_finished = True
                app.refresh_run_buttons()
                check_fast('normal')
                app.history = {103: [(0.,), (.4,), (2.,)], 101: [(0.,), (4.3,)]}
                app.update_scan_cadence()
                self.assertIn('平均 1.00 s', app.scan_cadence.get())
                self.assertIn('101 4.30 s', app.scan_cadence.get())
                self.assertIn('102 等待中', app.scan_cadence.get())
                app.events.put(('performance_stats', '峰峰值 45.0 mK'))
                app.events.put(('acquisition_done', {'error': ''}))
                app.events.put(('done', {'error': '', 'off_ok': True}))
                with patch.object(app, 'retry_outlet_probe'), patch.object(app, 'retry_discovery'), patch.object(app, 'poll_curves'):
                    app.poll()
                self.assertEqual(app.scan_cadence.get(), '')
                self.assertIn('多速率采集已停止', app.system_text.get())
                self.assertEqual(app.performance_stats.get(), '峰峰值 45.0 mK')
                self.assertIn('可先点', app.system_text.get())
                app.cold_head_combo.set('102')
                app.channel_combo.set('102')
                app.table.delete('102')
                app.update_measurement_options()
                self.assertEqual(app.cold_head_combo.get(), '')
                check_fast('disabled')
                with self.assertRaisesRegex(ValueError, '冷头温度'):
                    app.collect()
                app.cold_head_combo.set('103')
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
