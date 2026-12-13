"""Manual target selection, independent of the on-disk drive profile."""
import math
import tkinter as tk
from tkinter import ttk
from drive_profile import Profile, Step


def ask_manual_drive(owner, cfg):
    win = tk.Toplevel(owner)
    win.title('开始手动驱动')
    win.transient(owner)
    win.resizable(False, False)
    body = ttk.Frame(win, padding=16)
    body.pack(fill='both', expand=True)
    mode = tk.StringVar(win, value='恒定电压(V)')
    target = tk.StringVar(win, value='0')
    result = []
    ttk.Label(body, text='手动驱动保持所填目标，不执行驱动方案或性能测试。').grid(row=0,column=0,columnspan=2,pady=(0,12))
    ttk.Label(body,text='控制方式').grid(row=1,column=0,sticky='w')
    ttk.Combobox(body,textvariable=mode,values=('恒定电压(V)','恒定功率(W)'),state='readonly',width=18).grid(row=1,column=1,pady=5)
    ttk.Label(body,text='目标值').grid(row=2,column=0,sticky='w')
    entry = ttk.Entry(body,textvariable=target,width=20)
    entry.grid(row=2,column=1,pady=5)
    message = tk.StringVar(win)
    ttk.Label(body,textvariable=message,foreground='#b42318',wraplength=400).grid(row=3,column=0,columnspan=2,pady=5)
    def accept():
        try:
            profile = Profile('time',[Step(0,'voltage' if mode.get()=='恒定电压(V)' else 'power',float(target.get()))])
            profile.validate(cfg)
        except ValueError as exc:
            message.set(str(exc))
            return
        result.append(profile)
        win.destroy()
    ttk.Button(body,text='取消',command=win.destroy).grid(row=4,column=0,pady=(10,0))
    ttk.Button(body,text='下一步：复核保护参数',command=accept).grid(row=4,column=1,pady=(10,0))
    win.grab_set()
    entry.focus_set()
    owner.wait_window(win)
    return result[0] if result else None


class ManualPowerWindow(tk.Toplevel):
    def __init__(self, owner, state):
        super().__init__(owner)
        self.owner = owner
        self.title('7722 交流驱动 · 手动接管功率')
        self.transient(owner)
        self.resizable(False, False)
        body = ttk.Frame(self, padding=16)
        body.pack(fill='both', expand=True)
        self.target = tk.StringVar(self, value=str(state['target']))
        self.applied_target = None
        self.actual = tk.StringVar(self)
        self.committed = tk.StringVar(self)
        self.message = tk.StringVar(self)
        ttk.Label(body, text='目标功率 (W)').grid(row=0, column=0, sticky='w')
        self.entry = ttk.Entry(body, textvariable=self.target, width=14)
        self.entry.grid(row=0, column=1, sticky='w', padx=(8, 0))
        self.entry.bind('<Return>', self.commit)
        self.entry.bind('<FocusOut>', self.commit)
        ttk.Label(body, textvariable=self.actual).grid(row=1, column=0, columnspan=2, sticky='w', pady=(8, 0))
        ttk.Label(body, textvariable=self.committed).grid(row=2, column=0, columnspan=2, sticky='w')
        ttk.Label(body, text='按回车或离开输入框提交目标。关闭窗口后，可从交流驱动区重新打开。', wraplength=360).grid(
            row=3, column=0, columnspan=2, sticky='w', pady=(8, 0))
        ttk.Label(body, textvariable=self.message, wraplength=360).grid(row=4, column=0, columnspan=2, sticky='w', pady=8)
        self.resume_button = ttk.Button(body, command=self.resume)
        self.resume_button.grid(row=5, column=0, columnspan=2, sticky='w')
        self.update_state(state)
        self.update_actual(owner.last_drive_readings[2])
        self.entry.focus_set()
        self.entry.selection_range(0, 'end')

    def update_actual(self, power):
        self.actual.set('实测功率  -- W' if power is None else f'实测功率  {power:.2f} W')

    def update_state(self, state):
        self.applied_target = state['target']
        self.can_pid = state['can_pid']
        text = '交给 PID 并继续' if self.can_pid else '恢复原方案设定'
        self.resume_button.configure(text=text)
        target = f"当前功率目标  {self.applied_target:.3f} W" if state['tracking'] else '保持当前交流电压'
        self.committed.set(target)
        self.message.set(state['message'])
        self.set_pending(False)

    def set_pending(self, pending):
        self.entry.configure(state='readonly' if pending else 'normal')
        self.resume_button.configure(state='disabled' if pending else 'normal')

    def commit(self, _event=None):
        if self.owner.manual_power_pending or self.owner.manual_power_window is not self:
            return False
        try:
            value = float(self.target.get())
            if not math.isfinite(value):
                raise ValueError
        except ValueError:
            self.message.set('请输入有效的功率目标。')
            return False
        if value == self.applied_target:
            return True
        if self.owner.request_manual_power('target', value):
            self.message.set('正在提交功率目标…')
        return False

    def resume(self):
        if (not self.can_pid or self.commit()) and self.owner.request_manual_power('pid' if self.can_pid else 'restore'):
            self.message.set('正在确认是否可以恢复方案…')

    def destroy(self):
        if self.owner.manual_power_window is self:
            self.owner.manual_power_window = None
        super().destroy()
