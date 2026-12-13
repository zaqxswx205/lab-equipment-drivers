"""Read-only identification when a session device worker does not own the port."""
import threading

from communication.discovery import bounded_call


def probe_identity(port, baud, expected, emit, *, key='power_port', flow='none'):
    def run():
        try:
            profile = dict(baud=baud, bits=8, parity='N', stop=1, flow=flow)
            result = bounded_call('probe', dict(port=port, profiles=[profile]), 5, threading.Event())
            if not result['ok']:
                raise RuntimeError(result['error'])
            _, model, identity, _ = result['value']
            if model == '未识别':
                emit('', identity)
                return
            required = '采集设备' if key == 'meter_port' else '7722电源'
            if model != required or (expected and identity != expected):
                emit(identity, required + '身份未确认：' + identity)
                return
            emit(identity, '')
        except Exception as exc:
            emit('', str(exc))

    thread = threading.Thread(target=run, name='outlet-identity', daemon=True)
    thread.start()
    return thread
