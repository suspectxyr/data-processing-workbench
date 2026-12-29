# -*- coding: utf-8 -*-
"""v1.47 阿里云采集自测：配置、报文解析、去重、原始留档、分类型入库、错误留档、调度。"""
import base64
import datetime as dt
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import aliyun_cloud as ac
import 振弦数据库 as db
import 项目管理 as pm

REPO = pathlib.Path(__file__).resolve().parent.parent
RAW_HEX = "02040000000003413125201015052512266A30310A01023A643386394B2C8CA00C6A30310A01010124012801240120A00C0030F0BD03"
RAW = bytes.fromhex(RAW_HEX)

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"OK   {name}" + (f"  [{detail}]" if detail else ""))
    else:
        failed += 1
        print(f"FAIL {name}" + (f"  [{detail}]" if detail else ""))


def main():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="cloud147_")).resolve()

    # 1) 配置保存/归一化
    store = pm.ProjectStore(tmp)
    before_active = store.active_project().get("name")
    cfg = ac.default_config()
    cfg.update({"instance_id": " iot-test ", "region_id": "", "port": "abc",
                "concurrency": 99, "max_rps": "0.01", "devices": [
                    {"device": " 04000000000341 ", "product_key": " G4 ", "interval_sec": 1,
                     "lookback_min": 99999, "enabled": True},
                    {"device": "04000000000341", "product_key": "G4"},
                    {"device": "", "product_key": "G4"},
                ]})
    saved = ac.save_config(tmp, cfg)
    loaded = ac.load_config(tmp)
    check("config file written", ac.config_path(tmp).is_file())
    check("config normalized", loaded["instance_id"] == "iot-test" and loaded["region_id"] == "cn-shanghai"
          and loaded["port"] == 9222 and loaded["concurrency"] == 8 and loaded["max_rps"] == 0.1,
          loaded)
    check("device normalized/dedup", len(loaded["devices"]) == 1
          and loaded["devices"][0]["device"] == "04000000000341"
          and loaded["devices"][0]["product_key"] == "G4"
          and loaded["devices"][0]["interval_sec"] == 5
          and loaded["devices"][0]["lookback_min"] == 1440, loaded["devices"])

    # 2) 独立项目
    store, rec = ac.ensure_cloud_project(tmp, store)
    check("cloud project created", rec.get("name") == "阿里云采集")
    check("active project unchanged", store.active_project().get("name") == before_active)
    check("cloud project own dir", (store.path_of(rec) / "数据库").is_dir())

    # 3) 报文解析（真实云端 04 帧）
    parsed = ac.parse_cloud_frame(RAW)
    rec0 = parsed["records"][0]
    check("frame header/board", parsed["board_full"] == "04000000000341"
          and parsed["board_no"] == "0341" and parsed["board_type"] == 4)
    check("frame sensor timestamp", rec0["ts"] == "2026-12-25 15:10:20.250", rec0["ts"])
    check("frame 04 fields", rec0["fields"]["频率CH1"] == 14948
          and rec0["fields"]["频率CH2"] == 13190
          and rec0["fields"]["温度CH1(℃)"] == 18.25
          and len(parsed["records"]) == 1, rec0["fields"])
    bad = 0
    for label, data in [
        ("bad header", b"\x01" + RAW[1:]),
        ("bad cmd", RAW[:8] + b"\x30" + RAW[9:]),
        ("bad tail", RAW[:-1] + b"\x02"),
        ("too short", RAW[:10]),
        ("bad payload length", RAW[:9] + RAW[9:20] + RAW[-5:]),
    ]:
        try:
            ac.parse_cloud_frame(data)
        except Exception:
            bad += 1
    check("malformed frames rejected", bad == 5, bad)

    # 4) 采集器：假网关、同时间戳两组不同值、坏帧、去重、留档
    app_dir = tmp / "app"
    app_dir.mkdir()
    cfg_dir = app_dir / "配置"
    cfg_dir.mkdir()
    cfg = ac.default_config()
    cfg.update({
        "instance_id": "iot-060a02ah", "region_id": "cn-shanghai",
        "product_key": "g4mtQ5bcBrI", "product_name": "pd04",
        "devices": [{"device": "04000000000341", "product_key": "g4mtQ5bcBrI",
                     "product_name": "pd04", "enabled": True, "interval_sec": 300, "lookback_min": 15}],
    })
    ac.save_config(app_dir, cfg)
    # 同时间戳，改 CH1 频率低字节 3a64 -> 3a65
    raw2 = bytearray(RAW)
    raw2[24] = 0x65
    raw2 = bytes(raw2)
    raw_bad = RAW[:8] + b"\x30" + RAW[9:]
    mids = ["m-good-1", "m-good-2", "m-bad"]
    # 列表项故意只给最小字段（GenerateTime 在详情里）
    logs = [{"MessageId": m, "DeviceName": "04000000000341", "TraceId": "t-" + m} for m in mids]
    details = {
        "m-good-1": {"MessageContent": base64.b64encode(RAW).decode(),
                     "GenerateTime": 1766646611819, "TopicFullName": "/g4mtQ5bcBrI/04000000000341/user/output"},
        "m-good-2": {"MessageContent": base64.b64encode(raw2).decode(),
                     "GenerateTime": 1766646621819, "TopicFullName": "/g4mtQ5bcBrI/04000000000341/user/output"},
        "m-bad": {"MessageContent": base64.b64encode(raw_bad).decode(),
                  "GenerateTime": 1766646631819, "TopicFullName": "/g4mtQ5bcBrI/04000000000341/user/output"},
    }

    class FakeGw:
        def __init__(self):
            self.log_calls = 0
            self.msg_calls = []
        def fetch_logs(self, instance_id, region_id, product_key, device, start_ts, end_ts, page_size=50):
            self.log_calls += 1
            return list(logs)
        def fetch_message(self, instance_id, region_id, message_id):
            self.msg_calls.append(message_id)
            return dict(details[message_id])
        def close(self):
            pass

    fake = FakeGw()
    coll = ac.AliyunCollector(app_dir, gateway_factory=lambda _c: fake)
    key = ac._device_key(coll.config["devices"][0])
    res1 = coll.poll_device(key, gateway=fake)
    check("first poll counts", res1["fetched"] == 3 and res1["new_messages"] == 2
          and res1["samples_new"] == 2 and res1["parse_errors"] == 1, res1)
    db_path, raw_dir = coll.ensure_project()
    check("raw archive files", len(list(raw_dir.glob("*.json"))) == 3,
          sorted(p.name for p in raw_dir.glob("*.json")))
    conn = db.connect(str(db_path))
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT b.board_no, b.board_full, s.ts, s.seq, s.freq_ch1, s.temp_ch1, s.src "
            "FROM sample_04 s JOIN board b ON b.id=s.board_id ORDER BY s.seq")]
        check("same ts kept twice", len(rows) == 2 and rows[0]["seq"] == 0 and rows[1]["seq"] == 1
              and rows[0]["ts"] == "2026-12-25 15:10:20.250", rows)
        check("sensor values persisted", {r["freq_ch1"] for r in rows} == {14948, 14949}
              and all(r["temp_ch1"] == 18.25 and r["src"] == "阿里云" and r["board_no"] == "0341" for r in rows))
        audits = [dict(r) for r in conn.execute(
            "SELECT message_id, parse_status, parse_error, raw_base64, raw_hex, board_full, sample_count "
            "FROM aliyun_message ORDER BY message_id")]
        by_id = {r["message_id"]: r for r in audits}
        check("audit rows saved", len(audits) == 3 and by_id["m-good-1"]["parse_status"] == "ok"
              and by_id["m-good-2"]["parse_status"] == "ok"
              and by_id["m-bad"]["parse_status"] == "error", [(r["message_id"], r["parse_status"]) for r in audits])
        check("error raw kept", by_id["m-bad"]["raw_base64"] == base64.b64encode(raw_bad).decode()
              and by_id["m-bad"]["parse_error"] and by_id["m-bad"]["sample_count"] == 0,
              by_id["m-bad"]["parse_error"])
        check("valid raw/hex/board audit", by_id["m-good-1"]["raw_hex"] == RAW_HEX
              and by_id["m-good-1"]["board_full"] == "04000000000341"
              and by_id["m-good-1"]["sample_count"] == 1)
        # 重复拉取：不再取详情、不再入库
        n_detail = len(fake.msg_calls)
        res2 = coll.poll_device(key, gateway=fake)
        check("second poll dedup", res2["new_messages"] == 0 and res2["samples_new"] == 0
              and res2["skipped_dup"] == 3 and len(fake.msg_calls) == n_detail, res2)
        check("samples still 2", conn.execute("SELECT COUNT(*) FROM sample_04").fetchone()[0] == 2)
        row = raw_dir / "m-good-1.json"
        archived = json.loads(row.read_text(encoding="utf-8"))
        check("raw archive content", archived.get("message_id") == "m-good-1"
              and archived.get("message_content_base64") == details["m-good-1"]["MessageContent"]
              and archived.get("raw_hex") == RAW_HEX)
    finally:
        conn.close()
    check("events recorded", any("新增消息 2" in e["text"] for e in coll.snapshot()["events"]),
          [e["text"] for e in coll.snapshot()["events"][-2:]])

    # 5) 调度器启停（空假网关）
    class EmptyGw(FakeGw):
        def fetch_logs(self, *a, **k):
            return []
    eg = EmptyGw()
    cfg2 = ac.normalize_config(coll.config)
    cfg2["devices"][0]["interval_sec"] = 5
    coll.update_config(cfg2)
    coll._gateway_factory = lambda _c: eg
    coll.start()
    time.sleep(0.35)
    check("scheduler running", coll.is_running())
    coll.stop()
    check("scheduler stopped", not coll.is_running())
    coll.shutdown()

    # 5.5) v2.1 后台无界面登录：参数校验、headless 启动参数、旧可见 Chrome 自动迁移、收集器转发
    gw_test = ac.AliyunGateway(ac.default_config())
    val_errs = 0
    for u, p, kind in [("", "x", "ram"), ("u", "", "ram"), ("u", "p", "bad")]:
        try:
            gw_test.login(u, p, kind)
        except ac.CloudError:
            val_errs += 1
    check("login input validation", val_errs == 3, val_errs)

    captured_args = {}
    orig_popen, orig_find, orig_up = ac.subprocess.Popen, ac._find_chrome_exe, gw_test._chrome_up
    gw_test.profile_dir = tmp / "headless_profile"
    class _FakePopen:
        def __init__(self, args, **kw):
            captured_args["args"] = list(args)
    try:
        ac._find_chrome_exe = lambda _cfg: "chrome.exe"
        ac.subprocess.Popen = _FakePopen
        gw_test._chrome_up = lambda: True
        gw_test._launch_chrome()
    finally:
        ac.subprocess.Popen, ac._find_chrome_exe, gw_test._chrome_up = orig_popen, orig_find, orig_up
    check("headless chrome launch args", "--headless=new" in captured_args.get("args", [])
          and f"--user-data-dir={gw_test.profile_dir}" in captured_args.get("args", []),
          captured_args.get("args", [])[:4])

    calls = []
    gw_test._chrome_up = lambda: True
    gw_test._browser_is_headless = lambda: False
    gw_test._close_browser = lambda: calls.append("close")
    gw_test._launch_chrome = lambda: calls.append("launch")
    gw_test._ensure_chrome()
    check("visible legacy Chrome switched to headless", calls == ["close", "launch"], calls)
    calls.clear()
    gw_test._browser_is_headless = lambda: True
    gw_test._ensure_chrome()
    check("headless Chrome reused", calls == [], calls)

    class LoginGw(FakeGw):
        def login(self, username, password, account_type="ram"):
            self.login_args = (username, password, account_type)
            return {"ok": True, "already": False}
    lg = LoginGw()
    coll2 = ac.AliyunCollector(app_dir, gateway_factory=lambda _c: lg)
    r_login = coll2.login("user@example.onaliyun.com", "secret", "ram")
    check("collector login forwarded", r_login.get("ok") and lg.login_args == (
        "user@example.onaliyun.com", "secret", "ram"), getattr(lg, "login_args", None))
    check("login event recorded", any("后台登录成功" in e["text"] for e in coll2.snapshot()["events"]))
    coll2.shutdown()

    # 5.6) v2.2 登录后手机短信验证码：网关校验、收集器转发、短信页识别
    sg = ac.AliyunGateway(ac.default_config())
    sms_errs = []
    try:
        sg.send_login_sms()
    except ac.CloudError as exc:
        sms_errs.append(str(exc))
    for bad_code in ("", "12345", "1234567", "abcdef"):
        try:
            sg.verify_login_sms(bad_code)
        except ac.CloudError as exc:
            sms_errs.append(str(exc))
    check("sms stage validation", len(sms_errs) == 5
          and all("短信" in x or "验证码" in x for x in sms_errs), sms_errs)
    check("sms js helpers", "input[placeholder=" in sg._js_sms_visible()
          and "提交验证" in sg._js_click_sms_submit()
          and "获取验证码" in sg._js_click_sms_send())

    class SmsLoginGw(FakeGw):
        def __init__(self):
            super().__init__()
            self.login_args = None
            self.sent = 0
            self.code = None
        def login(self, username, password, account_type="ram"):
            self.login_args = (username, password, account_type)
            return {"ok": False, "sms_required": True, "href": "https://signin.aliyun.com/x/login.htm"}
        def send_login_sms(self):
            self.sent += 1
            return {"ok": True, "message": "验证码已发送"}
        def verify_login_sms(self, code):
            self.code = code
            return {"ok": True, "already": False, "href": "https://iot.console.aliyun.com/"}
    sms_gw = SmsLoginGw()
    coll3 = ac.AliyunCollector(app_dir, gateway_factory=lambda _c: sms_gw)
    r_login2 = coll3.login("user@example.onaliyun.com", "secret", "ram")
    check("sms login result forwarded", r_login2.get("sms_required") is True
          and sms_gw.login_args == ("user@example.onaliyun.com", "secret", "ram"), r_login2)
    check("sms send forwarded", coll3.send_login_sms().get("ok") and sms_gw.sent == 1)
    check("sms verify forwarded", coll3.verify_login_sms("123456").get("ok") and sms_gw.code == "123456")
    events3 = [e["text"] for e in coll3.snapshot()["events"]]
    check("sms events recorded", any("短信验证码已发送" in e for e in events3)
          and any("短信验证登录成功" in e for e in events3), events3[-4:])
    coll3.shutdown()

    class SmsLoginProbe(ac.AliyunGateway):
        def _attach(self):
            pass
        def _navigate(self, url, timeout=30.0):
            self._nav_count = getattr(self, "_nav_count", 0) + 1
            if self._nav_count <= 2:
                return {"href": "https://signin.aliyun.com/x/login.htm"}
            return {"href": "https://iot.console.aliyun.com/"}
        def _is_console_url(self, url):
            return str(url).startswith("https://iot.console.aliyun.com")
        def _find_frame(self, js, frames=(), timeout=15.0):
            return "frame-1"
        def _eval_frame(self, frame_id, js, timeout=8.0):
            return True
        def _wait_ram_password(self, frame_id, timeout=20.0):
            return True
        def _await_login_result(self, frame_ids=(), timeout=30.0, **kw):
            if kw.get("detect_sms", True):
                return {"sms_required": True, "frame_id": "frame-1",
                        "href": "https://signin.aliyun.com/x/login.htm"}
            return {"href": "https://iot.console.aliyun.com/"}
        def _refresh_template(self):
            self._template = None
        def _find_sms_frame(self, frame_ids=()):
            return "frame-1"
        def _login_error_text(self, frame_ids=()):
            return ""
        def _login_captcha_visible(self, frame_ids=()):
            return False
    probe = SmsLoginProbe(ac.default_config())
    res_probe = probe.login("user@example.onaliyun.com", "secret", "ram")
    check("login enters sms stage", res_probe.get("sms_required") is True
          and probe._sms_frame_id == "frame-1", res_probe)
    res_verify = probe.verify_login_sms("123456")
    check("sms verify completes login", res_verify.get("ok") is True
          and probe._sms_frame_id is None, res_verify)
    probe2 = SmsLoginProbe(ac.default_config())
    probe2._location = lambda: {"href": "https://signin.aliyun.com/x/login.htm"}
    aw = probe2._await_login_result(("frame-1",), timeout=1.0, detect_sms=True)
    check("await detects sms page", aw.get("sms_required") is True and aw.get("frame_id") == "frame-1", aw)

    # 6) 配置更新保留设备状态、不丢已保存配置
    cfg3 = ac.load_config(app_dir)
    check("config persisted devices", len(cfg3["devices"]) == 1
          and cfg3["instance_id"] == "iot-060a02ah"
          and cfg3["product_key"] == "g4mtQ5bcBrI")
    print(f"CHECKED={passed} FAIL={failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
