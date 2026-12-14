"""7722制冷机交流驱动与2700铂电阻采集界面。"""
import argparse
import multiprocessing
from pathlib import Path
import subprocess

from ui import App
from ui.constants import BASE


def installation_dir(base):
    """Reuse the installed outlet bindings and local broker from a linked checkout."""
    if not any((p / '.git').is_file() for p in (base, *base.parents)):
        return base
    common, root = subprocess.check_output(
        ['git', 'rev-parse', '--path-format=absolute', '--git-common-dir', '--show-toplevel'],
        cwd=base, encoding='utf-8').splitlines()
    home = Path(common).parent / base.relative_to(root)
    if not (home / 'config.ini').is_file():
        raise FileNotFoundError('找不到主工作区设备配置，请检查工作树路径')
    return home

if __name__ == '__main__':
    multiprocessing.freeze_support()
    parser = argparse.ArgumentParser()
    parser.add_argument('--smoke', action='store_true', help='构建界面后自动关闭，不连接硬件')
    parser.add_argument('--no-load-test', action='store_true', help='打开 100 K 无加热负载试验')
    parser.add_argument('--multirate', action='store_true', help='2700 冷头优先采集，仅限无负载试验')
    args = parser.parse_args()
    if args.multirate and not args.no_load_test:
        parser.error('--multirate 需要 --no-load-test')
    app = App(start_camera=not args.smoke, start_mqtt=not args.smoke,
              multirate=args.multirate,
              no_load_home=installation_dir(BASE) if args.no_load_test else None)
    if args.smoke:
        app.after(500, app.destroy)
    app.mainloop()
