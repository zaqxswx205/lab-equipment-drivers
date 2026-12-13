from ui import notices
"""Drive-stage table editor."""
import configparser
import io
import re
from tkinter import ttk

from drive_profile import profile_text_kelvin
from ui.profile_help import with_profile_help
from profile import functional

TRIGGERS = {'time': '仅时间', 'temperature': '仅温度', 'time_or_temperature': '时间或温度'}
MODES = {'voltage': '电压(V)', 'power': '功率(W)'}
COMPLETION = {'manual':'手动', 'duration':'持续时长', 'peak_to_peak':'峰峰值判稳'}
TEST_FIELDS = ('heater_w','stability_mode','duration_s','window_s','peak_to_peak_k')
COLUMNS = ('stage', 'trigger', 'seconds', 'temperature', 'mode', 'value', 'heater_w', 'pid_target_k', 'temperature_tolerance_k', 'stability_mode', 'judgment_s', 'peak_to_peak_k')


def judgment_field(row):
    return {'duration':'duration_s', 'peak_to_peak':'window_s'}.get(row['stability_mode'])


def cell_enabled(row, key):
    if key in ('mode', 'value'):
        return not row.get('pid_target_k', '').strip()
    if key == 'temperature_tolerance_k':
        return bool(row.get('pid_target_k', '').strip())
    if key == 'judgment_s':
        return judgment_field(row) is not None
    if key == 'peak_to_peak_k':
        return row['stability_mode'] == 'peak_to_peak'
    if key == 'stability_mode':
        return True
    if key == 'seconds':
        return row['trigger'] != 'temperature'
    return key != 'stage'


def set_cell_value(row, key, value):
    if not cell_enabled(row,key):
        return False
    if key == 'judgment_s':
        row[judgment_field(row)] = value
    else:
        if key == 'pid_target_k' and value.strip() and not row.get('temperature', '').strip():
            row['temperature'] = value
        if key == 'temperature' and not value.strip() and row.get('pid_target_k', '').strip():
            value = row['pid_target_k']
        if key == 'stability_mode':
            before = judgment_field(row)
            after = {'duration':'duration_s', 'peak_to_peak':'window_s'}.get(value)
            # Changing the meaning of the shared column keeps its visible value.
            if before and after:
                row[after] = row[before]
        row[key] = value
    return True


def rows_from_text(text):
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(profile_text_kelvin(text))
    sections = [s for s in parser.sections() if s != 'Drive']
    if sections != [f'Step {i}' for i in range(1, len(sections)+1)]:
        raise ValueError('阶段须按Step 1、Step 2…连续编号')
    rows = []
    for name in sections:
        section = dict(parser[name])
        trigger = section.get('trigger', parser.get('Drive', 'strategy'))
        entry_temperature = (section.get('at', '') if trigger == 'temperature' else
                             section.get('temperature_at', section.get('test_temperature_k', '')))
        if not entry_temperature.strip():
            entry_temperature = section.get('pid_target_k', '')
        rows.append(dict(trigger=trigger,
                         seconds=section.get('at', '') if trigger != 'temperature' else '',
                         temperature=entry_temperature,
                         mode=section.get('mode', 'voltage'), value=section.get('value', '0'),
                         points=section.get('performance_points', ''), extra=section,
                         pid_target_k=section.get('pid_target_k', ''),
                         temperature_tolerance_k=section.get('temperature_tolerance_k', '.1'),
                         **{key: section.get(key, {'heater_w':'', 'stability_mode':'manual', 'duration_s':'300', 'window_s':'300', 'peak_to_peak_k':'.1'}[key]) for key in TEST_FIELDS}))
    return rows


def text_from_rows(rows, original):
    if not rows:
        raise ValueError('至少保留一个阶段')
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(profile_text_kelvin(original))
    for section in list(parser.sections()):
        if section != 'Drive':
            parser.remove_section(section)
    parser['Drive'].update(strategy='mixed', time_unit='s', temperature_unit='K')
    point_index = 0
    for i, row in enumerate(rows, 1):
        pid_target = row.get('pid_target_k', '').strip()
        entry_temperature = row['temperature'].strip() or pid_target
        section = dict(row.get('extra', {}))
        section.update(trigger=row['trigger'], mode=row['mode'], value=row['value'],
                       at=entry_temperature if row['trigger'] == 'temperature' else row['seconds'])
        section.pop('pid_target_k', None)
        section.pop('temperature_tolerance_k', None)
        if row.get('pid_target_k', '').strip():
            section['pid_target_k'] = row['pid_target_k']
            section['temperature_tolerance_k'] = row.get('temperature_tolerance_k', '.1')
        section.pop('temperature_at', None)
        section.pop('performance_points', None)
        if row['trigger'] == 'time_or_temperature':
            section['temperature_at'] = entry_temperature
        for key in (*TEST_FIELDS, 'test_temperature_k'):
            section.pop(key, None)
        if row.get('heater_w', '').strip():
            point_index += 1
            section['performance_points'] = str(point_index)
            section['test_temperature_k'] = pid_target or entry_temperature
            section.update({key: row[key] for key in TEST_FIELDS})
        else:
            section.update({key: row[key] for key in TEST_FIELDS if key != 'heater_w'})
            if row['points'].strip():
                section['performance_points'] = row['points'].strip()
        parser[f'Step {i}'] = section
    out = io.StringIO()
    parser.write(out)
    # Keep commented stages and user notes when rebuilding active table rows.
    comments = "\n\n".join(re.findall(r"(?m)^(?:[ \t]*[;#][^\n]*(?:\n|$))+", original))
    return with_profile_help(comments + "\n\n" + out.getvalue())


class ProfileEditor(ttk.Frame):
    def __init__(self, parent, text):
        super().__init__(parent)
        self.source = text
        self.rows = functional.rows_from_text(text)
        self.dirty = False
        self.cell = None
        self.table_page = ttk.Frame(self)
        self.table_page.pack(fill='both', expand=True)
        toolbar = self.toolbar = ttk.Frame(self.table_page, padding=(0, 8))
        toolbar.pack(fill='x')
        for label, command in [('新增行', self.add), ('删除行', self.delete),
                                ('上移', lambda: self.move(-1)), ('下移', lambda: self.move(1))]:
            ttk.Button(toolbar, text=label, command=command).pack(side='left', padx=(0, 6))
        self.edit_hint = ttk.Label(toolbar, text='双击单元格编辑；回车或点击别处提交。')
        self.edit_hint.pack(side='left', padx=8)
        ttk.Label(self.table_page, text='SIMC 自动整定从实测功率寻找基准、选择扰动和采样时长。手动整定可指定功率和时长。').pack(anchor='w', pady=(0, 6))
        body = ttk.Frame(self.table_page)
        body.pack(fill='both', expand=True)
        self.table = ttk.Treeview(body, columns=functional.COLUMNS, show='headings', selectmode='browse')
        for key, title, width in zip(functional.COLUMNS,
            ('行', '执行·条件', '执行·累计秒数', '执行·温度(K)', '交流·控制方式', '交流·设定(V/W)',
             '加热·控制方式', '加热·功率(W)', '测试·判定方式', '测试·目标(K)', '测试·允许偏差(±K)', '时长(s)', '测试·峰峰值(K)',
             '整定·基准(W)', '整定·下限(K)'),
            (45, 145, 115, 115, 140, 135, 140, 115, 130, 115, 150, 125, 135, 130, 130)):
            self.table.heading(key, text=title)
            self.table.column(key, width=width, minwidth=60, stretch=True)
        vertical = ttk.Scrollbar(body, orient='vertical', command=self.table.yview)
        horizontal = ttk.Scrollbar(body, orient='horizontal', command=self.table.xview)
        self.table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        body.rowconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)
        self.table.grid(row=0, column=0, sticky='nsew')
        vertical.grid(row=0, column=1, sticky='ns')
        horizontal.grid(row=1, column=0, sticky='ew')
        self.table.bind('<Button-1>', lambda _: self.commit_cell())
        self.table.bind('<Double-1>', self.edit_cell)
        self.redraw()

    def redraw(self, selection=None):
        self.table.delete(*self.table.get_children())
        pid_target=None
        inherited_mode=None
        for i, row in enumerate(self.rows):
            if row['mode'] in functional.TEMP_CONTROL_MODES:
                pid_target=row['test_target_k']
                inherited_mode=row['mode']
            elif row['mode']!='keep':
                pid_target=None
                inherited_mode=None
            row['_pid_inherited']=pid_target
            values=dict(row,stage=i+1,trigger=functional.TRIGGER_LABELS[row['trigger']],mode=functional.MODES[row['mode']],
                        heater_action=functional.HEATERS[row['heater_action']],stability_mode=functional.COMPLETION[row['stability_mode']])
            for key in ('seconds','temperature','value','heater_w','temperature_tolerance_k','peak_to_peak_k',
                        'simc_base_w','simc_floor_k'):
                if not functional.cell_enabled(row,key):values[key]='—'
            if row['mode'] in functional.SIMC_MODES:
                values['heater_action']='保持当前设置'
                values['stability_mode']='—'
            if row['mode'] not in functional.TEMP_CONTROL_MODES:
                inherit_label = '沿用PID' if inherited_mode == 'pid' else '沿用控温'
                values['test_target_k']=(inherit_label if pid_target else row['test_target_k']) if row['stability_mode']!='none' else '—'
            duration_key = functional.duration_field(row)
            values['judgment_s'] = row[duration_key] if duration_key else '—'
            if row['mode']=='simc_auto':
                values.update(value='自动', simc_base_w='自动', judgment_s='自动')
            self.table.insert('', 'end', iid=str(i), values=tuple(values[k] for k in functional.COLUMNS))
        if selection is not None and self.rows:
            iid = str(min(selection, len(self.rows)-1))
            self.table.selection_set(iid)
            self.table.see(iid)

    def commit_cell(self, _=None):
        if self.cell:
            widget, index, key = self.cell
            value = widget.get()
            self.cell = None
            widget.destroy()
            mapping = self.mapping(key)
            labels = functional.TRIGGER_LABELS if key == 'trigger' else mapping
            value = next((k for k,v in labels.items() if v == value), value)
            functional.set_cell_value(self.rows[index], key, value)
            self.dirty = True
            self.redraw(index)

    def edit_cell(self, event):
        self.commit_cell()
        iid = self.table.identify_row(event.y)
        column = self.table.identify_column(event.x)
        if not iid or not column:
            return
        key = functional.COLUMNS[int(column[1:])-1]
        if key == 'stage':
            return
        row = self.rows[int(iid)]
        if not functional.cell_enabled(row,key):
            return
        box = self.table.bbox(iid, column)
        if not box:
            return
        if self.mapping(key):
            mapping = self.mapping(key)
            widget = ttk.Combobox(self.table, values=list(mapping.values()), state='readonly')
            widget.set(self.table.set(iid, key))
            widget.bind('<<ComboboxSelected>>', self.commit_cell)
        else:
            widget = ttk.Entry(self.table)
            widget.insert(0, row[functional.duration_field(row)] if key == 'judgment_s' else row[key])
        self.cell = widget, int(iid), key
        widget.place(x=box[0], y=box[1], width=box[2], height=box[3])
        widget.focus_set()
        widget.bind('<Return>', self.commit_cell)
        # A combobox popup takes focus while opening. Commit it on selection,
        # Enter, table click, or save, so opening the list cannot destroy it.
        if not isinstance(widget, ttk.Combobox):
            widget.bind('<FocusOut>', self.commit_cell)
        def cancel(_):
            self.cell = None
            widget.destroy()
        widget.bind('<Escape>', cancel)

    def selected(self):
        selected = self.table.selection()
        return int(selected[0]) if selected else None

    @staticmethod
    def mapping(key):
        return {'trigger':functional.TRIGGERS,'mode':functional.MODES,'heater_action':functional.HEATERS,
                'stability_mode':functional.COMPLETION}.get(key,{})

    def add(self):
        self.commit_cell()
        self.rows.append(functional.default_row())
        self.dirty = True
        self.redraw(len(self.rows)-1)

    def delete(self):
        self.commit_cell()
        index = self.selected()
        if index is not None:
            if len(self.rows) == 1:
                notices.warning(self, '无法删除', '至少保留一个阶段。', parent=self)
                return
            self.rows.pop(index)
            self.dirty = True
            self.redraw(index)

    def move(self, offset):
        self.commit_cell()
        index = self.selected()
        if index is not None and 0 <= index+offset < len(self.rows):
            other = index+offset
            self.rows[index], self.rows[other] = self.rows[other], self.rows[index]
            self.dirty = True
            self.redraw(other)

    def get_text(self):
        self.commit_cell()
        return functional.text_from_rows(self.rows, self.source)
