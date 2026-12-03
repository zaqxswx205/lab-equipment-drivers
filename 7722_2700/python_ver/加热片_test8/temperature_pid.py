"""Temperature outer loop: warmer -> more AC cooling power. No heater control."""
from dataclasses import dataclass
import math


@dataclass(frozen=True)
class PIDSettings:
    target_k: float = 100.
    kp: float = .1                 # W/K
    ki: float = 0.                 # W/(K*s)
    kd: float = 0.                 # W*s/K
    min_power: float = 0.
    max_power: float = 10.
    derivative_filter_s: float = 5.

    @classmethod
    def from_config(cls, cfg, target_k=None):
        values = {key: getattr(cfg, 'pid_'+key) for key in cls.__dataclass_fields__}
        if target_k is not None:
            values['target_k'] = target_k
        return cls(**values)

    def validate(self, cfg):
        if not all(math.isfinite(value) for value in self.__dict__.values()):
            raise ValueError('PID参数须为有限数值')
        if min(self.kp, self.ki, self.kd, self.derivative_filter_s) < 0:
            raise ValueError('PID增益和微分滤波时间须非负')
        if not 0 <= self.min_power < self.max_power <= cfg.max_power*.95:
            raise ValueError('PID功率须满足 0 ≤ 下限 < 上限 ≤ 交流最大功率的95%')
        reference = next(c for c in cfg.channels if c.channel == cfg.reference_channel)
        if not reference.min_temperature < self.target_k-273.15 < reference.max_temperature:
            raise ValueError('PID目标温度须严格位于参考通道保护范围内')


class TemperaturePID:
    """Parallel PID with measured dt, filtered measurement derivative and anti-windup.

    P = Kp*(T-Tset), I = Ki*integral(T-Tset)dt, D = Kd*dT/dt.
    Bias is the measured AC power at takeover. A setpoint change has no D kick.
    """
    def __init__(self, settings, initial_power):
        self.settings = settings
        self.bias = self.clamp(initial_power)
        self.integral = self.derivative = 0.
        self.last_at = self.last_temperature = None
        self.output = self.bias
        self.p = self.d = 0.

    def clamp(self, value):
        return min(self.settings.max_power, max(self.settings.min_power, value))

    def retune(self, settings):
        # Preserve the present target on live edits, except for newly tighter limits.
        self.settings = settings
        error = 0. if self.last_temperature is None else self.last_temperature-settings.target_k
        self.output = self.clamp(self.output)
        self.bias = self.output-settings.kp*error
        self.integral = self.derivative = self.d = 0.
        self.p = settings.kp*error

    def update(self, temperature_k, at):
        if not math.isfinite(temperature_k) or not math.isfinite(at):
            raise ValueError('PID温度或采样时间无效')
        if self.last_at is not None and at <= self.last_at:
            return self.output
        s = self.settings
        error = temperature_k-s.target_k
        dt = 0. if self.last_at is None else at-self.last_at
        if dt:
            slope = (temperature_k-self.last_temperature)/dt
            alpha = dt/(s.derivative_filter_s+dt)
            self.derivative += alpha*(slope-self.derivative)
        self.p, self.d = s.kp*error, s.kd*self.derivative
        delta_i = s.ki*error*dt
        candidate = self.bias+self.p+self.integral+delta_i+self.d
        # Integrate only when unsaturated or when the error unwinds saturation.
        if (s.min_power <= candidate <= s.max_power or
                candidate > s.max_power and delta_i < 0 or
                candidate < s.min_power and delta_i > 0):
            self.integral += delta_i
        self.output = self.clamp(self.bias+self.p+self.integral+self.d)
        self.last_at, self.last_temperature = at, temperature_k
        return self.output
