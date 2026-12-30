# -*- coding: utf-8 -*-
"""v2.8 自测：阿里云设备子项目、旧数据迁移、批量添加设备解析。"""
import json
import pathlib
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import aliyun_cloud as ac
import 项目管理 as pm
import 数据处理工作台 as work
import 振弦数据库 as db

CHECKED = 0
FAIL = 0


def check(name: str, cond: bool, detail=None) -> None:
    global CHECKED, FAIL
    CHECKED += 1
    print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f"  [{detail}]" if detail is not None else ""))
    if not cond:
        FAIL += 1


# 1) 批量添加设备解析：多行/分号/注释/默认 ProductKey/重复与错误
items, errs = work._parse_device_batch(
    "DEV1 pk1 产品 一\n# 注释\nDEV2, pk2, 产品二；DEV1 pk1 重复\n"
    "BAD@DEV pk3\nDEV3\nDEV4 pk4",
    default_pk="defpk", default_name="默认产品")
names = [(x["device"], x["product_key"], x["product_name"]) for x in items]
check("batch parse items", names == [
    ("DEV1", "pk1", "产品 一"),
    ("DEV2", "pk2", "产品二"),
    ("DEV3", "defpk", "默认产品"),
    ("DEV4", "pk4", "默认产品"),
], names)
check("batch parse errors", len(errs) == 1 and "BAD@DEV" in errs[0], errs)
items2, errs2 = work._parse_device_batch("DEV5", "", "")
check("batch parse missing pk", not items2 and len(errs2) == 1 and "缺少 ProductKey" in errs2[0],
      errs2)

# 2) 项目树层级与云项目识别
tmp = pathlib.Path(tempfile.mkdtemp(prefix="cloudv28_")).resolve()
cfg = ac.default_config()
cfg["devices"] = [
    {"device": "PD01000000000002", "product_key": "p-pd", "product_name": "PD01",
     "interval_sec": 900, "lookback_min": 60, "enabled": True},
    {"device": "04000000000341", "product_key": "p-040", "product_name": "pd04",
     "interval_sec": 900, "lookback_min": 60, "enabled": False},
    {"device": "NEWDEV1", "product_key": "p-new", "product_name": "new",
     "interval_sec": 900, "lookback_min": 60, "enabled": True},
]
ac.save_config(tmp, cfg)
store = pm.ProjectStore(tmp)
store, parent = ac.ensure_cloud_project(tmp, store)
root = store.path_of(parent)
check("cloud parent marked", parent.get("kind") == "cloud")
child0 = store.ensure_child(parent["id"], "pd01000000000002")
check("child created under cloud", child0.get("parent_id") == parent["id"]
      and store.path_of(child0).parent == root and len(store.children(parent["id"])) == 1)
child_same = store.ensure_child(parent["id"], "PD01000000000002")
check("ensure_child ignores case", child_same["id"] == child0["id"])
normal = store.create("普通项目")
check("cloud record detection", ac.is_cloud_record(store, parent)
      and ac.is_cloud_record(store, child0) and not ac.is_cloud_record(store, normal))
blocked = ""
try:
    store.remove(parent["id"])
    blocked = "removed"
except Exception as exc:
    blocked = str(exc)
check("parent with children cannot be removed", "子项目" in blocked, blocked)

# 3) 旧根库数据迁移到设备子项目
src_db = pm.project_db_path(root)
conn = db.connect(src_db)
ac._ensure_cloud_table(conn)
ts0 = "2026-12-30 09:00:00.000"
ts1 = "2026-12-30 09:00:01.000"
conn.execute("INSERT INTO board(board_no, board_type, module, board_full, first_ts, last_ts, n_rows, updated_at) "
             "VALUES (?,?,?,?,?,?,?,?)",
             ("0001", 5, "0x01", "05000000000001", ts0, ts1, 2, "2026-12-30 12:00:00"))
bid = int(conn.execute("SELECT id FROM board WHERE board_no='0001'").fetchone()[0])
conn.executemany(
    "INSERT INTO sample_05(board_id, ts, seq, accel_x, accel_y, accel_z, note, src) VALUES (?,?,?,?,?,?,?,?)",
    [(bid, ts0, 0, 1.0, 2.0, 3.0, "", "test"),
     (bid, ts1, 1, 4.0, 5.0, 6.0, "", "test")])
mids = ["m-old-1", "m-old-2", "m-old-ctl"]
conn.executemany(
    "INSERT INTO aliyun_message(message_id, device_name, product_key, message_ts, raw_base64, raw_hex, "
    "parse_status, board_no, board_type, sample_count, inserted_count, fetched_at) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
    [(mids[0], "pd01000000000002", "p-pd", ts0, "", "AA", "ok", "0001", 5, 1, 1, "2026-12-30 10:00:00"),
     (mids[1], "pd01000000000002", "p-pd", ts1, "", "BB", "ok", "0001", 5, 1, 1, "2026-12-30 10:00:00"),
     (mids[2], "pd01000000000002", "p-pd", "", "", "CC", "control", "", 0, 0, 0, "2026-12-30 10:00:00")])
db._recompute_board_stats(conn)
conn.commit()
conn.close()
raw_dir = db.raw_dir_for_db(src_db)
raw_dir.mkdir(parents=True, exist_ok=True)
for mid in mids:
    (raw_dir / db._raw_file_name(mid)).write_text(json.dumps({"message_id": mid}), encoding="utf-8")

res = ac.migrate_cloud_to_subprojects(tmp, store, parent=parent)
check("migrate created result", res.get("boards") == 1 and res.get("samples") == 2
      and res.get("audit") == 3 and res.get("raw_files") == 3
      and len(res.get("migrated_devices") or []) == 3, res)
by_name = {str(c.get("name") or "").lower(): c for c in store.children(parent["id"])}
check("all devices have child projects",
      {"pd01000000000002", "04000000000341", "newdev1"} <= set(by_name), sorted(by_name))
pd_rec = by_name["pd01000000000002"]
pd_root = store.path_of(pd_rec)
pd_db = pm.project_db_path(pd_root)
pconn = db.connect(pd_db, recompute=False)
try:
    pd_counts = (
        pconn.execute("SELECT COUNT(*) FROM board").fetchone()[0],
        pconn.execute("SELECT COUNT(*) FROM sample_05").fetchone()[0],
        pconn.execute("SELECT COUNT(*) FROM aliyun_message").fetchone()[0],
    )
finally:
    pconn.close()
check("child db has migrated data", pd_counts == (1, 2, 3), pd_counts)
check("child raw files copied", all((db.raw_dir_for_db(pd_db) / db._raw_file_name(m)).is_file()
                                    for m in mids))
rconn = db.connect(src_db, recompute=False)
try:
    root_counts = (
        rconn.execute("SELECT COUNT(*) FROM board").fetchone()[0],
        rconn.execute("SELECT COUNT(*) FROM sample_05").fetchone()[0],
        rconn.execute("SELECT COUNT(*) FROM aliyun_message").fetchone()[0],
    )
    marker = rconn.execute("SELECT value FROM meta WHERE key='cloud_split_v28'").fetchone()
finally:
    rconn.close()
check("root db cleaned after migration", root_counts == (0, 0, 0), root_counts)
check("root raw files removed", not list(raw_dir.glob("*.json")))
check("backup files and marker",
      (root / "备份" / "v2.8迁移前_振弦库.db").is_file()
      and (root / "备份" / "v2.8迁移前_项目列表.json").is_file()
      and marker is not None and str(marker[0]) == "1")
res2 = ac.migrate_cloud_to_subprojects(tmp, store, parent=parent)
check("second migration is idempotent", res2.get("already") is True, res2)

coll = ac.AliyunCollector(tmp, store)
ddb, draw = coll.ensure_project("PD01000000000002")
check("collector ensure_project(device) returns child paths",
      ddb == pd_db and draw == db.raw_dir_for_db(pd_db), (ddb, draw))
pdb, praw = coll.ensure_project()
check("collector ensure_project() returns root paths",
      pdb == src_db and praw == raw_dir, (pdb, praw))

print(f"CHECKED={CHECKED} FAIL={FAIL}")
sys.exit(1 if FAIL else 0)
