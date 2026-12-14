"""AC temperature control lifecycle, owned exclusively by the manager process."""
from dataclasses import asdict, replace
import math

from profile.model import Profile, Step
from profile.functional import FINE_MODES, PREDICTIVE_MODES
from profile.controller import DriveController
from profile.predictive_control import TemperatureMPC, TemperatureMPCPI
from profile.sequencer import Sequencer
from session.timing import publish_clock
from temperature_pid import PIDSettings, TemperaturePID


class PIDPowerOutOfRange(ValueError):
    pass


class PIDControl:
    def __init__(self, owner):
        self.owner = owner
        self.settings = PIDSettings.from_config(owner.cfg)
        self.controller = None
        self.control_mode = 'pid'
        self.paused_at = None
        self.pending_start = None

    @property
    def active(self):
        return self.controller is not None

    def snapshot(self, message=''):
        c = self.controller
        hold = c.pi if self.control_mode == 'neural_pi' and c else None
        return dict(active=self.active, starting=self.pending_start is not None,
                    neural_trim_w=hold.trim_w if hold else None,
                    control_mode=self.control_mode if self.active else 'pid',
                    phase=getattr(c, 'phase_label', '') if c else '',
                    settings=asdict(self.settings), message=message,
                    reference_channel=self.owner.cfg.reference_channel,
                    temperature_k=c.last_temperature if c else None,
                    output_w=c.output if c else None,
                    p=c.p if c else None, i=c.integral if c else None, d=c.d if c else None)

    def announce(self, message, log=True, configuration_result=None):
        status = self.snapshot(message)
        if configuration_result is not None:
            status['configuration_result'] = configuration_result
        self.owner.emit('pid_status', status)
        if log:
            self.owner.logger.log('AC_PID '+message+' '+str(self.snapshot()))

    def configure(self, values):
        settings = replace(PIDSettings(**values), max_power=self.owner.cfg.max_power)
        settings.validate(self.owner.cfg)
        profile = getattr(self.owner, 'drive_profile', None)
        if self.pending_start is not None and profile and profile.manual_pid_settings is not None:
            raise ValueError('请等待交流PID接管后再应用参数')
        performance = self.owner.performance
        program=getattr(self.owner,'program',None)
        if program and program.trial:
            raise ValueError('SIMC 参数整定期间请等待试验结束再修改 PID 设置')
        if self.active and program and program.testing and settings.target_k!=program.target:
            raise ValueError('测试目标由当前操作行指定，可调整PID增益与功率范围')
        if (self.active and performance and performance.phase not in ('complete','aborted') and
                settings.target_k != performance.point.temperature_k):
            raise ValueError('测试中目标温度由本行任务指定；可实时修改Kp、Ki、Kd和功率范围')
        self.settings = settings
        if self.pending_start is not None:
            self.pending_start = settings
        if self.active:
            self.controller.retune(settings)
            if program:program.reset_test()
            if performance and performance.phase not in ('complete','aborted'):
                performance.next_requested.clear()
                performance.reset_stability()
        self.announce('交流PID参数已应用'+('，继续控温。' if self.active else '。'), configuration_result=True)

    def drive_is_at_zero(self, drive):
        return (drive.off_confirmed and not drive.output_on and 'set' not in drive.pending.values() and
                self.power_target_reached(drive.measurement['power'], 0.))

    def check_drive(self, *, require_zero=False):
        s = self.owner
        drive = s.clients.get('drive')
        if self.active:
            raise ValueError('交流PID已经运行')
        if (s.stop.is_set() or s.exit_requested or s.shutdown.pending or s.rollback.pending or
                not s.controls.drive.is_set() or not drive or not drive.ready or drive.failed or
                drive.closing or not drive.measurement):
            raise ValueError('交流驱动尚未就绪，请等待设备连接和测量回读')
        if require_zero:
            if not self.drive_is_at_zero(drive):
                raise ValueError('请等待交流输出确认关闭且实测功率回到零，再启动PID')
        elif not drive.output_on:
            raise ValueError('请先正常开启交流驱动输出，再启动PID')
        return drive

    def start(self, target_k=None, performance=False, settings=None, startup_power=None, *, bumpless=False, control_mode='pid'):
        s = self.owner
        drive = self.check_drive(require_zero=startup_power == 0)
        if not s.controls.acquisition.is_set() or not self.valid_samples(s.last_round):
            raise ValueError('PID需要2700完成一轮有效且未越限的温度采样')
        if s.faults.get('meter'):
            raise ValueError('2700通信故障，不能使用旧温度启动PID')
        reference = next(row for row in s.last_round if row[0].channel == s.cfg.reference_channel)
        max_age = max(s.cfg.heartbeat_timeout, len(s.cfg.channels)*(s.cfg.interval+s.cfg.settle+8*s.cfg.timeout))
        if s.now()-reference[4] > max_age:
            raise ValueError('参考温度采样已过期，请等待新一轮采集')
        if s.performance and s.performance.phase not in ('complete', 'aborted') and not performance:
            raise ValueError('方案测试尚未完成，请通过测试行的PID目标启用控温')
        settings = settings or self.settings
        if target_k is not None:
            from dataclasses import replace
            settings = replace(settings, target_k=target_k)
        settings.validate(s.cfg)
        power = drive.measurement['power']
        predictive = control_mode in PREDICTIVE_MODES
        if not predictive and not settings.min_power <= power <= settings.max_power:
            # A confirmed startup at a PID limit can reach its power target
            # within tolerance from outside the limit. TemperaturePID clamps its bias.
            confirmed_start = (startup_power is not None and power > 0 and
                               settings.min_power <= startup_power <= settings.max_power and
                               self.power_target_reached(power, startup_power))
            if not confirmed_start:
                raise PIDPowerOutOfRange(f'交流实测 {power:.3f} W，超出 PID 功率范围 '
                                         f'{settings.min_power:g}–{settings.max_power:g} W，请调整 PID 功率范围或原驱动设定')
        self.settings = settings
        self.control_mode = control_mode
        init_power = 0. if startup_power == 0 else power
        if control_mode == 'mpc':
            self.controller = TemperatureMPC(settings, init_power, getattr(s, 'thermal_model', None))
        elif control_mode in ('mpc_pi', *FINE_MODES):
            self.controller = TemperatureMPCPI(settings, init_power, getattr(s, 'thermal_model', None),
                                               control_mode=control_mode, multirate=s.cfg.multirate)
        else:
            self.controller = TemperaturePID(settings, init_power)
            if bumpless:
                self.controller.bias -= settings.kp*(reference[2]+273.15-settings.target_k)
        self.paused_at = s.now()
        s.controller = DriveController(s.cfg, pid_tracking=True)
        s.controller.voltage = drive.setting
        self.update(s.last_round)
        if control_mode == 'mpc':
            start_msg = '预测控温(MPC)已启动。按方案行继续执行。'
        elif control_mode == 'fine_pi':
            start_msg = '精细PI对照启动，先由 MPC 接近目标，稳温阶段只记录神经预测。'
        elif control_mode == 'neural_pi':
            start_msg = '神经网络+PI 试验启动，先由 MPC 接近目标，稳温阶段在线学习。'
        elif control_mode == 'mpc_pi':
            start_msg = '预测+PI控温已启动。按方案行继续执行。'
        else:
            message = ('按方案行继续执行，PID调节交流有功功率。' if getattr(s,'program',None) else
                       'PID调节交流有功功率。' if getattr(s.controls,'drive_source',None) == 'manual' else
                       '方案暂停，PID调节交流有功功率。')
            start_msg = 'SIMC-PI 已接管。' if bumpless else '交流PID已启动。'+message
        self.announce(start_msg, configuration_result=True if (bumpless or predictive) else None)
        publish_clock(s)

    def power_target_reached(self, measured, target):
        return abs(measured - target) <= max(.02, target * self.owner.cfg.power_tolerance_rel)

    def start_when_sampled(self, samples):
        if self.pending_start is None:
            return
        s = self.owner
        profile = s.drive_profile
        direct_start = profile is not None and profile.manual_pid_settings is not None
        startup_power = None
        try:
            if not s.controls.acquisition.is_set():
                raise ValueError('2700采集已停止，已取消启动PID')
            if direct_start:
                if s.stop.is_set() or s.exit_requested or not s.controls.drive.is_set():
                    self.stop()
                    return
                if s.shutdown.pending:
                    return
                drive = s.clients.get('drive')
                if not drive or not drive.ready or not drive.measurement:
                    return
                startup_power = profile.steps[0].value
                if startup_power == 0:
                    if not self.drive_is_at_zero(drive):
                        return
                else:
                    if not drive.output_on or 'set' in drive.pending.values():
                        return
                    power = drive.measurement['power']
                    if power <= 0 or not self.power_target_reached(power, startup_power):
                        return
            else:
                self.check_drive()
            if not self.valid_samples(samples):
                return
            settings = self.pending_start
            self.pending_start = None
            self.start(settings=settings, startup_power=startup_power)
        except ValueError as exc:
            self.pending_start = None
            self.announce('PID请求未执行：'+str(exc))
            if direct_start:
                s.shutdown.request(drive=True)

    def valid_samples(self, samples):
        s = self.owner
        if not samples or len(samples) != len(s.cfg.channels) or s.measurement_errors:
            return False
        return all(t is not None and math.isfinite(t) and c.min_temperature <= t < c.max_temperature
                   for c, r, t, stamp, at in samples)

    def update(self, samples):
        if not self.active or not samples:
            return
        if not self.valid_samples(samples):
            raise ValueError('交流PID测温无效或越限')
        reference = next(row for row in samples if row[0].channel == self.owner.cfg.reference_channel)
        self.controller.update(reference[2]+273.15, reference[4])
        if self.control_mode == 'mpc':
            prefix = f"预测控温(MPC·{getattr(self.controller, 'phase_label', '预测')})"
        elif self.control_mode in FINE_MODES:
            pi = self.controller.pi
            self.owner.controller.fine_tolerance_rel = pi.fine_tolerance if pi and pi.fine else None
            name = '神经网络+PI' if self.control_mode == 'neural_pi' else '精细PI对照'
            prefix = f'{name}({self.controller.phase_label})'
        elif self.control_mode == 'mpc_pi':
            prefix = f"预测+PI控温({getattr(self.controller, 'phase_label', '接近')})"
        else:
            prefix = '交流PID控温中'
        message = (f'{prefix}，按方案行继续执行。' if getattr(self.owner,'program',None) else
                   f'{prefix}。' if getattr(self.owner.controls,'drive_source',None) == 'manual' else
                   f'{prefix}，方案暂停。')
        self.announce(message, log=False)

    def step(self):
        return Step(0., 'power', self.controller.output)

    def stop(self, reason='已手动停止交流PID，恢复驱动方案。'):
        if self.pending_start is not None:
            self.pending_start = None
            self.announce('已取消启动交流PID。')
        if not self.active:
            return
        s = self.owner
        if not getattr(s,'program',None):s.drive_epoch += s.now()-self.paused_at
        if s.sequencer:
            s.sequencer.completed_pid_stages.add(s.sequencer.index)
        self.controller = None
        self.control_mode = 'pid'
        self.paused_at = None
        drive = s.clients.get('drive')
        s.controller = DriveController(s.cfg)
        s.controller.voltage = drive.setting if drive else 0.
        self.announce(reason)
        publish_clock(s)

    def command(self, command):
        try:
            if command['kind'] != 'pid_stop' and getattr(self.owner, 'pending_drive_limits', None) is not None:
                raise ValueError('请等待交流保护上限应用完成')
            token = command.get('token')
            if token is not None and token != self.owner.drive_started_at:
                raise ValueError('交流驱动会话已变化，请重新操作PID')
            if command['kind'] == 'pid_configure':
                self.configure(command['settings'])
            elif command['kind'] in ('pid_start', 'pid_start_from_zero'):
                s = self.owner
                from_zero = command['kind'] == 'pid_start_from_zero'
                if getattr(s,'program',None):
                    raise ValueError('功能方案运行中，请通过操作行选择PID控温')
                if self.pending_start is not None:
                    return
                self.check_drive(require_zero=from_zero)
                if s.performance and s.performance.phase not in ('complete', 'aborted'):
                    raise ValueError('方案测试尚未完成，请通过测试行的PID目标启用控温')
                values = command.get('settings')
                settings = replace(PIDSettings(**values) if values is not None else self.settings, max_power=s.cfg.max_power)
                settings.validate(s.cfg)
                if from_zero:
                    if s.controls.drive_source != 'manual' or not s.drive_profile.holds_zero_output:
                        raise ValueError('仅手动驱动设为零时可从PID功率下限启动')
                    profile = Profile.manual_pid_start(settings)
                    profile.validate(s.cfg)
                    s.drive_profile = profile
                    s.sequencer = Sequencer(profile)
                    heater = s.clients.get('heater')
                    if heater and not heater.off_confirmed:
                        s.shutdown.request()
                self.pending_start = settings
                if not s.controls.acquisition.is_set():
                    s.controls.start_acquisition()
                    s.emit('acquisition_starting', '正在随交流PID启动2700采集…')
                self.announce('等待有效测温和交流启动功率达标后接管…' if from_zero else
                              '等待2700完成一轮有效测温后启动交流PID…')
            elif command['kind'] == 'pid_stop':
                s = self.owner
                profile = getattr(s, 'drive_profile', None)
                if profile and profile.manual_pid_settings is not None and (self.active or self.pending_start is not None):
                    s.shutdown.request(drive=True)
                    return
                if getattr(s,'program',None) and self.active:
                    s.program.abort('已手动停止PID')
                    s.shutdown.request(drive=True)
                    return
                if self.active and s.performance and s.performance.phase not in ('complete','aborted'):
                    s.abort_performance('交流PID已手动停止')
                else:
                    self.stop()
        except (ValueError, TypeError) as exc:
            result = False if command['kind'] == 'pid_configure' else None
            self.announce('PID请求未执行：'+str(exc), configuration_result=result)
