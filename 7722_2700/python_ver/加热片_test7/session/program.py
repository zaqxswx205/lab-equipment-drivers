"""Execute format-2 rows once, in order; retained outputs are independent."""
import csv
from datetime import datetime
import math
from pathlib import Path

from profile.functional import AUTO_TEMPERATURE_TRIGGERS, TIME_TRIGGERS
from profile.model import Step
from session.manual_power import ManualPower
from session.pid import PIDPowerOutOfRange
from stability import Stability


class FunctionalProgram:
    def __init__(self, owner):
        self.s=owner
        self.power=ManualPower(self)
        self.index=-1
        self.drive_step=Step(0.,'voltage',0.)
        self.heater_target=0.
        self.applied=False
        self.done=True
        self.aborted=False
        self.manual=False
        self.stability=None
        self.qualified=[]
        self.last_sample=None
        self.scheme_epoch=None
        self.forced=None
        self.waiting_for_rise = None
        self.detail=self.summary=None

    @property
    def row(self):
        return self.s.drive_profile.steps[self.index].actions if self.index>=0 else None

    @property
    def testing(self):
        return bool(self.row and self.row['stability_mode']!='none' and not self.done and not self.aborted)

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

    def enter(self,index,override=None):
        s=self.s;row=override or s.drive_profile.steps[index].actions
        mode=row['mode']
        if mode=='pid':
            target=float(row['value'])
            if not s.pid.active or s.pid.settings.target_k!=target:
                s.pid.stop('方案切换PID目标。')
                s.pid.start(target)
        self.waiting_for_rise = None
        self.index=index;s.sequencer.index=index
        self.done=False;self.applied=False;self.manual=False
        self.last_sample=None;self.qualified=[]
        self.started_at=s.now()
        if mode in ('voltage','power','off'):
            s.pid.stop('方案切换交流控制方式，退出PID。')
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
        self.notify(f'操作行{index+1}已执行：交流{mode}；加热{heater}；判定{row["stability_mode"]}。')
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
        return abs(drive.measurement[key]-self.drive_step.value)<=tolerance

    def tick(self,samples,valid):
        s=self.s
        if self.aborted or self.power.paused or not s.controls.drive.is_set() or s.exit_requested:return
        drive=s.clients.get('drive')
        if not drive or not drive.ready or drive.failed or s.drive_started_at is None:return
        if s.shutdown.pending:return
        reference=next((row[2] for row in (samples or s.last_round or []) if row[0].channel==s.cfg.reference_channel),None) if valid else None
        if self.done and self.index+1<len(s.drive_profile.steps):
            row=s.drive_profile.steps[self.index+1].actions
            if self.forced is not None or self.condition(row,reference):
                if (self.forced or row)['mode']=='pid' and (not valid or 'set' in drive.pending.values()):return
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
            if self.stability is None:self.done=True
            self.ready()
        if self.testing and self.applied and samples and valid:
            self.record_test(samples)

    def advance(self,index=None):
        if self.testing and self.applied and not self.power.paused and (index is None or index==self.index):self.manual=True

    def reset_test(self, message='PID参数已更新，当前测试重新判稳。'):
        if self.testing:
            self.stability.reset();self.qualified=[];self.manual=False
            self.notify(message)

    def open_records(self):
        if self.detail:return
        prefix=('SIM_' if self.s.simulation else '')+datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        self.detail=(Path(self.s.output_dir)/(prefix+'_functional_detail.csv')).open('x',encoding='utf-8-sig',newline='')
        self.summary=(Path(self.s.output_dir)/(prefix+'_functional_summary.csv')).open('x',encoding='utf-8-sig',newline='')
        self.detail_writer=csv.writer(self.detail);self.summary_writer=csv.writer(self.summary)
        self.detail_writer.writerow(['timestamp','row','target_K','temperature_K','heater_target_W','heater_power_W','ac_power_W','pid_target_W','qualified','kp','ki','kd'])
        self.summary_writer.writerow(['row','outcome','target_K','heater_target_W','n','span_s','temperature_mean_K','ac_mean_W','ac_min_W','ac_max_W','ac_std_W'])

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
        self.detail_writer.writerow([ref[3].isoformat(),self.index+1,self.target,value,self.heater_target,
            heater.measurement['power'] if heater and heater.measurement else 0.,power,
            s.pid.step().value if settings else '',qualified,
            settings.kp if settings else '',settings.ki if settings else '',settings.kd if settings else ''])
        self.detail.flush()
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
            math.sqrt(math.fsum((p-mean)**2 for p in powers)/len(powers)) if powers else ''])
        self.summary.flush()

    def abort(self,reason):
        if self.aborted:return
        if self.testing:self.summarize('aborted')
        self.aborted=True;self.power.abort();self.ready()
        self.notify('方案已终止：'+reason)

    def rewind(self,index):
        if self.testing:self.summarize('rollback')
        self.close()
        ac=('voltage',0.);heater=0.
        for step in self.s.drive_profile.steps[:index+1]:
            row=step.actions
            if row['mode']!='keep':ac=(row['mode'],float(row['value']) if row['mode']!='off' else 0.)
            if row['heater_action']=='off':heater=0.
            elif row['heater_action']=='power':heater=float(row['heater_w'])
        row=dict(self.s.drive_profile.steps[index].actions,mode=ac[0],value=str(ac[1]),
                 heater_action='power' if heater else 'off',heater_w=str(heater))
        self.index=index-1;self.done=True;self.aborted=False;self.forced=row
        self.waiting_for_rise = None
        self.heater_target=0.
        self.s.performance_heater_w=None
        self.scheme_epoch=self.s.now()-max([float(step.actions['seconds']) for step in self.s.drive_profile.steps[:index+1]
                                          if step.actions['trigger'] in TIME_TRIGGERS]+[0.])

    def close(self):
        for stream in (self.detail,self.summary):
            if stream:stream.close()
        self.detail=self.summary=None
