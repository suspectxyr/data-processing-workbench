# -*- coding: utf-8 -*-
"""v2.1 GUI 冒烟：实时自动跟随、目标项目选择、临时项目、跨项目转移入口。"""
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

tmp = pathlib.Path(tempfile.mkdtemp(prefix="vw21gui_")).resolve()
work.APP_DIR = tmp
work.PROJECT_DIR = tmp
work.PROJECT_NAME = "默认项目"
work.EVENT_LOG = eventlog.init(tmp / "事件日志")

shown = []
work.messagebox.showinfo = lambda *a, **k: shown.append(("info", a))
work.messagebox.showwarning = lambda *a, **k: shown.append(("warn", a))
work.messagebox.showerror = lambda *a, **k: shown.append(("error", a))
work.messagebox.askyesno = lambda *a, **k: True

def _walk(w):
    for ch in w.winfo_children():
        yield ch
        yield from _walk(ch)


app = work.App()
app.update()
try:
    mon = app.tab_mon
    db_tab = app.tab_db

    # 1) 收到另一台设备的数据时，自动把设备下拉和图表视图切到该设备
    class FakeRec:
        status = "已连接"
        db_written = 0
        csv_path = "x.csv"
        def __init__(self):
            self.rows_ = [
                {"dev": "0001", "dev_full": "04000000000001", "type_code": 4,
                 "ts": dt.datetime(2026, 12, 29, 10, 0, 0), "f": [1000.0], "t": [20.0],
                 "values": {}},
            ]
        def snapshot(self):
            return list(self.rows_)

    fake = FakeRec()
    mon.rec = fake
    mon._follow_sig = None
    changes = []
    orig_changed = mon._on_view_changed
    mon._on_view_changed = lambda: changes.append(mon.var_dev.get())
    mon._auto_follow_latest()
    assert mon.var_dev.get() == "04-0001", mon.var_dev.get()
    fake.rows_.append(
        {"dev": "0002", "dev_full": "0C000000000002", "type_code": 12,
         "ts": dt.datetime(2026, 12, 29, 10, 0, 5),
         "values": {"滚转X(°)": 1.2, "俯仰Y(°)": 0.3, "航向Z(°)": 45.0}})
    mon._auto_follow_latest()
    assert mon.var_dev.get() == "0C-0002", mon.var_dev.get()
    assert changes[-1] == "0C-0002", changes
    mon._on_view_changed = orig_changed
    mon.rec = None
    mon._follow_sig = None
    print("auto-follow OK:", mon.var_dev.get())

    # 2) 临时项目幂等；跨项目转移入口存在且板列表多选
    t1 = app.ensure_temp_project()
    t2 = app.ensure_temp_project()
    assert t1["id"] == t2["id"] and t1["name"] == "临时项目"
    assert str(app.project_store.path_of(t1)).endswith("临时项目")
    btns = [str(w.cget("text")) for w in _walk(db_tab)
            if isinstance(w, (tk.Button, ttk.Button))]
    assert "转移到其他项目…" in btns, [b for b in btns if "项目" in b]
    assert str(db_tab.tree.cget("selectmode")) == "extended"
    print("temp project / transfer button OK")

    # 3) 当前为阿里云采集项目时，实时采集前必须选择其他/临时项目
    cloud_rec = app.project_store.create("阿里云采集")
    app.project_store.create("项目A")
    app._reload_projects()
    app.switch_project(cloud_rec["id"])
    app.update()
    assert work.PROJECT_NAME == "阿里云采集"

    def answer_target():
        dlg = next((w for w in mon.winfo_children()
                    if isinstance(w, tk.Toplevel)
                    and w.title() == "选择实时采集数据存放项目"), None)
        if dlg is None:
            app.after(80, answer_target)
            return
        radios = [w for w in _walk(dlg) if isinstance(w, tk.Radiobutton)]
        temp_rb = next((r for r in radios if "临时项目" in str(r.cget("text"))), None)
        assert temp_rb is not None, [r.cget("text") for r in radios]
        temp_rb.invoke()
        ok_btn = next((w for w in _walk(dlg) if isinstance(w, (tk.Button, ttk.Button))
                       and str(w.cget("text")) == "确定"), None)
        assert ok_btn is not None
        ok_btn.invoke()

    app.after(80, answer_target)
    ok = mon._choose_realtime_target()
    app.update()
    assert ok, shown
    assert work.PROJECT_NAME == "临时项目", work.PROJECT_NAME
    assert app.current_project["name"] == "临时项目"
    print("realtime target picker OK ->", work.PROJECT_NAME)
    print("SMOKE v21 OK")
finally:
    try:
        app._on_close()
    except Exception:
        try:
            app.destroy()
        except Exception:
            pass
