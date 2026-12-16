"""Offline checks for the two matched 100 K presets and the test-only controls."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app import App
from ui.constants import BASE
from drive_profile import load_profile
from stability import HoldWindow


class NoLoadTests(TestCase):
    def test_peak_to_peak_ignores_offset_and_includes_unqualified_readings(self):
        window = HoldWindow()
        window.update(0., 100.45, 100.)
        for i in range(1, 201):
            result = window.update(i*3., 100.55, 100.)
        self.assertEqual((result.hold_span_s, result.hold_count, result.outside_10mK), (600., 201, 201))
        self.assertAlmostEqual(result.hold_peak_to_peak_mK, 100.)
        self.assertAlmostEqual(result.max_abs_error_mK, 550.)
        self.assertEqual(window.update(600.2, 100.55, 100.).hold_peak_to_peak_mK, 0.)
        self.assertEqual(window.update(604., 100., 100.).hold_count, 1)
        self.assertEqual(window.stats.hold_span_s, 0.)

    def test_no_load_ui(self):
        with TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home/'config.ini').write_bytes((BASE/'config.ini').read_bytes())
            with patch('ui.app.BASE', home):
                app = App(start_camera=False, start_mqtt=False, no_load_test=True)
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
