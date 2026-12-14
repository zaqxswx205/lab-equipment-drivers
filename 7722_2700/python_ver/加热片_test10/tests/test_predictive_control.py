"""Closed-loop and integration tests for independent MPC and MPC+PI drive modes."""
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import tkinter as tk
import unittest
from unittest.mock import Mock

from core import Channel, Config
from profile.functional import MODES, cell_enabled, parse_profile, rows_from_text, text_from_rows
from profile.predictive_control import TemperatureMPC, TemperatureMPCPI
from profile.thermal_model import ThermalModel
from session.controls import RunControls
from session.pid import PIDControl
from session.program import FunctionalProgram
from temperature_pid import PIDSettings
from ui.profile_editor import ProfileEditor


def simulate_plant(controller_cls, *, start_k: float, target_k: float, min_w: float = 10.0, max_w: float = 60.0,
                   heater_step_at: float | None = None, heater_step_w: float = 1.5, duration_s: float = 600.0):
    """Simulate a 2-node cryocooler + Dewar plant with dead-time and 2.5 s sampling."""
    model = ThermalModel(residual_net=None)
    settings = PIDSettings(target_k=target_k, kp=0.8, ki=0.01, kd=0.0, min_power=min_w, max_power=max_w)

    dt = 0.5
    delay_steps = 12  # 6.0 s dead-time
    tau_act = 3.0
    C_c, C_d = 90.0, 50.0
    G_cd = 2.5
    G_amb, G_d_amb = 0.045, 0.015
    eta = 0.36
    T_amb = 296.0

    T_c = start_k
    T_d = start_k + 1.5
    p_cmd = max_w * 0.9
    p_meas = p_cmd
    p_buf = [p_meas] * 40

    # Pre-warm online model briefly so initial steps mirror real post-voltage-ramp start
    ctrl = None
    temps = []
    handoff_jump = None
    prev_phase = None

    total_steps = int(duration_s / dt)
    for step in range(total_steps):
        t = step * dt
        q_heater = heater_step_w if (heater_step_at is not None and t >= heater_step_at) else 0.0
        if t < 15.0:
            p_cmd = 18.0 + 2.8 * t
        elif ctrl is None:
            ctrl = controller_cls(settings, p_meas, model)

        p_meas += (p_cmd - p_meas) * (dt / tau_act)
        p_buf.append(p_meas)
        p_del = p_buf[-1 - delay_steps]

        dTc = (-eta * p_del + G_amb * (T_amb - T_c) + G_cd * (T_d - T_c) + q_heater) / C_c
        dTd = (G_cd * (T_c - T_d) + G_d_amb * (T_amb - T_d)) / C_d
        T_c += dTc * dt
        T_d += dTd * dt
        model.add_power(t, p_meas)

        if step % 5 == 0:
            model.add_temperature(t, T_c)
            if ctrl is not None:
                prev_out = ctrl.output
                p_cmd = ctrl.update(T_c, t)
                if getattr(ctrl, 'phase', None) == 'pi' and prev_phase == 'mpc':
                    handoff_jump = abs(p_cmd - prev_out)
                prev_phase = getattr(ctrl, 'phase', None)
            temps.append((t, T_c))

    return ctrl, temps, handoff_jump


class PredictiveControlTests(unittest.TestCase):
    def test_mpc_cooldown_allows_small_undershoot_and_rejects_heater_step(self):
        for start_k, target_k, heater_at, dur in ((240.0, 200.0, 580.0, 840.0), (130.0, 100.0, 620.0, 880.0)):
            with self.subTest(target_k=target_k):
                ctrl, temps, _ = simulate_plant(
                    TemperatureMPC, start_k=start_k, target_k=target_k,
                    heater_step_at=heater_at, heater_step_w=1.5, duration_s=dur,
                )
                pre_heater = [k for t, k in temps if t < heater_at]
                settled_pre = [k for t, k in temps if heater_at - 60.0 <= t < heater_at]
                settled_post = [k for t, k in temps if t >= dur - 60.0]
                min_k = min(pre_heater)
                self.assertGreater(min_k, target_k - 0.85, f'excessive undershoot: {min_k}')
                self.assertLess(max(abs(k - target_k) for k in settled_pre), 0.25)
                self.assertLess(max(abs(k - target_k) for k in settled_post), 0.25)
                self.assertEqual(ctrl.control_mode, 'mpc')

    def test_mpc_pi_bumpless_handoff_and_fine_settling(self):
        ctrl, temps, handoff_jump = simulate_plant(
            TemperatureMPCPI, start_k=240.0, target_k=200.0,
            heater_step_at=600.0, heater_step_w=1.5, duration_s=880.0,
        )
        self.assertEqual(ctrl.phase, 'pi')
        self.assertIsNotNone(ctrl.pi_gains)
        self.assertTrue(ctrl.pi_gains[3])  # gains derived from online thermal model
        self.assertIsNotNone(handoff_jump)
        self.assertLess(handoff_jump, 0.5)

        pre_heater = [k for t, k in temps if t < 600.0]
        settled_pre = [k for t, k in temps if 540.0 <= t < 600.0]
        settled_post = [k for t, k in temps if t >= 820.0]
        self.assertGreater(min(pre_heater), 200.0 - 0.85)
        self.assertLess(max(abs(k - 200.0) for k in settled_pre), 0.20)
        self.assertLess(max(abs(k - 200.0) for k in settled_post), 0.15)

        # Large setpoint jump returns controller smoothly to MPC approach
        ctrl.retune(PIDSettings(target_k=190.0, kp=0.8, ki=0.01, kd=0.0, min_power=10.0, max_power=60.0))
        self.assertEqual(ctrl.phase, 'mpc')

    def test_functional_profile_validation_roundtrip_and_editor_rendering(self):
        cfg = Config(
            power_port='COM6', heater_port='COM5', meter_port='COM4',
            heater_control='power', max_power=65.0, heater_max_power=5.0,
            pid_min_power=10.0, pid_max_power=60.0, reference_channel=103,
            channels=[Channel(103, name='冷头', min_temperature=-235.0, max_temperature=35.0)],
        )
        self.assertIn('mpc', MODES)
        self.assertIn('mpc_pi', MODES)

        rows = [
            dict(trigger='time', seconds='0', temperature='', mode='voltage', value='10',
                 heater_action='keep', heater_w='', stability_mode='none', test_target_k='',
                 temperature_tolerance_k='.1', duration_s='300', window_s='300', peak_to_peak_k='.1',
                 simc_window_s='120', simc_base_w='', simc_floor_k=''),
            dict(trigger='time', seconds='15', temperature='', mode='mpc', value='',
                 heater_action='power', heater_w='1.5', stability_mode='peak_to_peak', test_target_k='200',
                 temperature_tolerance_k='.3', duration_s='600', window_s='300', peak_to_peak_k='.1',
                 simc_window_s='120', simc_base_w='', simc_floor_k=''),
            dict(trigger='completed', seconds='0', temperature='', mode='keep', value='',
                 heater_action='power', heater_w='2.5', stability_mode='peak_to_peak', test_target_k='',
                 temperature_tolerance_k='.3', duration_s='600', window_s='300', peak_to_peak_k='.1',
                 simc_window_s='120', simc_base_w='', simc_floor_k=''),
            dict(trigger='completed', seconds='0', temperature='', mode='mpc_pi', value='',
                 heater_action='keep', heater_w='', stability_mode='duration', test_target_k='180',
                 temperature_tolerance_k='.2', duration_s='300', window_s='300', peak_to_peak_k='.1',
                 simc_window_s='120', simc_base_w='', simc_floor_k=''),
        ]
        self.assertFalse(cell_enabled(rows[1], 'value'))
        self.assertTrue(cell_enabled(rows[1], 'test_target_k'))

        ini_text = text_from_rows(rows)
        reparsed = rows_from_text(ini_text)
        self.assertEqual([r['mode'] for r in reparsed], ['voltage', 'mpc', 'keep', 'mpc_pi'])
        self.assertEqual(reparsed[1]['test_target_k'], '200')
        self.assertEqual(reparsed[1]['heater_w'], '1.5')

        import configparser
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(ini_text)
        profile = parse_profile(parser)
        self.assertTrue(profile.requires_pid)
        self.assertTrue(profile.requires_temperature)
        profile.validate(cfg)

        root = tk.Tk()
        root.withdraw()
        try:
            editor = ProfileEditor(root, ini_text)
            vals_keep = editor.table.item('2', 'values')
            self.assertEqual(vals_keep[9], '沿用控温')
        finally:
            root.destroy()

    def test_program_and_pid_control_integrate_mpc_and_mpc_pi_from_low_power(self):
        self.exercise_hold('mpc_pi')

    def test_neural_and_matched_pi_record_real_control_terms(self):
        for mode in ('fine_pi', 'neural_pi'):
            with self.subTest(mode=mode):
                self.exercise_hold(mode)

    def exercise_hold(self, mode):
        cfg = Config(
            power_port='COM6', heater_port='COM5', meter_port='COM4',
            heater_control='power', max_power=65.0, heater_max_power=5.0,
            pid_min_power=10.0, pid_max_power=60.0, reference_channel=103,
            channels=[Channel(103, name='冷头', min_temperature=-235.0, max_temperature=35.0)],
        )
        rows = [
            dict(trigger='immediate', seconds='0', temperature='', mode='voltage', value='10',
                 heater_action='keep', heater_w='', stability_mode='none', test_target_k='',
                 temperature_tolerance_k='.1', duration_s='300', window_s='300', peak_to_peak_k='.1',
                 simc_window_s='120', simc_base_w='', simc_floor_k=''),
            dict(trigger='immediate', seconds='0', temperature='', mode=mode, value='',
                 heater_action='power', heater_w='1.0', stability_mode='manual', test_target_k='200',
                 temperature_tolerance_k='.3', duration_s='300', window_s='300', peak_to_peak_k='.1',
                 simc_window_s='120', simc_base_w='', simc_floor_k=''),
            dict(trigger='completed', seconds='0', temperature='', mode='keep', value='',
                 heater_action='power', heater_w='2.0', stability_mode='manual', test_target_k='',
                 temperature_tolerance_k='.3', duration_s='300', window_s='300', peak_to_peak_k='.1',
                 simc_window_s='120', simc_base_w='', simc_floor_k=''),
        ]
        import configparser
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(text_from_rows(rows))
        profile = parse_profile(parser)
        profile.validate(cfg)

        with TemporaryDirectory() as tmp:
            controls = RunControls(acquisition=True, drive=True, heater=False)
            now_box = [100.0]
            drive_client = SimpleNamespace(
                ready=True, failed=False, closing=False, output_on=True, off_confirmed=False,
                pending={}, setting=10.0, measurement={'power': 3.5, 'voltage': 10.0},
                measurement_at=100.0,
            )
            heater_client = SimpleNamespace(
                ready=True, failed=False, closing=False, output_on=True, off_confirmed=False,
                pending={}, measurement={'power': 1.0}, measurement_at=100.0,
            )
            sample = (cfg.channels[0], 100.0, 210.0 - 273.15, datetime.now(), 100.0)
            owner = SimpleNamespace(
                cfg=cfg,
                controls=controls,
                stop=threading.Event(),
                exit_requested=False,
                simulation=True,
                output_dir=Path(tmp),
                drive_profile=profile,
                drive_started_at=100.0,
                drive_epoch=100.0,
                performance=None,
                performance_heater_w=None,
                sequencer=SimpleNamespace(index=0, completed_pid_stages=set()),
                shutdown=SimpleNamespace(pending=False, request=Mock()),
                rollback=SimpleNamespace(pending=False),
                faults={},
                measurement_errors={},
                clients={'drive': drive_client, 'heater': heater_client},
                last_round=[sample],
                thermal_model=ThermalModel(residual_net=None),
                logger=SimpleNamespace(log=Mock()),
                emit=Mock(),
                now=lambda: now_box[0],
                fault=Mock(),
            )
            owner.pid = PIDControl(owner)
            owner.program = FunctionalProgram(owner)

            # Row 0: voltage 10 V
            owner.program.enter(0)
            owner.program.applied = owner.program.done = True
            # Row 1: the selected mode takes over even when measured power (3.5 W) < pid_min_power (10 W)
            owner.program.enter(1)
            self.assertTrue(owner.pid.active)
            self.assertEqual(owner.pid.control_mode, mode)
            snap = owner.pid.snapshot()
            self.assertEqual(snap['control_mode'], mode)
            self.assertEqual(snap['phase'], 'MPC接近')
            self.assertGreaterEqual(owner.pid.step().value, 10.0)

            if mode != 'mpc_pi':
                import csv
                import math
                for i in range(120):
                    now_box[0] += 2.65
                    temp = 200. if i < 5 else 200. + .033*math.sin(i*.78)
                    batch = [(cfg.channels[0],100.,temp-273.15,datetime.now(),now_box[0])]
                    owner.program.record_test(batch)
                    owner.pid.update(batch)
                self.assertEqual(owner.controller.fine_tolerance_rel, .003)
                with next(Path(tmp).glob('*functional_detail.csv')).open(encoding='utf-8-sig') as f:
                    logs = list(csv.DictReader(f))
                last = logs[-1]
                self.assertEqual(last['control_mode'],mode)
                self.assertEqual(last['nn_gate_passed'],'True')
                self.assertAlmostEqual(float(last['period_s']), 2.65*2*math.pi/.78, delta=.2)
                self.assertLess(float(last['combined_rmse_K']), .01)
                self.assertGreater(float(last['max_abs_error_mK']), 30.)
                self.assertGreater(int(last['outside_10mK']), 0)
                self.assertAlmostEqual(float(last['hold_peak_to_peak_mK']), 66., delta=.2)
                owner.program.summarize('manual_complete')
                with next(Path(tmp).glob('*functional_summary.csv')).open(encoding='utf-8-sig') as f:
                    summary = list(csv.DictReader(f))[-1]
                self.assertEqual(summary['hold_peak_to_peak_mK'], last['hold_peak_to_peak_mK'])
                self.assertEqual(summary['hold_count'], last['hold_count'])
                self.assertAlmostEqual(float(last['pi_base_W'])+float(last['nn_trim_W']),
                                       float(last['pid_target_W']))
                self.assertEqual(any(float(r['nn_trim_W'] or 0) for r in logs), mode=='neural_pi')

            # Row 2: adjacent keep + heater_w inherits target and keeps controller active
            ctrl_before = owner.pid.controller
            owner.program.enter(2)
            self.assertIs(owner.pid.controller, ctrl_before)
            self.assertEqual(owner.program.target, 200.0)
            self.assertEqual(owner.program.heater_target, 2.0)
            owner.program.close()

    def test_thermal_model_retains_fit_during_calm_steady_state(self):
        import math
        model = ThermalModel(residual_net=None)
        temp = 115.0
        p_buf = [55.0] * 16
        # Phase 1: excite with power step (55 W -> 25 W) over 120 s.
        for step in range(240):
            t = step * 0.5
            p = 55.0 if t < 40.0 else 25.0
            p_buf.append(p)
            p_del = p_buf[-9]  # 4 s delay
            temp += -0.004 * (p_del - 24.5) * 0.5
            model.add_power(t, p)
            if step % 5 == 0:
                model.add_temperature(t, temp)
        initial_fit = model.fit()
        self.assertIsNotNone(initial_fit)

        # Phase 2: 300 s of calm steady state (+/-0.2 W) where excitation variance drops below 1.5 W.
        for step in range(240, 840):
            t = step * 0.5
            p = 24.5 + 0.2 * math.sin(t * 0.2)
            p_buf.append(p)
            p_del = p_buf[-9]
            temp += -0.004 * (p_del - 24.5) * 0.5
            model.add_power(t, p)
            if step % 5 == 0:
                model.add_temperature(t, temp)
                fit = model.fit()
                self.assertIsNotNone(fit)
                self.assertTrue(-0.0065 <= fit.slope_gain <= -0.002)
                self.assertLess(abs(fit.equilibrium_w - 24.5), 1.0)

    def test_mpc_steady_state_no_false_braking_and_low_ripple(self):
        import math
        import statistics
        from profile.controller import DriveController
        from profile.model import Step

        cfg = Config(
            max_voltage=25.0,
            max_current=5.0,
            max_power=60.0,
            pid_min_power=10.0,
            pid_max_power=60.0,
            pid_power_slew_v_s=1.0,
            pid_power_tolerance_rel=0.02,
            pid_power_timeout=60.0,
            interval=0.5,
            reference_channel=103,
            channels=[Channel(103, name='冷头', min_temperature=-235.0, max_temperature=35.0)],
        )
        settings = PIDSettings(target_k=100.0, kp=0.8, ki=0.0, kd=0.0, min_power=10.0, max_power=60.0)
        model = ThermalModel(residual_net='auto')
        ctrl = TemperatureMPC(settings, 57.6, model)
        dc = DriveController(cfg, pid_tracking=True)
        dc.voltage = v_set = v_actual = 18.6

        dt = 0.5
        T_c, T_d = 125.0, 126.0
        C_c, C_d, G_cd, eta, T_amb = 75.0, 35.0, 3.5, 0.365, 296.0
        G_amb = 8.95 / 196.0
        p_buf = [57.6] * 30
        delay_steps = 8
        v_meas_hist = [18.6] * 10
        p_meas_hist = [57.6] * 10
        G_elec = 0.172
        p_cmd = 60.0
        log = []

        for step_i in range(1800):  # 900 s = 15 min
            t = step_i * dt
            v_actual += (v_set - v_actual) * (dt / 0.8)
            p_actual = v_actual * v_actual * G_elec
            v_meas_hist.append(v_actual)
            p_meas_hist.append(p_actual)
            v_m, p_m = v_meas_hist[-2], p_meas_hist[-3]
            i_m = p_m / max(v_m, 0.1) / 0.99

            p_buf.append(p_actual)
            p_del = p_buf[-1 - delay_steps]
            eff_cool = eta * p_del if p_del >= 12.0 else eta * max(0.0, p_del - 0.5 * (12.0 - p_del))
            T_c += (-eff_cool + G_amb * (T_amb - T_c) + G_cd * (T_d - T_c)) / C_c * dt
            T_d += (G_cd * (T_c - T_d)) / C_d * dt
            model.add_power(t, p_m)

            v_new = dc.update(
                Step(0.0, 'power', p_cmd), p_m, dt, t,
                measured_at=t, measured_voltage=v_m, measured_current=i_m,
            )
            if v_new is not None:
                v_set = v_new

            if step_i % 5 == 0:
                t_meas = T_c + 0.008 * math.sin(t * 0.41)
                model.add_temperature(t, t_meas)
                p_cmd = ctrl.update(t_meas, t)
                log.append((t, t_meas, p_cmd))

        after_settle = [p for t, _, p in log if t >= 350.0]
        steady_temps = [tk for t, tk, _ in log if t >= 400.0]
        self.assertGreater(min(after_settle), 18.0)
        self.assertLess(max(steady_temps) - min(steady_temps), 0.25)
        self.assertLess(statistics.stdev(steady_temps), 0.08)
