"""Execute format-2 rows once, in order; retained outputs are independent."""
import csv
from dataclasses import replace
from datetime import datetime
import math
from pathlib import Path

from profile.functional import AUTO_TEMPERATURE_TRIGGERS, FINE_MODES, COMPLETION, HEATERS, MODES, SIMC_MODES, TEMP_CONTROL_MODES, TIME_TRIGGERS
from profile.controller import DriveController, power_tolerance
from profile.model import Step
from session.manual_power import ManualPower
from session.pid import PIDPowerOutOfRange
from session.simc import SimcTrial
from stability import HoldStats, HoldWindow, Stability


class FunctionalProgram:
    def __init__(self, owner):
        self.s=owner
        self.power=ManualPower(self)
        self.index=-1
        self.drive_step=Step(0.,'voltage',0.)
        self.heater_target=0.
        self.applied=False
        self.applied_at=None
        self.done=True
        self.aborted=False
        self.manual=False
        self.stability=None
        self.hold_window = HoldWindow()
        self.qualified=[]
        self.last_sample=None
        self.scheme_epoch=None
        self.forced=None
        self.waiting_for_rise = None
        self.detail=self.summary=None
        self.trial = None
        self.tuned = None
        self.original_pid_settings = None

    @property
    def row(self):
        return self.s.drive_profile.steps[self.index].actions if self.index>=0 else None

    @property
    def testing(self):
        return bool(self.row and self.row['stability_mode']!='none' and not self.done and not self.aborted)

    @property
    def timed_voltage(self):
        return bool(self.row and self.row['trigger']=='time' and self.row['mode']=='voltage'
                    and self.row['heater_action']=='keep' and self.row['stability_mode']=='none'
                    and not self.aborted and not self.power.paused)

    def elapsed(self):
        now = self.power.paused_at if self.power.paused else self.s.now()
        return max(0.,now-(self.scheme_epoch or self.s.drive_started_at))

    def notify(self,text):
        self.s.emit('performance_status',text)
        self.s.logger.log('PROGRAM '+text)

    def ready(self):
        self.s.emit('program_test_ready',dict(ready=self.testing and self.applied and not self.power.paused,index=self.index))

    def condition(self,row,reference):
        trigger = row['trigger']
        if trigger in ('immediate', 'completed'):
            return True
        if trigger in TIME_TRIGGERS and self.elapsed() >= float(row['seconds']):
            if trigger=='time' and self.timed_voltage and self.applied_at is not None:
                hold = float(row['seconds']) - float(self.row['seconds'])
                return self.s.now() - self.applied_at >= hold
            return True
        if trigger == 'time' or reference is None:
            return False

        difference = reference + 273.15 - float(row['temperature'])
        if trigger in AUTO_TEMPERATURE_TRIGGERS:
            # Use the first valid reading while waiting for this row to select a direction.
            if self.waiting_for_rise is None:
                self.waiting_for_rise = difference < 0
            rising = self.waiting_for_rise
        else:
            rising = trigger == 'temperature_rise'
        return difference >= -1e-9 if rising else difference <= 1e-9

    def skip_tuning(self, index):
        profile = self.s.drive_profile
        return (profile.reuse_simc and profile.steps[index].actions['mode'] in SIMC_MODES
                and 'simc_kp' in profile.steps[index+1].actions)

    def enter(self,index,override=None):
        s=self.s;row=override or s.drive_profile.steps[index].actions
        mode=row['mode']
        if mode in TEMP_CONTROL_MODES:
            target=float(row['test_target_k'])
            if mode == 'pid':
                follows_simc = index > 0 and s.drive_profile.steps[index-1].actions['mode'] in SIMC_MODES
                fit = self.tuned if follows_simc else None
                saved = s.drive_profile.reuse_simc and 'simc_kp' in row
                if follows_simc and fit is None and not saved:
                    raise ValueError('本行缺少有效的 SIMC 整定结果')
                if saved or fit is not None or not s.pid.active or s.pid.control_mode != 'pid' or s.pid.settings.target_k!=target:
                    s.pid.stop('方案切换PID目标。')
                    base_settings = self.original_pid_settings or s.pid.settings
                    settings = replace(base_settings, target_k=target)
                    if fit:
                        settings = replace(settings, kp=fit.kp, ki=fit.ki, kd=0.)
                    elif saved:
                        settings = replace(settings, kp=float(row['simc_kp']), ki=float(row['simc_ki']), kd=0.)
                    s.pid.start(target, settings=settings, bumpless=saved or fit is not None, control_mode='pid')
                    self.original_pid_settings = base_settings if saved or fit else None
                    if fit:
                        self.tuned = None
            else:
                if not s.pid.active or s.pid.control_mode != mode or s.pid.settings.target_k != target:
                    s.pid.stop('方案切换控温方式或目标。')
                    base_settings = self.original_pid_settings or s.pid.settings
                    settings = replace(base_settings, target_k=target)
                    s.pid.start(target, settings=settings, control_mode=mode)
                    self.original_pid_settings = None
        self.waiting_for_rise = None
        self.index=index;s.sequencer.index=index
        self.done=False;self.applied=False;self.manual=False
        self.applied_at=None
        self.last_sample=None;self.qualified=[]
        self.hold_window.clear()
        self.started_at=s.now()
        if mode in SIMC_MODES:
            if self.skip_tuning(index):
                self.tuned = self.stability = None
                self.done = self.applied = True
                self.notify(f'第{index+1}行沿用方案中的 SIMC 参数，跳过整定。')
                self.ready()
                return
            target = float(s.drive_profile.steps[index+1].actions['test_target_k'])
            if mode=='simc_auto':
                drive = s.clients['drive']
                if not drive.output_on or not drive.measurement or s.now()-drive.measurement_at>s.cfg.heartbeat_timeout:
                    raise ValueError('自动整定需要有效的交流功率回读')
                base = min(s.pid.settings.max_power, max(.02, s.pid.settings.min_power, drive.measurement['power']))
                pulse = window = None
            else:
                base = float(row['simc_base_w'] or s.drive_profile.steps[index-1].actions['value'])
                pulse = float(row['value'])
                window = float(row['simc_window_s'])
                if not all(s.pid.settings.min_power <= value <= s.pid.settings.max_power for value in (base, pulse)):
                    raise ValueError('基准和脉冲功率超出当前 PID 功率范围')
            self.tuned = None
            floor = float(row['simc_floor_k']) if row['simc_floor_k'] else None
            if floor is not None:
                current_k = next(sample[2] for sample in s.last_round if
                                 sample[0].channel==s.cfg.reference_channel)+273.15
                if current_k <= floor:
                    raise ValueError(f'冷头 {current_k:.3f} K 已达到整定下限 {floor:g} K')
            self.trial = SimcTrial(s, index, base, pulse, target, floor, window, self.notify)
            s.controller = DriveController(s.cfg, pid_tracking=True)
            s.controller.voltage = s.clients['drive'].setting
            self.drive_step = Step(0., 'power', base)
            self.stability = None
            self.ready()
            return
        if mode in ('voltage','power','off'):
            s.pid.stop('方案切换交流控制方式，退出PID。')
            self.restore_pid_settings()
            self.drive_step=Step(0.,'voltage' if mode=='off' else mode,0. if mode=='off' else float(row['value']))
        heater=row['heater_action']
        if heater=='off':
            self.heater_target=0.
            s.shutdown.request()
        elif heater=='power':
            self.heater_target=float(row['heater_w'])
            s.performance_heater_w=self.heater_target
            if not s.controls.heater.is_set():s.controls.start_heater()
        self.target=(s.pid.settings.target_k if s.pid.active else
                     float(row['test_target_k']) if row['stability_mode']!='none' else None)
        self.stability=(Stability(row['stability_mode'],float(row['duration_s']),float(row['window_s']),float(row['peak_to_peak_k']))
                        if row['stability_mode']!='none' else None)
        mode_label = MODES.get(mode, mode)
        heater_label = HEATERS.get(heater, heater)
        stability_label = COMPLETION.get(row['stability_mode'], row['stability_mode'])
        self.notify(f'操作行{index+1}已执行：交流{mode_label}；加热{heater_label}；判定{stability_label}。')
        self.ready()

    def settled(self):
        s=self.s;drive=s.clients.get('drive');heater=s.clients.get('heater')
        if s.shutdown.pending or not drive or drive.failed or drive.pending:return False
        if self.heater_target:
            if not heater or heater.failed or not heater.output_on or not heater.measurement:return False
            if abs(heater.measurement['power']-self.heater_target)>max(.02,self.heater_target*s.cfg.power_tolerance_rel):return False
        elif heater and not heater.off_confirmed:return False
        if s.pid.active:return drive.output_on
        if self.drive_step.value==0:return drive.off_confirmed
        if not drive.output_on or not drive.measurement:return False
        key='power' if self.drive_step.mode=='power' else 'voltage'
        tolerance=max(.02,self.drive_step.value*s.cfg.power_tolerance_rel) if key=='power' else max(.01,self.drive_step.value*.01)
        if abs(drive.measurement[key]-self.drive_step.value)<=tolerance:
            return True
        if key == 'power':
            safe_ceiling = s.cfg.max_power * 0.96
            v = drive.measurement.get('voltage') or 0.
            i = drive.measurement.get('current') or 0.
            bound = max(drive.measurement['power'], v * i if v > 0 and i > 0 else 0.)
            if self.drive_step.value >= safe_ceiling - tolerance and bound >= safe_ceiling - tolerance:
                return True
        return False

    def tick(self,samples,valid):
        s=self.s
        if self.aborted or self.power.paused or not s.controls.drive.is_set() or s.exit_requested:return
        drive=s.clients.get('drive')
        if not drive or not drive.ready or drive.failed or s.drive_started_at is None:return
        if s.shutdown.pending:return
        if self.trial:
            try:
                heater = s.clients.get('heater')
                if self.heater_target:
                    if (not heater or heater.failed or not heater.output_on or not heater.measurement
                            or heater.measurement_at is None or s.now()-heater.measurement_at > s.cfg.heartbeat_timeout
                            or abs(heater.measurement['power']-self.heater_target) >
                            power_tolerance(self.heater_target, s.cfg.power_tolerance_rel)):
                        raise ValueError('整定期间加热实测功率未维持原设定')
                elif heater and not heater.off_confirmed:
                    raise ValueError('整定期间加热输出状态发生变化')
                reference = next((row for row in samples if row[0].channel==s.cfg.reference_channel), None) if samples and valid else None
                fit = self.trial.tick(reference)
                self.drive_step = Step(0., 'power', self.trial.target)
                if fit:
                    self.trial.close()
                    self.trial = None
                    self.tuned = fit
                    if not s.simulation and s.drive_profile.source_file:
                        from profile.simc import save_gains
                        try:
                            save_gains(s.drive_profile, self.index + 1, fit)
                        except (OSError, ValueError) as exc:
                            self.notify('本轮整定有效，结果未写入方案：' + str(exc))
                    self.applied = self.done = True
                    self.notify(f'SIMC 整定完成，下一行使用 PI · Kp={fit.kp:.5g} · Ki={fit.ki:.5g} · 有效延迟={fit.effective_delay_s:.1f} s')
            except ValueError as exc:
                s.fault('drive', 'SIMC 整定失败：'+str(exc))
            return
        reference=next((row[2] for row in (samples or s.last_round or []) if row[0].channel==s.cfg.reference_channel),None) if valid else None
        if self.done and self.index+1<len(s.drive_profile.steps):
            row=s.drive_profile.steps[self.index+1].actions
            skip = self.skip_tuning(self.index+1)
            if self.forced is not None or skip or self.condition(row,reference):
                if not skip and (self.forced or row)['mode'] in (*TEMP_CONTROL_MODES, *SIMC_MODES) and (not valid or 'set' in drive.pending.values()):return
                override=self.forced;self.forced=None
                index = self.index+1
                try:
                    self.enter(index,override)
                except PIDPowerOutOfRange as exc:
                    self.power.wait_for_pid(index,override,drive,exc)
                return
        if self.index<0:return
        if not self.applied and self.settled():
            self.applied=True
            self.applied_at = (max(self.started_at, drive.measurement_at)
                               if self.timed_voltage and self.drive_step.value>0 and drive.measurement_at is not None
                               else s.now())
            if self.stability is None:self.done=True
            self.ready()
        if self.testing and self.applied and samples and valid:
            self.record_test(samples)

    def advance(self,index=None):
        if self.testing and self.applied and not self.power.paused and (index is None or index==self.index):self.manual=True

    def reset_test(self, message='PID参数已更新，当前测试重新判稳。'):
        if self.testing:
            self.stability.reset();self.qualified=[];self.manual=False
            self.hold_window.clear()
            self.notify(message)

    def open_records(self):
        if self.detail:return
        prefix=('SIM_' if self.s.simulation else '')+datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        self.detail=(Path(self.s.output_dir)/(prefix+'_functional_detail.csv')).open('x',encoding='utf-8-sig',newline='')
        self.summary=(Path(self.s.output_dir)/(prefix+'_functional_summary.csv')).open('x',encoding='utf-8-sig',newline='')
        self.detail_writer=csv.writer(self.detail);self.summary_writer=csv.writer(self.summary)
        self.detail_writer.writerow(['timestamp','row','target_K','temperature_K','heater_target_W','heater_power_W','ac_power_W','pid_target_W','qualified','kp','ki','kd',
            'control_mode','phase','control_input_K','nn_delta_3_samples_K','nn_rmse_K','persistence_rmse_K','mean9_rmse_K',
            'pi_base_W','nn_trim_W','nn_gate_passed','effective_kp','effective_ki',
            'period_s','combined_delta_K','combined_rmse_K',*HoldStats._fields,'predicted_ripple_K'])
        self.summary_writer.writerow(['row','outcome','target_K','heater_target_W','n','span_s','temperature_mean_K','ac_mean_W','ac_min_W','ac_max_W','ac_std_W',
                                      *HoldStats._fields])

    def record_test(self,samples):
        s=self.s
        ref=next(row for row in samples if row[0].channel==s.cfg.reference_channel)
        at=ref[4]
        if at<self.started_at or self.last_sample is not None and at<=self.last_sample:return
        self.last_sample=at
        drive=s.clients['drive'];heater=s.clients.get('heater')
        value=ref[2]+273.15
        power=drive.measurement['power'] if drive.measurement else None
        qualified=(power is not None and abs(value-self.target)<=float(self.row['temperature_tolerance_k'])+1e-9 and self.settled())
        if s.pid.active and drive.measurement:
            qualified=qualified and abs(power-s.pid.step().value)<=max(.02,s.pid.step().value*s.cfg.power_tolerance_rel)
        if qualified:
            self.qualified.append((at,value,power))
            if self.row['stability_mode']=='peak_to_peak':
                while len(self.qualified)>1 and self.qualified[1][0]<=at-float(self.row['window_s']):self.qualified.pop(0)
        else:self.qualified=[]
        stable=self.stability.update(at,value,qualified)
        self.open_records()
        settings=s.pid.settings if s.pid.active else None
        # This row records the power target in effect BEFORE consuming ref.
        ctrl = s.pid.controller if settings else None
        mode = s.pid.control_mode if settings else ''
        pi = getattr(ctrl, 'pi', None)
        hold = pi if mode in FINE_MODES else None
        net = hold.net if hold else None
        if hold:
            self.hold_window.update(at, value, self.target)
        else:
            self.hold_window.clear()
        window = self.hold_window.stats
        self.detail_writer.writerow([ref[3].isoformat(),self.index+1,self.target,value,self.heater_target,
            heater.measurement['power'] if heater and heater.measurement else 0.,power,
            s.pid.step().value if settings else '',qualified,
            settings.kp if settings else '',settings.ki if settings else '',settings.kd if settings else '',
            mode, getattr(ctrl, 'phase_label', ''), getattr(ctrl, 'last_temperature', None),
            net.prediction if net else None, net.rmse if net else None, net.baseline if net else None, net.mean_rmse if net else None,
            hold.base_w if hold else None, hold.trim_w if hold else None, net.enabled if net else None,
            pi.settings.kp if pi else None, pi.settings.ki if pi else None,
            net.period_s if net else None, net.forecast if net else None, net.forecast_rmse if net else None,
            *(window or (None,)*len(HoldStats._fields)), net.predicted_ripple if net else None])
        self.detail.flush()
        if mode in FINE_MODES:
            stats = f'{ctrl.phase_label}  当前 {value:.4f} K'
            if window and window.hold_count > 1:
                label = '近10分钟' if window.hold_span_s >= 600 else f'累计{int(window.hold_span_s)}秒'
                stats += (f'\n{label}  峰峰值 {window.hold_peak_to_peak_mK:.1f} mK'
                          f'  均温 {window.hold_mean_K:.4f} K'
                          f'\n最低 {window.hold_min_K:.4f} K  最高 {window.hold_max_K:.4f} K')
            s.emit('performance_stats', stats)
        else:
            s.emit('performance_stats',f'操作行{self.index+1}：目标{self.target:g}K；当前{value:.4f}K；交流{power if power is not None else "--"}W；连续达标{self.stability.elapsed_s:.1f}s；'+('达标' if qualified else '等待温度/功率达标'))
        if stable or self.manual:
            self.summarize('manual_complete' if self.manual else self.row['stability_mode']+'_complete')
            self.done=True;self.ready()
            self.notify(f'操作行{self.index+1}测试完成，保留当前交流和加热状态，等待下一行。')

    def summarize(self,outcome):
        self.open_records()
        points=self.qualified;powers=[p[2] for p in points]
        mean=math.fsum(powers)/len(powers) if powers else None
        self.summary_writer.writerow([self.index+1,outcome,self.target,self.heater_target,len(points),
            points[-1][0]-points[0][0] if points else 0,
            math.fsum(p[1] for p in points)/len(points) if points else '',
            mean if powers else '',min(powers) if powers else '',max(powers) if powers else '',
            math.sqrt(math.fsum((p-mean)**2 for p in powers)/len(powers)) if powers else '',
            *(self.hold_window.stats or (None,)*len(HoldStats._fields))])
        self.summary.flush()

    def abort(self,reason):
        if self.aborted:return
        if self.testing:self.summarize('aborted')
        self.close_trial()
        self.aborted=True;self.power.abort();self.ready()
        self.notify('方案已终止：'+reason)

    def rewind(self,index):
        if self.testing:self.summarize('rollback')
        self.close()
        ac=('voltage',0.);heater=0.
        for step in self.s.drive_profile.steps[:index+1]:
            row=step.actions
            mode = row['mode']
            if mode!='keep' and mode not in SIMC_MODES:
                key = 'test_target_k' if mode in TEMP_CONTROL_MODES else 'value'
                ac = (mode, float(row[key]) if mode!='off' else 0.)
            if row['heater_action']=='off':heater=0.
            elif row['heater_action']=='power':heater=float(row['heater_w'])
        row=dict(self.s.drive_profile.steps[index].actions, mode=ac[0],
                 heater_action='power' if heater else 'off',heater_w=str(heater))
        if ac[0] in TEMP_CONTROL_MODES:
            row.update(test_target_k=str(ac[1]), value='')
        else:
            row['value']=str(ac[1])
        self.index=index-1;self.done=True;self.aborted=False;self.forced=row
        self.waiting_for_rise = None
        self.heater_target=0.
        self.s.performance_heater_w=None
        self.scheme_epoch=self.s.now()-max([float(step.actions['seconds']) for step in self.s.drive_profile.steps[:index+1]
                                          if step.actions['trigger'] in TIME_TRIGGERS]+[0.])

    def rewind_index(self, index):
        steps = self.s.drive_profile.steps
        source = next(i for i in range(index, -1, -1) if steps[i].actions['mode'] != 'keep')
        if steps[source].actions['mode'] in SIMC_MODES:
            return source-1
        if steps[source].actions['mode'] in TEMP_CONTROL_MODES:
            target = float(steps[source].actions['test_target_k'])
            for i in range(source-1, -1, -1):
                row = steps[i].actions
                if row['mode'] in SIMC_MODES:
                    return i-1
                if row['mode']!='keep' and (row['mode']!=steps[source].actions['mode'] or float(row['test_target_k'])!=target):
                    break
        return index

    def restore_pid_settings(self):
        if self.original_pid_settings is not None:
            self.s.pid.settings = self.original_pid_settings
            self.original_pid_settings = None

    def close_trial(self):
        if self.trial:
            self.trial.close()
            self.trial = None
        self.tuned = None

    def close(self):
        self.close_trial()
        self.restore_pid_settings()
        for stream in (self.detail,self.summary):
            if stream:stream.close()
        self.detail=self.summary=None
