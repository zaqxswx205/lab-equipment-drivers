"""Main-process experiment supervisor. All hardware I/O lives in child processes."""
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
import json
import time

from communication.process import DeviceProcess
from communication.multirate import REFERENCE_MAX_AGE, stale_channel, timing_for
from csv_recording import CsvRecording
from model.config_io import profile_path, recording_path
from model.measurements import check_measurements
from profile.model import load_profile, Step
from profile.controller import DriveController
from profile.sequencer import Sequencer
from profile.thermal_model import ThermalModel
from session.controls import DRIVE_CONFIG_FIELDS, HEATER_CONFIG_FIELDS, RunControls
from session.records import Logger
from session.shutdown import Shutdown
from session.recovery import MeterRecovery
from session.rollback import Rollback
from session.publishing import publish
from session.timing import publish_clock
from session.pid import PIDControl
from temperature_pid import PIDSettings


class Supervisor:
    asynchronous = True
    def __init__(self, cfg, stop, emit, simulation=False, max_cycles=None, output_dir=None, profile=None, controls=None, before_tick=None):
        self.before_tick = before_tick
        self.cfg,self.stop,self.emit,self.simulation = cfg,stop,emit,simulation
        self.controls = controls or RunControls(True,True,profile,heater=cfg.heater_enabled)
        self.profile,self.max_cycles = profile,max_cycles
        self.output_dir = Path(output_dir) if output_dir is not None else recording_path(cfg)
        self.output_dir.mkdir(parents=True,exist_ok=True)
        self.logger = Logger()
        prefix=('SIM_' if simulation else '')+datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        self.logger.open(self.output_dir/(prefix+'_communication.txt'))
        self.logger.log('CONFIG '+json.dumps(asdict(cfg),ensure_ascii=False))
        self.log_file=CsvRecording(self.output_dir,simulation,cfg.channels,multirate=cfg.multirate)
        self.clients={}
        self.outlet_probe_thread = self.outlet_probe_port = None
        self.shutdown=Shutdown(self)
        self.camera = {}
        self.recovery = MeterRecovery(self)
        self.rollback=Rollback(self)
        self.pid=PIDControl(self)
        self.thermal_model=ThermalModel()
        self.program=None
        self.devices=self  # PerformanceRun uses a small device lifecycle interface.
        self.performance=getattr(self.controls,'performance',None)
        self.performance_step=self.performance_heater_w=None
        self.drive_profile=None
        self.controller=self.sequencer=self.heater_controller=None
        self.current_step=None
        self.pending_drive_limits=None
        self.enabled=self.heater_enabled=False
        self.active_heater=False
        self.epoch=time.monotonic()
        self.drive_epoch=self.drive_started_at=None
        self.last_update=0.
        self.samples={}
        self.published_at = {}
        self.measurement_errors={}
        self.last_round=None
        self.cycles=0
        self.error=''
        self.off_ok=True
        self.exit_requested=False
        self.temperature_trigger_used=False
        self.faults={}
        self.announced={}
        self.last_clock=0.
        self.heater_cfg=replace(cfg,max_voltage=cfg.heater_max_voltage,max_current=cfg.heater_max_current,max_power=cfg.heater_max_power)

    @staticmethod
    def now():
        return time.monotonic()

    def stopped(self):
        if self.exit_requested:
            raise InterruptedError('已请求停止')

    def close_heater(self):
        if 'heater' not in self.clients:
            return True
        self.shutdown.request(drive=False)
        return False

    def change_drive_limits(self, command):
        drive = self.clients.get('drive')
        try:
            if (not drive or not drive.ready or drive.failed or drive.closing or self.shutdown.pending or
                    self.rollback.pending or self.stop.is_set() or self.exit_requested or not self.controls.drive.is_set()):
                raise ValueError('交流驱动尚未就绪或正在停止')
            if command['token'] != self.drive_started_at:
                raise ValueError('交流驱动会话已变化，请重新应用')
            if self.pending_drive_limits is not None:
                raise ValueError('正在等待上一组上限回读')
            if self.program and self.program.trial:
                raise ValueError('SIMC 参数整定期间请等待试验结束再修改交流保护上限')
            limits = {key: command['limits'][key] for key in ('max_voltage', 'max_current', 'max_power')}
            candidate = replace(self.cfg, **limits, pid_max_power=limits['max_power'])
            candidate.validate()
            if any(round(value, 6) != value for value in limits.values()):
                raise ValueError('保护上限最多保留六位小数')
            if (self.program and self.program.power.paused and self.program.power.step.mode == 'power'
                    and self.program.power.target > candidate.max_power):
                raise ValueError('手动功率目标超过新的交流最大功率上限，请先降低手动目标')
            profile = self.drive_profile
            if profile.manual_pid_settings is not None:
                profile = replace(
                    profile,
                    manual_pid_settings=replace(profile.manual_pid_settings, max_power=limits['max_power']),
                )
            profile.validate(candidate)
            if self.pid.pending_start is not None:
                replace(self.pid.pending_start, max_power=limits['max_power']).validate(candidate)
            if self.pid.active or self.drive_profile.requires_pid:
                replace(self.pid.settings, max_power=limits['max_power']).validate(candidate)
            self.pending_drive_limits = drive.request('set_limits', limits=limits)
            if self.pending_drive_limits is None:
                raise ValueError('交流电源目前无法接收上限设置')
        except (KeyError, TypeError, ValueError) as exc:
            self.emit('drive_limits_result', dict(error=str(exc)))

    def finish_drive_limits(self, reply):
        if reply['id'] != self.pending_drive_limits:
            return
        self.pending_drive_limits = None
        if not reply['ok']:
            message = '交流保护上限未能确认：'+reply['message']
            self.emit('drive_limits_result', dict(error=message))
            self.fault('drive', message, reply.get('communication', False))
            return
        result = reply['result']
        if 'limits' in result:
            for key, value in result['limits'].items():
                setattr(self.cfg, key, value)
            if 'max_power' in result['limits']:
                new_max = result['limits']['max_power']
                self.cfg.pid_max_power = new_max
                self.pid.settings = replace(self.pid.settings, max_power=new_max)
                if self.pid.pending_start is not None:
                    self.pid.pending_start = replace(self.pid.pending_start, max_power=new_max)
                if self.drive_profile is not None and self.drive_profile.manual_pid_settings is not None:
                    self.drive_profile = replace(
                        self.drive_profile,
                        manual_pid_settings=replace(self.drive_profile.manual_pid_settings, max_power=new_max),
                    )
                if self.pid.active:
                    self.pid.controller.retune(self.pid.settings)
                    self.pid.announce(f'交流最大功率已更新，控温功率上限同步为 {new_max:g} W。', configuration_result=True)
            if self.controller is not None:
                self.controller.voltage = self.clients['drive'].setting
            self.logger.log('DRIVE_LIMITS '+json.dumps(result['limits']))
        self.emit('drive_limits_result', result)

    def fault(self,role,message,communication=False):
        if role == 'meter' and self.cfg.multirate:
            # A multirate scan must rebuild its entire guard set after a loss.
            self.samples.clear()
            self.last_round = None
        elif role == 'meter' and communication and role in self.clients and self.recovery.meter_lost(message):
            return
        if self.recovery.phase:
            if communication and role in self.recovery.targets:
                client = self.clients[role]
                client.ready, client.failed, client.off_confirmed = False, True, False
                client.serial_off = False
                client.off_requested_at = None
                client.request('inhibit')
                self.recovery.isolate(role+'通信异常：'+message)
                return
            self.recovery.phase = None
            self.shutdown.parallel = True
            self.shutdown.request(drive=True)
        if role == 'drive' and self.pending_drive_limits is not None:
            self.pending_drive_limits = None
            self.emit('drive_limits_result', dict(error=message))
        if self.program and not self.program.aborted:
            self.program.abort(message)
            self.shutdown.request(drive=True)
        if role in ('meter','drive'):
            self.pid.stop('设备异常，交流PID已停止；恢复通信不会自动重新控温。')
        text=role+'异常：'+message
        if self.faults.get(role)==text:
            return
        self.faults[role]=text
        self.error=text
        self.logger.log(text)
        if role=='drive':
            self.emit('drive_sample', {})
        self.emit('alarm',text)
        self.abort_performance(text)
        if role=='meter':
            self.emit('measurement_fault',text)
            self.shutdown.request(drive=True)
            self.temperature_trigger_used=True
        elif role=='drive' or not communication:
            self.shutdown.request(drive=True)
        # Heater communication loss only reports and freezes further changes.
        # AC and meter remain active until temperature protection requests a stop.
        if role in self.clients and role!='meter':
            self.clients[role].failed=True
            self.clients[role].ready=False
            self.clients[role].off_confirmed=False
            self.clients[role].serial_off=False
            self.clients[role].request('inhibit')
        if self.performance:
            self.performance.reset_stability()
            self.performance.ready.clear()

    def abort_performance(self, reason):
        if not self.performance or self.performance.phase in ('aborted','complete'):
            return
        self.performance.phase='aborted'
        self.performance.ready.clear()
        self.performance.next_requested.clear()
        self.performance.close('aborted')
        self.performance_step=self.performance_heater_w=None
        self.temperature_trigger_used=True
        self.shutdown.request(drive=True)
        self.emit('performance_aborted', '测试已终止：'+reason+'；2700继续采集，电源关闭确认后可重新手动驱动。')

    def create(self,role):
        options=getattr(self.controls,'worker_options',{}).get(role,{})
        port = {'drive': self.cfg.power_port, 'heater': self.cfg.heater_port, 'meter': self.cfg.meter_port}[role].strip().upper()
        for other in self.clients:
            other_port = {'drive': self.cfg.power_port, 'heater': self.cfg.heater_port, 'meter': self.cfg.meter_port}[other].strip().upper()
            if other_port == port:
                raise ValueError('正在运行或请求启动的设备不能使用同一串口')
        self.clients[role]=DeviceProcess(role,self.cfg,self.simulation,options)
        self.logger.log('PROCESS '+role+' pid='+str(self.clients[role].process.pid))
        self.emit('status',{'drive':'正在连接交流7722…','heater':'正在连接加热7722…','meter':'正在连接2700…'}[role])

    def events(self):
        complete_round=None
        for role,client in sorted(self.clients.items(), key=lambda item: item[0] != 'meter'):
            for kind,data in client.poll():
                if not self.simulation:
                    key = {'drive':'power_port', 'heater':'heater_port', 'meter':'meter_port'}[role]
                    port, baud = getattr(self.cfg, key), getattr(self.cfg, key.replace('_port','_baud'))
                    if kind in ('ready', 'reconnected'):
                        self.emit('outlet_assigned', (port, key, client.identity, baud))
                    elif (kind in ('fault', 'reply') and data.get('communication') and not data.get('internal')
                          and data.get('op') != 'outlet_identity'):
                        self.emit('outlet_link_fault', (port, data['message'], key, baud))
                if kind=='trace':
                    self.logger.log(data['text'])
                elif kind=='release_warning':
                    self.logger.log(role+' '+data['message'])
                    self.emit('alarm', data['message'])
                elif kind=='ready':
                    client.ready=True
                    client.serial_off=True
                    if role=='drive':
                        self.drive_started_at=self.drive_epoch=self.now()
                        self.last_update=self.now()-self.cfg.interval
                        publish_clock(self)
                    elif role=='meter':
                        if self.cfg.multirate:
                            self.samples.clear()
                            self.last_round = None
                            self.published_at.clear()
                            self.emit('scan_cycle', None)
                        self.log_file.start(datetime.now())
                        self.emit('status','2700采集已开始（独立设备进程）')
                    else:
                        self.active_heater=True
                        self.emit('heater_starting','加热设备已连接，等待完整有效温度采样。')
                elif kind=='reconnected':
                    client.ready=True
                    if role == 'meter' or self.recovery.phase:
                        client.failed=False
                    if role == 'meter' and self.cfg.multirate:
                        self.samples.clear()
                        self.last_round = None
                        self.published_at.clear()
                        self.emit('scan_cycle', None)
                    if self.recovery.phase:
                        self.recovery.meter_after = self.now()
                    client.serial_off=data['off_confirmed']
                    client.output_on=data.get('enabled', False)
                    previous=self.faults.pop(role,None)
                    if self.error==previous and not self.faults:
                        self.error=''
                    text={'drive':'交流7722','heater':'加热7722','meter':'2700'}[role]+(
                        '通信已恢复，等待测温及电源校验。' if self.recovery.phase else '通信已恢复；不会自动开启电源输出。')
                    self.logger.log(text)
                    self.emit('connection_recovered', dict(role=role, text=text, previous=previous))
                    if role=='heater' and not self.recovery.phase:
                        self.shutdown.request(drive=False)
                elif kind=='measurement':
                    try:
                        check_measurements(data['values'],self.heater_cfg if role=='heater' else self.cfg,
                                           mode='DC' if role=='heater' else 'AC')
                    except Exception as exc:
                        self.fault(role,str(exc))
                        continue
                    client.measurement=data['values']
                    client.measurement_at=data['at']
                    client.output_on=data['enabled']
                    client.setting=data['setting']
                    if role=='drive':
                        self.enabled=data['enabled']
                        self.recovery.record(data['at'], client.measurement['power'])
                        self.thermal_model.add_power(data['at'], client.measurement['power'])
                        if self.program and self.program.trial and not self.recovery.phase:
                            self.program.trial.measurement(client.measurement_at, client.measurement['power'])
                        if not client.failed:
                            self.emit('drive_sample', client.measurement)
                        if self.enabled and self.controls.drive.is_set() and not self.shutdown.drive and not self.rollback.pending:
                            self.controls.drive_ready.set()
                    else:
                        self.heater_enabled=data['enabled']
                        target=self.performance_heater_w if self.performance_heater_w is not None else (self.cfg.heater_voltage if self.cfg.heater_control=='voltage' else self.cfg.heater_power)
                        key='voltage' if self.cfg.heater_control=='voltage' else 'power'
                        tolerance=max(.01,target*.01) if key=='voltage' else max(.02,target*self.cfg.power_tolerance_rel)
                        self.emit('heater_sample',dict(data['values'],control=self.cfg.heater_control,target=target,reached=abs(data['values'][key]-target)<=tolerance))
                        self.logger.log('HEATER '+json.dumps(data['values']))
                elif kind=='scan_cycle':
                    self.emit('scan_cycle', data)
                elif kind=='sample':
                    c=next(c for c in self.cfg.channels if c.channel==data['channel'])
                    t=data['temperature']
                    prev = self.samples.get(c.channel)
                    sample_at = data['at']
                    received_at = self.now()
                    queue_delay = received_at - sample_at
                    if self.cfg.multirate and queue_delay > .15:
                        self.logger.log(f'2700 样本排队延迟 ch={c.channel} queue={queue_delay:.3f}s')
                    gap_exceeded = None
                    if (self.cfg.multirate and prev is not None
                            and self.controls.drive.is_set() and 'drive' in self.clients):
                        gap = sample_at - prev[4]
                        limit = REFERENCE_MAX_AGE if c.channel == self.cfg.reference_channel else timing_for(self.cfg).timeout_s
                        if not 0 <= gap <= limit:
                            gap_exceeded = (gap, limit)
                    self.samples[c.channel]=(c,data['resistance'],t,data['stamp'],sample_at)
                    reason=('电阻无效/超出传感器换算范围' if t is None else
                            '温度越限' if not c.min_temperature<=t<c.max_temperature else '')
                    if reason:
                        self.measurement_errors[c.channel]=reason
                        self.temperature_trigger_used=True
                        self.shutdown.request(drive=True)
                        self.emit('alarm',f'通道{c.channel} {reason}；先确认加热OFF，再关闭交流；2700继续采集。')
                    else:
                        self.measurement_errors.pop(c.channel,None)
                        if c.channel == self.cfg.reference_channel and t is not None:
                            self.thermal_model.add_temperature(sample_at, t + 273.15)
                    if gap_exceeded is not None:
                        gap, limit = gap_exceeded
                        publish(self, list(self.samples.values()))
                        self.logger.log(f'2700 采样间隔超时 ch={c.channel} gap={gap:.3f}s limit={limit:.3f}s queue={queue_delay:.3f}s')
                        self.fault('meter', f'多速率采集通道 {c.channel} 数据超时，停止驱动并重新采集。')
                        continue
                    if data['last']:
                        stale = stale_channel(self.cfg, self.samples, sample_at) if self.cfg.multirate else None
                        if stale is not None:
                            # Record real measurements during startup and large
                            # scans without admitting stale data to control.
                            publish(self, list(self.samples.values()))
                            if len(self.samples) == len(self.cfg.channels) and self.controls.drive.is_set():
                                self.logger.log(f'2700 巡检数据过期 ch={stale} at={sample_at:.3f} queue={queue_delay:.3f}s')
                                self.fault('meter', '通道巡检用时超过设定超时，已取消驱动，请先单独采集检查各通道间隔。')
                            continue
                        complete_round=[self.samples[c.channel] for c in sorted(self.cfg.channels,key=lambda c:c.channel!=self.cfg.reference_channel) if c.channel in self.samples]
                        self.last_round=complete_round
                elif kind=='fault':
                    self.fault(role,data['message'],data.get('communication',False))
                elif kind=='reply':
                    if data['op'] == 'outlet_identity':
                        self.emit('outlet_probe_result', (port, data.get('result', ''), data.get('message', '')))
                        continue
                    if data['op']=='configure_zero' and data['ok']:
                        client.setting = 0.
                        client.output_on = False
                        if self.recovery.phase == 'configure':
                            self.recovery.configured.add(role)
                    elif data['op']=='set_limits':
                        self.finish_drive_limits(data)
                    elif data['ok'] and data['op']=='off':
                        client.serial_off=True
                        client.output_on=False
                        client.setting=0.
                        if role=='heater':self.heater_enabled=False
                        else:self.enabled=False
                        self.logger.log(role+' SERIAL_OFF_ACK')
                    elif not data['ok']:
                        if data['op']=='off':
                            client.off_confirmed=False
                            client.serial_off=False
                            self.shutdown.notice(role+'关断未确认：'+data['message']+'；2700继续采集。')
                        elif data['op']=='close':
                            client.closing=False
                            self.emit('alarm',role+'设备清理失败：'+data['message'])
                        elif (data['op']=='set' and self.rollback.pending and
                              data['id'] < self.rollback.pending['barrier']):
                            self.logger.log('回退：已丢弃旧阶段的调压请求')
                        elif data['op']!='set' or not self.shutdown.pending:
                            self.fault(role,data['message'],data.get('communication',False))
            if role != 'meter':
                if client.visual_required and client.serial_off:
                    if self.simulation or self.recovery.optical_off(role, client.off_requested_at):
                        client.visual_required = False
                        self.logger.log(role + (' SIM_OFF_CONFIRMED' if self.simulation else ' CAMERA_OFF_CONFIRMED'))
                    elif client.off_requested_at is not None and self.now() - client.off_requested_at >= 8.0:
                        reading = self.recovery.optical(role)
                        camera_shows_power = bool(
                            reading and not reading.get('dark')
                            and reading.get('power') is not None and reading['power'] > 0
                        )
                        if not camera_shows_power:
                            client.visual_required = False
                            self.logger.log(role + ' SERIAL_OFF_FALLBACK_CONFIRMED')
                if (client.failed and not client.off_confirmed and not self.simulation
                        and self.recovery.optical_off(role, client.off_requested_at)):
                    client.visual_required = False
                    client.output_on = False
                    client.setting = 0.
                    client.off_confirmed = True
                    if role == 'heater':
                        self.heater_enabled = False
                    else:
                        self.enabled = False
                    self.logger.log(role + ' CAMERA_ONLY_OFF_CONFIRMED')
                if not client.off_confirmed:
                    client.off_confirmed = client.serial_off and not client.visual_required
            if client.closing and client.failed and client.off_confirmed and not client.retired:
                client._retire()
            if client.closing and client.reap():
                del self.clients[role]
                self.faults.pop(role,None)
                if role=='meter':
                    self.emit('acquisition_done',{'error':''})
                    self.controls.acquisition_pending.clear()
                    self.samples.clear()
                    self.last_round = None
                else:
                    self.emit(role+'_done',{'error':'','off_ok':True})
                    getattr(self.controls,role+'_pending').clear()
                    if role=='heater':
                        self.active_heater=self.heater_enabled=False
                        self.heater_controller=None
                    else:
                        publish_clock(self,running=False)
                        self.controls.drive_ready.clear()
        if complete_round is not None and self.cfg.multirate and self.last_round is None:
            return None
        return complete_round

    def check_scan_age(self):
        if not self.cfg.multirate or not self.controls.drive.is_set() or 'drive' not in self.clients:
            return
        now = self.now()
        stale = stale_channel(self.cfg, self.samples, now)
        if stale is not None:
            row = self.samples.get(stale)
            if row is not None:
                limit = REFERENCE_MAX_AGE if stale == self.cfg.reference_channel else timing_for(self.cfg).timeout_s
                self.logger.log(f'2700 通道超时检查 ch={stale} age={now - row[4]:.3f}s limit={limit:.3f}s')
            else:
                self.logger.log(f'2700 通道超时检查 ch={stale} missing=True')
            self.fault('meter', f'多速率采集通道 {stale} 数据超时，停止驱动并重新采集。')

    def apply_idle_config(self, new_cfg):
        changed = False
        if 'drive' not in self.clients:
            for key in DRIVE_CONFIG_FIELDS:
                setattr(self.cfg, key, getattr(new_cfg, key))
            self.cfg.pid_max_power = self.cfg.max_power
            if not self.pid.active and self.pid.pending_start is None:
                self.pid.settings = PIDSettings.from_config(self.cfg)
            changed = True
        if 'heater' not in self.clients:
            for key in HEATER_CONFIG_FIELDS:
                setattr(self.cfg, key, getattr(new_cfg, key))
            self.heater_cfg = replace(
                self.cfg,
                max_voltage=self.cfg.heater_max_voltage,
                max_current=self.cfg.heater_max_current,
                max_power=self.cfg.heater_max_power,
            )
            changed = True
        if changed:
            self.logger.log('CONFIG_UPDATED ' + json.dumps(asdict(self.cfg), ensure_ascii=False))

    def requests(self):
        c=self.controls
        updated_cfg = c.take_config()
        if updated_cfg is not None:
            self.apply_idle_config(updated_cfg)
        if self.recovery.tripped:
            if self.recovery.healthy_round():
                self.recovery.tripped = False
            elif c.drive.is_set() or c.heater.is_set():
                self.shutdown.request(drive=True)
                self.emit('alarm', '故障关断后须等待2700完成有效测温，才能重新启动电源。')
        if self.program and not self.program.aborted and (not c.drive.is_set() or not c.acquisition.is_set() and self.drive_profile.requires_temperature):
            self.program.abort('驱动或采集停止')
            self.shutdown.request(drive=True)
        if self.program and not self.program.aborted and not self.rollback.pending and self.program.heater_target>0 and not c.heater.is_set():
            self.program.abort('加热已手动停止')
            self.shutdown.request(drive=True)
        import queue
        try:
            command=c.requests.get_nowait()
        except queue.Empty:
            command=None
        if command:
            if command['kind'].startswith('pid_'):
                self.pid.command(command)
            elif command['kind']=='rollback':
                self.rollback.request(command['index'],command.get('profile'),command.get('token'))
            elif command['kind']=='drive_limits':
                self.change_drive_limits(command)
            elif command['kind']=='program_power':
                self.program_power(command)
            elif command['kind']=='program_next' and self.program:
                self.program.advance(command.get('index'))
            elif command['kind']=='reload_thermal_model':
                from profile.residual_nn import ResidualThermalNet
                self.thermal_model.residual_net = ResidualThermalNet.load()
                self.logger.log('THERMAL_MODEL_RELOADED')
        if self.pid.active and (not c.drive.is_set() or not c.acquisition.is_set()):
            self.pid.stop('驱动或采集停止，交流PID已停止。')
            self.shutdown.request(drive=True)
        if not c.drive.is_set() or not c.acquisition.is_set():
            self.abort_performance('驱动或采集停止请求')
        if self.stop.is_set() or self.max_cycles is not None and self.cycles>=self.max_cycles:
            if not self.exit_requested:
                self.exit_requested=True
                self.shutdown.request(drive=True)
                c.drive.clear();c.heater.clear()
        if self.exit_requested:
            if not self.shutdown.pending and not any(k in self.clients for k in ('heater','drive')):
                c.acquisition.clear()
            elif 'meter' in self.clients:
                c.acquisition.set()
        elif c.heater.is_set() and not c.acquisition.is_set():
            c.start_acquisition()
            self.emit('acquisition_starting','加热前自动启动2700采集。')
        for role,event in (('meter',c.acquisition),('heater',c.heater),('drive',c.drive)):
            client=self.clients.get(role)
            if event.is_set() and client is None and not self.exit_requested:
                if (self.outlet_probe_thread and self.outlet_probe_thread.is_alive()
                        and self.outlet_probe_port == getattr(self.cfg, {'drive':'power_port','heater':'heater_port','meter':'meter_port'}[role]).upper()):
                    continue
                if role=='heater' and self.rollback.pending:
                    c.heater.clear()
                    c.heater_pending.clear()
                    self.emit('status','回退处理中，请等待阶段切换完成后再启动加热。')
                    continue
                if role in ('heater','drive') and (self.shutdown.pending or any(v.closing for v in self.clients.values())):
                    continue
                if role=='heater' and not c.heater_allowed():continue
                if self.cfg.multirate and role == 'heater':
                    c.heater.clear()
                    c.heater_pending.clear()
                    self.emit('alarm', '多速率无负载试验禁止加热。')
                    continue
                if role=='drive':
                    if self.cfg.multirate:
                        if 'meter' in self.faults:
                            self.shutdown.request(drive=True)
                            self.emit('alarm','请先停止本轮采集，排除测温故障后重新开始。')
                            continue
                        if not c.acquisition.is_set():
                            raise ValueError('多速率试验需要先开启测温')
                        if not self.pid.valid_samples(self.last_round) or stale_channel(self.cfg, self.samples, self.now()) is not None:
                            continue
                    heater = self.clients.get('heater')
                    if heater and not heater.off_confirmed:
                        if heater.ready:
                            self.shutdown.request()
                        continue
                    profile=c.profile() or self.profile or load_profile(profile_path(self.cfg),self.cfg)
                    profile.validate(self.cfg)
                    if profile.requires_temperature and not c.acquisition.is_set():raise ValueError('温度驱动需要先启动2700采集')
                    if profile.requires_performance and not self.performance:raise ValueError('缺少测试阶段参数')
                    self.drive_profile=profile
                    self.sequencer=Sequencer(profile)
                    self.controller=DriveController(self.cfg)
                    from session.program import FunctionalProgram
                    if self.program:self.program.close()
                    self.program=FunctionalProgram(self) if profile.functional else None
                    self.logger.log('PROFILE '+json.dumps(asdict(profile),ensure_ascii=False))
                if role=='heater':self.heater_controller=DriveController(self.heater_cfg)
                self.create(role)
                if role == 'drive' and profile.manual_pid_settings is not None:
                    self.pid.pending_start = profile.manual_pid_settings
                    self.pid.announce('等待有效测温和交流启动功率达标后接管…')
            elif client and not event.is_set() and not client.closing:
                if role=='drive':self.shutdown.request(drive=True)
                elif role=='heater':self.shutdown.request(drive=False)
                elif self.shutdown.pending or 'heater' in self.clients:
                    c.acquisition.set()
                elif role=='meter':
                    if 'drive' in self.clients and (self.drive_profile.requires_temperature or self.pid.active):
                        self.shutdown.request(drive=True)
                        c.acquisition.set()
                    else:
                        client.closing=True
                        client.request('close')

    def program_power(self, command):
        if self.program:
            self.program.power.command(command)
        else:
            self.emit('manual_power', dict(paused=False, target=None, can_pid=False, waiting_for_pid=False, tracking=False,
                                         message='手动功率接管仅用于运行中的功能方案。', error=True))

    def update_outputs(self,round_samples):
        if self.rollback.pending:
            return
        now=self.now()
        samples=round_samples or self.last_round or []
        valid=len(samples)==len(self.cfg.channels) and not self.measurement_errors and all(t is not None for c,r,t,stamp,at in samples)
        drive=self.clients.get('drive')
        limits_pending = self.pending_drive_limits is not None
        if self.program and not limits_pending:
            self.program.tick(round_samples,valid)
        timed_voltage = self.program and self.program.timed_voltage
        if timed_voltage and drive and drive.ready and not drive.closing and not drive.failed and self.controls.drive.is_set() and not limits_pending and not self.shutdown.pending:
            step = self.program.drive_step
            self.current_step = step
            if step.value == 0:
                if not drive.off_confirmed:
                    self.shutdown.request(drive=True, close_drive=False)
            elif not drive.pending and (not drive.output_on or abs(step.value-drive.setting)>1e-8):
                self.controller.update(step, 0., 0., now)
                drive.request('set', voltage=step.value, enabled=True)
        if now-self.last_update<self.cfg.interval and not round_samples:return
        dt=min(self.cfg.interval,max(0.,now-self.last_update))
        self.last_update=now
        if (round_samples and self.performance and drive and drive.ready and self.drive_epoch is not None
                and not self.faults and not self.shutdown.pending and not limits_pending):
            try:self.performance.update(self,round_samples,self.measurement_errors)
            except Exception as exc:
                self.fault('drive',str(exc))
        if (drive and drive.ready and not drive.closing and not drive.failed and self.controls.drive.is_set()
                and not self.shutdown.drive and not limits_pending and not timed_voltage):
            reference=samples[0][2] if valid else None
            if self.program or not self.drive_profile.requires_temperature or reference is not None:
                manual_step = self.program.power.step if self.program else None
                if manual_step is not None:
                    step = manual_step
                elif self.pid.active:
                    try:
                        self.pid.update(round_samples)
                    except ValueError as exc:
                        self.fault('meter',str(exc))
                        return
                    step=self.pid.step()
                elif self.program:
                    step=self.program.drive_step
                else:
                    step=self.performance_step or self.sequencer.select(now-self.drive_epoch,reference)
                    if (step.pid_target_k is not None and not step.performance_points and self.sequencer.index not in self.sequencer.completed_pid_stages
                            and self.current_step == step and drive.output_on and 'set' not in drive.pending.values()
                            and valid and not self.shutdown.pending):
                        self.pid.start(step.pid_target_k)
                        step=self.pid.step()
                self.current_step=step
                if step.value==0:
                    self.controller.update(step,0.,dt,now,measured_at=drive.measurement_at)
                    if not drive.off_confirmed:
                        self.shutdown.request(drive=True,close_drive=False)
                elif (drive.measurement and not self.shutdown.pending and
                      (manual_step is None or manual_step.mode == 'power') and
                      (not (self.pid.active or manual_step is not None or self.program and self.program.trial)
                       or 'set' not in drive.pending.values())):
                    try:
                        if manual_step is not None:
                            self.controller.voltage = drive.setting
                        voltage=self.controller.update(step,drive.measurement['power'],dt,now,
                                                       measured_at=drive.measurement_at,
                                                       measured_voltage=drive.measurement.get('voltage'),
                                                       measured_current=drive.measurement.get('current'))
                        if voltage is not None and (not drive.output_on or abs(voltage-drive.setting)>1e-8):
                            drive.request('set',voltage=voltage,enabled=True)
                    except Exception as exc:self.fault('drive',str(exc))
        if self.cfg.heater_temperature_enabled and not self.program and valid and not self.temperature_trigger_used:
            if samples[0][2]<=self.cfg.heater_trigger_temperature:
                if self.cfg.heater_trigger_action=='off':
                    self.temperature_trigger_used=True
                    self.shutdown.request()
                elif self.controls.heater_allowed():
                    self.temperature_trigger_used=True
                    self.controls.start_heater()
                    self.emit('heater_starting','参考温度达到阈值，准备加热。')
        heater=self.clients.get('heater')
        if heater and self.controls.heater.is_set() and not self.controls.heater_allowed():
            self.shutdown.request()
        if heater and heater.ready and not heater.failed and not heater.closing and self.controls.heater.is_set() and valid and not self.shutdown.pending and (not self.controls.drive.is_set() or drive and drive.ready):
            target=self.performance_heater_w if self.performance_heater_w is not None else (self.cfg.heater_voltage if self.cfg.heater_control=='voltage' else self.cfg.heater_power)
            if target==0:
                if not heater.off_confirmed:heater.request('off')
            elif heater.measurement:
                try:
                    voltage=self.heater_controller.update(Step(0,self.cfg.heater_control,target),heater.measurement['power'] if heater.output_on else 0.,dt,now,
                                                          measured_voltage=heater.measurement.get('voltage') if heater.output_on else 0.,
                                                          measured_current=heater.measurement.get('current') if heater.output_on else 0.)
                    if not heater.output_on or abs(voltage-heater.setting)>1e-8:
                        heater.request('set',voltage=voltage,enabled=True)
                except Exception as exc:self.fault('heater',str(exc))
        if round_samples and self.performance and not self.faults and not self.shutdown.pending:
            self.performance.record(self,round_samples,drive.measurement if drive else None,heater.measurement if heater else None)

    def run(self):
        while True:
            try:
                if self.before_tick:
                    self.before_tick(self)
                samples=self.events()
                self.check_scan_age()
                if self.cfg.multirate and self.last_round is None:
                    samples = None
                if self.recovery.tick():
                    if samples is not None:
                        publish(self,samples)
                    time.sleep(.02)
                    continue
                self.requests()
                self.shutdown.tick()
                self.rollback.tick()
                if self.pending_drive_limits is None:
                    self.pid.start_when_sampled(samples)
                self.update_outputs(samples)
                if samples is not None:publish(self,samples)
                elif not self.controls.acquisition.is_set() and self.now()-getattr(self,'last_publish',0)>=self.cfg.interval:
                    publish(self,[]);self.last_publish=self.now()
                if self.drive_started_at and self.now()-self.last_clock>=1.:
                    publish_clock(self,running='drive' in self.clients)
                    self.last_clock=self.now()
                if not self.clients and not any(e.is_set() for e in (self.controls.drive,self.controls.heater,self.controls.acquisition)):
                    break
            except Exception as exc:
                self.fault('drive',str(exc))
            time.sleep(.02)
        if self.performance:self.performance.close()
        if self.program:
            self.program.abort('本轮运行结束')
            self.program.close()
        self.log_file.close()
        self.logger.close()
        self.emit('done',{'error':self.error,'off_ok':True})


def run(cfg,stop,emit,simulation=False,max_cycles=None,output_dir=None,profile=None,controls=None,before_tick=None):
    try:
        cfg.validate()
        ports=[cfg.power_port.upper() if controls is None or controls.drive.is_set() else None,
               cfg.heater_port.upper() if (controls.heater.is_set() if controls else cfg.heater_enabled) else None,
               cfg.meter_port.upper() if controls is None or controls.acquisition.is_set() or controls.heater.is_set() else None]
        used=[p.strip() for p in ports if p]
        if len(set(used))!=len(used):raise ValueError('正在运行或请求启动的设备不能使用同一串口')
        requested = controls or RunControls(True, True, profile, heater=cfg.heater_enabled)
        if requested.drive.is_set():
            candidate=requested.profile() or profile or load_profile(profile_path(cfg),cfg)
            candidate.validate(cfg)
            if candidate.requires_performance and not getattr(requested,'performance',None):
                raise ValueError('驱动方案含测试阶段，请提供本方案中的加热和判稳参数')
            if candidate.requires_temperature and not requested.acquisition.is_set():
                raise ValueError('温度驱动方案需要先启动2700采集')
        if controls and getattr(controls,'performance',None):
            p=controls.profile() or profile or load_profile(profile_path(cfg),cfg)
            controls.performance.validate_profile(p)
    except Exception as exc:
        emit('alarm',str(exc))
        emit('done',{'error':str(exc),'off_ok':True})
        return
    supervisor = Supervisor(cfg,stop,emit,simulation,max_cycles,output_dir,profile,controls,before_tick)
    supervisor.run()
