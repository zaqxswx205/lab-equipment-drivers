"""Freeze control during a meter outage and supervise the still-live power devices."""
from collections import deque
from statistics import mean

from profile.controller import DriveController, power_tolerance
from profile.sequencer import Sequencer


class MeterRecovery:
    def __init__(self, owner):
        self.s = owner
        self.phase = None
        self.tripped = False
        self.history = deque()
        self.history_controller = None
        self.targets = {}
        self.configured = set()

    def optical(self, role):
        s = self.s
        data = s.camera
        if data.get('state') == 'scanned' and 0 <= s.now()-data['monotonic'] <= 15:
            return data.get('optical', {}).get('AC' if role == 'drive' else 'DC')

    def optical_off(self, role, requested):
        reading = self.optical(role)
        since = self.s.camera.get('optical', {}).get('since')
        return bool(reading and requested is not None and since is not None and since >= requested
                    and (reading.get('dark') or reading.get('power') == 0 or bool(reading.get('protection'))))

    def record(self, at, power):
        s = self.s
        if self.phase or not s.pid.active:
            self.history.clear()
            return
        if (self.history_controller is not s.pid.controller or self.history and
                not 0 < at-self.history[-1][0] <= s.cfg.heartbeat_timeout):
            self.history.clear()
        self.history_controller = s.pid.controller
        self.history.append((at, power))
        while len(self.history) > 1 and self.history[1][0] <= at-60:
            self.history.popleft()

    def baseline(self):
        s = self.s
        if (not self.history or self.history_controller is not s.pid.controller
                or self.history[-1][0]-self.history[0][0] < 60
                or s.now()-self.history[-1][0] > s.cfg.heartbeat_timeout):
            return None
        values = [w for _, w in self.history]
        average = mean(values)
        if max(abs(w-average) for w in values) <= power_tolerance(average, s.cfg.pid_power_tolerance_rel):
            return average

    def notice(self, message):
        self.s.logger.log('METER_RECOVERY ' + message)
        self.s.emit('recovery_status', message)

    def trip(self, reason):
        s = self.s
        self.phase = None
        self.tripped = True
        self.history.clear()
        s.shutdown.parallel = True
        s.fault('meter', reason)

    def meter_lost(self, reason):
        s = self.s
        s.samples.clear()
        s.last_round = None
        s.clients['meter'].ready = False
        s.faults['meter'] = reason
        self.meter_after = s.now()
        if self.phase:
            if self.phase in ('configure', 'ramp'):
                self.isolate('恢复过程中再次失去测温')
            return True
        devices = {role: dev for role, dev in s.clients.items() if role != 'meter'}
        if (not devices or s.shutdown.pending or s.exit_requested or s.stop.is_set() or s.rollback.pending
                or s.pending_drive_limits is not None or any(d.closing for d in devices.values())):
            return False
        self.phase = 'hold'
        self.started = s.now()
        self.targets = {role: (d.output_on, d.setting) for role, d in devices.items()}
        if any(not d.identity or d.measurement is None for d in devices.values()):
            self.trip('失联前电源状态未建立')
            return True
        heater = devices.get('heater')
        self.heating = bool(heater and heater.output_on and heater.measurement['power'] > 0)
        self.base = self.baseline() if s.pid.active else None
        self.notice('2700通信中断，暂停方案及调压，保持最后输出并监护功率。' + reason)
        from session.timing import publish_clock
        publish_clock(s, meter_hold=True)
        if s.pid.active and self.base is None:
            self.trip('控温功率缺少失联前连续稳定60秒的基准')
        return True

    def isolate(self, reason):
        s = self.s
        if self.phase != 'isolate':
            self.phase = 'isolate'
            self.configured.clear()
            self.retry_at = 0.
            self.isolated_at = s.now()
            self.last_visual_state = None
            for role in self.targets:
                dev = s.clients[role]
                dev.off_requested_at = None
                dev.off_confirmed = False
                dev.serial_off = False
                dev.request('inhibit')
            self.notice(reason + '；分别向可通信电源发送关闭指令，等待相机及通信恢复。')

    def healthy_round(self):
        s = self.s
        return ('meter' in s.clients and s.clients['meter'].ready and 'meter' not in s.faults and s.pid.valid_samples(s.last_round)
                and all(row[4] >= self.meter_after for row in s.last_round)
                and s.now()-min(r[4] for r in s.last_round) <=
                max(s.cfg.heartbeat_timeout, len(s.cfg.channels)*(s.cfg.interval+s.cfg.settle+8*s.cfg.timeout)))

    def tick(self):
        s = self.s
        if not self.phase:
            return False
        if (s.stop.is_set() or s.shutdown.pending or not s.controls.acquisition.is_set()
                or any(getattr(s.controls, r).is_set() != (r in self.targets) for r in ('drive','heater'))):
            self.trip('用户停止、控制状态改变或保护关断，取消自动恢复')
            return False
        now = s.now()
        devices = {role: s.clients[role] for role in self.targets}
        live = all(d.ready and not d.failed and d.measurement_at is not None
                   and now-d.measurement_at <= s.cfg.heartbeat_timeout for d in devices.values())
        if not live and self.phase != 'isolate':
            self.isolate('测温失联期间电源回读中断')
        if self.phase == 'hold':
            observations = {role: self.optical(role) for role in devices}
            if (s.camera.get('optical', {}).get('since') or 0) < self.started:
                observations.clear()
            if any(v and v['dark'] for v in observations.values()):
                self.isolate('固定面板暗屏')
                return True
            for role, d in devices.items():
                visual = observations.get(role)
                values = [d.measurement['power']]
                if visual and visual['power'] is not None:
                    values.append(visual['power'])
                if role == 'heater' and self.heating and min(values) <= 0:
                    self.trip('测温中断期间原有加热功率归零')
                    return True
                if role == 'drive' and self.base is not None and max(values) > self.base+10:
                    self.trip(f'交流功率超过稳定基准 {self.base:.2f} W 加 10 W')
                    return True
            if self.phase == 'hold' and self.healthy_round():
                self.resume()
            return True
        if self.phase == 'isolate':
            states = []
            for role in devices:
                reading = self.optical(role)
                if self.optical_off(role, self.isolated_at):
                    state = '暗屏' if reading['dark'] else '功率为零'
                else:
                    state = '关断未确认'
                states.append(('交流' if role == 'drive' else '加热') + state)
            if states != self.last_visual_state:
                self.last_visual_state = states
                self.notice('故障关断相机监护：' + '，'.join(states))
            if now >= self.retry_at:
                for role, d in devices.items():
                    if d.ready and not d.failed and (not d.off_confirmed or d.off_requested_at is None):
                        d.request('off')
                self.retry_at = now+1
            if not live or not self.healthy_round():
                return True
            for role, d in devices.items():
                visual = self.optical(role)
                if (not d.off_confirmed or d.off_requested_at is None or d.pending or
                    not s.simulation and (not self.optical_off(role, d.off_requested_at)
                                          or visual['dark'])):
                    return True
            self.phase = 'configure'
            self.configuring_at = now
            for d in devices.values():
                d.request('resume')
                d.request('configure_zero')
            return True
        if not self.healthy_round():
            self.isolate('恢复测温数据失效')
            return True
        if self.phase == 'configure' and self.configured == set(devices):
            if any(d.measurement_at < self.configuring_at for d in devices.values()):
                return True
            if any(d.output_on or d.measurement['power'] > .02 for d in devices.values()):
                self.trip('恢复前电源回读未回到零输出')
                return True
            if 'drive' in devices and s.controls.drive_source == 'profile':
                self.restart_program()
                return True
            self.phase = 'ramp'
            self.last_ramp = now
            self.notice('通信及关断已确认，开始按斜率恢复手动输出。')
        if self.phase == 'ramp' and now-self.last_ramp >= s.cfg.interval:
            dt = min(now-self.last_ramp, s.cfg.interval)
            self.last_ramp = now
            for role in ('drive', 'heater'):
                if role not in devices:
                    continue
                d = devices[role]
                enabled, target = self.targets[role]
                if d.pending or d.measurement_at < self.isolated_at:
                    break
                if enabled and (not d.output_on or abs(d.setting-target) > 1e-6):
                    d.request('set', voltage=min(target, d.setting+s.cfg.power_slew_v_s*dt), enabled=True)
                    break
            else:
                self.resume()
        return True

    def resume(self):
        s = self.s
        elapsed = s.now()-self.started
        self.phase = None
        self.history.clear()
        if s.drive_epoch is not None:
            s.drive_epoch += elapsed
        if s.pid.active:
            s.pid.paused_at += elapsed
            s.pid.controller.last_at = None
        for role, ctrl in [('drive', s.controller), ('heater', s.heater_controller)]:
            if ctrl and role in self.targets:
                ctrl.voltage = s.clients[role].setting
                ctrl.outside_since = ctrl.last_measurement_at = None
        if s.performance:
            s.performance.reset_stability()
            if s.performance.paused_at is not None:
                s.performance.paused_at += elapsed
        p = s.program
        if p:
            p.scheme_epoch = (p.scheme_epoch or s.drive_started_at)+elapsed
            if p.applied_at is not None:
                p.applied_at += elapsed
            if p.power.paused:
                p.power.paused_at += elapsed
            p.reset_test()
            if p.trial:
                p.close_trial()
                p.enter(p.index)
        self.notice('2700完整有效采样及电源回读已恢复，继续原控制状态。')

    def restart_program(self):
        from session.program import FunctionalProgram
        from performance import PerformanceRun
        s = self.s
        self.phase = None
        self.history.clear()
        s.pid.stop('通信恢复，从方案首行重新启动。')
        if s.program:
            s.program.abort('复合通信故障，重新执行方案')
            s.program.close()
            s.program = FunctionalProgram(s)
        if s.performance:
            s.performance.close('communication_restart')
            s.performance = s.controls.performance = PerformanceRun(s.performance.points)
        s.drive_epoch = s.drive_started_at = s.now()
        s.sequencer = Sequencer(s.drive_profile)
        s.controller = DriveController(s.cfg)
        s.current_step = s.performance_step = s.performance_heater_w = None
        s.temperature_trigger_used = False
        s.controls.drive_ready.clear()
        s.controls.heater.clear()
        self.notice('2700及电源恢复，已确认零输出并重设保护，从方案第一行开始。')
