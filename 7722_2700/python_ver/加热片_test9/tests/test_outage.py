from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import time
import unittest
from unittest.mock import Mock

from model.config import Config
from profile.functional import default_row, text_from_rows
from profile.model import Profile, Step, load_profile
from profile.simc import save_gains
from session.controls import RunControls
from session.program import FunctionalProgram
from session.recovery import MeterRecovery
from session.supervisor import Supervisor


class OutageTests(unittest.TestCase):
    def test_independent_threats_and_strict_ten_watt_boundary(self):
        for ac, dc, expect_trip in [(30., 1., False), (30.01, 1., True), (20., 0., True)]:
            with self.subTest(ac=ac, dc=dc):
                s = Mock(cfg=Config(), camera={})
                s.now.return_value = 100.
                s.stop.is_set.return_value = s.shutdown.pending = False
                s.clients = {r: SimpleNamespace(ready=True, failed=False, measurement_at=100.,
                              measurement={'power': w}) for r,w in [('drive',ac),('heater',dc)]}
                s.controls = RunControls(True, True, heater=True)
                r = MeterRecovery(s)
                r.phase, r.heating, r.base, r.started = 'hold', True, 20., 98.
                r.targets = dict.fromkeys(s.clients)
                r.healthy_round = lambda: False
                r.tick()
                self.assertEqual(s.fault.called, expect_trip)
                if expect_trip:
                    self.assertTrue(s.shutdown.parallel)

    def test_baseline_needs_continuous_stable_minute(self):
        owner = Mock(cfg=Config(), camera={})
        owner.pid.active = True
        r = MeterRecovery(owner)
        for sec in range(60):
            r.record(sec, 20.)
        owner.now.return_value = 60
        self.assertIsNone(r.baseline())
        r.record(60, 20.)
        self.assertEqual(r.baseline(), 20.)
        r.record(61, 24.)
        self.assertIsNone(r.baseline())
        r.record(80, 20.)
        self.assertIsNone(r.baseline())

    def test_persist_and_skip_only_matching_tuning_row(self):
        cfg = Config()
        with TemporaryDirectory() as folder:
            path = Path(folder)/'drive.ini'
            rows = [dict(default_row(), mode='power', value='5'), dict(default_row(), mode='simc_auto'),
                    dict(default_row(), mode='pid', trigger='completed', test_target_k='200')]
            path.write_text(text_from_rows(rows), encoding='utf-8')
            profile = load_profile(path, cfg)
            save_gains(profile, 2, SimpleNamespace(kp=.7, ki=.05))
            profile = load_profile(path, cfg)
            profile.reuse_simc = True
            s = Mock(drive_profile=profile)
            from temperature_pid import PIDSettings
            s.pid.settings = PIDSettings.from_config(cfg)
            program = FunctionalProgram(s)
            program.enter(1)
            self.assertTrue(program.done)
            self.assertIsNone(program.trial)
            program.enter(2)
            settings = s.pid.start.call_args.kwargs['settings']
            self.assertEqual((settings.kp, settings.ki, settings.kd), (.7, .05, 0))

    def test_optical_confirmation_requires_post_command_bursts(self):
        s = SimpleNamespace(camera=dict(state='scanned', monotonic=12.,
                optical=dict(since=10., AC=dict(dark=False, power=0.))), now=lambda:13.)
        r = MeterRecovery(s)
        self.assertTrue(r.optical_off('drive', 10.))
        self.assertFalse(r.optical_off('drive', 11.))
        self.assertFalse(r.optical_off('heater', 8.))
        s.camera['optical']['DC'] = dict(dark=True, power=None)
        self.assertTrue(r.optical_off('heater', 8.))
        s.now = lambda:30.
        self.assertFalse(r.optical_off('drive', 10.))

    def test_real_shutdown_gate_waits_for_camera_after_serial_ack(self):
        with TemporaryDirectory() as folder:
            s = Supervisor(Config(), Event(), Mock(), output_dir=folder)
            try:
                drive = Mock(closing=False, visual_required=True, serial_off=False,
                             off_confirmed=False, off_requested_at=s.now())
                s.clients['drive'] = drive
                drive.poll.return_value = [('reply', dict(ok=True, op='off'))]
                s.events()
                self.assertFalse(drive.off_confirmed)
                s.shutdown.request(drive=True)
                s.shutdown.tick()
                self.assertTrue(s.shutdown.pending)
                s.camera = dict(state='scanned', monotonic=s.now(),
                                optical=dict(since=s.now(), AC=dict(dark=False, power=0.)))
                drive.poll.return_value = []
                s.events()
                self.assertTrue(drive.off_confirmed)
                s.shutdown.tick()
                drive.request.assert_called_with('close')
            finally:
                s.log_file.close()
                s.logger.close()

    def exercise_disconnect(self, source, drop_power, cancel=False):
        with TemporaryDirectory() as folder:
            cfg = Config(heater_enabled=True, interval=.1, settle=0., power_slew_v_s=3.)
            profile = Profile('time', [Step(0., 'voltage', 2.)])
            controls = RunControls(True, True, profile, heater=True)
            controls.drive_source = source
            meter_flag, power_flag, drive_flag = (Path(folder)/n for n in ('meter', 'heater','drive'))
            controls.worker_options = dict(meter=dict(offline_flag=str(meter_flag)),
                                          heater=dict(offline_flag=str(power_flag)),
                                          drive=dict(offline_flag=str(drive_flag)))
            stop = Event()
            messages = []
            phases = set()
            triggered = recovered = False
            deadline = time.monotonic() + 15
            def tick(s):
                nonlocal triggered, recovered
                phases.add(s.recovery.phase)
                heater = s.clients.get('heater')
                if not triggered and heater and heater.output_on and heater.measurement['power'] > 0:
                    triggered = True
                    meter_flag.touch()
                if s.recovery.phase == 'hold':
                    if cancel:
                        stop.set()
                        meter_flag.unlink(missing_ok=True)
                    elif drop_power:
                        power_flag.touch()
                        if drop_power == 'both':
                            drive_flag.touch()
                    else:
                        meter_flag.unlink(missing_ok=True)
                if s.recovery.phase == 'isolate' and (drop_power != 'both' or all(
                        s.clients[r].failed for r in ('drive','heater'))):
                    meter_flag.unlink(missing_ok=True)
                    power_flag.unlink(missing_ok=True)
                    drive_flag.unlink(missing_ok=True)
                if 'hold' in phases and s.recovery.phase is None:
                    recovered = not s.recovery.tripped
                    stop.set()
                if time.monotonic() > deadline:
                    meter_flag.unlink(missing_ok=True)
                    power_flag.unlink(missing_ok=True)
                    drive_flag.unlink(missing_ok=True)
                    stop.set()
            supervisor = Supervisor(cfg, stop, lambda k,v: messages.append((k,v)), True,
                                    output_dir=folder, profile=profile, controls=controls, before_tick=tick)
            supervisor.run()
            notes = [v for k,v in messages if k == 'recovery_status']
            if cancel:
                self.assertIn('hold', phases)
                self.assertFalse(recovered)
                self.assertFalse(any('继续原控制状态' in text for text in notes))
                return
            self.assertTrue(recovered, notes)
            if drop_power:
                self.assertIn('isolate', phases)
                self.assertIn('configure', phases)
                if source == 'manual':
                    self.assertIn('ramp', phases)
                else:
                    self.assertIn('第一行', notes[-1])
            else:
                self.assertNotIn('isolate', phases)
                self.assertIn('继续原控制状态', notes[-1])

    def test_meter_only(self):
        self.exercise_disconnect('profile', False)

    def test_stop_cancels_automatic_recovery(self):
        self.exercise_disconnect('manual', False, cancel=True)

    def test_compound_failure_manual(self):
        self.exercise_disconnect('manual', True)

    def test_compound_failure_scheme(self):
        self.exercise_disconnect('profile', 'both')

    def test_camera_only_off_confirmed_when_serial_failed(self):
        from session.recovery import MeterRecovery
        from session.supervisor import Supervisor

        supervisor = Supervisor.__new__(Supervisor)
        supervisor.simulation = False
        supervisor.now = lambda: 100.
        supervisor.camera = dict(state='scanned', monotonic=100., optical=dict(since=100., AC=dict(dark=False, power=0.)))
        supervisor.recovery = MeterRecovery(supervisor)
        supervisor.logger = SimpleNamespace(log=Mock())
        supervisor.faults = {}
        supervisor.controls = SimpleNamespace(drive_ready=SimpleNamespace(clear=Mock()))
        supervisor.emit = Mock()
        supervisor.enabled = True
        supervisor.heater_enabled = False
        client = SimpleNamespace(
            poll=lambda: [],
            failed=True,
            serial_off=False,
            visual_required=True,
            off_confirmed=False,
            off_requested_at=99.,
            output_on=True,
            setting=10.,
            closing=True,
            retired=False,
            _retire=Mock(),
            reap=lambda: False,
        )
        supervisor.clients = {'drive': client}
        supervisor.events()
        self.assertTrue(client.off_confirmed)
        self.assertFalse(client.visual_required)
        self.assertFalse(client.output_on)
        self.assertFalse(supervisor.enabled)
        client._retire.assert_called_once()
        supervisor.logger.log.assert_any_call('drive CAMERA_ONLY_OFF_CONFIRMED')

    def test_optical_off_accepts_protection_and_serial_off_fallback_releases_after_timeout(self):
        from session.recovery import MeterRecovery
        from session.supervisor import Supervisor

        supervisor = Supervisor.__new__(Supervisor)
        supervisor.simulation = False
        now_box = [100.0]
        supervisor.now = lambda: now_box[0]
        supervisor.camera = dict(
            state='scanned', monotonic=100.0,
            optical=dict(since=100.0, AC=dict(dark=False, power=0.0, protection='DA_OCOVP')),
        )
        supervisor.recovery = MeterRecovery(supervisor)
        self.assertTrue(supervisor.recovery.optical_off('drive', 99.0))

        # When camera does not recognize AC (e.g. AC 未识别) and shows no positive power:
        # < 8 s still waits for camera; >= 8 s falls back to serial_off even if client.failed is True.
        supervisor.camera = dict(state='scanned', monotonic=100.0, optical=dict(since=100.0))
        supervisor.logger = SimpleNamespace(log=Mock())
        supervisor.faults = {}
        supervisor.controls = SimpleNamespace(drive_ready=SimpleNamespace(clear=Mock()))
        supervisor.emit = Mock()
        supervisor.enabled = False
        supervisor.heater_enabled = False
        client = SimpleNamespace(
            poll=lambda: [],
            failed=True,
            serial_off=True,
            visual_required=True,
            off_confirmed=False,
            off_requested_at=99.0,
            output_on=False,
            setting=0.0,
            closing=False,
            retired=False,
            _retire=Mock(),
            reap=lambda: False,
        )
        supervisor.clients = {'drive': client}

        now_box[0] = 104.0
        supervisor.events()
        self.assertFalse(client.off_confirmed)

        # If camera actively reports positive power > 0, fallback must stay blocked!
        supervisor.camera = dict(
            state='scanned', monotonic=108.0,
            optical=dict(since=108.0, AC=dict(dark=False, power=15.0)),
        )
        now_box[0] = 108.0
        supervisor.events()
        self.assertFalse(client.off_confirmed)

        # When camera does not show positive power after 8 s, fallback releases off_confirmed
        supervisor.camera = dict(state='scanned', monotonic=108.0, optical=dict(since=108.0))
        supervisor.events()
        self.assertTrue(client.off_confirmed)
        self.assertFalse(client.visual_required)
        supervisor.logger.log.assert_any_call('drive SERIAL_OFF_FALLBACK_CONFIRMED')

