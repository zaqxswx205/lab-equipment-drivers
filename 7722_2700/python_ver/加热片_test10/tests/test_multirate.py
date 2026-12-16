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

from app import App
from ui.constants import BASE
from communication.multirate import ColdHeadScan, scan_timing, stale_channel, timing_for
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


def multirate_app(folder):
    home = Path(folder)
    if not (home/'config.ini').exists():
        (home/'config.ini').write_bytes((BASE/'config.ini').read_bytes())
    with patch('ui.app.BASE', home):
        return App(start_camera=False, start_mqtt=False, no_load_test=True, multirate=True)


def scan_times():
    plan = ColdHeadScan(settings())
    now, previous = 0., None
    for i in range(2700):
        ch = plan.start_read(now)[0].channel
        # Switching includes 0.5 s settling. No relay change on repeated 103.
        now += (.22 if previous == ch else {101:.87, 102:.85, 103:.93}[ch])
        now += .01 * math.sin(i)
        yield ch, now
        previous = ch
        plan.finish_read(now)


class MultirateTests(TestCase):
    def test_automatic_sweep_and_deadlines(self):
        cfg = settings()
        timing = timing_for(cfg)
        self.assertEqual(timing.period_s, 5.)
        self.assertEqual(timing.timeout_s, 5.6)
        self.assertEqual(scan_timing(1, 5.).period_s, 5.)
        self.assertEqual(scan_timing(3, 5.).period_s, 5.)
        self.assertEqual(scan_timing(4, 5.).period_s, 5.9)
        self.assertEqual(scan_timing(2, .5).period_s, 3.05)
        self.assertEqual(scan_timing(0, 5.).timeout_s, 0.)
        for value in (-1., 0., math.nan, math.inf, 3601.):
            with self.assertRaisesRegex(ValueError, '采样周期'):
                replace(cfg, scan_period_s=value).validate()

    def test_continuous_reads_and_actual_cycle_statistics(self):
        plan = ColdHeadScan(settings())
        for start, end, expected in [(0.,.9,101),(.9,1.8,102),(1.8,2.7,103),
                                     (2.7,2.85,103),(2.85,4.95,103),(4.95,5.1,103)]:
            channel, cycle = plan.start_read(start)
            self.assertEqual(channel.channel, expected)
            self.assertIsNone(cycle)
            plan.finish_read(end)
        channel, cycle = plan.start_read(5.1)
        self.assertEqual(channel.channel, 101)
        self.assertEqual(cycle['count'], 4)
        self.assertAlmostEqual(cycle['period_s'], 5.1)
        self.assertAlmostEqual(cycle['mean_gap'], .8)
        self.assertAlmostEqual(cycle['max_gap'], 2.1)
        self.assertEqual(plan.deadline, 10.)

    def test_interleave_in_large_scan_and_after_long_switch(self):
        cfg = settings()
        cfg.channels.extend(replace(cfg.channels[0], channel=n) for n in (104,105,106))
        for first, expected in [(.9,[101,102,103,104,105,103,106,103]),
                                (1.3,[101,103,102,104,103,105,106,103])]:
            plan = ColdHeadScan(cfg)
            now = 0.
            for i, ch in enumerate(expected):
                self.assertEqual(plan.start_read(now)[0].channel, ch)
                now += .9 if i else first
                plan.finish_read(now)

    def test_overrun_finishes_all_guards_then_resets_deadline(self):
        plan = ColdHeadScan(settings())
        for start, end, expected in [(0.,.9,101),(.9,6.,102),(6.,6.9,103)]:
            self.assertEqual(plan.start_read(start)[0].channel, expected)
            plan.finish_read(end)
        self.assertEqual(plan.start_read(6.9)[0].channel, 101)
        self.assertAlmostEqual(plan.deadline, 11.9)

    def test_timeout_scales_with_slow_inputs_but_cold_head_is_independent(self):
        cfg = settings()
        cfg.channels.append(replace(cfg.channels[0], channel=104))
        samples = {c.channel: (None, None, None, None, 10.) for c in cfg.channels}
        samples[101] = (None, None, None, None, 5.)
        self.assertIsNone(stale_channel(cfg, samples, 10.))
        self.assertEqual(stale_channel(cfg, samples, 11.3), 101)
        samples[101] = samples[103]
        self.assertEqual(stale_channel(cfg, samples, 13.41), 103)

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
                ch = plan.start_read(now)[0].channel
                if ch == prev:
                    self.assertEqual(ch, selected)
                now += .20 if prev == ch else .88
                times[ch].append(now)
                plan.finish_read(now)
                prev = ch
            self.assertTrue(all(times.values()))
            self.assertLess(max(np.diff(times[selected])),3.4)
            for ch in set(ids)-{selected}:
                self.assertGreater(len(times[selected]),len(times[ch]))
                self.assertLess(max(np.diff(times[ch])), plan.timing.timeout_s)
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
            self.assertEqual(scan.start_read(0.)[0].channel, 101)
            scan.finish_read(.85)
            self.assertEqual(scan.start_read(.85)[0].channel, 102)
            scan.finish_read(1.7)
            self.assertEqual(scan.start_read(1.7)[0].channel, 103)
            save_config(path, cfg)
            self.assertNotIn('fast_channel', path.read_text(encoding='utf-8'))

    def test_legacy_manual_limits_are_replaced_by_automatic_timing(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)/'legacy.ini'
            save_config(path, settings())
            text = path.read_text(encoding='utf-8').replace('scan_period_s = 5.0',
                'slow_interval_s = 2.2\nfast_interval_s = 0.3\nfast_wait_s = 0.1\nfast_burst = 3\nguard_period_s = 45\nguard_timeout_s = 60')
            path.write_text(text, encoding='utf-8')
            cfg = load_config(path)
            self.assertAlmostEqual(cfg.scan_period_s, 4.4)
            self.assertAlmostEqual(timing_for(cfg).timeout_s, 5.)
            save_config(path, cfg)
            for retired in ('slow_interval_s', 'fast_interval_s', 'fast_wait_s', 'fast_burst', 'guard_period_s', 'guard_timeout_s'):
                self.assertNotIn(retired, path.read_text(encoding='utf-8'))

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
        self.assertEqual([c for c,t in stamps[:4]], [101,102,103,103])
        for channel in (101,102,103):
            gaps = np.diff([t for c,t in stamps if c == channel])
            self.assertLess(max(gaps), 3.4 if channel == 103 else 5.6)
            if channel == 103:
                self.assertLess(gaps.mean(), .5)
            else:
                self.assertAlmostEqual(gaps.mean(), 5., delta=.01)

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
                sup.samples[103] = sup.samples[102]
                sup.samples[101] = (None,None,None,None,4.3)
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

    def test_period_tracks_channel_count_across_both_slots(self):
        with TemporaryDirectory() as folder:
            app = multirate_app(folder)
            try:
                app.withdraw()
                for channel in ('104', '112', '120', '201', '205', '210'):
                    app.channel_combo.set(channel)
                    app.add_channel()
                    self.assertTrue(app.table.exists(channel))
                self.assertAlmostEqual(timing_for(app.collect()).period_s, 11.6)
                for cold_head in ('103', '205', '112'):
                    app.cold_head_combo.set(cold_head)
                    self.assertIn('自动延长至 11.6 s', app.scan_plan.get())
                    self.assertEqual(app.collect().scan_period_s, 5.)
                    self.assertEqual(app.collect().reference_channel, int(cold_head))
            finally:
                app.destroy()

    def test_new_multirate_session_has_fixed_meter_setup_and_no_slow_inputs(self):
        with TemporaryDirectory() as folder:
            home = Path(folder)
            cfg = replace(settings(), multirate=False, interval=2., settle=.8, nplc=2.)
            cfg.channels = [c for c in cfg.channels if c.channel == cfg.reference_channel]
            save_config(home/'config.ini', cfg)
            app = multirate_app(home)
            try:
                app.withdraw()
                self.assertEqual(timing_for(app.collect()).timeout_s, 0.)
                self.assertEqual(load_config(home/'config.ini').interval, 2.)
            finally:
                app.destroy()

    def test_poll_keeps_acquisition_cycles_separate_from_device_discovery(self):
        with TemporaryDirectory() as folder:
            app = multirate_app(folder)
            try:
                app.withdraw()
                app.controls.start_acquisition()
                app.run_finished = False
                app.scan_cadence.set('上一轮')
                previous_status = app.scan_status.get()
                with (patch.object(app, 'retry_outlet_probe'), patch.object(app, 'retry_discovery'),
                      patch.object(app, 'poll_curves'), patch.object(app, 'after') as schedule):
                    # Meter ready, multiple complete sweeps, then reconnect.
                    for count in (None, 14, 15, 13, None, 12):
                        cycle = None if count is None else dict(
                            period_s=4.4, count=count, mean_gap=.31, max_gap=2.64)
                        app.events.put(('scan_cycle', cycle))
                        app.events.put(('performance_stats', f'随后事件 {count}'))
                        app.controls.ui_heartbeat = 0.
                        app.poll()
                        schedule.assert_any_call(100, app.poll)
                        schedule.reset_mock()
                        self.assertGreater(app.controls.ui_heartbeat, 0.)
                        self.assertEqual(app.performance_stats.get(), f'随后事件 {count}')
                        self.assertEqual(app.scan_status.get(), previous_status)
                        self.assertEqual(app.last_scan_cycle, cycle)
                        if cycle:
                            self.assertIn(f'冷头 103 共 {count} 次', app.scan_cadence.get())
                        else:
                            self.assertEqual(app.scan_cadence.get(), '')
                    app.events.put(('scan_error', '测试串口离线'))
                    app.poll()
                    self.assertIn('测试串口离线', app.scan_status.get())
            finally:
                app.destroy()

    def test_multirate_window_and_config(self):
        with TemporaryDirectory() as folder:
            app = multirate_app(folder)
            try:
                app.withdraw()
                self.assertTrue(app.collect().multirate)
                self.assertEqual(app.path.name, 'config_multirate.ini')
                self.assertEqual(app.outlet_path, Path(folder)/'mqtt_outlet.json')
                self.assertEqual(len(app.profile_table.get_children()), 4)
                self.assertEqual(str(app.heater_button['state']), 'disabled')
                self.assertFalse(hasattr(app, 'fast_combo'))
                self.assertEqual(str(app.cold_head_combo['state']), 'readonly')
                self.assertEqual(app.cold_head_combo.get(), '103')
                tuning = app.cold_head_combo.master
                self.assertEqual(tuning.cget('text'), '2700 采集与保护')
                self.assertIs(app.period_entry.master, tuning)
                self.assertFalse(hasattr(app, 'rate_entries'))
                self.assertEqual(app.cold_head_combo.grid_info()['row'], app.period_entry.grid_info()['row'] + 1)
                self.assertAlmostEqual(timing_for(app.collect()).period_s, 5.)
                self.assertIn('可先点', app.system_text.get())
                self.assertEqual(app.scan_cadence.get(), '')
                self.assertEqual(app.performance_stats.get(), '')
                app.show_sampling_hint('scan_period_s')
                self.assertIn('相邻两轮', app.system_text.get())
                period = app.variables['scan_period_s'][0]
                period.set('0')
                with self.assertRaisesRegex(ValueError, '采样周期'):
                    app.collect()
                period.set('1')
                self.assertIn('自动延长至 3.05 s', app.scan_plan.get())
                period.set('5.6')
                app.save()
                self.assertIn('配置已保存', app.system_text.get())
                saved = load_config(app.path)
                self.assertEqual(saved.scan_period_s, 5.6)
                self.assertAlmostEqual(timing_for(saved).timeout_s, 6.2)
                app.cold_head_combo.set('102')
                self.assertEqual(app.collect().reference_channel, 102)
                app.cold_head_combo.set('103')
                app.run_finished = False
                app.refresh_run_buttons()
                self.assertTrue(app.cold_head_combo.instate(['disabled']))
                self.assertTrue(app.period_entry.instate(['disabled']))
                app.run_finished = True
                app.refresh_run_buttons()
                self.assertFalse(app.period_entry.instate(['disabled']))
                app.last_scan_cycle = dict(period_s=5.01, count=17, mean_gap=.29, max_gap=2.61)
                app.history = {103: [(0.,), (.4,), (2.,)], 101: [(0.,), (4.3,)]}
                app.update_scan_cadence()
                self.assertIn('上轮 5.01 s  冷头 103 共 17 次', app.scan_cadence.get())
                self.assertIn('平均 0.29 s  最长 2.61 s', app.scan_cadence.get())
                app.last_scan_cycle = None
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
                with self.assertRaisesRegex(ValueError, '冷头温度'):
                    app.collect()
                app.cold_head_combo.set('103')
                cfg = app.collect()
                cfg.heater_enabled = True
                with self.assertRaisesRegex(ValueError,'禁止加热'):
                    cfg.validate()
            finally:
                app.destroy()

    def test_continuous_meter_keeps_identity_probes_without_idle_sleep(self):
        import queue
        from communication.worker import DeviceLoop
        events, halt, jobs = queue.Queue(), Event(), queue.Queue()
        loop = DeviceLoop('meter', settings(), False, events, halt, Event(), {}, {})
        device = loop.device = Mock()
        clock = 0.
        reads = []
        def read(channel, stop):
            nonlocal clock
            reads.append((channel.channel, clock))
            clock += .9 if len(reads) <= 3 else .13
            if len(reads) == 20:
                halt.set()
            return 100., 5.
        device.read.side_effect = read
        device.query.return_value = 'KEITHLEY INSTRUMENTS INC.,MODEL 2700,123,B10'
        with patch('communication.worker.time.monotonic', side_effect=lambda: clock), \
                patch.object(jobs, 'get', wraps=jobs.get) as poll:
            loop.run(jobs)
        self.assertTrue(all(c.kwargs['timeout'] == 0 for c in poll.call_args_list))
        self.assertEqual([ch for ch, t in reads[:4]], [101,102,103,103])
        self.assertGreaterEqual(device.query.call_count, 2)
        device.query.assert_called_with('*IDN?')

    def test_simulated_meter_does_not_duplicate_guard_samples(self):
        events = []
        with TemporaryDirectory() as folder:
            stop = Event()
            counts = {101: 0, 102: 0}
            def record(kind, value):
                events.append((kind, value))
                if kind == 'sample':
                    for ch in counts:
                        if ch in value['temperatures']:
                            counts[ch] += 1
                    if min(counts.values()) >= 2:
                        stop.set()
            timer = Timer(12., stop.set)
            timer.start()
            try:
                run(settings(), stop, record, simulation=True,
                    output_dir=folder, controls=RunControls(acquisition=True))
            finally:
                timer.cancel()
            self.assertFalse([v for k,v in events if k == 'alarm'])
            with next(Path(folder).glob('*.csv')).open(encoding='utf-8-sig') as f:
                rows = list(csv.DictReader(f))
            cycles = [v for k,v in events if k == 'scan_cycle' and v]
            self.assertTrue(cycles)
            self.assertAlmostEqual(cycles[0]['period_s'], 5., delta=.4)
            # Shutdown can finish another read. Split at the next actual 101,
            # not an assumed number of trailing rows.
            starts = [r['通道101采样时间'] for r in rows if r['通道101采样时间']]
            self.assertGreaterEqual(len(starts), 2)
            stamps = [r['通道103采样时间'] for r in rows]
            self.assertEqual(len(stamps), len(set(stamps)))
            self.assertEqual(cycles[0]['count'], sum(t < starts[1] for t in stamps))
            self.assertGreaterEqual(len(rows), 8)
            self.assertGreaterEqual(min(counts.values()), 2)
            self.assertTrue(all(r['通道103采样时间'] for r in rows))
            for ch in [101,102]:
                stamps = [r[f'通道{ch}采样时间'] for r in rows if r[f'通道{ch}温度(K)']]
                self.assertEqual(len(stamps), len(set(stamps)))
                self.assertTrue(1 < len(stamps) < len(rows))

    def test_replay_121742_slow_101_keeps_102_and_103_within_deadlines(self):
        cfg = replace(settings(), scan_period_s=4.4)
        plan = ColdHeadScan(cfg)
        self.assertAlmostEqual(plan.timing.timeout_s, 5.0)
        readings = {}
        def step(now, dur, expected_ch):
            ch, _ = plan.start_read(now)
            self.assertEqual(ch.channel, expected_ch)
            end = now + dur
            readings[ch.channel] = (None, None, None, None, end)
            plan.finish_read(end)
            if len(readings) == 3:
                self.assertIsNone(stale_channel(cfg, readings, end))
            return end

        # First sweep matching the 12:17:36 - 12:17:40 cadence.
        t = step(36.185, .857, 101)
        t = step(t, .883, 102)
        t = step(t, .897, 103)
        for _ in range(13):
            t = step(t, .136, 103)
        self.assertAlmostEqual(t, 40.590, delta=.05)

        # Next sweep: 101 experiences a 350 ms probe/switch delay (1.172 s) plus 81 ms *IDN?.
        t = step(40.590, 1.172, 101)
        now = t + .081
        ch, _ = plan.start_read(now)
        self.assertEqual(ch.channel, 102)
        self.assertEqual(plan.last_decision['reason'], 'guard_deadline')
        self.assertFalse(plan.last_decision['conflict'])
        t = now + .880
        readings[102] = (None, None, None, None, t)
        plan.finish_read(t)
        self.assertLess(t - 37.925, 5.0)
        self.assertIsNone(stale_channel(cfg, readings, t))

        t = step(t, .900, 103)
        self.assertLess(t - 40.590, 3.4)
        self.assertIsNone(stale_channel(cfg, readings, t))

    def test_end_of_sweep_stops_repeats_early_when_guard_deadline_is_tight(self):
        cfg = replace(settings(), scan_period_s=4.4)
        plan = ColdHeadScan(cfg)
        # Sweep 1: 101 finishes fast (0.65 s), 102 finishes at 1.55 s, then 103 repeats.
        # At t=4.35 (< deadline=4.40), another 103 repeat would leave 101 < 0.30 s margin.
        for start, end, expected in [(0.0, 0.65, 101), (0.65, 1.55, 102), (1.55, 4.35, 103)]:
            ch, _ = plan.start_read(start)
            self.assertEqual(ch.channel, expected)
            plan.finish_read(end)
        ch, summary = plan.start_read(4.35)
        self.assertEqual(ch.channel, 101)
        self.assertIsNotNone(summary)
        self.assertEqual(plan.last_decision['reason'], 'guard_deadline')
        self.assertFalse(plan.last_decision['conflict'])
        self.assertAlmostEqual(plan.deadline, 8.80)
        plan.finish_read(5.20)
        self.assertLess(5.20 - 0.65, plan.timing.timeout_s)

    def test_unresolvable_deadline_conflict_marks_conflict_and_stops_drive(self):
        cfg = replace(settings(), scan_period_s=4.4)
        plan = ColdHeadScan(cfg)
        for start, end, expected in [(0.0, 0.85, 101), (0.85, 1.75, 102),
                                     (1.75, 2.65, 103), (2.65, 4.40, 103)]:
            self.assertEqual(plan.start_read(start)[0].channel, expected)
            plan.finish_read(end)
        # 101 stalls 2.5 s (finishes at 6.90, leaving both 103 and 102 past/over deadline).
        self.assertEqual(plan.start_read(4.40)[0].channel, 101)
        plan.finish_read(6.90)
        ch, _ = plan.start_read(6.90)
        self.assertEqual(plan.last_decision['reason'], 'deadline_conflict')
        self.assertTrue(plan.last_decision['conflict'])
        self.assertIn(ch.channel, (102, 103))

        with TemporaryDirectory() as folder:
            sup = Supervisor(cfg, Event(), Mock(), simulation=True, output_dir=folder,
                             controls=RunControls(True, True))
            try:
                sup.clients['drive'] = Mock()
                sup.now = lambda: 6.90
                sup.samples = {
                    101: (None, None, None, None, 6.90),
                    102: (None, None, None, None, 1.75),
                    103: (None, None, None, None, 4.40),
                }
                self.assertEqual(stale_channel(cfg, sup.samples, 6.90), 102)
                sup.check_scan_age()
                self.assertTrue(sup.shutdown.drive)
                self.assertFalse(sup.controls.drive.is_set())
            finally:
                sup.logger.close()
                sup.log_file.close()

    def test_multiguard_cross_sweep_slow_switch_respects_all_deadlines(self):
        cfg = replace(settings(), scan_period_s=5.9)
        cfg.channels.extend(replace(cfg.channels[0], channel=n) for n in (104, 105))
        cfg.validate()
        plan = ColdHeadScan(cfg)
        self.assertAlmostEqual(plan.timing.period_s, 5.9)
        self.assertAlmostEqual(plan.timing.timeout_s, 6.5)

        # Initial sweep (no prior guard deadlines): slow 101 picks reference_early.
        readings = {}
        t = 0.0
        for expected, dur in [(101, 1.3), (103, 0.9), (102, 0.9), (104, 0.9),
                              (103, 0.9), (105, 0.9), (103, 0.9)]:
            ch, _ = plan.start_read(t)
            self.assertEqual(ch.channel, expected)
            if expected == 103 and len(readings) == 1:
                self.assertEqual(plan.last_decision['reason'], 'reference_early')
            t += dur
            readings[expected] = (None, None, None, None, t)
            plan.finish_read(t)

        # Second sweep: after 103 repeats to deadline, 101 finishes normally (0.9 s),
        # then 102 slows down (1.3 s) with 104 deadline approaching -> guard_deadline.
        t += 0.2
        for expected, dur in [(101, 0.9), (102, 0.9), (103, 0.9), (104, 1.3), (105, 0.9), (103, 0.9)]:
            ch, _ = plan.start_read(t)
            self.assertEqual(ch.channel, expected)
            if expected == 105:
                self.assertEqual(plan.last_decision['reason'], 'guard_deadline')
                self.assertFalse(plan.last_decision['conflict'])
            t += dur
            readings[expected] = (None, None, None, None, t)
            plan.finish_read(t)
            self.assertIsNone(stale_channel(cfg, readings, t))

    def test_worker_defers_identity_during_guard_group_and_handles_slow_probe(self):
        import queue
        from communication.worker import DeviceLoop
        events, halt, jobs = queue.Queue(), Event(), queue.Queue()
        cfg = replace(settings(), scan_period_s=4.4, heartbeat_interval=2.0)
        loop = DeviceLoop('meter', cfg, False, events, halt, Event(), {}, {})
        device = loop.device = Mock()
        clock = 0.0
        timeline = []

        def query(cmd):
            nonlocal clock
            timeline.append(('IDN', clock, loop.scan.group_size if loop.scan else None))
            clock += 0.35  # Slow *IDN? response
            return 'KEITHLEY INSTRUMENTS INC.,MODEL 2700,123,B10'

        def read(channel, stop):
            nonlocal clock
            timeline.append((channel.channel, clock, loop.scan.group_size))
            if channel.channel == 101 and sum(1 for x in timeline if x[0] == 101) == 2:
                clock += 1.25  # Trigger scheduling trace on slow switch
            else:
                clock += 0.13 if loop.scan.channel == loop.scan.reference and timeline and len(timeline) >= 2 and timeline[-2][0] == 103 else 0.88
            if sum(1 for x in timeline if x[0] != 'IDN') >= 16:
                halt.set()
            return 100., 5.

        device.query.side_effect = query
        device.read.side_effect = read
        with patch('communication.worker.time.monotonic', side_effect=lambda: clock):
            loop.run(jobs)

        # *IDN? must not run when group_size > 0 unless overdue by >= heartbeat_interval.
        idn_calls = [item for item in timeline if item[0] == 'IDN']
        self.assertGreaterEqual(len(idn_calls), 2)
        for _, _, group_size in idn_calls:
            self.assertEqual(group_size, 0)

        emitted = []
        while not events.empty():
            emitted.append(events.get_nowait())
        traces = [d['text'] for k, d in emitted if k == 'trace' and '2700 调度' in d['text']]
        self.assertTrue(traces)
        self.assertIn('reason=', traces[0])
        self.assertIn('dur=', traces[0])

        # Verify reconnect resets ColdHeadScan state cleanly.
        loop.scan.last_done[101] = 99.0
        device.setup.reset_mock()
        with patch('core.Meter', return_value=device), \
                patch('communication.worker.time.monotonic', side_effect=lambda: clock):
            loop.reconnect()
        self.assertEqual(loop.scan.last_done, {})
        self.assertIsNone(loop.scan.started)

    def test_supervisor_consumes_fresh_sample_before_age_check_and_catches_late_gap(self):
        from datetime import datetime
        cfg = replace(settings(), scan_period_s=4.4)
        with TemporaryDirectory() as folder:
            events = []
            sup = Supervisor(cfg, Event(), lambda k, v: events.append((k, v)),
                             simulation=True, output_dir=folder,
                             controls=RunControls(True, True))
            try:
                dev = Mock(closing=False, failed=False)
                drive = Mock(closing=False, failed=False, ready=True, pending={}, setting=0.,
                             output_on=False, measurement=None, measurement_at=None,
                             serial_off=False, visual_required=False, off_confirmed=False,
                             off_requested_at=None)
                drive.poll.return_value = []
                sup.clients['meter'] = dev
                sup.clients['drive'] = drive

                # (a) Sample arrived on time at 14.90 while Supervisor wakes up at 15.05
                # (past 102's 10.0 + 5.0 = 15.0 deadline). Consuming events() first prevents false fault.
                sup.samples = {
                    101: (cfg.channels[0], 100., 5., datetime.now(), 14.0),
                    102: (cfg.channels[1], 100., 5., datetime.now(), 10.0),
                    103: (cfg.channels[2], 100., 5., datetime.now(), 13.5),
                }
                sup.now = lambda: 15.05
                dev.poll.return_value = [
                    ('sample', dict(channel=102, resistance=100., temperature=5.,
                                    stamp=datetime.now(), at=14.90, last=False)),
                    ('sample', dict(channel=103, resistance=100., temperature=5.,
                                    stamp=datetime.now(), at=15.02, last=True)),
                ]
                def stop_after_tick(_):
                    pass
                with patch.object(sup, 'requests'), patch.object(sup.shutdown, 'tick'), \
                        patch.object(sup.rollback, 'tick'), patch.object(sup, 'update_outputs'):
                    sup.clients_original = None
                    batch = sup.events()
                    sup.check_scan_age()
                self.assertIsNotNone(batch)
                self.assertNotIn('meter', sup.faults)
                self.assertFalse(sup.shutdown.drive)

                # Verify run() itself processes events() before check_scan_age() so wake-up
                # after deadline does not fault when a fresh sample is already queued.
                sup.samples = {
                    101: (cfg.channels[0], 100., 5., datetime.now(), 14.0),
                    102: (cfg.channels[1], 100., 5., datetime.now(), 10.0),
                    103: (cfg.channels[2], 100., 5., datetime.now(), 13.5),
                }
                dev.poll.return_value = [
                    ('sample', dict(channel=102, resistance=100., temperature=5.,
                                    stamp=datetime.now(), at=14.90, last=False)),
                ]
                def clear_on_second_tick(_):
                    if getattr(sup, '_ran_once', False):
                        sup.clients.clear()
                        sup.controls.drive.clear()
                        sup.controls.acquisition.clear()
                    sup._ran_once = True
                sup.before_tick = clear_on_second_tick
                dev.poll.reset_mock()
                with patch.object(sup, 'requests'), patch.object(sup, 'update_outputs'), \
                        patch('session.supervisor.time.sleep'):
                    # Second tick has empty poll; make samples fresh for second tick
                    def poll_side_effect():
                        if dev.poll.call_count == 1:
                            return [('sample', dict(channel=102, resistance=100., temperature=5.,
                                                    stamp=datetime.now(), at=14.90, last=False))]
                        return []
                    dev.poll.side_effect = poll_side_effect
                    sup.run()
                self.assertNotIn('meter', sup.faults)
                self.assertFalse(sup.shutdown.drive)

                # (b) Genuinely late sample (gap 5.20 > 5.0) is caught inside events().
                sup2 = Supervisor(cfg, Event(), lambda k, v: events.append((k, v)),
                                  simulation=True, output_dir=folder,
                                  controls=RunControls(True, True))
                try:
                    sup2.clients['meter'] = dev
                    sup2.clients['drive'] = drive
                    sup2.samples = {
                        101: (cfg.channels[0], 100., 5., datetime.now(), 14.0),
                        102: (cfg.channels[1], 100., 5., datetime.now(), 10.0),
                        103: (cfg.channels[2], 100., 5., datetime.now(), 13.5),
                    }
                    sup2.last_round = list(sup2.samples.values())
                    sup2.now = lambda: 15.25
                    dev.poll.side_effect = None
                    dev.poll.return_value = [
                        ('sample', dict(channel=102, resistance=100., temperature=5.,
                                        stamp=datetime.now(), at=15.20, last=False)),
                    ]
                    out = sup2.events()
                    self.assertIsNone(out)
                    self.assertIn('meter', sup2.faults)
                    self.assertTrue(sup2.shutdown.drive)
                    self.assertFalse(sup2.samples)

                    # (d) Meter reconnected clears stale multirate state.
                    sup2.samples = {101: (cfg.channels[0], 100., 5., datetime.now(), 14.0)}
                    sup2.last_round = [sup2.samples[101]]
                    dev.poll.return_value = [('reconnected', dict(off_confirmed=True))]
                    sup2.events()
                    self.assertEqual(sup2.samples, {})
                    self.assertIsNone(sup2.last_round)
                finally:
                    sup2.logger.close()
                    sup2.log_file.close()
            finally:
                sup.logger.close()
                sup.log_file.close()

    def test_long_run_with_periodic_hiccups_has_no_false_timeouts(self):
        cfg = replace(settings(), scan_period_s=4.4)
        plan = ColdHeadScan(cfg)
        readings = {}
        now = 0.0
        prev = None
        sweep_periods = []
        for i in range(7500):
            ch, summary = plan.start_read(now)
            if summary:
                sweep_periods.append(summary['period_s'])
            cid = ch.channel
            if cid == prev == 103:
                dur = 0.137
            else:
                dur = {101: 0.87, 102: 0.89, 103: 0.90}[cid]
            # Inject periodic +0.35 s hiccups across channels and occasional 0.08 s *IDN? overhead.
            if i % 37 == 5 and cid != 103:
                dur += 0.35
            elif i % 53 == 11 and cid == 103:
                dur += 0.35
            if i % 29 == 3 and plan.group_size == 0:
                dur += 0.08
            now += dur
            readings[cid] = (None, None, None, None, now)
            plan.finish_read(now)
            if len(readings) == 3:
                self.assertIsNone(stale_channel(cfg, readings, now))
            prev = cid
        self.assertGreaterEqual(len(sweep_periods), 500)
        self.assertAlmostEqual(sum(sweep_periods) / len(sweep_periods), 4.4, delta=0.1)
