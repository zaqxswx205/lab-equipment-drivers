"""One status destination for lifecycle messages, warnings and errors."""
from tkinter import messagebox


DEVICE_SOURCES = ('drive', 'heater', 'acquisition')
RUNTIME_SOURCES = ('runtime', 'performance', 'manual_power', 'profile_save')
DEDICATED_SOURCES = ('sampling_hint', 'camera', 'outlet')
STATE_SOURCES = DEVICE_SOURCES + RUNTIME_SOURCES + DEDICATED_SOURCES


class StatusCenter:
    def __init__(self):
        self.states = {}
        self.notice = ''
        self.notice_source = None
        self.alerts = {}

    @property
    def alert(self):
        return '\n'.join(text for text, level in self.alerts.values())

    @property
    def alert_lines(self):
        return tuple(('【警告】' if level == 'warning' else '【报警/错误】') + text
                     for text, level in dict.fromkeys(self.alerts.values()))

    @property
    def level(self):
        return ('error' if any(level != 'warning' for text, level in self.alerts.values())
                else 'warning' if self.alerts else 'status')

    def update(self, source, text, level='status'):
        text = str(text).strip().replace('\n', '；')
        if (source != 'notice'
                and level not in ('warning', 'error', 'alarm')):
            self.alerts.pop(source, None)
        if source in STATE_SOURCES:
            self.states[source] = text
        elif source not in ('profile', 'discovery', 'session_busy', 'shutdown') and (text or self.notice_source == source):
            self.notice = text
            self.notice_source = source
        if level in ('warning', 'error', 'alarm'):
            self.alerts.pop(source, None)
            if text:
                self.alerts[source] = (text, level)
        return self.render()

    def render(self):
        lines = list(self.alert_lines)
        shown = {text for text, _ in self.alerts.values()}

        def unique_items(keys):
            items = []
            for key in keys:
                value = self.states.get(key, '')
                if value and value not in shown and value not in items:
                    items.append(value)
            shown.update(items)
            return items

        device_items = unique_items(DEVICE_SOURCES)
        if device_items:
            lines.append('；'.join(device_items))

        runtime_items = unique_items(RUNTIME_SOURCES)
        if runtime_items:
            lines.append('；'.join(runtime_items))

        for key in DEDICATED_SOURCES:
            for item in unique_items((key,)):
                lines.append(item)

        if self.notice and self.notice not in shown:
            lines.append(self.notice)

        return '\n'.join(lines)


def notify(owner, title, text, level='error', **kwargs):
    target=owner
    visited=set()
    while target is not None and id(target) not in visited:
        visited.add(id(target))
        report=getattr(target,'report_status',None)
        if callable(report):
            report(f'{title}：{text}',level)
            return 'ok'
        target=getattr(target,'master',None)
    # Test harnesses and standalone dialogs may not have an application center.
    method=messagebox.showerror if level=='error' else messagebox.showwarning if level=='warning' else messagebox.showinfo
    return method(title,text,**kwargs)


def error(owner,title,text,**kwargs):
    return notify(owner,title,text,'error',**kwargs)


def warning(owner,title,text,**kwargs):
    return notify(owner,title,text,'warning',**kwargs)


def info(owner,title,text,**kwargs):
    return notify(owner,title,text,'status',**kwargs)
