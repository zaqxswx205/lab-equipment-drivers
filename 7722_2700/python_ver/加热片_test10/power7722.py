"""公共库7722接口的实验保护适配层。

实现电压源功能；制冷机功率模式由阶段驱动层根据有功功率反馈调压。
"""
from __future__ import annotations

import math
import re
import time
import threading

import library_bootstrap
from itech7722 import ITech7722 as LibraryPower
from instruments.transport7722 import SerialTransport, SimTransport


class PowerOutputFault(RuntimeError):
    """The protection register or output readback prevents continued control."""


# IT-M7700 Programming Guide, Questionable Status register, bits 0–7.
PROTECTION_MESSAGES = (
    '电压有效值过高', '电压峰值过高', '电压有效值过低', '电流有效值过高',
    '电流峰值过高', '输出功率过高', '风扇故障', '电源温度过高',
)


def error_code(reply):
    match = re.match(r'^\s*([+-]?\d+)\s*,', reply or '')
    return int(match[1]) if match else None


def number(value):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError('电源参数必须为有限数值')
    return format(value, '.6f').rstrip('0').rstrip('.') or '0'


class ITech7722(LibraryPower):
    """电压源接口。正常写入后检查错误队列，关断可独立执行。"""
    def __init__(self, transport, log=None):
        super().__init__(transport, log=log)
        self.tp = transport
        self.log = log or (lambda direction, message: None)
        self.checked_writes = False
        self._io_lock = threading.RLock()
        self._inhibited = threading.Event()
        self._remote = False
        self._off_ack = False
        self.setting = {'mode': 'AC', 'value': 0., 'frequency': 50.}
        self.limits = {'max_voltage': 0., 'max_current': 0., 'max_power': 0.}

    def raw(self, command):
        with self._io_lock:
            return self._raw_locked(command)

    def inhibit_output(self):
        # 先锁存，再等待正在进行的串口事务；后续ON/调压均拒绝。
        self._inhibited.set()

    def _raw_locked(self, command):
        if self._inhibited.is_set() and not command.endswith('?') and command != 'OUTP:STAT OFF':
            raise RuntimeError('测温保护已锁止电源，禁止重新开启或调整输出')
        self.log('>>', command)
        if command.endswith('?'):
            reply = self.tp.query(command)
            self.log('<<', reply)
            return reply
        if command.startswith('OUTP:STAT '):
            self._off_ack = False
        self.tp.write(command)
        if command == 'SYST:REM':
            self._remote = True
        return ''

    def error_queue(self, history=False):
        previous = []
        for _ in range(32):
            reply = self.raw('SYST:ERR?')
            code = error_code(reply)
            if code is None:
                raise RuntimeError('7722错误队列响应无效: '+reply)
            if code == 0:
                if previous and not history:
                    raise RuntimeError('7722拒绝指令: '+'; '.join(previous))
                return previous
            previous.append(reply)
            if history:
                self.log('历史错误', reply)
        raise RuntimeError('7722错误队列未正常结束')

    def write(self, command):
        self.raw(command)
        if self.checked_writes:
            self.error_queue()

    def identify(self):
        return self.raw('*IDN?')

    def prepare_run(self):
        self.error_queue(history=True)
        self.checked_writes = True
        self.write('SYST:REM')

    def set_function_mode(self, mode):
        if mode not in ('AC', 'DC'):
            raise ValueError('仅支持AC/DC输出模式')
        LibraryPower.set_function_mode(self, mode)

    def _send(self, key, **kw):
        command = self._fmt(key, **kw)
        if command:
            if command.endswith('?'):
                return self.raw(command)
            self.write(command)
        return None

    def set_protection_limits(self, max_voltage, max_current, max_power):
        values = (max_voltage, max_current, max_power)
        if any(not math.isfinite(v) or not 0 < v <= rating
               for v, rating in zip(values, (300, 6, 600))):
            raise ValueError('7722保护参数超出300V/6A/600W有效范围')
        LibraryPower.set_protection_limits(self, *values)

    def change_protection_limits(self, limits):
        settings = (
            ('PROT:RMS:VOLT', 'max_voltage'), ('PROT:RMS:CURR', 'max_current'),
            ('PROT:MAX:CURR:LIM', 'max_current'), ('PROT:POW', 'max_power'),
        )
        for command, key in settings:
            if limits[key] != self.limits[key]:
                self.write(f'{command} {number(limits[key])}')
        for command, key in settings:
            actual = self.measured_number(command+'?')
            if not math.isclose(actual, limits[key], rel_tol=1e-9, abs_tol=1e-9):
                raise RuntimeError(f'保护上限回读不一致（{key} 请求 {limits[key]:g}，回读 {actual:g}）')
        self.limits.update(limits)

    def set_voltage(self, voltage):
        if not math.isfinite(voltage) or not 0 <= voltage <= self.limits['max_voltage']:
            raise ValueError('电压设定超过配置上限')
        LibraryPower.set_voltage(self, voltage)

    def apply_setting(self, control, value, frequency):
        if control != 'CV':
            raise ValueError('电源接口只支持CV；功率目标由软件反馈调压实现')
        if self.setting['mode'] == 'AC' and (not math.isfinite(frequency) or frequency <= 0):
            raise ValueError('交流频率必须为有限正数')
        self.set_voltage(value)
        self.write('PROT:MAX:CURR:LIM '+number(self.limits['max_current']))
        if self.setting['mode'] == 'AC':
            self.write('SOUR:NORM:FREQ '+number(frequency))
        self.setting['frequency'] = frequency if self.setting['mode'] == 'AC' else 0.

    def output_on(self):
        self.write('OUTP:STAT ON')

    def output_off(self):
        self.write('OUTP:STAT OFF')

    def read_output_state(self):
        self._off_ack = False
        reply = self.raw('OUTP:STAT?').strip().upper()
        if reply in ('OFF', '0', '+0', '0.0', '+0.0'):
            self._off_ack = True
            return False
        if reply in ('ON', '1', '+1', '1.0', '+1.0'):
            return True
        raise ValueError(f'7722输出状态回读无效：{reply!r}')

    def verify_output(self, expected_on):
        reply = self.raw('STAT:QUES:COND?').strip()
        if not re.fullmatch(r'\+?[0-9]+', reply) or int(reply) > 255:
            raise PowerOutputFault(f'7722保护状态回读无效：{reply!r}')
        mask = int(reply)
        if mask:
            alarms = '、'.join(message for bit, message in enumerate(PROTECTION_MESSAGES) if mask & (1 << bit))
            raise PowerOutputFault(f'7722保护触发（{alarms}）')
        try:
            actual_on = self.read_output_state()
        except ValueError as exc:
            raise PowerOutputFault(str(exc)) from exc
        if actual_on != expected_on:
            raise PowerOutputFault('7722交流输出意外关闭' if expected_on else '7722交流输出意外开启')
        return actual_on

    def output_off_confirmed(self, attempts=5, delay=.2):
        """等待继电器状态更新；仅明确的OFF回读可以确认关断。"""
        checked = self.checked_writes
        self.checked_writes = False
        failure = '未收到OFF确认'
        last_link_error = None
        try:
            for attempt in range(attempts):
                try:
                    last_link_error = None
                    self.output_off()
                    time.sleep(delay)
                    if not self.read_output_state():
                        self.log('关断确认', f'第{attempt+1}次已确认OFF')
                        return
                    failure = 'OUTP:STAT? 回读ON，未确认OFF'
                except Exception as exc:
                    failure = f'{exc}，未确认OFF'
                    if isinstance(exc, OSError):
                        last_link_error = exc
                self.log('关断重试', f'第{attempt+1}次: {failure}')
            if last_link_error is not None:
                raise OSError(failure) from last_link_error
            raise RuntimeError(failure)
        finally:
            self.checked_writes = checked

    def measured_number(self, command, optional=False):
        reply = self.raw(command)
        try:
            value = float(reply)
            if math.isfinite(value):
                return value
        except (TypeError, ValueError):
            pass
        if optional:
            return None
        raise RuntimeError(f'7722测量响应无效: {command} = {reply!r}')

    def measure(self, mode=None):
        mode = mode or self.setting['mode']
        if mode not in ('AC', 'DC'):
            raise ValueError('无效测量模式')
        result = {
            'voltage': self.measured_number(f'MEAS:VOLT:{mode}?'),
            'current': self.measured_number(f'MEAS:CURR:{mode}?'),
            'power': self.measured_number('MEAS:POW?'),
            'power_factor': self.measured_number('MEAS:POW:PFAC?', optional=True),
        }
        if result['power_factor'] is not None and abs(result['power_factor']) > 1:
            result['power_factor'] = None
        return result

    def close(self, *, disconnect=False):
        """Release a confirmed-off remote session. Never write on a broken link."""
        with self._io_lock:
            try:
                if not disconnect and self._remote and self._off_ack:
                    # IT-M7700 Programming Guide p.28. LOC is the final frame.
                    # Keep the output lock latched, including during handoff.
                    self.inhibit_output()
                    self.log('>>', 'SYST:LOC')
                    self.tp.write('SYST:LOC')
                    self.log('LOCAL_SENT', '已发送切回面板控制命令')
            finally:
                self._remote = False
                self.tp.close()
