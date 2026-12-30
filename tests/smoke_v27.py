# -*- coding: utf-8 -*-
"""v2.7 GUI 冒烟：下拉选择框、定时采集指定时间点/多少分钟后及配置记忆。"""
import datetime as dt
import os
import pathlib
import sys
import tempfile
import tkinter as tk
from tkinter import ttk

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
os.chdir(REPO)

import eventlog
import 数据处理工作台 as work

tmp = pathlib.Path(tempfile.mkdtemp(prefix="vw27gui_")).resolve()
os.environ["LOCALAPPDATA"] = str(tmp / "localappdata")
work.APP_DIR = tmp
work.PROJECT_DIR = tmp
work.PROJECT_NAME = "默认项目"
work.EVENT_LOG = eventlog.init(tmp / "事件日志")
shown = []
work.messagebox.showinfo = lambda *a, **k: shown.append(("info", a))
work.messagebox.showwarning = lambda *a, **k: shown.append(("warn", a))
work.messagebox.showerror = lambda *a, **k: shown.append(("error", a))


def walk(w):
    for ch in w.winfo_children():
        yield ch
        yield from walk(ch)


app = work.App()
app.update()
try:
    mon = app.tab_mon
    assert isinstance(mon.cb_baud, ttk.Combobox), type(mon.cb_baud)
    assert "38400" in [str(v) for v in mon.cb_baud.cget("values")]

    mon.var_code.set("04000000000001")
    mon.var_module.set("04 D9 17")
    app.update()

    dlg = work.TimerDialog(mon, mon)
    app.update()
    assert dlg.var_start_mode.get() == "指定时间点"
    assert str(dlg.cb_start_mode.cget("state")) == "readonly"
    assert dlg.clock_panel.winfo_ismapped(), "默认应显示指定日期时间控件"
    assert not dlg.offset_panel.winfo_ismapped()
    for cb in (dlg.cb_date, dlg.cb_hour, dlg.cb_min, dlg.cb_sec):
        assert isinstance(cb, ttk.Combobox), type(cb)
        assert str(cb.cget("state")) == "readonly", cb.cget("state")
    now0 = dt.datetime.now().replace(microsecond=0)
    future = (now0 + dt.timedelta(minutes=10)).replace(second=0)
    dlg.var_date.set(future.strftime("%Y-%m-%d"))
    dlg.var_hour.set(f"{future.hour:02d}")
    dlg.var_min.set(f"{future.minute:02d}")
    dlg.var_sec.set(f"{future.second:02d}")
    clock_frame, timer_frame, params, now, start, start_label, unit = dlg._make_frames()
    assert start == future, (start, future)
    assert start_label.startswith("指定时间"), start_label
    assert clock_frame and timer_frame and len(params) >= 9
    assert "定时开始" in dlg.txt_preview.get("1.0", "end"), \
        dlg.txt_preview.get("1.0", "end")
    assert "参数有误" not in dlg.txt_preview.get("1.0", "end"), \
        dlg.txt_preview.get("1.0", "end")

    past_date = (now0 - dt.timedelta(days=1)).strftime("%Y-%m-%d")
    dlg.var_date.set(past_date)
    past_err = ""
    try:
        dlg._make_frames()
    except ValueError as exc:
        past_err = str(exc)
    assert "必须晚于当前时间" in past_err, past_err

    dlg.var_start_mode.set("多少分钟后")
    dlg._on_start_mode_changed()
    app.update()
    assert dlg.offset_panel.winfo_ismapped(), "切到“多少分钟后”应显示偏移控件"
    assert not dlg.clock_panel.winfo_ismapped()
    dlg.var_offset.set("7")
    _cf, _tf, _params, now2, start2, label2, _unit = dlg._make_frames()
    delta = (start2 - now2).total_seconds()
    assert 419 <= delta <= 421, delta
    assert label2 == "对时后 7 分钟", label2

    # 切回具体时间并保存/重开，验证两类配置字段和日期时间回填
    dlg.var_start_mode.set("指定时间点")
    dlg._on_start_mode_changed()
    dlg.var_date.set(future.strftime("%Y-%m-%d"))
    dlg.var_hour.set(f"{future.hour:02d}")
    dlg.var_min.set(f"{future.minute:02d}")
    dlg.var_sec.set(f"{future.second:02d}")
    _cf, _tf, params2, _now, start3, _label3, _unit = dlg._make_frames()
    mode = work.ep.timer_mode(dlg.var_return.get(), dlg.var_save.get())
    dlg._save_timer_cfg(params2, mode, start3)
    cfg_path = tmp / "配置" / "定时采集.json"
    assert cfg_path.is_file(), cfg_path
    saved_cfg = work.dk.load_timer_cfg(cfg_path, 0x04)
    assert saved_cfg.get("start_mode") == "指定时间点", saved_cfg
    assert saved_cfg.get("start_time") == future.strftime("%Y-%m-%d %H:%M:%S"), saved_cfg
    dlg.destroy()
    app.update()

    dlg2 = work.TimerDialog(mon, mon)
    app.update()
    assert dlg2.var_start_mode.get() == "指定时间点"
    assert dlg2.var_date.get()[:10] == future.strftime("%Y-%m-%d"), dlg2.var_date.get()
    assert dlg2.var_hour.get() == f"{future.hour:02d}"
    assert dlg2.var_min.get() == f"{future.minute:02d}"
    assert dlg2.var_sec.get() == f"{future.second:02d}"
    reopened_start = dlg2._make_frames()[4]
    assert abs((reopened_start - future).total_seconds()) <= 1, (reopened_start, future)
    dlg2.destroy()
    app.update()

    # 功能测试对话框：检测超时与发送间隔均为选择框
    td = work.TestDialog(mon, mon, mon.board_bytes(), mon.module_bytes())
    app.update()
    try:
        combos = [w for w in walk(td) if isinstance(w, ttk.Combobox)]
        vals = [[str(v) for v in w.cget("values")] for w in combos]
        assert any("150" in v and "1000" in v for v in vals), vals
        assert any("5.0" in v or "5" in v for v in vals), vals
    finally:
        td._cancel()
        app.update()

    print("SMOKE v27 comboboxes and concrete timer start OK")
finally:
    try:
        app._on_close()
    except Exception:
        try:
            app.destroy()
        except Exception:
            pass
