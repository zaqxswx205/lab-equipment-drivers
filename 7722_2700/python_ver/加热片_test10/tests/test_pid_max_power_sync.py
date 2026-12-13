"""Tests for automatic synchronization of pid_max_power with AC max_power."""
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest

from core import Channel, Config, load_config, save_config
from profile.controller import DriveController
from profile.model import Profile, Step
from profile.settings import settings_from_profile_text
from session.controls import RunControls
from session.pid import PIDControl
from session.supervisor import Supervisor
from temperature_pid import PIDSettings, TemperaturePID


def _cfg(**overrides):
    defaults = dict(
        max_power=55.0,
        pid_min_power=10.0,
        pid_max_power=55.0,
        reference_channel=103,
        channels=[Channel(103, 0.0, -238.0, 35.0)],
    )
    defaults.update(overrides)
    return Config(**defaults)


class PIDMaxPowerSyncTests(unittest.TestCase):
    def test_pid_settings_allows_equal_max_power_and_rejects_above(self):
        cfg = _cfg()
        PIDSettings(target_k=200.0, min_power=10.0, max_power=55.0).validate(cfg)
        with self.assertRaises(ValueError):
            PIDSettings(target_k=200.0, min_power=10.0, max_power=55.01).validate(cfg)

    def test_load_config_syncs_pid_max_power_to_max_power(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'config.ini'
            cfg = _cfg(max_power=65.0, pid_min_power=10.0, pid_max_power=50.0)
            save_config(path, cfg)
            loaded = load_config(path)
            self.assertEqual(loaded.max_power, 65.0)
            self.assertEqual(loaded.pid_max_power, 65.0)

    def test_settings_from_profile_text_syncs_pid_max_power_when_max_power_rises(self):
        cfg = _cfg()
        profile_text = (
            '[Drive]\n'
            'format_version = 2\n'
            '[Step 1]\n'
            'trigger = immediate\n'
            'mode = power\n'
            'value = 60\n'
            'heater_action = off\n'
            'stability_mode = none\n'
        )
        updated = settings_from_profile_text(profile_text, cfg)
        self.assertEqual(updated.max_power, 60.0)
        self.assertEqual(updated.pid_max_power, updated.max_power)

    def test_drive_controller_ceiling_guard_keeps_power_below_max_power(self):
        cfg = _cfg(
            max_voltage=25.0,
            max_power=55.0,
            pid_min_power=10.0,
            pid_max_power=55.0,
            pid_power_slew_v_s=1.0,
            pid_power_tolerance_rel=0.02,
            pid_power_timeout=60.0,
            interval=0.5,
        )
        ctrl = DriveController(cfg, pid_tracking=True)
        ctrl.voltage = 19.6
        step = Step(0.0, 'power', 55.0)

        # Slightly above safe_ceiling while inside 2% deadband -> should step down, never timeout.
        for i in range(1, 5):
            v = ctrl.update(step, 55.2, 0.5, i * 0.5, measured_at=i * 0.5)
            self.assertIsNone(ctrl.outside_since)
            self.assertLess(v, 19.6)

        # Well below target -> ramps up only toward safe_ceiling (< cfg.max_power).
        ctrl.voltage = 18.0
        v_up = ctrl.update(step, 50.0, 0.5, 5.0, measured_at=5.0)
        self.assertGreater(v_up, 18.0)

    def test_supervisor_live_drive_limits_sync_pid_settings_and_active_controller(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        cfg = _cfg(max_power=65.0, pid_min_power=10.0, pid_max_power=65.0)
        events = []
        sup = Supervisor(
            cfg,
            threading.Event(),
            lambda kind, value: events.append((kind, value)),
            simulation=True,
            output_dir=folder.name,
            controls=RunControls(True, True, heater=False),
        )
        self.addCleanup(sup.logger.close)
        self.addCleanup(sup.log_file.close)
        sup.drive_started_at = 123.0
        sup.drive_profile = Profile.manual_pid_start(PIDSettings.from_config(cfg))
        drive = SimpleNamespace(
            ready=True,
            failed=False,
            closing=False,
            setting=18.5,
            request=lambda kind, **kwargs: 99 if kind == 'set_limits' else None,
        )
        sup.clients['drive'] = drive
        sup.pid.controller = TemperaturePID(PIDSettings.from_config(cfg), 62.0)

        # Lowering max_power to 55 W succeeds and syncs active controller + settings.
        sup.change_drive_limits({
            'token': 123.0,
            'limits': {'max_voltage': 25.0, 'max_current': 4.0, 'max_power': 55.0},
        })
        self.assertEqual(sup.pending_drive_limits, 99, msg=events)
        sup.finish_drive_limits({
            'id': 99,
            'ok': True,
            'result': {'limits': {'max_voltage': 25.0, 'max_current': 4.0, 'max_power': 55.0}},
        })
        self.assertEqual(sup.cfg.max_power, 55.0)
        self.assertEqual(sup.cfg.pid_max_power, 55.0)
        self.assertEqual(sup.pid.settings.max_power, 55.0)
        self.assertEqual(sup.pid.controller.settings.max_power, 55.0)
        self.assertLessEqual(sup.pid.controller.output, 55.0)
        self.assertTrue(any(k == 'drive_limits_result' and 'limits' in v for k, v in events))

        # Lowering max_power to <= pid_min_power (10 W) is rejected.
        events.clear()
        sup.change_drive_limits({
            'token': 123.0,
            'limits': {'max_voltage': 25.0, 'max_current': 4.0, 'max_power': 10.0},
        })
        self.assertIsNone(sup.pending_drive_limits)
        self.assertTrue(any(k == 'drive_limits_result' and 'error' in v for k, v in events))

    def test_pid_control_configure_forces_synced_max_power(self):
        cfg = _cfg()
        events = []
        owner = SimpleNamespace(
            cfg=cfg,
            performance=None,
            program=None,
            drive_profile=None,
            emit=lambda kind, value: events.append((kind, value)),
            logger=SimpleNamespace(log=lambda text: None),
        )
        pid = PIDControl(owner)
        pid.configure({
            'target_k': 200.0,
            'kp': 0.8,
            'ki': 0.0,
            'kd': 0.0,
            'min_power': 10.0,
            'max_power': 42.0,
            'derivative_filter_s': 5.0,
        })
        self.assertEqual(pid.settings.max_power, 55.0)
        self.assertEqual(events[-1][1]['settings']['max_power'], 55.0)

    def test_lagged_voltage_ramp_never_overshoots_max_power_opp(self):
        cfg = _cfg(
            max_voltage=25.0,
            max_power=65.0,
            pid_min_power=10.0,
            pid_max_power=65.0,
            pid_power_slew_v_s=1.0,
            pid_power_tolerance_rel=0.02,
            pid_power_timeout=60.0,
            interval=0.5,
        )
        ctrl = DriveController(cfg, pid_tracking=True)
        v_set = 20.84
        v_meas = 20.28
        ctrl.voltage = v_set
        g_eff = 0.140
        step = Step(0.0, 'power', 65.0)
        max_seen_power = 0.0
        for i in range(1, 35):
            # Simulate lagged IT-M7722 output voltage slewing behind setpoint.
            v_meas += min(0.28, max(-0.5, v_set - v_meas))
            p_meas = g_eff * (v_meas ** 2)
            max_seen_power = max(max_seen_power, p_meas)
            out = ctrl.update(step, p_meas, 0.5, i * 0.5, measured_at=i * 0.5, measured_voltage=v_meas)
            if out is not None:
                v_set = out
        self.assertLess(max_seen_power, 65.0)
        self.assertLessEqual(p_meas, 63.8)
        self.assertIsNone(ctrl.outside_since)

    def test_apparent_power_limit_prevents_opp_on_inductive_load(self):
        cfg = _cfg(
            max_voltage=25.0,
            max_power=65.0,
            pid_min_power=10.0,
            pid_max_power=65.0,
            pid_power_slew_v_s=1.0,
            pid_power_tolerance_rel=0.02,
            pid_power_timeout=60.0,
            interval=0.5,
        )
        ctrl = DriveController(cfg, pid_tracking=True)
        v_set = 20.54
        v_meas = 19.98
        ctrl.voltage = v_set
        g_active = 0.135
        pf = 0.95
        p_lag = g_active * (v_meas ** 2)
        step = Step(0.0, 'power', 65.0)
        max_active = 0.0
        max_apparent = 0.0
        for i in range(1, 45):
            v_meas += min(0.28, max(-0.5, v_set - v_meas))
            i_meas = (g_active / pf) * v_meas
            p_true = g_active * (v_meas ** 2)
            p_lag = 0.55 * p_lag + 0.45 * p_true
            max_active = max(max_active, p_true)
            max_apparent = max(max_apparent, v_meas * i_meas)
            out = ctrl.update(
                step, p_lag, 0.5, i * 0.5,
                measured_at=i * 0.5, measured_voltage=v_meas, measured_current=i_meas,
            )
            if out is not None:
                v_set = out
        self.assertLess(max_active, 65.0)
        self.assertLess(max_apparent, 63.5)
        self.assertIsNone(ctrl.outside_since)

    def test_constant_power_equal_max_power_allowed_and_settles_below_limit(self):
        cfg = _cfg(
            max_voltage=25.0,
            max_power=55.0,
            pid_min_power=10.0,
            pid_max_power=55.0,
            power_slew_v_s=0.5,
            power_tolerance_rel=0.05,
            power_timeout=60.0,
            interval=0.5,
        )
        profile_text = (
            '[Drive]\n'
            'format_version = 2\n'
            '[Step 1]\n'
            'trigger = immediate\n'
            'mode = power\n'
            'value = 55\n'
            'heater_action = off\n'
            'stability_mode = none\n'
        )
        from profile.functional import parse_profile
        from session.program import FunctionalProgram
        import configparser
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(profile_text)
        profile = parse_profile(parser)
        profile.validate(cfg)

        ctrl = DriveController(cfg, pid_tracking=False)
        v_set = 18.0
        v_meas = 17.5
        ctrl.voltage = v_set
        g_active = 0.135
        pf = 0.95
        step = Step(0.0, 'power', 55.0)
        max_apparent = 0.0
        for i in range(1, 45):
            v_meas += min(0.22, max(-0.5, v_set - v_meas))
            i_meas = (g_active / pf) * v_meas
            p_meas = g_active * (v_meas ** 2)
            max_apparent = max(max_apparent, v_meas * i_meas)
            v_set = ctrl.update(
                step, p_meas, 0.5, i * 0.5,
                measured_voltage=v_meas, measured_current=i_meas,
            )
        self.assertLess(max_apparent, 55.0)
        self.assertIsNone(ctrl.outside_since)

        owner = SimpleNamespace(
            cfg=cfg,
            shutdown=SimpleNamespace(pending=False),
            pid=SimpleNamespace(active=False),
            clients={'drive': SimpleNamespace(
                failed=False,
                pending={},
                output_on=True,
                measurement={'voltage': v_meas, 'current': i_meas, 'power': p_meas},
            )},
        )
        prog = FunctionalProgram(owner)
        prog.drive_step = step
        self.assertTrue(prog.settled())

    def test_idle_config_updates_stopped_devices_without_disturbing_active_meter(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        cfg = _cfg(
            max_power=65.0,
            pid_min_power=10.0,
            pid_max_power=65.0,
            heater_power=1.0,
            heater_max_power=2.0,
        )
        controls = RunControls(acquisition=True, drive=False, heater=False)
        sup = Supervisor(
            cfg,
            threading.Event(),
            lambda kind, value: None,
            simulation=True,
            output_dir=folder.name,
            controls=controls,
        )
        self.addCleanup(sup.logger.close)
        self.addCleanup(sup.log_file.close)
        # 2700 meter is active; 7722 drive and heater are stopped.
        sup.clients['meter'] = SimpleNamespace(closing=False)

        updated = _cfg(
            max_power=55.0,
            pid_min_power=12.0,
            pid_max_power=55.0,
            heater_power=1.5,
            heater_max_power=3.0,
            reference_channel=101,
            channels=[Channel(101, 0.0, -238.0, 35.0)],
        )
        controls.set_config(updated)
        sup.requests()
        self.assertEqual(sup.cfg.max_power, 55.0)
        self.assertEqual(sup.cfg.pid_max_power, 55.0)
        self.assertEqual(sup.pid.settings.max_power, 55.0)
        self.assertEqual(sup.heater_cfg.max_power, 3.0)
        # Active meter channel config was NOT overwritten while acquiring.
        self.assertEqual(sup.cfg.reference_channel, 103)

        # When drive client is active, idle config reload does not clobber running drive.
        sup.clients['drive'] = SimpleNamespace(closing=False)
        another = _cfg(max_power=48.0, pid_min_power=12.0, pid_max_power=48.0, heater_max_power=4.0)
        controls.set_config(another)
        sup.requests()
        self.assertEqual(sup.cfg.max_power, 55.0)
        self.assertEqual(sup.heater_cfg.max_power, 4.0)

    def test_drive_controller_ramps_down_immediately_even_above_safe_ceiling(self):
        cfg = _cfg(
            max_voltage=25.0,
            max_power=60.0,
            pid_min_power=10.0,
            pid_max_power=60.0,
            pid_power_slew_v_s=1.0,
            pid_power_tolerance_rel=0.02,
            pid_power_timeout=60.0,
            interval=0.5,
        )
        ctrl = DriveController(cfg, pid_tracking=True)
        ctrl.voltage = 18.28
        v_meas = 18.30
        i_meas = 3.165  # apparent = 57.92 VA > safe_ceiling = 57.6
        p_meas = 57.88

        v_out1 = ctrl.update(
            Step(0.0, 'power', 42.5), p_meas, 0.5, 1.0,
            measured_at=1.0, measured_voltage=v_meas, measured_current=i_meas,
        )
        self.assertLess(v_out1, 16.5)

        v_out2 = ctrl.update(
            Step(0.0, 'power', 10.0), p_meas, 0.5, 1.5,
            measured_at=1.5, measured_voltage=v_meas, measured_current=i_meas,
        )
        self.assertLess(v_out2, 10.0)

    def test_drive_controller_step_down_waits_for_lagged_voltage_without_bounce(self):
        cfg = _cfg(
            max_voltage=25.0,
            max_power=60.0,
            pid_min_power=10.0,
            pid_max_power=60.0,
            pid_power_slew_v_s=1.0,
            pid_power_tolerance_rel=0.02,
            pid_power_timeout=60.0,
            interval=0.5,
        )
        ctrl = DriveController(cfg, pid_tracking=True)
        ctrl.voltage = 12.53

        # Target drops from 25 W to 17.3 W: should drop immediately to ~10.39 V.
        v1 = ctrl.update(
            Step(0.0, 'power', 17.3), 25.01, 0.5, 1.0,
            measured_at=1.0, measured_voltage=12.49, measured_current=2.02,
        )
        self.assertAlmostEqual(v1, 12.49 * (17.3 / 25.01) ** 0.5, places=3)

        # Next tick: V_meas is still lagged at 12.49 V while P_meas shows 17.81 W.
        # predicted_down = 17.81 * (v1 / 12.49)^2 <= 17.3 + tol, so voltage must hold v1.
        v2 = ctrl.update(
            Step(0.0, 'power', 17.3), 17.81, 0.5, 1.5,
            measured_at=1.5, measured_voltage=12.49, measured_current=1.64,
        )
        self.assertAlmostEqual(v2, v1, places=6)


if __name__ == '__main__':
    unittest.main()
