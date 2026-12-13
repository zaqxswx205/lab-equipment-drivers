"""Accelerated SIMC regression cases; no instrument or GUI access."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from model.config import Config
from profile.thermal_model import ThermalModel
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

    def test_field_like_steep_cooldown_brakes_without_deep_undershoot(self):
        trial = self.trial(54.716)
        temperature = 213.72
        p_actual = pd = 54.716
        tmin = temperature
        fit = None
        for step in range(4500):
            now = round(step * 0.2, 3)
            self.clock = now
            target = trial.target
            p_actual = min(target, p_actual + 0.5) if p_actual < target else max(target, p_actual - 1.0)
            pd += (p_actual - pd) * 0.2 / 6.0
            p_eq = 17.4 + 0.72 * (temperature - 200.)
            temperature += -0.0135 * (pd - p_eq) * 0.2
            tmin = min(tmin, temperature)
            if step % 3 == 0:
                trial.measurement(now, p_actual)
            reference = (None, 0., temperature - 273.15, None, now) if step % 13 == 0 else None
            fit = trial.tick(reference)
            if fit:
                break
        self.assertIsNotNone(fit)
        self.assertGreater(tmin, 195.5)
        self.assertGreater(fit.kp, 0.)
        self.assertGreater(fit.ki, 0.)

    def test_thermal_model_identifies_and_distinguishes_power_cut(self):
        model = ThermalModel()
        temp = 214.0
        pd = 55.0
        for step in range(300):
            t = step * 0.5
            p = 55.0 if t < 40 else (30.0 if t < 80 else 25.0)
            pd += (p - pd) * 0.5 / 4.0
            temp += -0.010 * (pd - 18.0) * 0.5
            model.add_power(t, p)
            if step % 5 == 0:
                model.add_temperature(t, temp)
        hold_fc = model.predict(horizon_s=30., step_s=3., future_power=25.0, target_k=200.0)
        cut_fc = model.predict(horizon_s=30., step_s=3., future_power=15.0, target_k=200.0)
        self.assertIsNotNone(hold_fc)
        self.assertTrue(hold_fc.identified)
        self.assertLess(hold_fc.fit.slope_gain, 0.)
        self.assertGreater(cut_fc.min_temp_k, hold_fc.min_temp_k + 0.5)

    def test_residual_nn_plugs_into_thermal_model_and_sim_to_real_pipeline(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from profile.residual_nn import DEFAULT_WEIGHTS_PATH, ResidualThermalNet
        from profile.sim_to_real import build_residual_dataset, simulate_cryocooler_run

        self.assertTrue(DEFAULT_WEIGHTS_PATH.exists())
        loaded = ResidualThermalNet.load()
        self.assertIsNotNone(loaded)

        # Verify ThermalModel auto-loads residual weights and labels hybrid forecast
        model = ThermalModel()
        self.assertIsNotNone(model.residual_net)
        trace = simulate_cryocooler_run(seed=7, duration_s=180.)
        p_idx = 0
        for t, k in trace.temperature:
            while p_idx < len(trace.power) and trace.power[p_idx][0] <= t:
                model.add_power(*trace.power[p_idx])
                p_idx += 1
            model.add_temperature(t, k)
        fc = model.predict(horizon_s=30., step_s=3.)
        self.assertIsNotNone(fc)
        self.assertIn('残差NN', fc.label)

        # Verify dataset extraction & save/load roundtrip
        X, Y_res, Y_phys = build_residual_dataset([trace])
        self.assertGreater(len(X), 10)
        self.assertEqual(X.shape[1], 18)
        self.assertEqual(Y_res.shape[1], 10)
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / 'weights.json'
            net = ResidualThermalNet(hidden_dim=8, seed=1)
            net.fit(X, Y_res, epochs=5, batch_size=16)
            net.save(out)
            restored = ResidualThermalNet.load(out)
            self.assertIsNotNone(restored)
            self.assertEqual(restored.predict_residuals(X[0]).shape, (10,))


