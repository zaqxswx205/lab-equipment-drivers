"""Version 2: ordered conditions and independent AC/heater/test actions."""
import configparser
import io
import math

TRIGGERS = {'immediate': '立即（按行顺序）', 'time': '累计时间到', 'temperature_reached': '温度到达', 'temperature': '温度降到',
            'time_or_temperature_reached': '时间或温度到达', 'completed': '上一测试完成'}
LEGACY_TRIGGERS = {'temperature_rise': '温度升到（旧）',
                   'time_or_temperature': '时间或温度降到（旧）'}
TRIGGER_LABELS = {**TRIGGERS, **LEGACY_TRIGGERS}
AUTO_TEMPERATURE_TRIGGERS = ('temperature_reached', 'time_or_temperature_reached')
TEMPERATURE_TRIGGERS = (*AUTO_TEMPERATURE_TRIGGERS, 'temperature', *LEGACY_TRIGGERS)
TIME_TRIGGERS = ('time', 'time_or_temperature', 'time_or_temperature_reached')
SIMC_MODES = ('simc_auto', 'simc')
FINE_MODES = ('fine_pi', 'neural_pi')
PREDICTIVE_MODES = ('mpc', 'mpc_pi', *FINE_MODES)
TEMP_CONTROL_MODES = ('pid', *PREDICTIVE_MODES)
MODES = {'keep':'保持当前设置', 'voltage':'恒电压(V)', 'power':'恒功率(W)', 'simc_auto':'SIMC自动整定', 'simc':'SIMC手动整定',
         'pid':'PID控温', 'mpc':'预测控温(MPC)', 'mpc_pi':'预测+PI控温',
         'fine_pi':'精细PI（对照）', 'neural_pi':'神经网络+PI（试验）', 'off':'关闭输出'}
HEATERS = {'keep':'保持当前设置', 'off':'关闭加热', 'power':'设置功率(W)'}
COMPLETION = {'none':'不判稳', 'manual':'手动结束', 'duration':'持续达标', 'peak_to_peak':'峰峰值判稳'}
SIMC_FIELDS = ('simc_base_w', 'simc_floor_k', 'simc_window_s')
COLUMNS = ('stage','trigger','seconds','temperature','mode','value','heater_action','heater_w',
           'stability_mode','test_target_k','temperature_tolerance_k','judgment_s','peak_to_peak_k',
           'simc_base_w','simc_floor_k')


def default_row():
    return dict(trigger='immediate',seconds='0',temperature='',mode='keep',value='',heater_action='keep',
                heater_w='',stability_mode='none',test_target_k='',temperature_tolerance_k='.1',
                duration_s='1800',window_s='1800',peak_to_peak_k='.1',simc_window_s='120',
                simc_base_w='',simc_floor_k='')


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
            if old.get('pid_target_k','').strip():row.update(mode='pid',value='')
            result.append(row)
        return result
    p=configparser.ConfigParser(interpolation=None);p.read_string(text)
    sections=[s for s in p.sections() if s!='Drive']
    if sections!=[f'Step {i}' for i in range(1,len(sections)+1)]:raise ValueError('操作行须按Step 1、Step 2…连续编号')
    result=[]
    for section in sections:
        row=default_row();row.update(dict(p[section]))
        if row['mode'] in TEMP_CONTROL_MODES and row['value'].strip():
            row.update(test_target_k=row['value'], value='')
        if p.get('Drive','time_unit',fallback='s')=='min' and row['seconds'].strip():row['seconds']=str(float(row['seconds'])*60)
        if p.get('Drive','temperature_unit',fallback='K').upper()=='C' and row['temperature'].strip():
            row['temperature']=str(round(float(row['temperature'])+273.15,10))
        result.append(row)
    if p.get('Drive','simc_power_input',fallback='delta')=='delta':
        for previous, row in zip(result, result[1:]):
            if previous['mode']=='power' and row['mode']=='simc':
                try:
                    row['value']=format(float(previous['value'])+float(row['value']), '.15g')
                except ValueError:
                    pass  # Validation reports malformed input with its row number.
    return result


def text_from_rows(rows, original=''):
    if not rows:raise ValueError('至少保留一行操作')
    p=configparser.ConfigParser(interpolation=None)
    p['Drive']=dict(format_version='2',strategy='mixed',time_unit='s',temperature_unit='K')
    if any(row.get('mode')=='simc' for row in rows):
        p['Drive']['simc_power_input']='target'
    for i,row in enumerate(rows,1):
        p[f'Step {i}']={k:str(row.get(k,v)) for k,v in default_row().items()
                        if k not in SIMC_FIELDS or row.get('mode')=='simc'
                        or (row.get('mode')=='simc_auto' and k=='simc_floor_k')}
        if row['mode'] == 'pid':
            for key in ('simc_kp', 'simc_ki'):
                if key in row:
                    p[f'Step {i}'][key] = str(row[key])
    out=io.StringIO();p.write(out)
    return out.getvalue()


def duration_field(row):
    if row['mode']=='simc':
        return 'simc_window_s'
    return {'duration':'duration_s', 'peak_to_peak':'window_s'}.get(row['stability_mode'])


def cell_enabled(row,key):
    if key=='stage':return False
    if key=='seconds':return row['trigger'] in TIME_TRIGGERS
    if key=='temperature':return row['trigger'] in TEMPERATURE_TRIGGERS
    if key=='value':return row['mode'] in ('voltage','power','simc')
    if key=='simc_base_w':return row['mode']=='simc'
    if key=='simc_floor_k':return row['mode'] in SIMC_MODES
    if key=='judgment_s':return duration_field(row) is not None
    if row['mode'] in SIMC_MODES and key in ('heater_action','heater_w','stability_mode','test_target_k',
                                     'temperature_tolerance_k','peak_to_peak_k'):
        return False
    if key=='heater_w':return row['heater_action']=='power'
    if key=='test_target_k':return row['mode'] in TEMP_CONTROL_MODES or (row['stability_mode']!='none' and not row.get('_pid_inherited'))
    if key=='temperature_tolerance_k':return row['stability_mode']!='none'
    if key=='peak_to_peak_k':return row['stability_mode']=='peak_to_peak'
    return True


def set_cell_value(row,key,value):
    if not cell_enabled(row,key):return False
    if key=='judgment_s':key=duration_field(row)
    if key=='mode' and value!=row['mode'] and value in ('voltage','power',*TEMP_CONTROL_MODES,*SIMC_MODES):
        row['value']=''
        if value in SIMC_MODES:row.update(heater_action='keep',stability_mode='none')
        if value in TEMP_CONTROL_MODES and row['stability_mode']=='none':
            row['stability_mode']='manual'
    row[key]=value
    return True


def validate(rows,cfg,*,warnings=None):
    from .controller import power_tolerance
    from .simc import pulse_problem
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
            if row['trigger']=='completed' and (i==1 or (rows[i-2]['stability_mode']=='none' and rows[i-2]['mode'] not in SIMC_MODES)):
                raise ValueError('上一测试或整定完成须紧接相应操作行')
            if row['mode'] in ('voltage','power'):
                value=number(row,'value');limit=cfg.max_voltage if row['mode']=='voltage' else cfg.max_power
                if not 0<=value<=limit:raise ValueError('交流设定超出保护范围')
                ac=(row['mode'],value)
                ac_source = i
            elif row['mode']=='off':ac=('voltage',0.)
            elif row['mode'] in SIMC_MODES:
                if i==1 or rows[i-2]['mode']!='power' or ac[1]<=0 or i==len(rows) or rows[i]['mode']!='pid':
                    raise ValueError('SIMC 须插在非零恒功率行与 PID 控温行之间')
                if row['heater_action']!='keep' or row['stability_mode']!='none':
                    raise ValueError('SIMC 整定期间须保持加热设定，并关闭本行判稳')
                if row['mode']=='simc':
                    if number(row,'simc_window_s')<=0:
                        raise ValueError('整定每段时长须大于零')
                    base=number(row,'simc_base_w') if row['simc_base_w'].strip() else ac[1]
                    pulse=number(row,'value')
                    if not all(cfg.pid_min_power<=power<=cfg.pid_max_power and 0<power<=cfg.max_power
                               for power in (base,pulse)):
                        raise ValueError('基准和脉冲功率须为正，并在 PID 功率及交流保护范围内')
                    problem = pulse_problem(base, pulse, cfg.pid_power_tolerance_rel)
                    if problem:
                        raise ValueError(problem)
                target_k = number(rows[i],'test_target_k')
                if row['simc_floor_k'].strip():
                    floor = number(row,'simc_floor_k')
                    if not reference.min_temperature+273.15 <= floor <= target_k:
                        raise ValueError('整定最低温度须在参考通道保护下限与下一行 PID 目标之间')
                if cell_enabled(row,'temperature') and number(row,'temperature')<=target_k:
                    raise ValueError('整定触发温度须高于下一行 PID 目标')
            elif row['mode'] in TEMP_CONTROL_MODES:
                if row['mode'] == 'pid' and ('simc_kp' in row or 'simc_ki' in row):
                    if not all(key in row and number(row, key) > 0 for key in ('simc_kp', 'simc_ki')):
                        raise ValueError('保存的 SIMC 结果须含正数 Kp 和 Ki')
                target = number(row,'test_target_k')
                settings = PIDSettings.from_config(cfg,target)
                settings.validate(cfg)
                if not ac or ac[1]<=0:raise ValueError('控温接管前须先设置非零交流驱动')
                if row['mode'] == 'pid' and ac[0] == 'power' and rows[i-2]['mode'] not in SIMC_MODES:
                    power = ac[1]
                    limits = f'{settings.min_power:g}–{settings.max_power:g} W'
                    if not settings.min_power <= power <= settings.max_power:
                        raise ValueError(f'第{ac_source}行恒功率设定 {power:g} W 超出 PID 接管范围 {limits}，请调整恒功率设定或 PID 功率范围')
                    tolerance = power_tolerance(power, cfg.power_tolerance_rel)
                    low, high = max(0., power - tolerance), power + tolerance
                    if warnings is not None and (low < settings.min_power or high > settings.max_power):
                        warnings.append(f'第{i}行 PID 接管：第{ac_source}行恒功率设定 {power:g} W，允许偏差对应 '
                                        f'{low:g}–{high:g} W，可能超出 PID 范围 {limits}。')
                elif row['mode'] in PREDICTIVE_MODES and ac[0] == 'power' and ac[1] > settings.max_power:
                    if warnings is not None:
                        warnings.append(f'第{i}行 {MODES[row["mode"]]} 接管：第{ac_source}行恒功率 {ac[1]:g} W 高于控温上限 {settings.max_power:g} W，接管后将限幅到 {settings.max_power:g} W。')
                ac=(row['mode'],target)
            elif ac is None:raise ValueError('第一行须明确设置交流驱动，不能选择保持')
            if row['heater_action']=='off':heater=0.
            elif row['heater_action']=='power':
                heater=number(row,'heater_w')
                if not 0<heater<=cfg.heater_max_power*.95:raise ValueError('加热功率须大于0且不超过保护的95%')
            if heater and ac[0] not in TEMP_CONTROL_MODES and ac[1]==0:raise ValueError('关闭交流前须明确关闭加热')
            if row['stability_mode']!='none':
                if ac[0] not in TEMP_CONTROL_MODES and ac[1]==0:raise ValueError('测试判定需要非零交流驱动')
                target=ac[1] if ac[0] in TEMP_CONTROL_MODES else number(row,'test_target_k')
                if not reference.min_temperature<target-273.15<reference.max_temperature:raise ValueError('测试目标须在保护范围内')
                if number(row,'temperature_tolerance_k')<=0:raise ValueError('允许偏差须大于0')
                Stability(row['stability_mode'], number(row,'duration_s'),number(row,'window_s'),number(row,'peak_to_peak_k'))
        except ValueError as exc:raise ValueError(f'操作行{i}：{exc}') from exc


def parse_profile(p):
    from .model import Profile,Step
    out=io.StringIO();p.write(out);rows=rows_from_text(out.getvalue())
    return Profile('mixed',[Step(0.,'voltage',0.,trigger=row['trigger'],actions=row) for row in rows],format_version=2)
