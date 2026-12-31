# -*- coding: utf-8 -*-
"""v1.47 GUI 冒烟：阿里云采集页可创建、配置保存、设备列表、事件区与独立项目。"""
import os
import pathlib
import sys
import tempfile
import time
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

tmp = pathlib.Path(tempfile.mkdtemp(prefix="vw147gui_")).resolve()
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

orig_has_saved = work.cloud.AliyunCollector.has_saved_session
orig_check_login = work.cloud.AliyunCollector.check_login
work.cloud.AliyunCollector.has_saved_session = lambda self: True
work.cloud.AliyunCollector.check_login = lambda self: True
app = work.App()
app.update()
try:
    tabs = [app.nb.tab(i, "text") for i in range(app.nb.index("end"))]
    assert tabs == ["① 实时监测", "② 分析", "③ 数据库", "④ 阿里云采集"], tabs
    assert not any(p.get("name") == "阿里云采集" for p in app.project_store.projects), \
        "未打开云页前不应自动创建阿里云采集项目"
    app.select_tab(3)
    app.update()
    tab = app.tab_cloud
    deadline = time.time() + 3.0
    while (time.time() < deadline
           and tab.var_login_status.get() != "已自动恢复上次登录，无需重新输入账号密码"):
        app.update()
        time.sleep(0.02)
    app.update()
    assert tab.var_login_status.get() == "已自动恢复上次登录，无需重新输入账号密码", \
        tab.var_login_status.get()
    assert app.nb.index(app.nb.select()) == 3
    assert hasattr(tab, "tree") and hasattr(tab, "log_text")
    assert hasattr(tab, "_on_save") and hasattr(tab, "_on_trigger_all")
    assert any(p.get("name") == "阿里云采集" for p in app.project_store.projects)

    # 配置保存与设备列表刷新（不实际连接 Chrome/不触发网络）
    tab.var_instance.set("iot-060a02ah")
    tab.var_region.set("cn-shanghai")
    tab.var_product_key.set("g4mtQ5bcBrI")
    tab.var_product_name.set("pd04")
    tab.var_port.set("9222")
    tab.var_conc.set("2")
    tab.var_rps.set("2")
    cfg = tab._build_config()
    cfg["devices"] = [{"device": "04000000000341", "product_key": "g4mtQ5bcBrI",
                       "product_name": "pd04", "enabled": True,
                       "interval_sec": 300, "lookback_min": 15}]
    tab.aliyun.update_config(cfg)
    tab._refresh_tree(force=True)
    app.update()
    kids = tab.tree.get_children("")
    assert len(kids) == 1 and tab.tree.item(kids[0], "values")[1] == "04000000000341", kids
    assert "尚未拉取" in tab.tree.item(kids[0], "values")[7]
    tab._on_save()
    assert any(kind == "info" for kind, _ in shown), shown
    assert tab.var_login_status.get() == "配置已保存"
    assert tab.log_text.get("1.0", "end").strip()
    # v2.1：登录改为软件内账号密码对话框，不启动可见浏览器
    tab._on_open_login()
    app.update()
    dlg = getattr(tab, "_login_dialog", None)
    assert dlg is not None and dlg.winfo_exists(), "应打开软件内登录对话框"
    labels = []
    def _walk(w):
        for ch in w.winfo_children():
            try:
                if ch.winfo_class() in ("Label", "TLabel") and getattr(ch, "cget", None):
                    labels.append(str(ch.cget("text")))
            except Exception:
                pass
            _walk(ch)
    _walk(dlg)
    assert any("不保存到配置或日志" in t for t in labels), labels
    def _find_cancel(w):
        for ch in w.winfo_children():
            try:
                if str(ch.cget("text")) == "取消":
                    return ch
            except Exception:
                pass
            r = _find_cancel(ch)
            if r is not None:
                return r
        return None
    cancel = _find_cancel(dlg)
    assert cancel is not None, "登录对话框应有取消按钮"
    cancel.invoke()
    app.update()
    assert getattr(tab, "_login_dialog", None) is None, "取消后应关闭并清理对话框引用"

    # v2.1：后台登录成功回调（假 gateway，不访问网络）
    orig_login = tab.aliyun.login
    seen_login = []
    def _fake_login(username, password, account_type="ram"):
        seen_login.append((username, password, account_type))
        return {"ok": True, "already": False, "href": "https://iot.console.aliyun.com/"}
    tab.aliyun.login = _fake_login
    try:
        tab._on_open_login()
        app.update()
        dlg2 = tab._login_dialog
        assert dlg2 is not None and dlg2.winfo_exists()
        entries = [w for w in _walk_all(dlg2) if w.winfo_class() == "Entry"]
        assert len(entries) >= 2, len(entries)
        entries[0].insert(0, "user@example.onaliyun.com")
        entries[1].insert(0, "temporary-secret")
        login_btn = next(w for w in _walk_all(dlg2)
                         if isinstance(w, (tk.Button, ttk.Button))
                         and str(w.cget("text")) == "登录")
        login_btn.invoke()
        deadline = time.time() + 3.0
        while (time.time() < deadline
               and (tab.var_login_status.get() == "正在后台登录阿里云…"
                    or getattr(tab, "_login_dialog", None) is not None)):
            app.update()
            time.sleep(0.02)
        app.update()
        assert seen_login == [("user@example.onaliyun.com", "temporary-secret", "ram")], seen_login
        assert tab.var_login_status.get() == "登录成功，可以开始拉取", tab.var_login_status.get()
        assert getattr(tab, "_login_dialog", None) is None
    finally:
        tab.aliyun.login = orig_login

    # v2.2：登录后进入手机短信验证码阶段：发送验证码、提交 6 位验证码
    orig_send = tab.aliyun.send_login_sms
    orig_verify = tab.aliyun.verify_login_sms
    seen_sms = {"send": 0, "code": None}
    def _fake_login_sms(username, password, account_type="ram"):
        return {"ok": False, "sms_required": True, "href": "https://signin.aliyun.com/x/login.htm"}
    def _fake_send_sms():
        seen_sms["send"] += 1
        return {"ok": True, "message": "验证码已发送到手机，请查收短信并在 5 分钟内输入 6 位验证码"}
    def _fake_verify_sms(code):
        seen_sms["code"] = code
        return {"ok": True, "already": False, "href": "https://iot.console.aliyun.com/"}
    tab.aliyun.login = _fake_login_sms
    tab.aliyun.send_login_sms = _fake_send_sms
    tab.aliyun.verify_login_sms = _fake_verify_sms
    try:
        tab._on_open_login()
        app.update()
        dlg3 = tab._login_dialog
        assert dlg3 is not None and dlg3.winfo_exists()
        entries = [w for w in _walk_all(dlg3) if w.winfo_class() == "Entry"]
        assert len(entries) >= 3, len(entries)
        entries[0].insert(0, "user@example.onaliyun.com")
        entries[1].insert(0, "temporary-secret")
        login_btn = next(w for w in _walk_all(dlg3)
                         if isinstance(w, (tk.Button, ttk.Button))
                         and str(w.cget("text")) == "登录")
        login_btn.invoke()
        deadline = time.time() + 3.0
        while (time.time() < deadline
               and tab.var_login_status.get() != "需要手机短信验证码"):
            app.update()
            time.sleep(0.02)
        app.update()
        assert tab.var_login_status.get() == "需要手机短信验证码", tab.var_login_status.get()
        assert tab._login_dialog is dlg3 and dlg3.winfo_exists()
        assert str(entries[0].cget("state")) == "disabled"
        assert str(entries[1].cget("state")) == "disabled"
        assert entries[2].winfo_ismapped(), "短信验证码输入框应显示"
        submit_btn = next(w for w in _walk_all(dlg3)
                          if isinstance(w, (tk.Button, ttk.Button))
                          and str(w.cget("text")) == "提交验证码")
        send_btn = next(w for w in _walk_all(dlg3)
                        if isinstance(w, (tk.Button, ttk.Button))
                        and str(w.cget("text")) == "发送验证码")
        send_btn.invoke()
        deadline = time.time() + 3.0
        while (time.time() < deadline
               and tab.var_login_status.get() != "验证码已发送，请查收手机短信"):
            app.update()
            time.sleep(0.02)
        app.update()
        assert seen_sms["send"] == 1, seen_sms
        assert tab.var_login_status.get() == "验证码已发送，请查收手机短信", tab.var_login_status.get()
        entries[2].insert(0, "123456")
        submit_btn.invoke()
        deadline = time.time() + 3.0
        while (time.time() < deadline
               and (getattr(tab, "_login_dialog", None) is not None)):
            app.update()
            time.sleep(0.02)
        app.update()
        assert seen_sms["code"] == "123456", seen_sms
        assert tab.var_login_status.get() == "登录成功，可以开始拉取", tab.var_login_status.get()
        assert getattr(tab, "_login_dialog", None) is None
    finally:
        tab.aliyun.login = orig_login
        tab.aliyun.send_login_sms = orig_send
        tab.aliyun.verify_login_sms = orig_verify

    # v2.6：设备正在拉取时，手动按钮不应提示“已提交”，而是明确提示正在拉取
    orig_trigger_all = tab.aliyun.trigger_now
    orig_trigger_device = tab.aliyun.trigger_device
    tab.aliyun.trigger_now = lambda: False
    tab.aliyun.trigger_device = lambda _key: False
    try:
        tab._on_trigger_all()
        app.update()
        assert tab.var_login_status.get() == "已有拉取任务在运行，请稍候", tab.var_login_status.get()
        if tab.tree.get_children(""):
            tab.tree.selection_set(tab.tree.get_children("")[0])
        tab._on_trigger_selected()
        app.update()
        assert tab.var_login_status.get() == "该设备正在拉取中，请稍候", tab.var_login_status.get()
    finally:
        tab.aliyun.trigger_now = orig_trigger_all
        tab.aliyun.trigger_device = orig_trigger_device

    # v2.7/v2.8：全局设置已移入右上角设置页，区域/并发/限速/周期/回溯仍为选择框
    assert not hasattr(tab, "cb_region"), "云采集页顶部全局设置应已移除"
    sd = work.SettingsDialog(app, work.APP_DIR / "ai_config.json",
                             on_saved=app._settings_saved, app_dir=work.APP_DIR,
                             page="cloud")
    app.update()
    try:
        assert sd._cur_page == "cloud", sd._cur_page
        assert isinstance(sd.cv_cb_region, ttk.Combobox), type(sd.cv_cb_region)
        assert str(sd.cv_cb_region.cget("state")) == "readonly", sd.cv_cb_region.cget("state")
        assert any("华东2（上海）" in str(v) for v in sd.cv_cb_region.cget("values")), \
            sd.cv_cb_region.cget("values")
        for name in ("cv_cb_conc", "cv_cb_rps", "cv_cb_interval", "cv_cb_lookback"):
            cb = getattr(sd, name)
            assert isinstance(cb, ttk.Combobox), (name, type(cb))
            assert str(cb.cget("state")) == "readonly", (name, cb.cget("state"))
        sd.cv_region.set("华东2（上海）")
        sd.cv_conc.set("3")
        sd.cv_instance.set("iot-060a02ah")
        sd._save_cloud_page()
        app.update()
        current = tab._build_config()
        assert current["region_id"] == "cn-shanghai", current
        assert current["concurrency"] == 3, current
        assert current["instance_id"] == "iot-060a02ah", current
    finally:
        sd.destroy()
        app.update()

    dev_dlg = work.CloudDeviceDialog(tab, None, {"interval_sec": 300, "lookback_min": 15})
    app.update()
    try:
        assert isinstance(dev_dlg.ent_interval, ttk.Combobox), type(dev_dlg.ent_interval)
        assert isinstance(dev_dlg.ent_lookback, ttk.Combobox), type(dev_dlg.ent_lookback)
        assert "900" in [str(v) for v in dev_dlg.ent_interval.cget("values")]
        assert "60" in [str(v) for v in dev_dlg.ent_lookback.cget("values")]
    finally:
        dev_dlg.destroy()
        app.update()

    # v2.7：账号密码加密保存后，再次打开登录框应自动提交到短信验证码阶段
    try:
        tab.aliyun.clear_login_credentials()
    except Exception:
        pass
    assert tab.aliyun.save_login_credentials(
        "saved@example.onaliyun.com", "saved-secret", "ram")
    assert tab.aliyun.has_saved_login()
    orig_login2 = tab.aliyun.login
    orig_send2 = tab.aliyun.send_login_sms
    orig_verify2 = tab.aliyun.verify_login_sms
    auto_seen = []
    def _fake_saved_login(username, password, account_type="ram"):
        auto_seen.append((username, password, account_type))
        return {"ok": False, "sms_required": True, "href": "https://signin.aliyun.com/x/login.htm"}
    def _fake_noop():
        raise AssertionError("未到验证码阶段不应发送短信")
    tab.aliyun.login = _fake_saved_login
    tab.aliyun.send_login_sms = _fake_noop
    tab.aliyun.verify_login_sms = _fake_noop
    try:
        tab._on_open_login()
        app.update()
        deadline = time.time() + 4.0
        while (time.time() < deadline
               and tab.var_login_status.get() != "需要手机短信验证码"):
            app.update()
            time.sleep(0.02)
        app.update()
        assert auto_seen == [("saved@example.onaliyun.com", "saved-secret", "ram")], auto_seen
        assert tab.var_login_status.get() == "需要手机短信验证码", tab.var_login_status.get()
        dlg4 = tab._login_dialog
        assert dlg4 is not None and dlg4.winfo_exists()
        entries = [w for w in _walk_all(dlg4) if w.winfo_class() == "Entry"]
        assert len(entries) >= 3 and entries[0].get() == "saved@example.onaliyun.com"
        assert entries[2].winfo_ismapped(), "自动登录后应显示短信验证码输入框"
        save_cb = next(w for w in _walk_all(dlg4) if w.winfo_class() == "TCheckbutton"
                       and "加密保存账号密码" in str(w.cget("text")))
        assert save_cb.instate(["selected"]), "已保存凭据时复选框应勾选"
        clear_btn = next(w for w in _walk_all(dlg4)
                         if isinstance(w, (tk.Button, ttk.Button))
                         and str(w.cget("text")) == "清除已保存")
        assert "disabled" in clear_btn.state(), "验证码阶段清除按钮应禁用"
        cancel4 = next(w for w in _walk_all(dlg4)
                       if isinstance(w, (tk.Button, ttk.Button))
                       and str(w.cget("text")) == "取消")
        cancel4.invoke()
        app.update()
        assert getattr(tab, "_login_dialog", None) is None
        assert tab.aliyun.has_saved_login(), "取消登录不应删除已保存的账号密码"

        # 再次打开，立即点“清除已保存”，自动提交应被取消且凭据删除
        before_seen = len(auto_seen)
        tab._on_open_login()
        dlg5 = tab._login_dialog
        assert dlg5 is not None and dlg5.winfo_exists()
        clear5 = next(w for w in _walk_all(dlg5)
                      if isinstance(w, (tk.Button, ttk.Button))
                      and str(w.cget("text")) == "清除已保存")
        clear5.invoke()
        deadline = time.time() + 0.6
        while time.time() < deadline:
            app.update()
            time.sleep(0.02)
        assert len(auto_seen) == before_seen, auto_seen
        assert not tab.aliyun.has_saved_login(), "清除后不应再保留加密凭据"
        assert tab.var_login_status.get() == "已清除本机保存的账号密码", \
            tab.var_login_status.get()
        cancel5 = next(w for w in _walk_all(dlg5)
                       if isinstance(w, (tk.Button, ttk.Button))
                       and str(w.cget("text")) == "取消")
        cancel5.invoke()
        app.update()
        assert getattr(tab, "_login_dialog", None) is None
    finally:
        tab.aliyun.login = orig_login2
        tab.aliyun.send_login_sms = orig_send2
        tab.aliyun.verify_login_sms = orig_verify2
        try:
            tab.aliyun.clear_login_credentials()
        except Exception:
            pass

    # v2.12：进度条与百分比
    key = work.cloud._device_key(tab.aliyun.snapshot()["config"]["devices"][0])
    tab.aliyun._set_progress(key, "04000000000341", 45.0, "fetch", "已拉取 9/20 条")
    tab._refresh_progress()
    app.update()
    assert abs(float(tab.progress_bar.cget("value")) - 45.0) < 0.01, tab.progress_bar.cget("value")
    progress_text = tab.var_progress.get()
    assert "04000000000341" in progress_text and "45.0%" in progress_text and "已拉取 9/20 条" in progress_text, progress_text
    tab.aliyun._set_progress(key, "04000000000341", 0.0, "error", "拉取失败")
    tab._refresh_progress()
    assert tab.var_progress.get().endswith("失败"), tab.var_progress.get()
    tab.aliyun._progress.clear()
    tab._refresh_progress()
    assert tab.var_progress.get() == "等待拉取", tab.var_progress.get()
    assert str(tab.progress_bar.cget("mode")) == "determinate"
    print("SMOKE v212 progress bar OK")

    print("tab:", tabs)
    print("tree:", tab.tree.item(kids[0], "values"))
    print("projects:", [p.get("name") for p in app.project_store.projects])
    print("SMOKE v21 login dialog OK")
    print("SMOKE v22 sms login dialog OK")
    print("SMOKE v23 login persistence OK")
    print("SMOKE v26 manual pull busy guard OK")
    print("SMOKE v27 cloud combobox and saved-login OK")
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
