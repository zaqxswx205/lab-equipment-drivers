from queue import Queue
from threading import Event
from unittest import TestCase
from unittest.mock import Mock

from communication.worker import DeviceLoop
from instruments.transport7722 import SimTransport
from model.config import Config
from power7722 import ITech7722
from session.shutdown import Shutdown


class LocalHandoffTests(TestCase):
    def test_normal_stop_releases_remote_only_after_off(self):
        for role in ('drive', 'heater'):
            loop = DeviceLoop(role, Config(), True, Queue(), Event(), Event(), {}, {})
            loop.initialize()
            tp = loop.device.tp
            loop.execute('set', dict(voltage=.1, enabled=True))
            loop.inhibit.set()
            with self.assertRaises(RuntimeError):
                loop.execute('close', {})
            loop.execute('off', {})
            loop.execute('close', {})
            self.assertTrue(tp.closed)
            self.assertFalse(tp.state['remote'])
            self.assertEqual(tp.commands[-3:], ['OUTP:STAT OFF','OUTP:STAT?','SYST:LOC'])
            self.assertTrue(loop.inhibit.is_set())

    def test_no_local_write_on_unknown_on_or_lost_link(self):
        for mode in ('lost', 'unknown', 'on', 'probe'):
            tp = SimTransport()
            power = ITech7722(tp)
            if mode != 'probe':
                power.prepare_run()
            if mode != 'unknown':
                power.output_off_confirmed(delay=0)
            if mode == 'on':
                power.output_on()
            power.close(disconnect=mode=='lost')
            self.assertNotIn('SYST:LOC', tp.commands)

    def test_release_failure_closes_and_reports(self):
        events = Queue()
        loop = DeviceLoop('drive', Config(), True, events, Event(), Event(), {}, {})
        loop.initialize()
        loop.device.tp.write = Mock(side_effect=OSError('link lost'))
        loop.execute('close', {})
        self.assertTrue(loop.halt.is_set())
        self.assertTrue(loop.device.tp.closed)
        self.assertIn('release_warning', [k for k,v in events.queue])

    def test_wait_for_optical_confirmation_without_repeating_acknowledged_off(self):
        owner = Mock(cfg=Config())
        owner.now.return_value = 20.
        owner.recovery.optical.return_value = None
        drive = Mock(serial_off=True,failed=False,closing=False,off_confirmed=False,
                     off_requested_at=18.,measurement={'power':0.},measurement_at=19.)
        owner.clients = {'drive': drive}
        shutdown = Shutdown(owner)
        shutdown.request(drive=True)
        shutdown.tick()
        drive.request.assert_not_called()
        self.assertTrue(shutdown.pending)
        owner.recovery.optical.return_value = {'power':2.}
        shutdown.tick()
        drive.request.assert_called_with('off')
