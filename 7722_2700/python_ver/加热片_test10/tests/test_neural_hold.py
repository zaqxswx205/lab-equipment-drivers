"""Causal forecast, actuator isolation, fallback and reproducible offline A/B."""
import math
import unittest
from dataclasses import replace
from unittest.mock import patch

import numpy as np

from evaluate_neural_hold import simulate
from model.config import Config
from profile.controller import DriveController
from profile.functional import MODES, default_row, rows_from_text, text_from_rows, validate
from profile.model import Step
from profile.neural_hold import NeuralHoldPI, RippleNet
from profile.predictive_control import TemperatureMPCPI
from temperature_pid import PIDSettings


SETTINGS = PIDSettings(target_k=100., kp=6.45, ki=.15, min_power=10., max_power=60.)


def ripple(i):
    return 100. + .033*math.sin(2*math.pi*i*2.65/21.65)


class NeuralHoldTests(unittest.TestCase):
    def test_forecast_is_scored_before_label_is_trained(self):
        net = RippleNet()
        for i in range(120):
            net.observe(ripple(i))
            self.assertEqual(len(net.training), min(96, max(0, i-10)))
            if i < 30:
                self.assertIsNone(net.prediction)
            if i < 56:
                self.assertFalse(net.enabled)
        self.assertTrue(net.enabled)
        self.assertLess(net.rmse, .25 * net.baseline)
        self.assertLess(abs(net.prediction - (ripple(122)-ripple(119))), .01)

    def test_unpredictable_noise_and_flat_input_disable_compensation(self):
        for seq in [np.full(200,100.),np.random.default_rng(11).normal(100.,.018,200)]:
            ctrl = NeuralHoldPI(SETTINGS,24.)
            for i, value in enumerate(seq):
                ctrl.update(value,i*2.65)
                self.assertFalse(ctrl.net.enabled)
                self.assertEqual(ctrl.trim_w,0.)

    def test_duplicate_missing_and_bad_data(self):
        ctrl = NeuralHoldPI(SETTINGS,24.)
        for i in range(120):
            ctrl.update(ripple(i),i*2.65)
        self.assertTrue(ctrl.net.enabled)
        original = ctrl.output
        self.assertEqual(ctrl.update(88.,119*2.65), original)
        with self.assertRaises(ValueError):
            ctrl.update(float('nan'),120*2.65)
        with patch('numpy.linalg.solve',side_effect=np.linalg.LinAlgError):
            ctrl.update(ripple(120),120*2.65)
        self.assertEqual(ctrl.trim_w,0.)
        self.assertFalse(ctrl.net.enabled)
        ctrl.update(100.,400.)
        self.assertFalse(ctrl.fine)
        self.assertFalse(ctrl.net.pending)
        ctrl.update(101.,402.65)
        self.assertFalse(ctrl.fine)

    def test_two_modes_use_same_handoff_and_only_neural_mode_corrects(self):
        for mode in ('fine_pi','neural_pi'):
            ctrl = TemperatureMPCPI(SETTINGS,24.,None,control_mode=mode)
            for i in range(3):
                self.assertEqual(ctrl.update(100.,2.65*i),24.)
            self.assertIsInstance(ctrl.pi,NeuralHoldPI)
            trims = []
            for i in range(3,130):
                output = ctrl.update(ripple(i),2.65*i)
                self.assertAlmostEqual(output,ctrl.pi.base_w+ctrl.pi.trim_w)
                self.assertLessEqual(abs(ctrl.pi.trim_w),.250001)
                trims.append(ctrl.pi.trim_w)
            self.assertTrue(ctrl.pi.net.enabled)
            self.assertEqual(any(trims),mode=='neural_pi')
            ctrl.retune(replace(SETTINGS,max_power=21.))
            self.assertLessEqual(ctrl.output,21.)
            self.assertFalse(ctrl.pi.net.enabled)
            ctrl.update(106.,2.65*130)
            self.assertIsNone(ctrl.pi)
            self.assertEqual(ctrl.phase,'mpc')

    def test_optional_fine_adjustment_preserves_original_fault_threshold(self):
        cfg = Config(max_power=60.,max_voltage=25.,pid_power_tolerance_rel=.02)
        drive = DriveController(cfg,pid_tracking=True)
        drive.voltage = 12.
        step = Step(0,'power',24.)
        self.assertEqual(drive.update(step,23.8,.5,1.),12.)
        drive.fine_tolerance_rel = .003
        self.assertGreater(drive.update(step,23.8,.5,2.),12.)
        drive.update(step,23.8,.5,100.)
        self.assertIsNone(drive.outside_since)
        drive.update(step,22.,.5,102.)
        with self.assertRaises(RuntimeError):
            drive.update(step,22.,.5,102.+cfg.pid_power_timeout+1)

    def test_offline_sinusoidal_plant_with_paired_commands(self):
        t = np.arange(-420.,0.,2.65)
        data = (t,100.+.033*np.sin(2*np.pi*t/21.65),np.full_like(t,24.),100.,np.full_like(t,24.))
        a,base = simulate(data,False)
        b,active = simulate(data,True)
        self.assertFalse(base.any())
        self.assertTrue(active.any())
        self.assertLess(np.std(b[t>=-240]), np.std(a[t>=-240]))

    def test_roundtrip_and_control_requirements(self):
        cfg = Config(max_power=60.,pid_max_power=60.)
        for mode in ('neural_pi','fine_pi'):
            rows = [dict(default_row(),mode='power',value='24'),
                    dict(default_row(),mode=mode,test_target_k='100',stability_mode='manual',
                         temperature_tolerance_k='.05')]
            parsed = rows_from_text(text_from_rows(rows))
            self.assertIn(mode,MODES)
            self.assertEqual(parsed[1]['mode'],mode)
            validate(parsed,cfg)
            with self.assertRaisesRegex(ValueError,'非零'):
                validate(parsed[1:],cfg)
