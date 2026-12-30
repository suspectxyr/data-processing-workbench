# -*- coding: utf-8 -*-
"""v2.5 无头自测：超过 7 天的数据打包归档（样本/审计/原始 JSON），只能导入，导入后不被再次归档。"""
import datetime as dt
import json
import os
import pathlib
import shutil
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "src"))
os.chdir(HERE)
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import aliyun_cloud as ac
import 振弦数据库 as db

CHECKED = 0
FAIL = 0


def check(name: str, cond: bool, detail=None):
    global CHECKED, FAIL
    CHECKED += 1
    print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f"  [{detail}]" if detail is not None else ""))
    if not cond:
        FAIL += 1


tmp = pathlib.Path(tempfile.mkdtemp(prefix="vwarc_"))
proj = tmp / "测试项目"
db_path = proj / "数据库" / "振弦库.db"
db_path.parent.mkdir(parents=True, exist_ok=True)
conn = db.connect(db_path)
ac._ensure_cloud_table(conn)

now = dt.datetime(2026, 12, 30, 12, 0, 0)
old_ts0 = "2026-12-20 08:00:00.000"
old_ts1 = "2026-12-20 08:00:01.000"
new_ts = "2026-12-29 10:00:00.000"
old_msg = "msg-old-1"
new_msg = "msg-new-1"

conn.execute("INSERT INTO board(board_no, board_type, module, board_full, first_ts, last_ts, n_rows, updated_at) "
             "VALUES (?,?,?,?,?,?,?,?)",
             ("0001", 5, "0x01", "05000000000001", old_ts0, new_ts, 3, "2026-12-30 12:00:00"))
bid = int(conn.execute("SELECT id FROM board WHERE board_no='0001'").fetchone()[0])
conn.executemany(
    "INSERT INTO sample_05(board_id, ts, seq, accel_x, accel_y, accel_z, note, src) VALUES (?,?,?,?,?,?,?,?)",
    [(bid, old_ts0, 0, 1.0, 2.0, 3.0, "", "test"),
     (bid, old_ts1, 1, 4.0, 5.0, 6.0, "", "test"),
     (bid, new_ts, 0, 7.0, 8.0, 9.0, "", "test")])
conn.executemany(
    "INSERT INTO aliyun_message(message_id, device_name, product_key, message_ts, raw_base64, raw_hex, "
    "parse_status, board_no, board_type, sample_count, inserted_count, fetched_at) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
    [(old_msg, "PD01000000000002", "g4mtFIiH3hW", old_ts0, "", "AA", "ok", "0001", 5, 2, 2,
      "2026-12-20 09:00:00"),
     (new_msg, "PD01000000000002", "g4mtFIiH3hW", new_ts, "", "BB", "ok", "0001", 5, 1, 1,
      "2026-12-30 11:00:00")])
db._recompute_board_stats(conn)
conn.commit()

raw_dir = db.raw_dir_for_db(db_path)
raw_dir.mkdir(parents=True, exist_ok=True)
old_raw = raw_dir / db._raw_file_name(old_msg)
new_raw = raw_dir / db._raw_file_name(new_msg)
old_raw.write_text(json.dumps({"message_id": old_msg, "v": 1}), encoding="utf-8")
new_raw.write_text(json.dumps({"message_id": new_msg, "v": 2}), encoding="utf-8")
old_raw_bytes = old_raw.read_bytes()

res = db.archive_older_than(conn, db_path, days=7, app_version="test", now=now)
check("archive created", res.get("created") is True, res)
check("archive counts rows/audit/raw",
      res.get("rows") == 2 and res.get("audit_rows") == 1 and res.get("raw_files") == 1
      and res.get("raw_removed") == 1 and res.get("boards") == 1, res)
arc_path = pathlib.Path(str(res.get("path")))
check("archive under project 归档 with .vwarc.zip",
      arc_path.is_file() and arc_path.parent == proj / "归档" and arc_path.name.endswith(".vwarc.zip"), arc_path)
check("archive label/cutoff",
      res.get("label") == "2026-12-23 12:00 之前" and res.get("cutoff") == "2026-12-23 12:00:00.000",
      (res.get("label"), res.get("cutoff")))
info = db.read_package(arc_path)
check("manifest marked archive", info.get("archive") is True and info.get("kind") == "archive", info.get("kind"))
check("manifest boards/rows/audit/raw",
      len(info.get("boards") or []) == 1 and info.get("rows") == 2
      and info.get("audit_rows") == 1 and info.get("raw_files") == 1, info)
check("active samples keep only new",
      conn.execute("SELECT COUNT(*) FROM sample_05").fetchone()[0] == 1
      and conn.execute("SELECT COUNT(*) FROM sample_05 WHERE ts< ?", ("2026-12-23",)).fetchone()[0] == 0)
brow = conn.execute("SELECT n_rows, first_ts, last_ts FROM board WHERE board_no='0001'").fetchone()
check("board stats recomputed", int(brow[0]) == 1 and brow[1] == new_ts and brow[2] == new_ts, tuple(brow))
check("active audit keep only new",
      [r[0] for r in conn.execute("SELECT message_id FROM aliyun_message")] == [new_msg])
check("old raw removed/new raw kept", not old_raw.exists() and new_raw.exists())

archives = db.list_archives(db_path)
check("list_archives", len(archives) == 1 and archives[0].get("archive") is True
      and archives[0].get("rows") == 2 and archives[0].get("name") == arc_path.name, archives)
info2 = db.read_package(arc_path)
firsts = [b.get("first_ts") for b in info2.get("boards") or [] if b.get("first_ts")]
lasts = [b.get("last_ts") for b in info2.get("boards") or [] if b.get("last_ts")]
check("archive boards have bounds", firsts and lasts
      and min(firsts) == old_ts0 and max(lasts) == old_ts1, (firsts, lasts))

again = db.archive_older_than(conn, db_path, days=7, app_version="test", now=now)
check("re-archive no old data", again.get("created") is False and again.get("rows") == 0, again)
conn.close()

conn = db.connect(db_path, recompute=False)
imp = db.import_archive(conn, arc_path)
check("import restores rows", imp.get("archive") is True and imp.get("new") == 2
      and imp.get("dup") == 0 and imp.get("boards") == 1, imp)
check("import restores audit/raw/keep",
      imp.get("audit_new") == 1 and imp.get("raw_restored") == 1
      and imp.get("keep_msgs") == 1 and imp.get("keep_ranges") == 1, imp)
check("samples/audit restored",
      conn.execute("SELECT COUNT(*) FROM sample_05").fetchone()[0] == 3
      and conn.execute("SELECT COUNT(*) FROM aliyun_message").fetchone()[0] == 2)
brow = conn.execute("SELECT n_rows, first_ts, last_ts FROM board WHERE board_no='0001'").fetchone()
check("stats after import", int(brow[0]) == 3 and brow[1] == old_ts0 and brow[2] == new_ts, tuple(brow))
check("raw restored identical", old_raw.is_file() and old_raw.read_bytes() == old_raw_bytes)

protected = db.archive_older_than(conn, db_path, days=7, app_version="test", now=now)
check("imported old data protected from re-archive",
      protected.get("created") is False
      and conn.execute("SELECT COUNT(*) FROM sample_05").fetchone()[0] == 3
      and conn.execute("SELECT COUNT(*) FROM aliyun_message").fetchone()[0] == 2, protected)

normal = proj / "数据库" / "普通包.vwpkg.zip"
db.export_package(conn, normal, note="normal", app_version="test")
try:
    db.import_archive(conn, normal)
    rejected = False
except ValueError as exc:
    rejected = "不是自动归档包" in str(exc)
check("normal package rejected by import_archive", rejected)
conn.close()
shutil.rmtree(tmp, ignore_errors=True)
print(f"CHECKED={CHECKED} FAIL={FAIL}")
sys.exit(1 if FAIL else 0)
