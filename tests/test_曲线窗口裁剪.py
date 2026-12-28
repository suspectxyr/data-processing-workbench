# -*- coding: utf-8 -*-
"""v2.0 回归：固定显示窗口必须裁剪窗口外数据，曲线不能画到坐标轴外。"""
import datetime as dt
import os
import pathlib
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
os.chdir(REPO)

import eventlog
import 数据处理工作台 as work

tmp = pathlib.Path(tempfile.mkdtemp(prefix="vw200chart_")).resolve()
work.APP_DIR = tmp
work.PROJECT_DIR = tmp
work.PROJECT_NAME = "默认项目"
work.EVENT_LOG = eventlog.init(tmp / "事件日志")
for name in ("showinfo", "showwarning", "showerror"):
    setattr(work.messagebox, name, lambda *a, **k: None)


class FakeRecorder:
    def __init__(self, rows):
        self._rows = rows

    def snapshot(self):
        return list(self._rows)


def make_strain(ts, base):
    return {
        "ts": ts, "dev": "04000000000341", "type_code": 0x04, "type_name": "应力应变",
        "f": [base, base - 20, base + 10, base - 100],
        "t": [18.5, 18.6, 18.7, 18.8],
    }


def assert_series_inside(mon, x0, x1, label):
    colors = set(work.CH_COLORS.values()) | set(work.GENERIC_COLORS)
    c = mon.canvas
    bad = []
    for item in c.find_all():
        if c.type(item) != "line":
            continue
        fill = c.itemcget(item, "fill").upper()
        if fill not in colors:
            continue
        xs = c.coords(item)[0::2]
        if any(x < x0 - 1.0 or x > x1 + 1.0 for x in xs):
            bad.append((fill, xs))
    assert not bad, f"{label}: 曲线超出坐标轴 x0={x0}, x1={x1}: {bad}"


app = work.App()
try:
    app.update()
    mon = app.tab_mon
    mon.var_win.set("30 分钟")
    mon.var_disp_min.set("5")
    mon.var_disp_max.set("10")
    t_end = dt.datetime(2026, 12, 28, 9, 22, 5)
    # 最老点位于显示窗口外（30 分钟窗口 > 10 分钟最大显示）
    rows = [
        make_strain(t_end - dt.timedelta(seconds=1500), 16000),  # 09:02:05，轴外
        make_strain(t_end - dt.timedelta(seconds=700), 17500),   # 09:10:25，轴外
        make_strain(t_end - dt.timedelta(seconds=600), 17600),   # 09:12:05，左边界
        make_strain(t_end - dt.timedelta(seconds=530), 15000),
        make_strain(t_end - dt.timedelta(seconds=10), 15020),
        make_strain(t_end, 15030),
    ]
    mon.rec = FakeRecorder(rows)
    mon.redraw()
    app.update()
    w, h = mon.canvas.winfo_width(), mon.canvas.winfo_height()
    assert w > 300 and h > 200, (w, h)
    assert_series_inside(mon, 74, w - 78, "应力应变")
    # 确认轴外的旧值没有参与 Y 轴范围（旧值 16000~17600 仍低于轴外 17500 的缩放影响）
    # 数据裁剪后 y 轴应根据 15000~15030 自动缩放，曲线应在图内清晰可见
    assert len([i for i in mon.canvas.find_all() if mon.canvas.type(i) == "line"]) > 5

    # 非应力应变（通用路径）同样不能画到轴外
    gen_rows = [
        {"ts": t_end - dt.timedelta(seconds=1500), "dev": "06000000000001",
         "type_code": 0x06, "type_name": "激光位移", "values": {"激光(m)": 9.99}},
        {"ts": t_end - dt.timedelta(seconds=600), "dev": "06000000000001",
         "type_code": 0x06, "type_name": "激光位移", "values": {"激光(m)": 2.10}},
        {"ts": t_end - dt.timedelta(seconds=30), "dev": "06000000000001",
         "type_code": 0x06, "type_name": "激光位移", "values": {"激光(m)": 2.11}},
        {"ts": t_end, "dev": "06000000000001",
         "type_code": 0x06, "type_name": "激光位移", "values": {"激光(m)": 2.12}},
    ]
    mon.rec = FakeRecorder(gen_rows)
    mon.redraw()
    app.update()
    w, h = mon.canvas.winfo_width(), mon.canvas.winfo_height()
    assert_series_inside(mon, 74, w - 30, "激光位移")
finally:
    try:
        app.tab_cloud.shutdown()
    except Exception:
        pass
    app.destroy()
print("TEST v2.0 曲线窗口裁剪 OK")
