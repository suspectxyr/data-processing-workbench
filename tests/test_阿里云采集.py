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
import threading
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


def _raises_cloud(fn) -> bool:
    try:
        fn()
    except ac.CloudError:
        return True
    except Exception:
        return False
    return False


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
    legacy = ac.normalize_config({"instance_id": "iot-test", "max_rps": 2.0, "devices": []})
    chosen = ac.normalize_config({"max_rps": 2.0, "config_version": 2, "devices": []})
    capped = ac.normalize_config({"max_rps": 99, "config_version": 2, "devices": []})
    check("legacy max_rps migrates to 8", legacy["max_rps"] == 8.0
          and legacy["config_version"] == 2 and chosen["max_rps"] == 2.0, (legacy, chosen))
    check("max_rps capped at official 10 qps", capped["max_rps"] == 10.0
          and loaded["devices"][0]["last_end_ts"] == 0, capped["max_rps"])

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
        def fetch_logs(self, instance_id, region_id, product_key, device, start_ts, end_ts,
                       page_size=50, progress=None):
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
    db_path, raw_dir = coll.ensure_project("04000000000341")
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

    # 5.7) v2.3 DeviceName 保留大小写、PD01 协议（3B 通讯模块前缀、0x31/0xE1、
    #      加速度网关批量帧与 DATASTART/DATAEND 控制帧）
    case_cfg = ac.normalize_config({"devices": [
        {"device": " PD01000000000002 ", "product_key": "g4mtFIiH3hW"}]})
    check("device name case preserved",
          case_cfg["devices"][0]["device"] == "PD01000000000002",
          case_cfg["devices"][0]["device"])
    gw_case = ac.AliyunGateway(ac.default_config())
    seen_params = {}
    gw_case._api_post = lambda action, product, params, allow_refresh=True: (
        seen_params.update(params)
        or {"CustomerLog": {"TotalPage": 1, "Logs": {"CustomerLogItem": []}}}
    )
    gw_case.fetch_logs("iot-test", "cn-shanghai", "g4mtFIiH3hW",
                       "PD01000000000002", 1, 2)
    check("fetch_logs keeps device case",
          seen_params.get("DeviceName") == "PD01000000000002",
          seen_params.get("DeviceName"))

    pd01_strain = bytes.fromhex(
        "02044D170400000000034D31263602090330122645454545454545454545454545454545"
        "6A30310A01010084008400000000140C0033ED9F03")
    p_strain = ac.parse_cloud_frame(pd01_strain)
    check("PD01 strain 0x31 parsed",
          p_strain["board_full"] == "0400000000034D" and p_strain["module"] == "044D17"
          and p_strain["cmd"] == 0x31 and len(p_strain["records"]) == 1
          and p_strain["records"][0]["ts"] == "2026-12-30 09:02:36.260"
          and p_strain["records"][0]["fields"].get("频率CH1") == 17733,
          p_strain["records"][:1])

    pd01_e1 = bytes.fromhex(
        "0204EB16040000000002EBE1221502090330122645454545454545454545454545454545"
        "6A30310A0101FFDCFFDCFFDCFFD8740C00333B5703")
    p_e1 = ac.parse_cloud_frame(pd01_e1)
    check("PD01 strain 0xE1 parsed",
          p_e1["cmd"] == 0xE1 and p_e1["board_full"] == "040000000002EB"
          and p_e1["records"][0]["ts"] == "2026-12-30 09:02:15.220",
          p_e1["records"][:1])

    pd01_batch = bytes.fromhex(
        "0205D616050000000000D6310293092F0BE0DE49901746502F0B50DE4BE01745D02F0BD0"
        "DE4A101745602F0BD0DE48901746A02F0B40DE49801748102F0C10DE46001746100044950203")
    p_batch = ac.parse_cloud_frame(pd01_batch, fallback_ts="2026-12-30 08:46:22.847")
    first_acc = p_batch["records"][0]["fields"] if p_batch["records"] else {}
    check("PD01 gateway accel batch parsed",
          p_batch.get("gateway_batch") is True and p_batch["board_full"] == "050000000000D6"
          and p_batch["module"] == "05D616" and len(p_batch["records"]) == 6
          and p_batch.get("gateway_addr") == 0x029309
          and p_batch["records"][0]["ts"] == "2026-12-30 08:46:22.847"
          and first_acc.get("X") == 192702 and first_acc.get("Y") == -138087
          and first_acc.get("Z") == 95333,
          first_acc)
    batch_need_ts = False
    try:
        ac.parse_cloud_frame(pd01_batch)
    except ac.CloudParseError as exc:
        batch_need_ts = "接收时间" in str(exc)
    check("gateway batch needs receive timestamp", batch_need_ts)

    pd01_end = bytes.fromhex("0205D616050000000000D63144415441454E4400124E5203")
    p_end = ac.parse_cloud_frame(pd01_end)
    check("PD01 DATAEND control frame",
          p_end.get("control") == "DATAEND" and p_end["records"] == [],
          p_end.get("control"))
    pd01_start = bytes.fromhex(
        "0205D616050000000000D63102933F6000300882583408000500493E44415441535441525400246F0A03")
    p_start = ac.parse_cloud_frame(pd01_start)
    check("PD01 DATASTART with metadata",
          p_start.get("control") == "DATASTART" and p_start["records"] == [],
          p_start.get("control"))

    # 5.8) v2.3 登录态跨重启持久化：DPAPI 加密保存会话 Cookie、只补缺失 Cookie
    probe_profile = tmp / "persist_profile"
    probe_secret = "dpw-probe-cookie-value-0123456789"
    probe_cookies = [
        {"name": "login_aliyunid_ticket", "value": probe_secret, "domain": ".aliyun.com",
         "path": "/", "secure": True, "httpOnly": True, "sameSite": "None",
         "session": True, "expires": -1},
        {"name": "aliyun_lang", "value": "zh", "domain": ".aliyun.com", "path": "/",
         "secure": True, "httpOnly": False, "sameSite": "None",
         "expires": time.time() + 3600},
        {"name": "other_site", "value": "do-not-save", "domain": "example.com",
         "path": "/", "secure": False, "httpOnly": False},
    ]
    session_ok = ac.save_session_file(probe_profile, probe_cookies)
    session_blob = ac.session_file_path(probe_profile).read_bytes() if session_ok else b""
    check("session file encrypted",
          session_ok and probe_secret.encode() not in session_blob
          and b"login_aliyunid_ticket" not in session_blob,
          len(session_blob))
    loaded_session = ac.load_session_cookies(probe_profile)
    loaded_ticket = next((c for c in loaded_session if c.get("name") == "login_aliyunid_ticket"), {})
    check("session loads only aliyun cookies",
          len(loaded_session) == 2 and loaded_ticket.get("value") == probe_secret
          and "expires" not in loaded_ticket
          and all("aliyun.com" in str(c.get("domain")) for c in loaded_session),
          [c.get("name") for c in loaded_session])
    bad_profile = tmp / "broken_session_profile"
    bad_profile.mkdir()
    ac.session_file_path(bad_profile).write_bytes(b"not-a-dpapi-blob")
    check("corrupt session file ignored", ac.load_session_cookies(bad_profile) == []
          and ac.has_saved_session(bad_profile) is False)

    class FakeCdp:
        def __init__(self, cookies):
            self.cookies = [dict(c) for c in cookies]
            self.calls = []

        def call(self, method, params=None, timeout=30.0):
            self.calls.append((method, dict(params or {})))
            if method == "Network.getAllCookies":
                return {"cookies": [dict(c) for c in self.cookies]}
            if method == "Network.setCookies":
                for c in (params or {}).get("cookies", []):
                    self.cookies.append(dict(c))
                return {}
            return {}

        def close(self):
            pass

    gw_save = ac.AliyunGateway({**ac.default_config(), "profile_dir": str(probe_profile)})
    gw_save._cdp = FakeCdp(probe_cookies)
    check("session not saved before auth", gw_save.save_session_state() is False)
    gw_save._session_authenticated = True
    saved_after_auth = gw_save.save_session_state()
    check("session saved after auth", saved_after_auth and ac.has_saved_session(probe_profile))

    existing_cookie = {
        "name": "aliyun_lang", "value": "newer", "domain": ".aliyun.com", "path": "/",
        "secure": True, "httpOnly": False, "sameSite": "None", "expires": time.time() + 7200,
    }
    restore_cdp = FakeCdp([existing_cookie])
    gw_restore = ac.AliyunGateway({**ac.default_config(), "profile_dir": str(probe_profile)})
    gw_restore._cdp = restore_cdp
    restored = gw_restore._restore_session_cookies()
    set_calls = [p for m, p in restore_cdp.calls if m == "Network.setCookies"]
    restored_cookies = (set_calls[0].get("cookies") if set_calls else [])
    check("restore only missing session cookies",
          restored == 1 and len(set_calls) == 1 and len(restored_cookies) == 1
          and restored_cookies[0].get("name") == "login_aliyunid_ticket"
          and restored_cookies[0].get("value") == probe_secret,
          [c.get("name") for c in restored_cookies])

    class PersistGw(FakeGw):
        def __init__(self):
            super().__init__()
            self.saved = 0
            self.closed = 0

        def save_session_state(self):
            self.saved += 1
            return True

        def close(self):
            self.closed += 1

    persist_gw = PersistGw()
    coll4 = ac.AliyunCollector(app_dir, gateway_factory=lambda _c: persist_gw)
    coll4._get_gateway()
    coll4.shutdown()
    check("collector saves login state before closing browser",
          persist_gw.saved >= 1 and persist_gw.closed == 1,
          [persist_gw.saved, persist_gw.closed])

    # 5.9) v2.6 手动与定时拉取按设备互斥：避免同一 MessageId 并发写入导致 UNIQUE 冲突
    conc_dir = tmp / "app_conc"
    conc_dir.mkdir()
    cfg_c = ac.default_config()
    cfg_c.update({"instance_id": "iot-test", "devices": [
        {"device": "04000000000341", "product_key": "g4mtQ5bcBrI", "enabled": True,
         "interval_sec": 900, "lookback_min": 5},
        {"device": "04000000000342", "product_key": "g4mtQ5bcBrI", "enabled": True,
         "interval_sec": 900, "lookback_min": 5},
    ]})
    ac.save_config(conc_dir, cfg_c)
    cc = ac.AliyunCollector(conc_dir, gateway_factory=lambda _c: EmptyGw())
    key_a = ac._device_key(cc.config["devices"][0])
    key_b = ac._device_key(cc.config["devices"][1])
    release = threading.Event()
    started = []
    calls = []

    def _fake_poll(k):
        calls.append(k)
        started.append(k)
        release.wait(5.0)
        return {"fetched": 0, "new_messages": 0, "samples_new": 0,
                "skipped_dup": 0, "parse_errors": 0, "control_frames": 0}

    cc.poll_device = _fake_poll
    r1 = cc.trigger_device(key_a)
    deadline = time.time() + 3.0
    while time.time() < deadline and key_a not in started:
        time.sleep(0.01)
    snap_busy = cc.snapshot()
    r2 = cc.trigger_device(key_a)
    events_dup = [e["text"] for e in cc.snapshot()["events"]]
    check("manual trigger claims device",
          r1 is True and key_a in started and key_a in snap_busy["inflight"],
          (r1, started, snap_busy["inflight"]))
    check("duplicate manual pull skipped",
          r2 is False and calls.count(key_a) == 1
          and any("已跳过重复手动拉取" in e for e in events_dup),
          (r2, calls, events_dup[-2:]))
    check("scheduler claim blocks manual trigger",
          cc._claim_device(key_b) is True and cc.trigger_device(key_b) is False
          and key_b not in calls,
          calls)
    # key_a 仍在手动拉取、key_b 被模拟的调度任务占用 → 立即拉取全部应全部跳过
    r_all_busy = cc.trigger_now()
    events_all_busy = [e["text"] for e in cc.snapshot()["events"]]
    check("trigger_now skips when all devices busy",
          r_all_busy is False and len(calls) == 1
          and any("已跳过重复手动拉取" in e for e in events_all_busy),
          (r_all_busy, calls, events_all_busy[-2:]))
    cc._release_device(key_b)
    # 释放 key_b 后，全部拉取只会启动 key_b，key_a 仍被跳过
    r_all_partial = cc.trigger_now()
    deadline = time.time() + 3.0
    while time.time() < deadline and key_b not in started:
        time.sleep(0.01)
    check("trigger_now skips only busy device",
          r_all_partial is True and calls.count(key_a) == 1 and calls.count(key_b) == 1
          and key_a in cc.snapshot()["inflight"] and key_b in cc.snapshot()["inflight"],
          (r_all_partial, calls, cc.snapshot()["inflight"]))
    release.set()
    deadline = time.time() + 3.0
    while time.time() < deadline and set([key_a, key_b]) & set(cc.snapshot()["inflight"]):
        time.sleep(0.02)
    check("manual claims released after finish",
          key_a not in cc.snapshot()["inflight"] and key_b not in cc.snapshot()["inflight"],
          cc.snapshot()["inflight"])
    # 停止定时采集不应清空仍被运行中任务占用的互斥标记，也不应阻止新的手动拉取
    cc._claim_device(key_b)
    cc._running = True
    cc.stop()
    check("stop keeps active inflight claim",
          key_b in cc.snapshot()["inflight"], cc.snapshot()["inflight"])
    cc._release_device(key_b)
    release.clear()
    baseline = len(calls)
    r_after_stop = cc.trigger_now()
    deadline = time.time() + 3.0
    while time.time() < deadline and len(calls) < baseline + 2:
        time.sleep(0.02)
    release.set()
    deadline = time.time() + 3.0
    while time.time() < deadline and (key_a in cc.snapshot()["inflight"]
                                      or key_b in cc.snapshot()["inflight"]):
        time.sleep(0.02)
    check("manual trigger works after scheduler stopped",
          r_after_stop is True and len(calls) == baseline + 2
          and cc.snapshot()["inflight"] == [],
          (r_after_stop, len(calls), baseline, cc.snapshot()["inflight"]))
    cc.shutdown()

    # 5.10) v2.7 本机加密保存账号密码、自动登录凭据与短信提示过滤
    login_dir = tmp / "login_profile"
    login_dir.mkdir()
    check("no saved login initially",
          not ac.has_saved_login(login_dir)
          and ac.load_login_credentials(login_dir) is None)
    login_user = "alice@example.onaliyun.com"
    login_pwd = "Temporary-Secret-9876"
    ok_save = ac.save_login_credentials(login_dir, login_user, login_pwd, "ram")
    login_file = ac.login_file_path(login_dir)
    raw_login = login_file.read_bytes() if login_file.is_file() else b""
    check("save login credentials encrypted",
          ok_save and login_file.is_file()
          and login_user.encode("utf-8") not in raw_login
          and login_pwd.encode("utf-8") not in raw_login
          and len(raw_login) > 40,
          (ok_save, login_file.name, len(raw_login)))
    saved = ac.load_login_credentials(login_dir) or {}
    check("load saved login credentials",
          saved.get("username") == login_user
          and saved.get("password") == login_pwd
          and saved.get("account_type") == "ram"
          and int(saved.get("saved_at") or 0) > 0,
          {k: (v if k != "password" else "***") for k, v in saved.items()})
    check("invalid login credentials rejected",
          not ac.save_login_credentials(login_dir, "x@example.com", "pw", "other")
          and (ac.load_login_credentials(login_dir) or {}).get("username") == login_user)
    # 保存凭据仅保存在传入路径；通过收集器包装读写/清除
    lc = ac.AliyunCollector(tmp / "app_login", gateway_factory=lambda _c: EmptyGw())
    lc.config["profile_dir"] = str(login_dir)
    check("collector saved-login wrappers",
          lc.has_saved_login()
          and (lc.load_login_credentials() or {}).get("username") == login_user)
    check("collector clears saved login",
          lc.clear_login_credentials() and not lc.has_saved_login()
          and not login_file.exists())
    login_file.write_bytes(b"corrupted-not-dpapi")
    check("corrupted login file ignored",
          ac.load_login_credentials(login_dir) is None
          and not ac.has_saved_login(login_dir)
          and ac.clear_login_credentials(login_dir)
          and not login_file.exists())
    check("sms benign hints filtered",
          ac._is_benign_sms_hint("请输入验证码")
          and ac._is_benign_sms_hint("验证码不能为空")
          and ac._is_benign_sms_hint("不能为空")
          and ac._is_benign_sms_hint("验证码已发送到手机")
          and not ac._is_benign_sms_hint("发送失败：网络异常")
          and not ac._is_benign_sms_hint("操作过于频繁，请稍后重试"))

    class HintSmsGw:
        def __init__(self, fail_text=""):
            self._lock = threading.RLock()
            self._sms_frame_id = "frame-sms"
            self.fail_text = fail_text
            self.feedback_calls = 0

        def _find_sms_frame(self, frame_ids=()):
            return True

        def _login_captcha_visible(self, frame_ids=()):
            return False

        def _js_click_sms_send(self):
            return "send"

        def _js_sms_send_feedback(self):
            return "feedback"

        def _eval_frame(self, frame_id, js, timeout=5.0):
            if js == "send":
                return '{"ok": true}'
            self.feedback_calls += 1
            if self.feedback_calls == 1:
                return '{"toast": "", "text": ""}'
            return '{"toast": "验证码已发送", "text": ""}'

        def _login_error_text(self, frame_ids=()):
            return self.fail_text

        send_login_sms = ac.AliyunGateway.send_login_sms

    hint_ok = HintSmsGw("请输入验证码")
    res_hint_ok = hint_ok.send_login_sms()
    hint_empty = HintSmsGw("不能为空")
    res_hint_empty = hint_empty.send_login_sms()
    hint_bad = HintSmsGw("网络异常，请稍后重试")
    hint_err = ""
    try:
        hint_bad.send_login_sms()
    except ac.CloudError as exc:
        hint_err = str(exc)
    check("sms send ignores benign validation text",
          bool(res_hint_ok.get("ok")) and hint_ok.feedback_calls >= 2,
          (res_hint_ok, hint_ok.feedback_calls))
    check("sms send ignores bare empty-field validation",
          bool(res_hint_empty.get("ok")) and hint_empty.feedback_calls >= 2,
          (res_hint_empty, hint_empty.feedback_calls))
    empty_code_err = ""
    try:
        ac.AliyunGateway(ac.default_config()).verify_login_sms("")
    except ac.CloudError as exc:
        empty_code_err = str(exc)
    check("sms submit still requires code",
          "请输入 6 位数字验证码" in empty_code_err, empty_code_err)
    check("sms send still raises real failure",
          "发送验证码失败" in hint_err and "网络异常" in hint_err, hint_err)

    # 5.11) v2.10 关闭后不再重启 Chrome/继续拉取；长拉取期间实时更新进度
    close_dir = tmp / "app_close"
    close_dir.mkdir()
    cfg_close = ac.default_config()
    cfg_close.update({"instance_id": "iot-test", "devices": [
        {"device": "04000000000341", "product_key": "g4mtQ5bcBrI",
         "enabled": True, "interval_sec": 900, "lookback_min": 5}]})
    ac.save_config(close_dir, cfg_close)
    cg = ac.AliyunGateway(ac.default_config())
    cg._close_cdp = lambda: None
    cg.close()
    close_api_err = ""
    try:
        cg._api_post("GetCustomerLog", "iot", {})
    except ac.CloudError as exc:
        close_api_err = str(exc)
    check("gateway refuses api after close",
          cg._closing and "采集已停止" in close_api_err, close_api_err)

    cg2 = ac.AliyunGateway(ac.default_config())
    attach_calls = []
    cg2._ensure_template = lambda: None
    cg2._close_cdp = lambda: None
    cg2._attach = lambda: attach_calls.append(1)

    def _closing_eval(*a, **k):
        cg2._closing = True
        raise OSError("socket closed")

    cg2._eval = _closing_eval
    retry_err = ""
    try:
        cg2._api_post("GetCustomerLog", "iot", {})
    except ac.CloudError as exc:
        retry_err = str(exc)
    check("gateway does not reconnect after closing",
          "采集已停止" in retry_err and not attach_calls, (retry_err, attach_calls))

    cg3 = ac.AliyunGateway(ac.default_config())
    cg3._closing = True
    chrome_checked = []
    cg3._chrome_up = lambda: chrome_checked.append(1) or False
    chrome_err = ""
    try:
        cg3._ensure_chrome()
    except ac.CloudError as exc:
        chrome_err = str(exc)
    check("gateway does not relaunch chrome after close",
          "采集已停止" in chrome_err and not chrome_checked, chrome_err)

    closed_coll = ac.AliyunCollector(close_dir)
    keyz = ac._device_key(closed_coll.config["devices"][0])
    closed_coll.shutdown()
    get_err = poll_closed_err = trig_closed_err = ""
    try:
        closed_coll._get_gateway()
    except ac.CloudError as exc:
        get_err = str(exc)
    try:
        closed_coll.poll_device(keyz, gateway=EmptyGw())
    except ac.CloudError as exc:
        poll_closed_err = str(exc)
    try:
        closed_coll.trigger_now()
    except ac.CloudError as exc:
        trig_closed_err = str(exc)
    check("collector refuses work after shutdown",
          closed_coll._closed
          and all("采集已停止" in s for s in (get_err, poll_closed_err, trig_closed_err)),
          (get_err, poll_closed_err, trig_closed_err))

    progress_dir = tmp / "app_progress"
    progress_dir.mkdir()
    ac.save_config(progress_dir, cfg_close)
    pcol = ac.AliyunCollector(progress_dir)

    class ProgressGw(FakeGw):
        def __init__(self, owner):
            super().__init__()
            self.owner = owner
            self.seen_notes = []
            self.seen_pulls = []
            self.list_notes = []

        def fetch_logs(self, instance_id, region_id, product_key, device, start_ts, end_ts,
                       page_size=50, progress=None):
            if progress:
                progress(1, 3, 2)
                self.list_notes.append(str(self.owner.snapshot()["config"]["devices"][0].get("last_note") or ""))
                progress(3, 3, 3)
                self.list_notes.append(str(self.owner.snapshot()["config"]["devices"][0].get("last_note") or ""))
            return super().fetch_logs(instance_id, region_id, product_key, device,
                                      start_ts, end_ts, page_size, progress)

        def fetch_message(self, instance_id, region_id, message_id):
            snap = self.owner.snapshot()["config"]["devices"][0]
            self.seen_notes.append(str(snap.get("last_note") or ""))
            self.seen_pulls.append(str(snap.get("last_pull") or ""))
            return super().fetch_message(instance_id, region_id, message_id)

    pg = ProgressGw(pcol)
    pkey = ac._device_key(pcol.config["devices"][0])
    pres = pcol.poll_device(pkey, gateway=pg)
    final_cfg = pcol.snapshot()["config"]["devices"][0]
    check("poll shows live progress during pull",
          pres["fetched"] == 3 and len(pg.seen_notes) == 3
          and all(n.startswith("正在拉取") for n in pg.seen_notes)
          and "0/3" in pg.seen_notes[0] and all(pg.seen_pulls),
          (pg.seen_notes, pg.seen_pulls))
    check("poll shows log-list page progress",
          len(pg.list_notes) == 2
          and all(n.startswith("正在获取日志列表") for n in pg.list_notes)
          and "1/3" in pg.list_notes[0] and "已获取 2 条" in pg.list_notes[0]
          and "3/3" in pg.list_notes[1] and "已获取 3 条" in pg.list_notes[1],
          pg.list_notes)
    check("poll writes final stats after completion",
          str(final_cfg.get("last_note") or "").startswith("拉取 3")
          and final_cfg.get("last_added") == 2 and final_cfg.get("last_fetched") == 3,
          (final_cfg.get("last_note"), final_cfg.get("last_added")))
    pcol.shutdown()

    # v2.11：fetch_logs 分页回调
    class PageGw(ac.AliyunGateway):
        def __init__(self):
            super().__init__(ac.default_config())
            self.calls = 0

        def _api_post(self, action, service, params):
            self.calls += 1
            if self.calls == 1:
                return {"CustomerLog": {"TotalPage": 2, "Logs": {"CustomerLogItem": [
                    {"MessageId": "p1"}, {"MessageId": "p2"}]}}}
            return {"CustomerLog": {"TotalPage": 2, "Logs": {"CustomerLogItem": [
                {"MessageId": "p3"}]}}}

    page_gw = PageGw()
    page_seen = []
    page_items = page_gw.fetch_logs(
        "iot-test", "cn-shanghai", "g4mt", "dev", 1, 2, 50,
        progress=lambda p, t, n: page_seen.append((p, t, n)))
    check("fetch_logs reports page progress",
          page_seen == [(1, 2, 2), (2, 2, 3)]
          and [x["MessageId"] for x in page_items] == ["p1", "p2", "p3"],
          (page_seen, page_items))

    # v2.12：增量窗口、进度状态、回溯增大回退完整窗口、失败不推进窗口
    inc_dir = tmp / "app_inc"
    inc_dir.mkdir()
    inc_cfg = ac.default_config()
    inc_cfg.update({
        "instance_id": "iot-test", "region_id": "cn-shanghai",
        "devices": [{"device": "04000000000341", "product_key": "g4mtQ5bcBrI",
                     "product_name": "pd04", "enabled": True,
                     "interval_sec": 300, "lookback_min": 60}],
    })
    ac.save_config(inc_dir, inc_cfg)
    icol = ac.AliyunCollector(inc_dir)
    ikey = ac._device_key(icol.config["devices"][0])

    class IncrGw(FakeGw):
        def __init__(self, owner):
            super().__init__()
            self.owner = owner
            self.windows = []
            self.progress_seen = []
        def fetch_logs(self, instance_id, region_id, product_key, device, start_ts, end_ts,
                       page_size=50, progress=None):
            self.windows.append((int(start_ts), int(end_ts)))
            if progress:
                progress(1, 2, 0)
                self.progress_seen.append(dict(self.owner.snapshot()["progress"][ikey]))
                progress(2, 2, 0)
                self.progress_seen.append(dict(self.owner.snapshot()["progress"][ikey]))
            return []

    ig = IncrGw(icol)
    t0 = int(time.time())
    icol.poll_device(ikey, gateway=ig)
    dev1 = icol.snapshot()["config"]["devices"][0]
    check("incremental first poll uses full lookback",
          abs(ig.windows[0][0] - (t0 - 3600)) <= 4
          and ig.windows[0][1] >= t0
          and dev1["last_end_ts"] == ig.windows[0][1]
          and dev1["last_lookback_min"] == 60, (ig.windows, dev1.get("last_end_ts")))
    check("list progress states",
          len(ig.progress_seen) == 2
          and ig.progress_seen[0]["phase"] == "list"
          and abs(ig.progress_seen[0]["percent"] - 5.0) <= 0.05
          and abs(ig.progress_seen[1]["percent"] - 10.0) <= 0.05,
          ig.progress_seen)
    prog_done = icol.snapshot()["progress"][ikey]
    check("progress completes at 100 percent",
          prog_done["phase"] == "done" and prog_done["percent"] == 100.0
          and "已完成" in prog_done["text"], prog_done)
    time.sleep(1.05)
    icol.poll_device(ikey, gateway=ig)
    dev2 = icol.snapshot()["config"]["devices"][0]
    check("second poll uses incremental window",
          ig.windows[1][0] == ig.windows[0][1] - 120
          and ig.windows[1][1] > ig.windows[0][1]
          and dev2["last_end_ts"] == ig.windows[1][1], ig.windows)
    cfg_inc = icol.snapshot()["config"]
    cfg_inc["devices"][0]["lookback_min"] = 120
    icol.update_config(cfg_inc)
    t3 = int(time.time())
    icol.poll_device(ikey, gateway=ig)
    check("increased lookback resets full window",
          abs(ig.windows[2][0] - (t3 - 7200)) <= 4,
          (ig.windows[2], t3 - 7200))
    icol.shutdown()

    fail_dir = tmp / "app_inc_fail"
    fail_dir.mkdir()
    ac.save_config(fail_dir, inc_cfg)
    fcol = ac.AliyunCollector(fail_dir)
    fkey = ac._device_key(fcol.config["devices"][0])

    class FailIncrGw(FakeGw):
        def fetch_logs(self, instance_id, region_id, product_key, device, start_ts, end_ts,
                       page_size=50, progress=None):
            return [{"MessageId": "fail-1", "DeviceName": "04000000000341"}]
        def fetch_message(self, instance_id, region_id, message_id):
            raise ac.CloudError("模拟详情失败")

    try:
        fcol.poll_device(fkey, gateway=FailIncrGw())
    except ac.CloudError:
        pass
    fdev = fcol.snapshot()["config"]["devices"][0]
    check("failed poll does not advance window",
          fdev["last_end_ts"] == 0 and fdev["last_error"] == "模拟详情失败"
          and fcol.snapshot()["progress"][fkey]["phase"] == "error",
          (fdev.get("last_end_ts"), fdev.get("last_error")))
    fcol.shutdown()

    # v2.13：云端设备列表 API（QueryProductList + QueryDevice）分页、脱敏与进度
    lg = ac.AliyunGateway(ac.default_config())
    lcalls = []

    def _fake_list_post(action, product, params, allow_refresh=True):
        lcalls.append((action, product, dict(params)))
        if action == "QueryProductList":
            if params["CurrentPage"] == 1:
                return {
                    "RequestId": "r1", "Code": "200", "Success": True,
                    "Data": {
                        "PageCount": 2, "PageSize": 100, "Total": 3,
                        "List": {"ProductInfo": [
                            {"ProductKey": "pkA", "ProductName": "产品A", "DeviceCount": 3},
                            {"ProductKey": "pkB", "ProductName": "产品B", "DeviceCount": 0},
                        ]},
                    },
                }
            return {
                "RequestId": "r2", "Code": "200", "Success": True,
                "Data": {
                    "PageCount": 2, "PageSize": 100, "Total": 3,
                    "List": {"ProductInfo": {
                        "ProductKey": "pkC", "ProductName": "产品C", "DeviceCount": 1}},
                },
            }
        if action == "QueryDevice":
            if params["ProductKey"] == "pkA":
                if params["CurrentPage"] == 1:
                    infos = [
                        {"DeviceName": "DEV_A", "ProductKey": "pkA", "DeviceStatus": "ONLINE",
                         "DeviceSecret": "SECRET_A"},
                        {"DeviceName": "DEV_B", "ProductKey": "pkA", "DeviceStatus": "OFFLINE",
                         "DeviceSecret": "SECRET_B"},
                    ]
                else:
                    infos = [
                        {"DeviceName": "DEV_C", "ProductKey": "pkA", "DeviceStatus": "ONLINE",
                         "DeviceSecret": "SECRET_C"},
                    ]
                return {
                    "RequestId": "d1", "PageSize": 100, "PageCount": 2, "Total": 3,
                    "Page": params["CurrentPage"],
                    "Data": {"DeviceInfo": infos},
                }
            if params["ProductKey"] == "pkC":
                return {
                    "RequestId": "d2", "PageSize": 100, "PageCount": 1, "Total": 1,
                    "Page": 1,
                    "Data": {"DeviceInfo": {
                        "DeviceName": "DEV_D", "ProductKey": "pkC", "DeviceStatus": "UNACTIVE",
                        "DeviceSecret": "SECRET_D"}},
                }
        raise AssertionError((action, product, params))

    lg._api_post = _fake_list_post
    lsteps = []
    all_res = lg.list_all_devices(
        "iot-test", "cn-shanghai",
        progress=lambda i, t, c, label: lsteps.append((i, t, c, label)))
    lproducts = all_res["products"]
    ldevices = all_res["devices"]
    check("list products pagination and metadata",
          [p["product_key"] for p in lproducts] == ["pkA", "pkB", "pkC"]
          and [p["device_count"] for p in lproducts] == [3, 0, 1]
          and lproducts[2]["product_name"] == "产品C"
          and [(c[0], c[1], c[2]["CurrentPage"]) for c in lcalls
               if c[0] == "QueryProductList"]
          == [("QueryProductList", "iot", 1), ("QueryProductList", "iot", 2)],
          lproducts)
    check("list devices pagination and skip empty product",
          [(d["device"], d["product_key"], d["status"], d["product_name"]) for d in ldevices]
          == [("DEV_A", "pkA", "ONLINE", "产品A"),
              ("DEV_B", "pkA", "OFFLINE", "产品A"),
              ("DEV_C", "pkA", "ONLINE", "产品A"),
              ("DEV_D", "pkC", "UNACTIVE", "产品C")]
          and not any(c[0] == "QueryDevice" and c[2].get("ProductKey") == "pkB" for c in lcalls),
          ldevices)
    check("list devices strips secrets",
          all(set(d) == {"device", "product_key", "status", "product_name"} for d in ldevices)
          and "SECRET" not in json.dumps(all_res, ensure_ascii=False),
          [sorted(d) for d in ldevices])
    check("list devices reports product progress",
          lsteps == [(1, 3, 3, "产品A"), (2, 3, 3, "产品B"), (3, 3, 4, "产品C")], lsteps)
    check("list devices validates instance and product",
          _raises_cloud(lambda: lg.list_products("", "cn-shanghai"))
          and _raises_cloud(lambda: lg.list_devices("iot-test", "cn-shanghai", "")),
          lcalls)

    class ListCollectorGw(FakeGw):
        def __init__(self):
            super().__init__()
            self.list_args = None

        def list_all_devices(self, instance_id, region_id, progress=None):
            self.list_args = (instance_id, region_id)
            if progress:
                progress(1, 1, 1, "测试产品")
            return {"products": [{"product_key": "pk", "product_name": "测试产品",
                                  "device_count": 1}],
                    "devices": [{"device": "DEV", "product_key": "pk",
                                 "product_name": "测试产品", "status": "ONLINE"}]}

    list_dir = tmp / "app_list"
    list_dir.mkdir()
    lcfg = ac.default_config()
    lcfg.update({"instance_id": "iot-list", "region_id": "cn-shanghai"})
    ac.save_config(list_dir, lcfg)
    list_gw = ListCollectorGw()
    lcol = ac.AliyunCollector(list_dir, gateway_factory=lambda _cfg: list_gw)
    lres = lcol.list_all_devices()
    check("collector lists cloud devices and logs event",
          list_gw.list_args == ("iot-list", "cn-shanghai")
          and len(lres["devices"]) == 1
          and any("读取云端设备列表：1 个产品，1 台设备" in e["text"]
                  for e in lcol.snapshot()["events"]),
          lcol.snapshot()["events"])
    lcol.shutdown()

    # 6) 配置更新保留设备状态、不丢已保存配置
    cfg3 = ac.load_config(app_dir)
    check("config persisted devices", len(cfg3["devices"]) == 1
          and cfg3["instance_id"] == "iot-060a02ah"
          and cfg3["product_key"] == "g4mtQ5bcBrI")
    print(f"CHECKED={passed} FAIL={failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
