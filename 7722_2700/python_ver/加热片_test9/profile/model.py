"""Drive profile dataclasses, file loading, and editor K-normalisation."""
from __future__ import annotations

import configparser
import io
import math
from dataclasses import dataclass, field

from model.config import Config
from temperature_pid import PIDSettings


@dataclass(frozen=True)
class Step:
    at: float
    mode: str
    value: float
    trigger: str | None = None
    temperature_at: float | None = None
    performance_points: tuple[int, ...] = ()
    pid_target_k: float | None = None
    actions: dict | None = None


@dataclass
class Profile:
    strategy: str = 'time'
    steps: list[Step] = field(default_factory=lambda: [Step(0., 'voltage', 0.)])
    format_version: int = 1
    manual_pid_settings: PIDSettings | None = None
    reuse_simc: bool = False
    source_file: str = ''

    @property
    def functional(self):
        return self.format_version==2

    @property
    def holds_zero_output(self):
        return (not self.functional and self.strategy == 'time' and self.manual_pid_settings is None and
                len(self.steps) == 1 and self.steps[0] in (Step(0., 'voltage', 0.), Step(0., 'power', 0.)))

    @classmethod
    def manual_pid_start(cls, settings):
        return cls('time', [Step(0., 'power', settings.min_power)], manual_pid_settings=settings)

    def trigger_for(self, step):
        return step.trigger or self.strategy

    @property
    def requires_temperature(self):
        if self.functional:
            from .functional import TEMPERATURE_TRIGGERS, TEMP_CONTROL_MODES
            return any(s.actions['trigger'] in TEMPERATURE_TRIGGERS or
                       s.actions['mode'] in TEMP_CONTROL_MODES or s.actions['heater_action']=='power' or s.actions['stability_mode']!='none' for s in self.steps)
        return self.requires_pid or any(self.trigger_for(step) in ("temperature", "time_or_temperature") for step in self.steps)

    @property
    def requires_pid(self):
        if self.manual_pid_settings is not None:
            return True
        if self.functional:
            from .functional import TEMP_CONTROL_MODES
            return any(s.actions['mode'] in TEMP_CONTROL_MODES for s in self.steps)
        return any(step.pid_target_k is not None for step in self.steps)

    @property
    def requires_performance(self):
        return any(step.performance_points for step in self.steps)

    def validate(self, cfg, *, warnings=None):
        if self.manual_pid_settings is not None:
            settings = self.manual_pid_settings
            settings.validate(cfg)
            if self.strategy != 'time' or len(self.steps) != 1 or self.steps[0] != Step(0., 'power', self.steps[0].value):
                raise ValueError('手动PID直接启动须指定一个交流启动功率')
            power = self.steps[0].value
            if not settings.min_power <= power <= settings.max_power:
                raise ValueError('交流启动功率须在PID功率范围内')
        if self.functional:
            from .functional import validate
            if not self.steps:raise ValueError('至少保留一行操作')
            return validate([s.actions for s in self.steps],cfg,warnings=warnings)
        if self.strategy not in ('time', 'temperature', 'mixed') or not self.steps:
            raise ValueError('驱动方案须为time、temperature或mixed，且至少有一个阶段')
        linked = [point for step in self.steps for point in step.performance_points]
        if linked and (any(type(n) is not int or n <= 0 for n in linked) or linked != list(range(1, len(linked)+1))):
            raise ValueError("performance_points须按阶段顺序连续引用1,2,3…，不可重复或跳号")
        previous = {}
        reference = next((c for c in cfg.channels if c.channel == cfg.reference_channel), None)
        if self.requires_temperature and reference is None:
            raise ValueError('参考温度通道必须是已添加的采集通道')
        for i, step in enumerate(self.steps, 1):
            if step.pid_target_k is not None:
                pid_settings = PIDSettings.from_config(cfg, step.pid_target_k)
                pid_settings.validate(cfg)
                if step.value <= 0:
                    raise ValueError('PID阶段须使用非零制冷设定')
                if step.mode == 'power' and not pid_settings.min_power <= step.value <= pid_settings.max_power:
                    raise ValueError(f'阶段{i}制冷功率不在PID功率范围内，请在“交流PID控温…”中调整功率上下限')
            trigger = self.trigger_for(step)
            if trigger not in ("time", "temperature", "time_or_temperature"):
                raise ValueError(f"阶段{i}须指定 trigger=time、temperature 或 time_or_temperature")
            if self.strategy != "mixed" and trigger != self.strategy:
                raise ValueError("混合触发条件须使用 strategy=mixed")
            if not math.isfinite(step.at) or not math.isfinite(step.value) or step.value < 0:
                raise ValueError(f'阶段{i}阈值与设定必须为有限数值，设定须非负')
            if step.mode not in ('voltage', 'power'):
                raise ValueError(f'阶段{i}模式只支持voltage(V)或power(W)')
            if step.performance_points and step.value <= 0:
                raise ValueError("等待性能点的阶段必须有非零输出设定")
            limit = cfg.max_voltage if step.mode == 'voltage' else cfg.max_power
            if step.value > limit:
                if step.mode == 'voltage':
                    raise ValueError(
                        f'阶段{i}（电压模式）：设定电压 {step.value:.15g} V，'
                        f'超过“7722 交流驱动 → 最大电压(V)”设置的 {cfg.max_voltage:.15g} V 上限。')
                raise ValueError(
                    f'阶段{i}（功率模式）：目标有功功率 {step.value:.15g} W，'
                    f'超过“7722 交流驱动 → 最大功率(W)”设置的 {cfg.max_power:.15g} W 上限。')
            if trigger == 'time_or_temperature':
                if step.at < 0 or step.temperature_at is None or not math.isfinite(step.temperature_at):
                    raise ValueError('时间或温度阶段须填写非负累计秒数at和有限温度temperature_at')
                if not reference.min_temperature < step.temperature_at < reference.max_temperature:
                    raise ValueError('降温阈值必须严格位于参考通道的温度保护范围内')
            elif trigger == 'time':
                if step.at < 0 or (trigger in previous and step.at <= previous[trigger]):
                    raise ValueError('时间阶段的at为非负秒数，必须按文件顺序严格递增')
            elif not reference.min_temperature < step.at < reference.max_temperature:
                raise ValueError('降温阈值必须严格位于参考通道的温度保护范围内')
            elif trigger in previous:
                preceding = self.steps[i-2] if i > 1 else None
                continuing_pid = bool(preceding and step.performance_points and preceding.performance_points and
                                      step.pid_target_k is not None and step.pid_target_k == preceding.pid_target_k)
                repeated_test = bool(step.performance_points and preceding and preceding.performance_points)
                if not continuing_pid and (step.at > previous[trigger] or step.at == previous[trigger] and not repeated_test):
                    raise ValueError('温度阶段的at必须按文件顺序严格递减')
            previous[trigger] = step.at


def _read_parser(path):
    p = configparser.ConfigParser(interpolation=None)
    if not p.read(path, encoding='utf-8-sig'):
        raise FileNotFoundError(f'驱动方案不存在: {path}')
    return p


def _parse_profile(p):
    if p.getint('Drive','format_version',fallback=1)==2:
        from .functional import parse_profile
        return parse_profile(p)
    sections = [s for s in p.sections() if s != 'Drive']
    if sections != [f'Step {i}' for i in range(1, len(sections)+1)]:
        raise ValueError('阶段须依次命名为[Step 1]、[Step 2]…，不能缺号或乱序')
    unit = p.get('Drive', 'temperature_unit', fallback='C').strip().upper()
    if unit not in ('C', 'K'):
        raise ValueError('temperature_unit 只支持 C 或 K')
    time_unit = p.get('Drive', 'time_unit', fallback='s').strip().lower()
    if time_unit not in ('s', 'min'):
        raise ValueError('time_unit 只支持 s 或 min')
    strategy = p.get('Drive', 'strategy')
    steps = []
    point_index = 0
    for section in sections:
        trigger = p.get(section, 'trigger', fallback=strategy).strip().lower()
        pid_text = p.get(section, 'pid_target_k', fallback='').strip()
        pid_target = float(pid_text) if pid_text else None
        entry_default = pid_target if unit == 'K' or pid_target is None else round(pid_target-273.15, 10)
        at = (entry_default if trigger == 'temperature' and pid_target is not None and
              not p.get(section, 'at', fallback='').strip() else p.getfloat(section, 'at'))
        if trigger in ('time', 'time_or_temperature') and time_unit == 'min':
            at *= 60
        if trigger == 'temperature' and unit == 'K':
            at = round(at-273.15, 10)
        temperature_at = ((entry_default if pid_target is not None and not p.get(section, 'temperature_at', fallback='').strip()
                           else p.getfloat(section, 'temperature_at')) if trigger == 'time_or_temperature' else None)
        if temperature_at is not None and unit == 'K':
            temperature_at = round(temperature_at-273.15, 10)
        if p.get(section, 'heater_w', fallback='').strip():
            point_index += 1
            bindings = (point_index,)
        else:
            bindings = tuple(int(n.strip()) for n in p.get(section, 'performance_points', fallback='').split(',') if n.strip())
        steps.append(Step(at, p.get(section, 'mode').strip().lower(),
                          p.getfloat(section, 'value'),
                          trigger if strategy == 'mixed' or p.has_option(section, 'trigger') else None, temperature_at,
                          bindings, pid_target))
    return Profile(strategy, steps)


def load_profile(path, cfg, *, warnings=None):
    from pathlib import Path
    profile = _parse_profile(_read_parser(path))
    profile.source_file = str(Path(path).resolve())
    profile.validate(cfg, warnings=warnings)
    return profile


def profile_text_kelvin(text):
    """编辑器统一展示K；无单位标记的旧方案按C转换。"""
    p = configparser.ConfigParser(interpolation=None)
    p.read_string(text)
    if p.getint('Drive','format_version',fallback=1)==2:
        from .functional import rows_from_text,text_from_rows
        return text_from_rows(rows_from_text(text))
    unit = p.get('Drive', 'temperature_unit', fallback='C').strip().upper()
    if unit not in ('C', 'K'):
        raise ValueError('temperature_unit 只支持 C 或 K')
    time_unit = p.get('Drive', 'time_unit', fallback='s').strip().lower()
    if time_unit not in ('s', 'min'):
        raise ValueError('time_unit 只支持 s 或 min')
    if unit == 'K' and time_unit == 's':
        return text
    for section in p.sections():
        if section == 'Drive':
            continue
        trigger = p.get(section, 'trigger', fallback=p.get('Drive', 'strategy'))
        pid_target = p.get(section, 'pid_target_k', fallback='').strip()
        if pid_target and unit != 'K':
            for key, active in (('at', trigger == 'temperature'), ('temperature_at', trigger == 'time_or_temperature')):
                if active and not p.get(section, key, fallback='').strip():
                    p[section][key] = str(round(float(pid_target)-273.15, 10))
        if trigger in ('time', 'time_or_temperature') and time_unit == 'min':
            p[section]['at'] = str(p.getfloat(section, 'at')*60)
        if trigger == 'temperature' and unit != 'K':
            p[section]['at'] = str(round(p.getfloat(section, 'at')+273.15, 10))
        elif trigger == 'time_or_temperature' and unit != 'K':
            p[section]['temperature_at'] = str(round(p.getfloat(section, 'temperature_at')+273.15, 10))
    p['Drive']['temperature_unit'] = 'K'
    p['Drive']['time_unit'] = 's'
    out = io.StringIO()
    p.write(out)
    return out.getvalue()
