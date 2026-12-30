# -*- coding: utf-8 -*-
"""v2.8 GUI 冒烟：启动迁移旧云数据到设备子项目、项目树、全局设置入口、批量添加设备。"""
import json
import os
import pathlib
import shutil
import sys
import tempfile
from types import SimpleNamespace

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
os.chdir(REPO)

import eventlog
import 项目管理 as pm
import 数据处理工作台 as work
import 振弦数据库 as db
import aliyun_cloud as ac

tmp = pathlib.Path(tempfile.mkdtemp(prefix="vwv28gui_")).resolve()
os.environ["LOCALAPPDATA"] = str(tmp / "localappdata")
work.APP_DIR = tmp
work.PROJECT_DIR = tmp
work.PROJECT_NAME = "默认项目"
work.EVENT_LOG = eventlog.init(tmp / "事件日志")
shown = []
work.messagebox.showinfo = lambda *a, **k: shown.append(("info", a))
work.messagebox.showwarning = lambda *a, **k: shown.append(("warn", a))
work.messagebox.showerror = lambda *a, **k: shown.append(("error", a))

def _walk_all(w):
    for ch in w.winfo_children():
        yield ch
        yield from _walk_all(ch)

# 准备旧版云根项目（数据放在根库/根 raw），模拟 v2.7 升级到 v2.8 的启动现场。
cfg = ac.default_config()
cfg["auto_start"] = False
cfg["devices"] = [
    {"device": "PD01000000000002", "product_key": "p-pd", "product_name": "PD01",
     "interval_sec": 900, "lookback_min": 60, "enabled": True},
    {"device": "04000000000341", "product_key": "p-040", "product_name": "pd04",
     "interval_sec": 900, "lookback_min": 60, "enabled": False},
]
ac.save_config(tmp, cfg)
store0 = pm.ProjectStore(tmp)
store0, parent0 = ac.ensure_cloud_project(tmp, store0)
parent_id = parent0["id"]
root0 = store0.path_of(parent0)
store0.set_active(parent_id)
conn = db.connect(pm.project_db_path(root0))
ac._ensure_cloud_table(conn)
ts = "2026-12-30 09:00:00.000"
conn.execute("INSERT INTO board(board_no, board_type, module, board_full, first_ts, last_ts, n_rows, updated_at) "
             "VALUES (?,?,?,?,?,?,?,?)",
             ("0001", 5, "0x01", "05000000000001", ts, ts, 1, "2026-12-30 12:00:00"))
bid = int(conn.execute("SELECT id FROM board WHERE board_no='0001'").fetchone()[0])
conn.execute(
    "INSERT INTO sample_05(board_id, ts, seq, accel_x, accel_y, accel_z, note, src) VALUES (?,?,?,?,?,?,?,?)",
    (bid, ts, 0, 1.0, 2.0, 3.0, "", "test"))
conn.execute(
    "INSERT INTO aliyun_message(message_id, device_name, product_key, message_ts, raw_base64, raw_hex, "
    "parse_status, board_no, board_type, sample_count, inserted_count, fetched_at) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
    ("m-old-1", "pd01000000000002", "p-pd", ts, "", "AA", "ok", "0001", 5, 1, 1, "2026-12-30 10:00:00"))
db._recompute_board_stats(conn)
conn.commit()
conn.close()
raw0 = db.raw_dir_for_db(pm.project_db_path(root0))
raw0.mkdir(parents=True, exist_ok=True)
(raw0 / db._raw_file_name("m-old-1")).write_text(json.dumps({"message_id": "m-old-1"}), encoding="utf-8")

orig_has_saved = work.cloud.AliyunCollector.has_saved_session
orig_check_login = work.cloud.AliyunCollector.check_login
work.cloud.AliyunCollector.has_saved_session = lambda self: True
work.cloud.AliyunCollector.check_login = lambda self: True
app = work.App()
app.update()
try:
    # 1) 启动时完成迁移，并自动从云根容器切到第一个启用的设备子项目
    assert work.PROJECT_NAME == "PD01000000000002", work.PROJECT_NAME
    assert app.current_project["parent_id"] == parent_id, app.current_project
    cids = work.cloud.cloud_parent_ids(app.project_store)
    assert parent_id in cids
    assert parent_id in app._expanded_projects
    kids = {c["name"].lower(): c for c in app.project_store.children(parent_id)}
    assert {"pd01000000000002", "04000000000341"} <= set(kids), kids
    pd_id = kids["pd01000000000002"]["id"]
    d04_id = kids["04000000000341"]["id"]
    assert app.tab_db.db_path == pm.project_db_path(app.project_store.path_of(kids["pd01000000000002"]))
    rconn = db.connect(pm.project_db_path(root0), recompute=False)
    try:
        assert rconn.execute("SELECT COUNT(*) FROM aliyun_message").fetchone()[0] == 0
    finally:
        rconn.close()
    pconn = db.connect(app.tab_db.db_path, recompute=False)
    try:
        assert pconn.execute("SELECT COUNT(*) FROM sample_05").fetchone()[0] == 1
    finally:
        pconn.close()
    print("startup migrate/tree active child OK")

    # 2) 点击云根项目只展开/收起，不切到空壳根；点击设备子项目才切换
    orig_identify = app.project_tree.identify_row
    app.project_tree.identify_row = lambda y, _iid=f"proj:{parent_id}": _iid
    try:
        app._project_tree_click(SimpleNamespace(y=0))
        assert app.current_project["id"] == pd_id
        assert parent_id not in app._expanded_projects
        app._project_tree_click(SimpleNamespace(y=0))
        assert app.current_project["id"] == pd_id
        assert parent_id in app._expanded_projects
        assert app.project_tree.exists(f"proj:{pd_id}")
        assert app.project_tree.exists(f"proj:{d04_id}")
        app.project_tree.identify_row = lambda y, _iid=f"proj:{d04_id}": _iid
        app._project_tree_click(SimpleNamespace(y=0))
        assert app.current_project["id"] == d04_id, app.current_project
        assert app.tab_db.db_path == pm.project_db_path(app.project_store.path_of(kids["04000000000341"]))
    finally:
        app.project_tree.identify_row = orig_identify
    print("cloud parent folder click and child switch OK")

    # 3) 云页已去掉全局输入框，保留「全局设置…」和批量添加入口
    app.switch_project(pd_id)
    app.select_tab(3)
    app.update()
    tab = app.tab_cloud
    tab.on_shown()
    app.update()
    texts = []
    for w in _walk_all(tab):
        try:
            texts.append(str(w.cget("text")))
        except Exception:
            pass
    assert "⚙ 全局设置…" in texts, texts
    assert "批量添加…" in texts, texts
    entries = [w for w in _walk_all(tab) if w.winfo_class() == "TEntry" and w.winfo_ismapped()]
    assert not entries, entries
    devs = [tab.tree.item(i, "values") for i in tab.tree.get_children("")]
    assert len(devs) == 2 and any(str(v[1]).lower() == "pd01000000000002" for v in devs), devs
    print("cloud page globals removed / batch entry OK")

    # 4) 批量添加对话框：默认参数、设备列表解析
    dlg = work.CloudBatchAddDialog(tab, default_pk="p-pd", default_name="PD01",
                                   default_interval=900, default_lookback=60,
                                   product_keys=["p-pd"])
    app.update_idletasks()
    dlg.txt.insert("1.0", "BATCH001\nBATCH002\n# 忽略注释\nBATCH001\n")
    dlg.cb_interval.set("900")
    dlg.cb_lookback.set("60")
    dlg.var_enabled.set(True)
    dlg._ok()
    app.update_idletasks()
    items = (dlg.result or {}).get("items") or []
    assert [x["device"] for x in items] == ["BATCH001", "BATCH002"], items
    assert all(x["product_key"] == "p-pd" and x["product_name"] == "PD01"
               and x["interval_sec"] == 900 and x["lookback_min"] == 60 and x["enabled"] for x in items), items
    print("batch add dialog OK")
    print("SMOKE v28 cloud subprojects OK")
finally:
    work.cloud.AliyunCollector.has_saved_session = orig_has_saved
    work.cloud.AliyunCollector.check_login = orig_check_login
    try:
        app._on_close()
    except Exception:
        try:
            app.destroy()
        except Exception:
            pass
    shutil.rmtree(tmp, ignore_errors=True)
