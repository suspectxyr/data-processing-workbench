# -*- coding: utf-8 -*-
"""v2.3 真实 Chrome 冒烟：会话 Cookie 在关闭/重启 Chrome 后由加密快照自动恢复。"""
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import time

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import aliyun_cloud as ac


def main() -> int:
    if os.name != "nt":
        print("SKIP: Windows DPAPI/Chrome smoke only")
        return 0
    try:
        exe = ac._find_chrome_exe({})
    except Exception as exc:
        print(f"SKIP: no Chrome for persistence smoke ({exc})")
        return 0

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    prof = pathlib.Path(tempfile.mkdtemp(prefix="dpw_persist_smoke_"))
    base = f"http://127.0.0.1:{port}"
    probe_name = "__dpw_persist_probe"
    probe_value = "dpw-probe-" + str(int(time.time()))

    def launch() -> bool:
        args = [
            exe, "--headless=new", "--disable-gpu", "--no-first-run",
            "--no-default-browser-check", f"--remote-debugging-port={port}",
            f"--user-data-dir={prof}", "--remote-allow-origins=*", "about:blank",
        ]
        subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                ac._json_get(base + "/json/version", timeout=1)
                return True
            except Exception:
                time.sleep(0.25)
        return False

    def page_cdp() -> ac._Cdp:
        pages = ac._json_get(base + "/json", timeout=5)
        page = next(p for p in pages if p.get("type") == "page")
        cdp = ac._Cdp(page["webSocketDebuggerUrl"])
        cdp.call("Network.enable")
        return cdp

    def close_browser() -> None:
        try:
            ver = ac._json_get(base + "/json/version", timeout=3)
            ws = ver.get("webSocketDebuggerUrl")
            if ws:
                browser = ac._Cdp(ws)
                try:
                    browser.call("Browser.close", timeout=5)
                finally:
                    browser.close()
        except Exception:
            pass
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                ac._json_get(base + "/json/version", timeout=1)
            except Exception:
                break
            time.sleep(0.2)
        time.sleep(0.5)

    def matching(cdp: ac._Cdp) -> list[dict]:
        cookies = cdp.call("Network.getAllCookies").get("cookies") or []
        return [c for c in cookies if c.get("name") == probe_name]

    try:
        assert launch(), "首次启动 headless Chrome 失败"
        cdp = page_cdp()
        cdp.call("Network.setCookies", {"cookies": [{
            "name": probe_name, "value": probe_value,
            "url": "https://iot.console.aliyun.com/", "domain": ".aliyun.com",
            "path": "/", "secure": True, "httpOnly": True, "sameSite": "None",
        }]})
        first = matching(cdp)
        assert len(first) == 1 and first[0].get("session") is True, first
        gw = ac.AliyunGateway({"profile_dir": str(prof), "port": port})
        gw._cdp = cdp
        gw._session_authenticated = True
        assert gw.save_session_state(), "登录态加密保存失败"
        blob = ac.session_file_path(prof).read_bytes()
        assert probe_value.encode() not in blob and b"__dpw_persist_probe" not in blob, \
            "Cookie 明文出现在快照文件中"
        cdp.close()
        close_browser()

        assert launch(), "第二次启动 headless Chrome 失败"
        cdp2 = page_cdp()
        assert len(matching(cdp2)) == 0, "Chrome 正常关闭后不应保留会话 Cookie，测试前提不成立"
        gw2 = ac.AliyunGateway({"profile_dir": str(prof), "port": port})
        gw2._cdp = cdp2
        restored = gw2._restore_session_cookies()
        second = matching(cdp2)
        assert restored == 1 and len(second) == 1 and second[0].get("value") == probe_value, \
            (restored, second)
        cdp2.close()
        close_browser()
        print("SMOKE v23 login persistence across Chrome restart OK")
        return 0
    finally:
        try:
            close_browser()
        except Exception:
            pass
        for _ in range(10):
            try:
                shutil.rmtree(prof)
                break
            except Exception:
                time.sleep(0.5)


if __name__ == "__main__":
    raise SystemExit(main())
