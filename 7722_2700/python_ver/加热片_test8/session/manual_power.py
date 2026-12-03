"""Temporary AC power control while a functional drive program is paused."""
import math

from profile.controller import DriveController
from profile.model import Step
from session.timing import publish_clock


class ManualPower:
    def __init__(self, program):
        self.program = program
        self.s = program.s
        self.paused_at = None
        self.waiting_row = None
        self.pid_target = None
        self.target = None
        self.step = None

    @property
    def paused(self):
        return self.paused_at is not None

    def emit(self, message='', *, error=False):
        self.s.emit('manual_power', dict(paused=self.paused, target=self.target,
                    waiting_for_pid=self.waiting_row is not None, can_pid=self.pid_target is not None,
                    tracking=self.step is not None and self.step.mode == 'power',
                    message=message, error=error))
        if message:
            self.s.logger.log('MANUAL_POWER '+message)

    def set_step(self, step, drive):
        self.step = step
        self.s.controller = DriveController(self.s.cfg)
        self.s.controller.voltage = drive.setting

    def pause(self, drive, *, waiting_row=None, pid_target=None):
        s = self.s
        self.paused_at = s.now()
        self.waiting_row = waiting_row
        self.pid_target = pid_target
        s.pid.stop('方案已暂停，交流PID已交出控制。')
        self.set_step(Step(0., 'voltage', drive.setting), drive)
        self.program.ready()
        publish_clock(s)

    def wait_for_pid(self, index, row, drive, error):
        actions = row or self.s.drive_profile.steps[index].actions
        self.pause(drive, waiting_row=(index, row), pid_target=float(actions['test_target_k']))
        self.emit(f'操作行{index+1}等待 PID 接管：{error}。请在7722交流驱动中手动接管功率。', error=True)

    def clear(self):
        self.paused_at = self.waiting_row = self.pid_target = self.target = self.step = None

    def abort(self):
        if self.paused:
            self.clear()
            self.emit()

    def command(self, command):
        s, program = self.s, self.program
        drive = s.clients.get('drive')
        try:
            if command.get('token') != s.drive_started_at:
                raise ValueError('交流驱动会话已变化')
            if (program.aborted or s.stop.is_set() or s.exit_requested or s.shutdown.pending
                    or s.rollback.pending or s.pending_drive_limits is not None or s.faults
                    or not s.controls.drive.is_set() or not drive or not drive.ready or drive.failed
                    or drive.closing or not drive.output_on or not drive.measurement):
                raise ValueError('请在交流驱动正常运行且输出开启时操作')
            action = command['action']
            if program.trial:
                raise ValueError('SIMC 参数整定期间不能手动接管功率；可停止驱动结束试验')
            if (drive.measurement_at is None or s.now()-drive.measurement_at > max(s.cfg.heartbeat_timeout, 2*s.cfg.interval)
                    or action in ('pid', 'restore') and 'set' in drive.pending.values()):
                raise ValueError('请等待当前调压完成及新的交流实测值')
            if action == 'start':
                if not self.paused:
                    self.pause(drive, pid_target=s.pid.settings.target_k if s.pid.active else None)
                if self.target is None:
                    self.target = drive.measurement['power']
                    if 0 < self.target <= s.cfg.max_power*.95:
                        self.set_step(Step(0., 'power', self.target), drive)
                if self.step.mode == 'voltage':
                    self.emit('方案已暂停，保持当前交流电压。请输入允许范围内的正功率目标。')
                else:
                    self.emit('方案已暂停，交流进入手动恒功率控制。')
                return
            if not self.paused or self.target is None:
                raise ValueError('请先手动接管功率')
            if action == 'target':
                target = float(command['target'])
                if not math.isfinite(target) or not 0 < target <= s.cfg.max_power*.95:
                    raise ValueError(f'手动目标须大于 0 W 且不超过 {s.cfg.max_power*.95:g} W；关断请使用停止驱动')
                if target != self.target or self.step.mode != 'power':
                    self.set_step(Step(0., 'power', target), drive)
                    self.target = target
                self.emit(f'已提交手动功率目标 {target:g} W，等待实测跟踪。')
                return
            if action == 'pid':
                if self.pid_target is None:
                    raise ValueError('当前方案位置没有待接管的 PID 目标')
                if self.step.mode != 'power' or not s.pid.power_target_reached(drive.measurement['power'], self.target):
                    raise ValueError('请先等待实测功率达到手动目标')
                if self.waiting_row is not None:
                    program.enter(*self.waiting_row)
                else:
                    s.pid.start(self.pid_target)
            elif action == 'restore':
                if self.pid_target is not None:
                    raise ValueError('此处需交给 PID 并继续方案')
                self.set_step(program.drive_step, drive)
            else:
                raise ValueError('未知的手动功率操作')
            if program.testing:
                program.reset_test('恢复方案，当前测试重新判稳。')
                program.applied = False
            paused_for = s.now()-self.paused_at
            program.scheme_epoch = (program.scheme_epoch or s.drive_started_at) + paused_for
            if program.applied_at is not None:
                program.applied_at += paused_for
            self.clear()
            program.ready()
            publish_clock(s)
            self.emit('已交给 PID，继续原方案。' if action == 'pid' else '已恢复原方案设定。')
        except (ValueError, TypeError) as exc:
            self.emit('手动功率操作未执行：'+str(exc), error=True)
