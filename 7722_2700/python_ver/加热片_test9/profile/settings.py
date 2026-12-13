"""Synchronise editable settings from a drive file before starting a session."""
import configparser
import math
from dataclasses import replace

from .model import _parse_profile, _read_parser


def power_limit(target):
    """Include the 5% headroom, avoiding a floating-point boundary rejection."""
    limit = target / .95
    if limit * .95 < target:
        limit = math.nextafter(limit, math.inf)
    return limit


def settings_from_profile(path, cfg):
    """Return a validated copy; never change the caller or start device output.

    Keep user limits that already cover every stage. The file cannot tell us
    the required current or the voltage needed to achieve a power target.
    """
    return _settings_from_parser(_read_parser(path), cfg)


def settings_from_profile_text(text, cfg, *, warnings=None):
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(text)
    return _settings_from_parser(parser, cfg, warnings=warnings)


def _settings_from_parser(parser, cfg, *, warnings=None):
    profile = _parse_profile(parser)
    candidate = replace(cfg)
    if profile.functional:
        rows=[s.actions for s in profile.steps]
        for row in rows:
            if row['mode']=='voltage':candidate.max_voltage=max(candidate.max_voltage,float(row['value']))
            if row['mode']=='power':candidate.max_power=max(candidate.max_power,float(row['value']))
        heater=[float(r['heater_w']) for r in rows if r['heater_action']=='power']
        if heater:
            candidate.heater_control='power'
            candidate.heater_power=heater[0]
            candidate.heater_max_power=max(candidate.heater_max_power,power_limit(max(heater)))
            replace(candidate,heater_enabled=True).validate()
        candidate.pid_max_power = candidate.max_power
        candidate.validate()
        profile.validate(candidate, warnings=warnings)
        return candidate
    for step in profile.steps:
        if not math.isfinite(step.value) or step.value < 0:
            raise ValueError('方案设定须为非负有限数值')
        if step.mode == 'voltage':
            candidate.max_voltage = max(candidate.max_voltage, step.value)
        elif step.mode == 'power':
            candidate.max_power = max(candidate.max_power, step.value)
    heater = [parser.getfloat(s, 'heater_w') for s in parser.sections()
              if s != 'Drive' and parser.get(s, 'heater_w', fallback='').strip()]
    if heater:
        if any(not math.isfinite(value) or value <= 0 for value in heater):
            raise ValueError('方案加热功率须为正的有限数值')
        candidate.heater_control = 'power'
        candidate.heater_power = heater[0]
        candidate.heater_max_power = max(candidate.heater_max_power, power_limit(max(heater)))
        # Validate the heater settings even when its output is currently disabled.
        replace(candidate, heater_enabled=True).validate()
        from plan_io import points_from_drive
        from performance import PerformanceRun
        import io
        content = io.StringIO()
        parser.write(content)
        points = points_from_drive(content.getvalue(), candidate)
        PerformanceRun(points).validate_profile(profile)
    candidate.pid_max_power = candidate.max_power
    candidate.validate()
    profile.validate(candidate)
    return candidate
