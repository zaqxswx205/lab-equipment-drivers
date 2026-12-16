"""7722制冷机交流驱动与2700铂电阻采集界面。"""
import argparse
import multiprocessing

from ui import App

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
              multirate=args.multirate, no_load_test=args.no_load_test)
    if args.smoke:
        app.after(500, app.destroy)
    app.mainloop()
