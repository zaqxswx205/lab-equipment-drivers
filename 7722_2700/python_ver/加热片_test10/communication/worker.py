"""Device operations run only on this thread, including idle communication probes."""
import queue
import time
import threading
from dataclasses import replace

from model.measurements import check_measurements
from communication.multirate import ColdHeadScan, REPEAT_READ_S, SWITCH_READ_S
from power7722 import PowerOutputFault


class DeviceLoop:
    def __init__(self, role, cfg, simulation, events, halt, inhibit, state, options):
        self.role, self.cfg, self.simulation = role, cfg, simulation
        self.events, self.halt, self.inhibit, self.state = events, halt, inhibit, state
        self.options = options
        self.device = None
        self.ready = False
        self.next_sample = self.next_probe = 0.
        self.channels = sorted(cfg.channels, key=lambda c: c.channel != cfg.reference_channel)
        self.index = 0
        self.scan = None
        self.identity = None
        self.output_on = False
        self.drive_protection_fault = False
        self.next_protection_check = 0.
        self.setting = 0.
        self.identity = options.get('expected_identity')
        self.recovery_only = options.get('recover_only', False)

    def check_offline(self):
        from pathlib import Path
        marker = self.options.get('offline_flag')
        if marker and Path(marker).exists():
            raise TimeoutError('测试：设备已断电/离线')

    def mark_disconnected(self):
        self.ready = False
        self.next_probe = time.monotonic()+2.
        if self.role != 'meter':
            self.recovery_only = True
            self.inhibit.set()

    def open_power(self, *, reconnect=False):
        import core

        cfg = self.cfg
        port, baud = ((cfg.heater_port, cfg.heater_baud) if self.role == 'heater' else
                      (cfg.power_port, cfg.power_baud))
        action = '重连' if reconnect else '初始化'
        self.emit('trace', text=f'{self.role} {action}：打开7722串口 {port}（{baud} baud）')
        try:
            transport = core.SimTransport() if self.simulation else core.SerialTransport(port, baud, timeout=cfg.timeout)
        except OSError as exc:
            raise OSError(f'无法打开7722串口 {port}：{exc}') from exc
        self.emit('trace', text=f'{self.role} {action}：7722串口 {port} 已打开')
        self.device = core.ITech7722(transport, log=lambda d,t: self.emit('trace', text=self.role+' '+d+' '+t))
        self.device._inhibited = self.inhibit

    def reconnect(self):
        """Reopen a fresh handle. Power recovery performs queries only, never ON/OFF."""
        self.check_offline()
        simulated_state = (dict(self.device.tp.state) if self.simulation and self.device and
                           self.role != 'meter' else None)
        if self.device:
            if self.role != 'meter':
                self.emit('trace', text=f'{self.role} 重连：关闭旧7722串口句柄')
                self.device.close(disconnect=True)
            else:
                self.device.close()
            self.device = None
        if self.role == 'meter':
            self.initialize()
            self.emit('reconnected', off_confirmed=True)
            return
        self.inhibit.set()
        self.open_power(reconnect=True)
        if simulated_state is not None:
            self.device.tp.state.update(simulated_state)
        actual = self.device.identify().strip()
        model = actual.split(',')
        allowed = ('SIM7722',) if self.simulation else ('IT-M7722','M7722','IT7722','IT-7722')
        if len(model)<2 or model[1].strip().upper() not in allowed:
            raise ValueError('重连设备不是7722')
        if self.identity and actual != self.identity:
            raise ValueError('重连设备身份已变化，拒绝恢复控制；请重新识别设备')
        self.identity = actual
        self.output_on = self.device.read_output_state()
        self.ready = True
        self.emit('reconnected', off_confirmed=not self.output_on, enabled=self.output_on,
                  identity=self.identity)

    def emit(self, kind, **data):
        self.events.put((kind, data))

    def verify_drive_output(self):
        if self.role != 'drive' or self.inhibit.is_set():
            return
        try:
            self.device.verify_output(self.output_on)
        except PowerOutputFault as exc:
            self.drive_protection_fault = True
            self.inhibit.set()
            self.emit('fault', communication=False, message=str(exc))
            raise
        self.next_protection_check = time.monotonic()+1.

    def initialize(self):
        import core
        self.check_offline()
        cfg = self.cfg
        if self.role == 'meter':
            if self.device is None:
                self.device = core.SimMeter(cfg, None) if self.simulation else core.Meter(cfg, lambda t: self.emit('trace', text=t))
            self.device.setup()
            if cfg.multirate:
                self.scan = ColdHeadScan(cfg)
                self.index = 0
        else:
            heater = self.role == 'heater'
            self.open_power()
            self.identity = self.device.identify().strip()
            model = self.identity.split(',')
            allowed = ('SIM7722',) if self.simulation else ('IT-M7722','M7722','IT7722','IT-7722')
            if len(model)<2 or model[1].strip().upper() not in allowed:
                raise ValueError('电源型号不是7722，拒绝输出')
            self.configure_zero_output()
        self.ready = True
        self.emit('ready', off_confirmed=True, identity=self.identity)

    def configure_zero_output(self):
        cfg = self.cfg
        heater = self.role == 'heater'
        self.device.prepare_run()
        self.device.output_off_confirmed(attempts=1, delay=0 if self.simulation else .2)
        self.device.set_function_mode('DC' if heater else 'AC')
        self.device.set_protection_limits(*((cfg.heater_max_voltage,cfg.heater_max_current,cfg.heater_max_power)
                                            if heater else (cfg.max_voltage,cfg.max_current,cfg.max_power)))
        self.device.apply_setting('CV',0,0 if heater else cfg.frequency)
        self.output_on, self.setting = False, 0.

    def execute(self, op, data):
        if op == 'initialize':
            self.initialize()
        elif op == 'set':
            if self.inhibit.is_set() or self.drive_protection_fault:
                raise RuntimeError('设备已锁止，丢弃旧输出指令')
            self.verify_drive_output()
            self.device.set_voltage(data['voltage'])
            if data['enabled'] and not self.output_on:
                self.device.output_on()
            self.output_on, self.setting = data['enabled'], data['voltage']
            self.emit_measurement()
        elif op == 'set_limits' and self.role == 'drive':
            return self.set_drive_limits(data['limits'])
        elif op == 'barrier':
            pass  # Acknowledge only after every earlier I/O operation has finished.
        elif op == 'outlet_identity':
            if not self.ready:
                raise TimeoutError('设备正在重连')
            if self.role == 'meter':
                return self.device.query('*IDN?').strip()
            identity = self.device.identify().strip()
            if identity != self.identity:
                raise ValueError('重启后设备身份与串口进程记录不符')
            return identity
        elif op == 'configure_zero':
            if self.drive_protection_fault or self.device.identify().strip() != self.identity:
                raise ValueError('恢复前身份或保护状态异常')
            self.device.verify_output(False)
            self.configure_zero_output()
        elif op == 'test_release_off' and self.simulation:
            self.options['off_unconfirmed'] = False
        elif op == 'test_trip' and self.simulation and self.role == 'drive':
            self.device.tp.state.update(output=False, protection_mask=data['mask'])
        elif op == 'off':
            if not self.ready:
                self.reconnect()
            if self.options.get('off_unconfirmed'):
                raise TimeoutError('测试：OFF回读无法确认')
            self.device.output_off_confirmed(attempts=1, delay=0 if self.simulation else .2)
            self.output_on, self.setting = False, 0.
        elif op == 'close':
            if self.role != 'meter' and self.output_on:
                raise RuntimeError('输出未确认OFF，拒绝释放设备进程')
            if self.device:
                if self.role == 'meter':
                    self.device.close()
                else:
                    try:
                        self.device.close()
                    except Exception as exc:
                        # The serial handle is already closed in finally. Do not
                        # reconnect or cycle the outlet on a failed local handoff.
                        self.emit('release_warning', message=f'7722 切回面板控制或释放串口失败：{exc}')
            self.halt.set()
        else:
            raise ValueError('未知设备操作：'+op)

    def set_drive_limits(self, limits):
        if self.inhibit.is_set() or self.drive_protection_fault or not self.ready:
            return dict(error='交流驱动目前不能应用上限')
        self.verify_drive_output()
        candidate = replace(self.cfg, **limits)
        candidate.validate()
        if self.output_on:
            if self.setting > candidate.max_voltage:
                return dict(error='新电压上限低于当前设定电压')
            measured = self.device.measure('AC')
            check_measurements(measured, self.cfg)
            try:
                check_measurements(measured, candidate)
            except RuntimeError:
                return dict(error='新上限低于当前实测值，请先降低输出')
        self.verify_drive_output()
        if self.inhibit.is_set():
            return dict(error='交流驱动正在关断')
        self.device.change_protection_limits(limits)
        self.verify_drive_output()
        self.cfg = candidate
        return dict(limits=limits)

    def emit_measurement(self):
        self.check_offline()
        if self.options.get('communication_fault'):
            raise TimeoutError('测试：设备无响应')
        if self.options.get('block_io'):
            time.sleep(float(self.options['block_io']))
        values = self.device.measure('DC' if self.role == 'heater' else 'AC')
        self.verify_drive_output()
        self.emit('measurement', values=values, enabled=self.output_on, setting=self.setting, at=time.monotonic())

    def sample(self):
        self.check_offline()
        from datetime import datetime
        if self.options.get('block_io'):
            time.sleep(float(self.options['block_io']))
        if self.options.get('communication_fault'):
            raise TimeoutError('测试：2700无响应')
        if self.scan:
            previous = self.scan.channel
            started = time.monotonic()
            channel, summary = self.scan.start_read(started)
            if summary:
                self.emit('scan_cycle', **summary)
            if self.simulation:
                # SimMeter has no serial latency. Avoid flooding the event queue.
                if self.halt.wait(REPEAT_READ_S if previous == channel else SWITCH_READ_S):
                    return
        else:
            channel = self.channels[self.index]
        resistance, temperature = self.device.read(channel, self.halt)
        if 'temperature_c' in self.options or self.simulation and self.options.get('temperature_file'):
            from model.pt100 import resistance as to_resistance
            if self.simulation and self.options.get('temperature_file'):
                from pathlib import Path
                temperature=float(Path(self.options['temperature_file']).read_text(encoding='utf-8'))
            else:
                temperature = self.options['temperature_c']
            resistance = to_resistance(temperature, channel.sensor_type, channel.sensor_curve)+channel.lead_ohm
        at = time.monotonic()
        self.emit('sample', channel=channel.channel, resistance=resistance, temperature=temperature,
                  stamp=datetime.now(), at=at, last=(channel.channel == self.cfg.reference_channel
                                                    if self.scan else self.index == len(self.channels)-1))
        if self.scan:
            self.scan.finish_read(at)
            duration = at - started
            decision = self.scan.last_decision
            nominal = REPEAT_READ_S if previous == channel else SWITCH_READ_S
            if decision and (decision['conflict']
                             or decision['reason'] in ('guard_deadline', 'reference_early', 'deadline_conflict')
                             or duration > nominal + .25):
                fmt = lambda v: 'None' if v is None else f'{v:.3f}s'
                self.emit(
                    'trace',
                    text=(f"2700 调度 ch={decision['channel']} reason={decision['reason']} "
                          f"ref_margin={fmt(decision['ref_margin'])} "
                          f"guard_margin={fmt(decision['guard_margin'])} "
                          f"alt_margin={fmt(decision['alt_margin'])} "
                          f"dur={duration:.3f}s conflict={decision['conflict']}"),
                )
        else:
            self.index = (self.index+1)%len(self.channels)

    def run(self, jobs):
        self.state.update(started=time.monotonic(), operation='initialize')
        try:
            self.reconnect() if self.recovery_only else self.initialize()
        except Exception as exc:
            self.mark_disconnected()
            self.emit('fault', communication=isinstance(exc, (OSError, TimeoutError)), message=str(exc))
        finally:
            self.state['started'] = None
        while not self.halt.is_set():
            job = None
            try:
                # A real read already blocks on the meter. Poll commands between
                # reads without inserting an extra delay in continuous mode.
                job = jobs.get(timeout=0 if self.scan and self.ready else .02)
                op = job['op']
                if op in ('set', 'set_limits') and time.monotonic()>job['expires']:
                    raise RuntimeError('输出指令已过期，拒绝执行')
                self.state.update(started=time.monotonic(), operation=op, timed_out=False)
                result = self.execute(op, job['data'])
                self.emit('reply', id=job['id'], op=op, ok=True, result=result)
            except queue.Empty:
                now = time.monotonic()
                try:
                    if not self.ready:
                        if now >= self.next_probe:
                            self.next_probe = now+2.
                            self.state.update(started=now, operation='initialize', timed_out=False)
                            self.reconnect()
                        continue
                    self.state.update(started=now, operation='sample' if self.role=='meter' else 'heartbeat', timed_out=False)
                    if self.role == 'meter':
                        due = now >= self.next_sample
                        next_id = getattr(self, 'next_identity', 0.)
                        in_guard_group = self.scan is not None and self.scan.group_size > 0
                        # Keep identity checks enabled, but avoid inserting *IDN? inside
                        # a guard switching group unless the check is already overdue.
                        id_due = now >= next_id and (not in_guard_group or now - next_id >= self.cfg.heartbeat_interval)
                        if (self.scan or not due) and id_due:
                            if not self.simulation:
                                identity = self.device.query('*IDN?').split(',')
                                if len(identity)<2 or identity[1].strip().upper() not in ('2700','MODEL 2700'):
                                    raise RuntimeError('2700身份回读无效')
                            self.next_identity = time.monotonic()+self.cfg.heartbeat_interval
                        if not self.halt.is_set() and (self.scan or due):
                            self.next_sample = now+self.cfg.interval
                            self.sample()
                    elif self.role != 'meter' and not self.drive_protection_fault and now>=self.next_probe:
                        self.next_probe = now+max(.1,self.cfg.interval)
                        if now>=getattr(self, 'next_identity', 0):
                            if self.device.identify().strip()!=self.identity:
                                raise RuntimeError('设备身份回读发生变化')
                            self.next_identity = now+self.cfg.heartbeat_interval
                        self.emit_measurement()
                    elif self.role == 'drive' and not self.drive_protection_fault and now>=self.next_protection_check:
                        self.verify_drive_output()
                except PowerOutputFault:
                    # The drive has already latched the trip and reported it to the supervisor.
                    pass
                except Exception as exc:
                    self.mark_disconnected()
                    self.emit('fault', communication=isinstance(exc,(OSError,TimeoutError)),message=str(exc))
                    self.next_sample = self.next_probe = time.monotonic()+1.
                finally:
                    self.state['started'] = None
                continue
            except Exception as exc:
                if isinstance(exc, (OSError, TimeoutError, ValueError)):
                    self.mark_disconnected()
                self.emit('reply', id=job['id'], op=job['op'], ok=False,
                          communication=isinstance(exc,(OSError,TimeoutError)), message=str(exc))
            finally:
                self.state['started'] = None
