"""Offline checks for the two matched 100 K presets and the test-only controls."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app import App, BASE
from drive_profile import load_profile
from stability import HoldWindow


class NoLoadTests(TestCase):
    def test_raw_window_counts_excursions_and_resets_on_gap(self):
        window = HoldWindow()
        window.update(0., -.010001)
        for i in range(1, 201):
            result = window.update(i*3., .010)
        span, worst, outside, count = result
        self.assertEqual((span, outside, count), (600., 1, 201))
        self.assertAlmostEqual(worst, 10.001)
        self.assertEqual(window.update(603., 0.), (600., 10., 0, 201))
        self.assertEqual(window.update(607., .02), (0., 20., 1, 1))

    def test_no_load_ui(self):
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home/'config.ini').write_bytes((BASE/'config.ini').read_bytes())
            with patch('ui.app.BASE', home):
                app = App(start_camera=False, start_mqtt=False, no_load_home=home)
            self.addCleanup(app.destroy)
            app.withdraw()
            self.assertEqual(app.outlet_path, home/'mqtt_outlet.json')
            self.assertEqual(app.path.name, 'config_no_load.ini')
            self.assertEqual(str(app.run_profile_button['state']), 'normal')
            self.assertEqual(str(app.heater_button['state']), 'disabled')
            self.assertEqual(len(app.profile_table.get_children()), 4)
            cfg = app.collect()
            self.assertFalse(cfg.heater_enabled or cfg.heater_temperature_enabled)
            self.assertEqual(cfg.heater_power, 0.)
            self.assertEqual(Path(cfg.profile_file).name, 'AI_100K_0W.ini')
            profiles = []
            for name, mode in [('AI', 'neural_pi'), ('PI', 'fine_pi')]:
                plan = load_profile(BASE/f'{name}_100K_0W.ini', cfg)
                rows = [s.actions.copy() for s in plan.steps]
                self.assertTrue(all(r['heater_action'] != 'power' for r in rows))
                self.assertEqual(rows[-1].pop('mode'), mode)
                self.assertEqual(float(rows[-1]['test_target_k']), 100.)
                self.assertEqual(float(rows[-1]['temperature_tolerance_k']), .01)
                profiles.append(rows)
            self.assertEqual(*profiles)
            with patch.object(app, 'ensure_meter_port') as meter:
                app.start_part('heater')
                app.start_part('drive')
                meter.assert_not_called()
                self.assertIsNone(app.worker)
