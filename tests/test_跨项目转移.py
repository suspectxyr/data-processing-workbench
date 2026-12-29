# -*- coding: utf-8 -*-
"""v2.1 无头自测：数据库多选采集板跨项目转移（样本、应答、冲突、回滚）。"""
import os
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "src"))
os.chdir(HERE)
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import 振弦数据库 as db

CHECKED = 0
FAIL = 0


def check(name: str, cond: bool, detail=None):
    global CHECKED, FAIL
    CHECKED += 1
    print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f"  [{detail}]" if detail is not None else ""))
    if not cond:
        FAIL += 1


tmp = pathlib.Path(tempfile.mkdtemp(prefix="vwtransfer_"))
src = db.connect(tmp / "src.db")
dst = db.connect(tmp / "dst.db")

full04 = "04000000000001"
full0C = "0C000000000002"
full06 = "06000000000003"

# 源项目：04 两条（同时间戳不同 seq）、0C 一条、06 一条（不转移）
db.upsert_records(src, {
    "0001": [
        {"ts": "2026-12-28 10:00:00.000", "fields": {"频率CH1": 1000.5, "温度CH1(℃)": 20.25}, "note": "n1"},
        {"ts": "2026-12-28 10:00:00.000", "fields": {"频率CH1": 1001.5, "温度CH1(℃)": 20.5}, "note": "n2"},
    ],
    "0002": [{"ts": "2026-12-28 10:00:01.000", "fields": {"滚转X(°)": 1.2, "俯仰Y(°)": -0.3, "航向Z(°)": 45.6}}],
    "0003": [{"ts": "2026-12-28 10:00:02.000", "fields": {"激光(m)": 2.101}}],
}, src="v21", fulls={"0001": full04, "0002": full0C, "0003": full06})
db.insert_reply(src, {"recv_time": "2026-12-28 10:00:00.000", "dev": "0001",
                      "dev_full": full04, "cmd": 10, "raw_hex": "AA BB CC"}, src="live")
db.insert_reply(src, {"recv_time": "2026-12-28 10:00:01.000", "dev": "0002",
                      "dev_full": full0C, "cmd": 10, "raw_hex": "DD EE FF"}, src="live")

# 目标项目：不相关板 + 冲突场景板
db.upsert_records(dst, {
    "0009": [{"ts": "2026-12-27 09:00:00.000", "fields": {"激光(m)": 0.5}}],
}, src="old", fulls={"0009": "06000000000009"})
db.upsert_records(dst, {
    "CONFLICT": [{"ts": "2026-12-27 09:00:00.000", "fields": {"滚转X(°)": 9.9}}],
}, src="old", fulls={"CONFLICT": full0C})

# 1) 完整板号冲突：应拒绝且两侧完全不变
before_src = db.count_samples(src)
before_dst = db.count_samples(dst)
try:
    db.transfer_boards(src, dst, ["0002"])
    conflict_ok = False
    detail = "did not raise"
except ValueError as exc:
    conflict_ok = "完整板号" in str(exc)
    detail = str(exc)
check("conflict by same board_full is rejected", conflict_ok, detail)
check("conflict leaves source and dest unchanged",
      db.count_samples(src) == before_src and db.count_samples(dst) == before_dst,
      (db.count_samples(src), db.count_samples(dst)))

# 2) 源板不存在、同库转移、空选择：应拒绝
for label, args, expect in (
    ("missing board", (src, dst, ["NOPE"]), "找不到"),
    ("same connection", (src, src, ["0001"]), "不能相同"),
    ("same database path", (src, db.connect(tmp / "src.db"), ["0001"]), "不能相同"),
    ("empty selection", (src, dst, []), "没有选中"),
):
    try:
        db.transfer_boards(*args)
        ok = False
        msg = "did not raise"
    except ValueError as exc:
        ok = expect in str(exc)
        msg = str(exc)
    check(f"validation: {label}", ok, msg)
    if label == "same database path":
        try:
            args[1].close()
        except Exception:
            pass

# 清除冲突板后再转移 04 + 0C 两块
db.delete_board(dst, "CONFLICT")
before_dst_rows = db.count_samples(dst)
res = db.transfer_boards(src, dst, ["0001", "0002"])
check("transfer returns board and sample counts",
      res["boards"] == 2 and res["moved"] == 3 and res["replies"] == 2, res)

q4 = db.query(dst, "0001", type_code=4)
check("04 samples transferred with duplicate ts and notes",
      len(q4) == 2 and list(q4["频率CH1"]) == [1000.5, 1001.5]
      and list(q4["备注"]) == ["n1", "n2"], list(q4.astype(str).to_dict("records")))
qC = db.query(dst, "0002", type_code=12)
check("0C fields transferred", len(qC) == 1
      and float(qC.iloc[0]["滚转X(°)"]) == 1.2
      and float(qC.iloc[0]["俯仰Y(°)"]) == -0.3
      and float(qC.iloc[0]["航向Z(°)"]) == 45.6, qC.to_dict("records"))
check("all dst rows increased by moved samples",
      db.count_samples(dst) == before_dst_rows + 3, db.count_samples(dst))
check("source keeps unselected board only",
      db.boards(src)["主板号"].tolist() == ["0003"], db.boards(src)["主板号"].tolist())
check("source sample count dropped by 3", db.count_samples(src) == 1, db.count_samples(src))
check("source replies transferred",
      src.execute("SELECT COUNT(*) FROM reply").fetchone()[0] == 0
      and dst.execute("SELECT COUNT(*) FROM reply").fetchone()[0] == 2,
      (src.execute("SELECT COUNT(*) FROM reply").fetchone()[0],
       dst.execute("SELECT COUNT(*) FROM reply").fetchone()[0]))
check("source stats updated", int(db.boards(src).iloc[0]["记录数"]) == 1,
      db.boards(src).to_dict("records"))
check("dest board stats updated",
      sorted(int(r) for r in db.boards(dst)["记录数"].tolist()) == [1, 1, 2],
      db.boards(dst)["记录数"].tolist())
check("dst board type normalized",
      int(dict(zip(db.boards(dst)["主板号"], db.boards(dst)["类型"]))["0002"]) == 12,
      db.boards(dst)[["主板号", "类型"]].to_dict("records"))

# 3) 重开数据库：数据不应丢失或被应答回填重复
src.close()
dst.close()
src2 = db.connect(tmp / "src.db")
dst2 = db.connect(tmp / "dst.db")
check("reopen dest keeps sample and reply counts",
      db.count_samples(dst2) == before_dst_rows + 3
      and dst2.execute("SELECT COUNT(*) FROM reply").fetchone()[0] == 2,
      (db.count_samples(dst2), dst2.execute("SELECT COUNT(*) FROM reply").fetchone()[0]))
check("reopen source does not resurrect transferred boards",
      db.boards(src2)["主板号"].tolist() == ["0003"]
      and db.count_samples(src2) == 1,
      (db.boards(src2)["主板号"].tolist(), db.count_samples(src2)))

# 4) 同名 board_no 冲突
db.upsert_records(src2, {"0003": [{"ts": "2026-12-28 10:00:03.000", "fields": {"激光(m)": 2.102}}]},
                  src="v21", fulls={"0003": full06})
db.upsert_records(dst2, {"0003": [{"ts": "2026-12-27 09:00:00.000", "fields": {"激光(m)": 0.5}}]},
                  src="old", fulls={"0003": "06000000000014"})
try:
    db.transfer_boards(src2, dst2, ["0003"])
    dup_ok = False
    dup_msg = "did not raise"
except ValueError as exc:
    dup_ok = "主板号" in str(exc)
    dup_msg = str(exc)
check("conflict by same board_no is rejected", dup_ok, dup_msg)
check("rejected duplicate leaves source intact", db.count_samples(src2) == 2, db.count_samples(src2))

src2.close()
dst2.close()
print(f"\nCHECKED={CHECKED}  FAIL={FAIL}")
sys.exit(1 if FAIL else 0)
