"""Exercise idle serial checks on the actual Tk form, with no instrument I/O."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app import App, BASE
from core import load_config


class IdleCheckTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        (home/'config.ini').write_bytes((BASE/'config.ini').read_bytes())
        with patch('ui.app.BASE', home):
            self.ui = App(start_camera=False, start_mqtt=False, no_load_home=home, multirate=True)
        app = self.ui
        self.addCleanup(app.destroy)
        app.withdraw()
        app.bindings = {'ABC123': dict(port='COM6', baud=9600, identity='expected', key='power_port')}
        app.outlet_states = {'ABC123': 1}
        self.probe = self.enterContext(patch('ui.outlet.probe_identity'))
        self.meter = self.enterContext(patch.object(app, 'ensure_meter_port'))
        self.confirm = self.enterContext(patch('ui.actions.confirm_parameters', return_value=False))
        self.thread = self.enterContext(patch('ui.actions.threading.Thread'))
        app.retry_outlet_probe()
        self.probe.assert_called_once()
        app.refresh_run_buttons()

    def finish(self, identity='expected', error=''):
        self.probe.call_args.args[3](identity, error)
        kind, value = self.ui.events.get_nowait()
        self.assertEqual(kind, 'outlet_idle_check')
        self.ui.outlet_event(kind, value)
        self.ui.update_idletasks()
        self.assertFalse(self.ui.scanning)
        self.assertIsNone(self.ui.idle_check)

    def test_edit_and_save_snapshot_without_flicker(self):
        app = self.ui
        app.channel_combo.set('103')
        for widget in (app.data_directory_entry, app.choose_data_directory_button,
                       app.run_profile_button, app.cold_head_combo, app.scan_button,
                       app.acquisition_button, *app.rate_entries.values()):
            self.assertFalse(widget.instate(['disabled']))
        app.variables['slow_interval_s'][0].set('2.7')
        app.save()
        app.variables['slow_interval_s'][0].set('2.9')
        app.save()
        app.variables['slow_interval_s'][0].set('3.1')
        self.assertFalse(app.path.exists())
        self.finish()
        self.assertEqual(load_config(app.path).slow_interval_s, 2.9)
        self.assertEqual(app.variables['slow_interval_s'][0].get(), '3.1')
        self.thread.assert_not_called()

    def test_acquisition_waits_and_uses_latest_edits_once(self):
        app = self.ui
        app.acquisition_button.invoke()
        app.variables['slow_interval_s'][0].set('2.6')
        app.variables['data_directory'][0].set(str(app.path.parent))
        app.retry_outlet_probe()
        self.probe.assert_called_once()
        self.thread.assert_not_called()
        self.meter.assert_not_called()
        self.assertFalse(app.path.exists())
        self.finish()
        self.meter.assert_called_once()
        self.thread.return_value.start.assert_called_once()
        self.assertEqual(app.cfg.slow_interval_s, 2.6)
        self.assertEqual(app.cfg.data_directory, str(app.path.parent))
        self.assertTrue(app.acquisition_busy)
        self.assertTrue(app.cold_head_combo.instate(['disabled']))

    def test_profile_still_requires_confirmation(self):
        app = self.ui
        app.run_profile_button.invoke()
        self.assertEqual(app.run_profile_button['text'], '取消等待启动')
        self.confirm.assert_not_called()
        self.finish()
        self.confirm.assert_called_once()
        self.thread.assert_not_called()
        self.assertFalse(app.drive_busy)

    def test_cancel_before_probe_returns(self):
        app = self.ui
        app.acquisition_button.invoke()
        app.acquisition_button.invoke()
        self.finish()
        self.meter.assert_not_called()
        self.thread.assert_not_called()

    def test_failed_check_cancels_start_but_keeps_explicit_save(self):
        app = self.ui
        app.save()
        app.run_profile_button.invoke()
        self.finish('', 'timeout')
        self.assertTrue(app.path.exists())
        self.assertIn('已取消启动', app.status.get())
        self.confirm.assert_not_called()
        self.thread.assert_not_called()

    def test_assignment_change_blocks_deferred_start(self):
        app = self.ui
        app.run_profile_button.invoke()
        app.variables['power_port'][0].set('COM9')
        self.finish()
        self.confirm.assert_not_called()
        self.thread.assert_not_called()

    def test_closing_only_finishes_an_explicit_save(self):
        app = self.ui
        app.save()
        app.toggle_acquisition()
        app.close()
        self.assertTrue(app.closing)
        self.finish()
        self.assertTrue(app.path.exists())
        self.thread.assert_not_called()

    def test_recovery_cancels_start(self):
        app = self.ui
        app.toggle_profile()
        app.recoveries['ABC123'].busy = True
        self.finish()
        self.confirm.assert_not_called()
        self.assertIn('已取消启动', app.status.get())

    def test_poll_during_confirmation_does_not_claim_the_port(self):
        app = self.ui
        def during_dialog(*args, **kwargs):
            app.recoveries['ABC123'].check_at = 0
            app.retry_outlet_probe()
            self.probe.assert_called_once()
            return False
        self.confirm.side_effect = during_dialog
        app.toggle_profile()
        self.finish()
        self.confirm.assert_called_once()
        self.thread.assert_not_called()

    def test_stop_cancels_queued_operation_and_manual_scan_remains_exclusive(self):
        app = self.ui
        app.toggle_acquisition()
        app.stop()
        self.finish()
        self.thread.assert_not_called()
        app.scanning = True
        app.refresh_run_buttons()
        for widget in (app.data_directory_entry, app.cold_head_combo, app.run_profile_button,
                       app.acquisition_button, app.rate_entries['slow_interval_s']):
            self.assertTrue(widget.instate(['disabled']))
        app.toggle_acquisition()
        self.meter.assert_not_called()

    def test_device_configuration_waits_for_port(self):
        app = self.ui
        app.scan_button.invoke()
        self.assertTrue(app.idle_check.open_devices)
        with patch.object(app, 'scan_devices') as scan:
            self.finish()
            scan.assert_called_once()
