"""Version 2: ordered conditions and independent AC/heater/test actions."""
import configparser
import io
import math

TRIGGERS = {'immediate': '立即（按行顺序）', 'time': '累计时间到', 'temperature_reached': '温度到达',
            'time_or_temperature_reached': '时间或温度到达', 'completed': '上一测试完成'}
LEGACY_TRIGGERS = {'temperature': '温度降到（旧）', 'temperature_rise': '温度升到（旧）',
                   'time_or_temperature': '时间或温度降到（旧）'}
TRIGGER_LABELS = {**TRIGGERS, **LEGACY_TRIGGERS}
AUTO_TEMPERATURE_TRIGGERS = ('temperature_reached', 'time_or_temperature_reached')
TEMPERATURE_TRIGGERS = (*AUTO_TEMPERATURE_TRIGGERS, *LEGACY_TRIGGERS)
TIME_TRIGGERS = ('time', 'time_or_temperature', 'time_or_temperature_reached')
MODES = {'keep':'保持当前设置', 'voltage':'恒电压(V)', 'power':'恒功率(W)', 'pid':'PID控温(K)', 'off':'关闭输出'}
HEATERS = {'keep':'保持当前设置', 'off':'关闭加热', 'power':'设置功率(W)'}
COMPLETION = {'none':'不判稳', 'manual':'手动结束', 'duration':'持续达标', 'peak_to_peak':'峰峰值判稳'}
COLUMNS = ('stage','trigger','seconds','temperature','mode','value','heater_action','heater_w',
           'stability_mode','test_target_k','temperature_tolerance_k','judgment_s','peak_to_peak_k')


def default_row():
    return dict(trigger='immediate',seconds='0',temperature='',mode='keep',value='',heater_action='keep',
                heater_w='',stability_mode='none',test_target_k='',temperature_tolerance_k='.1',
                duration_s='1800',window_s='1800',peak_to_peak_k='.1')


def is_functional(text):
    p=configparser.ConfigParser(interpolation=None);p.read_string(text)
    return p.getint('Drive','format_version',fallback=1)==2


def rows_from_text(text):
    if not is_functional(text):
        from ui.profile_editor import rows_from_text as legacy_rows
        result=[]
        for old in legacy_rows(text):
            row=default_row()
            row.update({k:old[k] for k in ('trigger','seconds','temperature','mode','value','heater_w',
                                          'duration_s','window_s','peak_to_peak_k','temperature_tolerance_k')})
            row['heater_action']='power' if old['heater_w'].strip() else 'keep'
            row['stability_mode']=old['stability_mode'] if old['heater_w'].strip() else 'none'
            row['test_target_k']=old.get('pid_target_k','').strip() or old['temperature']
            if old.get('pid_target_k','').strip():row.update(mode='pid',value=old['pid_target_k'])
            result.append(row)
        return result
    p=configparser.ConfigParser(interpolation=None);p.read_string(text)
    sections=[s for s in p.sections() if s!='Drive']
    if sections!=[f'Step {i}' for i in range(1,len(sections)+1)]:raise ValueError('操作行须按Step 1、Step 2…连续编号')
    result=[]
    for section in sections:
        row=default_row();row.update(dict(p[section]))
        if p.get('Drive','time_unit',fallback='s')=='min' and row['seconds'].strip():row['seconds']=str(float(row['seconds'])*60)
        if p.get('Drive','temperature_unit',fallback='K').upper()=='C' and row['temperature'].strip():
            row['temperature']=str(round(float(row['temperature'])+273.15,10))
        result.append(row)
    return result


def text_from_rows(rows, original=''):
    if not rows:raise ValueError('至少保留一行操作')
    p=configparser.ConfigParser(interpolation=None)
    p['Drive']=dict(format_version='2',strategy='mixed',time_unit='s',temperature_unit='K')
    for i,row in enumerate(rows,1):
        p[f'Step {i}']={k:str(row.get(k,v)) for k,v in default_row().items()}
    out=io.StringIO();p.write(out)
    return out.getvalue()


def cell_enabled(row,key):
    if key=='stage':return False
    if key=='seconds':return row['trigger'] in TIME_TRIGGERS
    if key=='temperature':return row['trigger'] in TEMPERATURE_TRIGGERS
    if key=='value':return row['mode'] in ('voltage','power','pid')
    if key=='heater_w':return row['heater_action']=='power'
    if key=='test_target_k':return row['stability_mode']!='none' and row['mode']!='pid' and not row.get('_pid_inherited')
    if key=='temperature_tolerance_k':return row['stability_mode']!='none'
    if key=='judgment_s':return row['stability_mode'] in ('duration','peak_to_peak')
    if key=='peak_to_peak_k':return row['stability_mode']=='peak_to_peak'
    return True


def set_cell_value(row,key,value):
    if not cell_enabled(row,key):return False
    if key=='judgment_s':key='window_s' if row['stability_mode']=='peak_to_peak' else 'duration_s'
    if key=='mode' and value!=row['mode'] and value in ('voltage','power','pid'):
        row['value']=''
    row[key]=value
    return True


def validate(rows,cfg,*,warnings=None):
    from .controller import power_tolerance
    from temperature_pid import PIDSettings
    from stability import Stability
    ac=None;heater=0.
    ac_source = None
    if any(r['heater_action']=='power' for r in rows):
        from dataclasses import replace
        replace(cfg,heater_enabled=True).validate()
        if cfg.heater_control!='power':raise ValueError('功能方案的加热设置使用功率，请将加热控制方式设为恒定功率')
        if len({p.strip().upper() for p in (cfg.power_port,cfg.heater_port,cfg.meter_port)})!=3:
            raise ValueError('方案使用加热时，交流电源、加热电源和2700须使用不同串口')
    reference=next((c for c in cfg.channels if c.channel==cfg.reference_channel),None)
    if reference is None:raise ValueError('参考温度通道必须是已添加的采集通道')
    def number(row,key):
        try:value=float(row[key])
        except (ValueError,TypeError):raise ValueError(f'{key}须填写有效数值')
        if not math.isfinite(value):raise ValueError(f'{key}须为有限数值')
        return value
    for i,row in enumerate(rows,1):
        try:
            if row['trigger'] not in TRIGGER_LABELS or row['mode'] not in MODES or row['heater_action'] not in HEATERS or row['stability_mode'] not in COMPLETION:
                raise ValueError('执行条件、交流控制、加热控制或测试判定无效')
            if cell_enabled(row,'seconds') and number(row,'seconds')<0:raise ValueError('累计时间不能为负数')
            if cell_enabled(row,'temperature'):
                if not reference.min_temperature<number(row,'temperature')-273.15<reference.max_temperature:raise ValueError('触发温度须在参考通道保护范围内')
            if row['trigger']=='completed' and (i==1 or rows[i-2]['stability_mode']=='none'):raise ValueError('上一测试完成须紧接一行测试')
            if row['mode'] in ('voltage','power'):
                value=number(row,'value');limit=cfg.max_voltage if row['mode']=='voltage' else cfg.max_power*.95
                if not 0<=value<=limit:raise ValueError('交流设定超出保护范围')
                ac=(row['mode'],value)
                ac_source = i
            elif row['mode']=='off':ac=('voltage',0.)
            elif row['mode']=='pid':
                target = number(row,'value')
                settings = PIDSettings.from_config(cfg,target)
                settings.validate(cfg)
                if not ac or ac[1]<=0:raise ValueError('PID接管前须先设置非零交流驱动')
                if ac[0] == 'power':
                    power = ac[1]
                    limits = f'{settings.min_power:g}–{settings.max_power:g} W'
                    if not settings.min_power <= power <= settings.max_power:
                        raise ValueError(f'第{ac_source}行恒功率设定 {power:g} W 超出 PID 接管范围 {limits}，请调整恒功率设定或 PID 功率范围')
                    tolerance = power_tolerance(power, cfg.power_tolerance_rel)
                    low, high = max(0., power - tolerance), power + tolerance
                    if warnings is not None and (low < settings.min_power or high > settings.max_power):
                        warnings.append(f'第{i}行 PID 接管：第{ac_source}行恒功率设定 {power:g} W，允许偏差对应 '
                                        f'{low:g}–{high:g} W，可能超出 PID 范围 {limits}。')
                ac=('pid',target)
            elif ac is None:raise ValueError('第一行须明确设置交流驱动，不能选择保持')
            if row['heater_action']=='off':heater=0.
            elif row['heater_action']=='power':
                heater=number(row,'heater_w')
                if not 0<heater<=cfg.heater_max_power*.95:raise ValueError('加热功率须大于0且不超过保护的95%')
            if heater and ac[0]!='pid' and ac[1]==0:raise ValueError('关闭交流前须明确关闭加热')
            if row['stability_mode']!='none':
                if ac[0]!='pid' and ac[1]==0:raise ValueError('测试判定需要非零交流驱动')
                target=ac[1] if ac[0]=='pid' else number(row,'test_target_k')
                if not reference.min_temperature<target-273.15<reference.max_temperature:raise ValueError('测试目标须在保护范围内')
                if number(row,'temperature_tolerance_k')<=0:raise ValueError('允许偏差须大于0')
                Stability(row['stability_mode'], number(row,'duration_s'),number(row,'window_s'),number(row,'peak_to_peak_k'))
        except ValueError as exc:raise ValueError(f'操作行{i}：{exc}') from exc


def parse_profile(p):
    from .model import Profile,Step
    out=io.StringIO();p.write(out);rows=rows_from_text(out.getvalue())
    return Profile('mixed',[Step(0.,'voltage',0.,trigger=row['trigger'],actions=row) for row in rows],format_version=2)
