# -*- coding: utf-8 -*-
"""v2.13 GUI 冒烟：云端设备列表读取、筛选、勾选、添加与立即拉取接线。"""
import os
import pathlib
import sys
import tempfile
import time
import tkinter as tk

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
os.chdir(REPO)

import eventlog
import 数据处理工作台 as work

tmp = pathlib.Path(tempfile.mkdtemp(prefix="vw213gui_")).resolve()
os.environ["LOCALAPPDATA"] = str(tmp / "localappdata")
work.APP_DIR = tmp
work.PROJECT_DIR = tmp
work.PROJECT_NAME = "默认项目"
work.EVENT_LOG = eventlog.init(tmp / "事件日志")

shown = []
work.messagebox.showinfo = lambda *a, **k: shown.append(("info", a))
work.messagebox.showwarning = lambda *a, **k: shown.append(("warn", a))
work.messagebox.showerror = lambda *a, **k: shown.append(("error", a))
work.messagebox.askyesno = lambda *a, **k: True

orig_has_saved = work.cloud.AliyunCollector.has_saved_session
orig_check_login = work.cloud.AliyunCollector.check_login
orig_trigger = work.cloud.AliyunCollector.trigger_device
work.cloud.AliyunCollector.has_saved_session = lambda self: True
work.cloud.AliyunCollector.check_login = lambda self: True
pulled = []
work.cloud.AliyunCollector.trigger_device = (
    lambda self, key: (pulled.append(key), True)[1])

app = work.App()
app.update()
try:
    app.select_tab(3)
    app.update()
    tab = app.tab_cloud

    data = {
        "products": [
            {"product_key": "pkA", "product_name": "产品A", "device_count": 2},
            {"product_key": "pkB", "product_name": "产品B", "device_count": 1},
        ],
        "devices": [
            {"device": "DEV_A", "product_key": "pkA", "product_name": "产品A",
             "status": "ONLINE"},
            {"device": "DEV_C", "product_key": "pkA", "product_name": "产品A",
             "status": "OFFLINE"},
            {"device": "DEV_B", "product_key": "pkB", "product_name": "产品B",
             "status": "UNACTIVE"},
        ],
    }
    steps = []

    def loader(progress):
        progress(1, 2, 2, "产品A")
        progress(2, 2, 3, "产品B")
        steps.append("loaded")
        return data

    root = tk.Toplevel(app)
    root.withdraw()
    dlg = work.CloudDeviceListDialog(
        root, loader=loader,
        existing_keys={work.cloud._device_key({"product_key": "pkA", "device": "DEV_A"})})
    deadline = time.time() + 3.0
    while time.time() < deadline and dlg._loading:
        app.update()
        time.sleep(0.02)
    app.update()
    try:
        assert not dlg._loading, dlg.var_status.get()
        assert steps == ["loaded"], steps
        rows = dlg.tree.get_children()
        assert len(rows) == 3, rows
        existing_n = sum(1 for iid in rows
                         if str(dlg.tree.item(iid, "values")[-1]) == "已有")
        assert existing_n == 1, [dlg.tree.item(i, "values") for i in rows]
        # 产品筛选
        dlg.var_product.set("产品B（pkB）")
        dlg._render()
        assert len(dlg.tree.get_children()) == 1
        # 搜索筛选
        dlg.var_product.set("全部产品")
        dlg.var_search.set("DEV_C")
        app.update()
        assert len(dlg.tree.get_children()) == 1
        dlg.var_search.set("")
        dlg._render()
        assert len(dlg.tree.get_children()) == 3
        # 全选当前筛选、取消/勾选统计
        dlg._check_visible(True)
        assert len(dlg._checked) == 3
        assert "已选 3 / 3 台" in dlg.var_count.get(), dlg.var_count.get()
        dlg._confirm(False)
        app.update()
        assert dlg.result and not dlg.result["pull"] and len(dlg.result["devices"]) == 3
        assert not dlg.winfo_exists()
    finally:
        try:
            if dlg.winfo_exists():
                dlg._cancel()
        except Exception:
            pass
        try:
            root.destroy()
        except Exception:
            pass

    # 集成：已有设备跳过，新设备添加并创建子项目；勾选的已有/新设备都提交拉取
    cfg = work.json.loads(work.json.dumps(tab.aliyun.snapshot()["config"]))
    cfg["devices"] = [{
        "device": "DEV_A", "product_key": "pkA", "product_name": "产品A",
        "interval_sec": 300, "lookback_min": 15, "enabled": True,
    }]
    tab.aliyun.update_config(cfg)
    tab._refresh_tree(force=True)
    app.update()

    class StubListDialog:
        def __init__(self, parent, loader=None, existing_keys=None):
            self.result = {
                "devices": [
                    {"device": "DEV_A", "product_key": "pkA", "product_name": "产品A"},
                    {"device": "DEV_X", "product_key": "pkX", "product_name": "产品X"},
                ],
                "pull": True,
            }

    orig_dialog = work.CloudDeviceListDialog
    orig_wait = tab.wait_window
    work.CloudDeviceListDialog = StubListDialog
    tab.wait_window = lambda _dlg: None
    try:
        tab._on_pick_devices()
        app.update()
    finally:
        work.CloudDeviceListDialog = orig_dialog
        tab.wait_window = orig_wait

    devs = tab._get_devices()
    keys = {work.cloud._device_key(d) for d in devs}
    assert len(devs) == 2, devs
    assert "pkX|dev_x" in keys and "pkA|dev_a" in keys, keys
    new_dev = next(d for d in devs if d["device"] == "DEV_X")
    assert new_dev["interval_sec"] == int(cfg.get("interval_sec") or 300), new_dev
    assert new_dev["lookback_min"] == int(cfg.get("lookback_min") or 15), new_dev
    assert pulled == ["pkA|dev_a", "pkX|dev_x"], pulled
    assert "从云端列表新增 1 台" in tab.var_login_status.get(), tab.var_login_status.get()
    assert "已有 1 台" in tab.var_login_status.get(), tab.var_login_status.get()
    assert "已提交拉取 2 台" in tab.var_login_status.get(), tab.var_login_status.get()
    assert any(p.get("name") == "DEV_X" for p in app.project_store.projects), \
        [p.get("name") for p in app.project_store.projects]
    print("SMOKE v213 cloud device list OK")
finally:
    work.cloud.AliyunCollector.has_saved_session = orig_has_saved
    work.cloud.AliyunCollector.check_login = orig_check_login
    work.cloud.AliyunCollector.trigger_device = orig_trigger
    try:
        app._on_close()
    except Exception:
        try:
            app.destroy()
        except Exception:
            pass
