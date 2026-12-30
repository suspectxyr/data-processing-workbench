# -*- coding: utf-8 -*-
"""v2.5 GUI 冒烟：7 天自动归档、归档行灰色且只能导入、导入后可查看、侧栏入口。"""
import datetime as dt
import json
import os
import pathlib
import sys
import tempfile
import time

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
os.chdir(REPO)

import aliyun_cloud as ac
import eventlog
import 振弦数据库 as db
import 数据处理工作台 as work

tmp = pathlib.Path(tempfile.mkdtemp(prefix="vwarcgui_")).resolve()
db_path = tmp / "数据库" / "振弦库.db"
db_path.parent.mkdir(parents=True, exist_ok=True)

now = dt.datetime.now()
old_ts0 = (now - dt.timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S.000")
old_ts1 = (now - dt.timedelta(days=10) + dt.timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S.000")
new_ts = (now - dt.timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S.000")
old_msg, new_msg = "gui-old-1", "gui-new-1"

conn = db.connect(db_path)
ac._ensure_cloud_table(conn)
conn.execute("INSERT INTO board(board_no, board_type, module, board_full, first_ts, last_ts, n_rows, updated_at) "
             "VALUES (?,?,?,?,?,?,?,?)",
             ("0001", 5, "0x01", "05000000000001", old_ts0, new_ts, 3, now.strftime("%Y-%m-%d %H:%M:%S")))
bid = int(conn.execute("SELECT id FROM board WHERE board_no='0001'").fetchone()[0])
conn.executemany(
    "INSERT INTO sample_05(board_id, ts, seq, accel_x, accel_y, accel_z, note, src) VALUES (?,?,?,?,?,?,?,?)",
    [(bid, old_ts0, 0, 1.0, 2.0, 3.0, "", "smoke"),
     (bid, old_ts1, 1, 4.0, 5.0, 6.0, "", "smoke"),
     (bid, new_ts, 0, 7.0, 8.0, 9.0, "", "smoke")])
conn.executemany(
    "INSERT INTO aliyun_message(message_id, device_name, product_key, message_ts, raw_base64, raw_hex, "
    "parse_status, board_no, board_type, sample_count, inserted_count, fetched_at) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
    [(old_msg, "PD01000000000002", "g4mtFIiH3hW", old_ts0, "", "AA", "ok", "0001", 5, 2, 2,
      old_ts0),
     (new_msg, "PD01000000000002", "g4mtFIiH3hW", new_ts, "", "BB", "ok", "0001", 5, 1, 1,
      new_ts)])
db._recompute_board_stats(conn)
conn.commit()
conn.close()
raw_dir = db.raw_dir_for_db(db_path)
raw_dir.mkdir(parents=True, exist_ok=True)
(raw_dir / db._raw_file_name(old_msg)).write_text('{"message_id":"gui-old-1"}', encoding="utf-8")
(raw_dir / db._raw_file_name(new_msg)).write_text('{"message_id":"gui-new-1"}', encoding="utf-8")

work.APP_DIR = tmp
work.PROJECT_DIR = tmp
work.PROJECT_NAME = "默认项目"
work.EVENT_LOG = eventlog.init(tmp / "事件日志")
shown = []
work.messagebox.showinfo = lambda *a, **k: shown.append(("info", a))
work.messagebox.showwarning = lambda *a, **k: shown.append(("warn", a))
work.messagebox.showerror = lambda *a, **k: shown.append(("error", a))
work.messagebox.askyesno = lambda *a, **k: True
work.filedialog.askopenfilename = lambda *a, **k: ""
work.filedialog.asksaveasfilename = lambda *a, **k: ""

app = work.App()
app.update()
tab = app.tab_db
assert tab._archive_after_id is not None, "应安排自动归档定时器"
app.after_cancel(tab._archive_after_id)
tab._archive_after_id = None
try:
    root_pid = app.project_tree.get_children("")[0].split(":", 1)[1]
    app.open_project_type(root_pid, 5)
    app.update()
    rows = tab.tree.get_children("")
    print("initial rows:", [(i, tab.tree.item(i, "values")) for i in rows])
    assert any(tab.tree.item(i, "values")[0] == "0001" for i in rows)

    shown.clear()
    tab.run_archive_now()
    deadline = time.time() + 15
    while time.time() < deadline:
        app.update()
        if not tab._archive_busy and any(str(i).startswith("arch:") for i in tab.tree.get_children("")):
            break
        time.sleep(0.05)
    app.update()
    arch_iids = [i for i in tab.tree.get_children("") if str(i).startswith("arch:")]
    print("after archive rows:", [(i, tab.tree.item(i, "values")) for i in tab.tree.get_children("")])
    assert arch_iids, "归档后数据库列表应显示灰色归档行"
    ai = arch_iids[0]
    vals = tab.tree.item(ai, "values")
    assert str(vals[0]).startswith("【归档】") and vals[1] == "仅导入", vals
    assert "archive" in tuple(tab.tree.item(ai, "tags")), tab.tree.item(ai, "tags")
    arc_path = pathlib.Path(db.list_archives(db_path)[0]["path"])
    assert arc_path.is_file()
    print("archive:", arc_path.name, "rows:", vals)
    assert db.connect(db_path, recompute=False).execute("SELECT COUNT(*) FROM sample_05").fetchone()[0] == 1

    # 归档行不可直接打开：选中后 preview 被拦截并提示仅导入
    shown.clear()
    tab.tree.selection_set(ai)
    app.update()
    texts = [str(a[0]) for kind, a in shown]
    print("blocked messages:", texts)
    assert "归档数据（仅导入）" in texts, texts
    assert "归档包：" in tab.var_meta.get() and "（仅导入）" in tab.var_meta.get(), tab.var_meta.get()
    assert "归档数据不可以直接打开" in tab.var_tip.get(), tab.var_tip.get()
    assert "disabled" in tab.btn_next.state(), tab.btn_next.state()
    # 其他操作也被拦截，且不会打开文件对话框
    shown.clear()
    tab.export_pack()
    app.update()
    assert any(str(a[0]) == "归档数据（仅导入）" for kind, a in shown), shown
    tab.merge_selected()
    assert any(str(a[0]) == "归档数据（仅导入）" for kind, a in shown), shown

    # 通过「导入归档…」把归档导回当前库
    shown.clear()
    work.filedialog.askopenfilename = lambda *a, **k: str(arc_path)
    tab.import_archive_via_dialog()
    deadline = time.time() + 15
    while time.time() < deadline:
        app.update()
        try:
            c = db.connect(db_path, recompute=False)
            n = int(c.execute("SELECT COUNT(*) FROM sample_05").fetchone()[0])
            c.close()
        except Exception:
            n = 0
        if n == 3 and any(str(a[0]) == "导入归档" for kind, a in shown):
            break
        time.sleep(0.05)
    app.update()
    assert n == 3, n
    assert any(str(a[0]) == "导入归档" for kind, a in shown), shown
    c = db.connect(db_path, recompute=False)
    keep_n = int(c.execute("SELECT COUNT(*) FROM archive_keep").fetchone()[0])
    audit_n = int(c.execute("SELECT COUNT(*) FROM aliyun_message").fetchone()[0])
    c.close()
    assert keep_n == 1 and audit_n == 2, (keep_n, audit_n)

    # 侧栏项目树展开后出现归档节点
    app._expanded_projects.add(root_pid)
    app._reload_projects()
    app.update()
    kids = app.project_tree.get_children(app.project_tree.get_children("")[0])
    arch_kids = [k for k in kids if str(k).startswith("archproj:")]
    print("project sidebar archive nodes:", [(k, app.project_tree.item(k, "text")) for k in arch_kids])
    assert arch_kids, kids
    assert "[归档]" in app.project_tree.item(arch_kids[0], "text") and "仅导入" in app.project_tree.item(arch_kids[0], "text")
    assert "archive" in tuple(app.project_tree.item(arch_kids[0], "tags"))

    # 导入后旧数据受 archive_keep 保护，不会再次被归档
    tab.refresh()
    app.update()
    shown.clear()
    tab.run_archive_now()
    deadline = time.time() + 15
    while time.time() < deadline:
        app.update()
        if not tab._archive_busy and any(str(a[0]) == "立即归档" for kind, a in shown):
            break
        time.sleep(0.05)
    app.update()
    assert len(db.list_archives(db_path)) == 1, db.list_archives(db_path)

    # 关闭时取消自动归档定时器
    tab.shutdown()
    assert tab._closing and tab._archive_after_id is None
    print("SMOKE v25 archive OK")
finally:
    try:
        app._on_close()
    except Exception:
        try:
            app.destroy()
        except Exception:
            pass
