# -*- coding: utf-8 -*-
"""阿里云物联网平台日志拉取（v2.13）。

通过本机 Chrome 的无界面 CDP 会话登录并复用控制台登录状态；默认不保存账号密码/令牌，
可选在登录时用 Windows 当前用户的 DPAPI 加密后保存账号密码到专用配置目录的 aliyun_login.dat，
下次打开登录框自动提交并直接进入手机短信验证码阶段；不保存短信验证码；
支持登录后手机短信验证码：软件内点击发送验证码并提交 6 位验证码完成登录。
支持从云端读取全部产品与设备列表，在对话框中选择设备添加并立即拉取日志。
发送验证码时忽略“请输入验证码”等页面校验提示，仅在真实失败时报错。
登录成功后将阿里云 Cookie（含会话 Cookie）用 Windows 当前用户的 DPAPI 加密保存，
下次启动自动恢复，关闭工作台再打开无需重复登录。
手动立即拉取与定时拉取按设备互斥，避免同一设备并发拉取造成 MessageId 主键冲突。
长回溯拉取时实时更新设备进度；关闭工作台后停止拉取且不再重连或重启 Chrome。
获取日志列表阶段按页显示“正在获取日志列表 第 X/Y 页，已获取 N 条”。
拉取进度条/百分比：列表阶段 0~10%、逐条消息阶段 10~100%；
成功拉取后记录结束时间，下一轮默认做增量窗口（重叠 2 分钟），失败不推进；
默认限速 8 次/秒（旧默认 2 自动迁移），上限为 QueryMessageInfo 的 10 QPS。
定时调用控制台日志接口（GetCustomerLog + QueryMessageInfo），原始报文留档，
支持保留 DeviceName 大小写、PD01 的 3 字节通讯模块前缀、0x31/0xE1 数据帧和
网关批量加速度帧，解析后写入独立项目「阿里云采集」的分类型样本表。
每台设备自动建立「阿里云采集/<设备号>」子项目，各自保存原始报文与数据库；
升级后首次启动会把旧版云根库中的数据按设备拆到对应子项目并保留备份。
"""

from __future__ import annotations

import base64
import ctypes
import datetime as dt
import json
import os
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

import e22_proto as ep
import 振弦数据库 as db
import 项目管理 as pm


CONFIG_FILE_NAME = "阿里云采集.json"
CLOUD_PROJECT_NAME = "阿里云采集"
RAW_DIR_NAME = "阿里云原始"
RAW_SOURCE = "阿里云"
LOG_URL = "https://iot.console.aliyun.com/lk/monitor/log"
API_URL = "https://iot.console.aliyun.com/data/api.json"
RAM_LOGIN_URL = "https://signin.aliyun.com/login.htm"
MAIN_LOGIN_URL = "https://signin.aliyun.com/changeSite.htm"

_CONNECTION_KEYS = ("instance_id", "region_id", "port", "profile_dir", "chrome_path", "max_rps")


class CloudError(RuntimeError):
    """阿里云采集失败（可展示给用户）。"""


class LoginRequired(CloudError):
    """需要用户在软件内重新登录阿里云。"""


class CloudParseError(ValueError):
    """云端原始报文格式不合法。"""


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

def default_profile_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return str(Path(base) / "DataProcessingWorkbench" / "aliyun_browser")


SESSION_FILE_NAME = "aliyun_session.dat"
_SESSION_VERSION = 1
_SESSION_ENTROPY = b"DataProcessingWorkbench.aliyun.session.v1"
_SESSION_COOKIE_DOMAINS = ("aliyun.com", "aliyuncs.com", "alibabacloud.com", "onaliyun.com")
LOGIN_FILE_NAME = "aliyun_login.dat"
_LOGIN_VERSION = 1
_LOGIN_ENTROPY = b"DataProcessingWorkbench.aliyun.login.v1"


def login_file_path(profile_dir: str | Path) -> Path:
    """保存阿里云账号密码的加密文件（位于专用 Chrome 配置目录）。"""
    return Path(profile_dir) / LOGIN_FILE_NAME


def save_login_credentials(profile_dir: str | Path, username: str,
                           password: str, account_type: str = "ram") -> bool:
    """在本机用当前 Windows 用户的 DPAPI 加密保存账号密码；失败返回 False。"""
    username = str(username or "").strip()
    password = str(password or "")
    kind = str(account_type or "ram").strip().lower()
    if not username or not password or kind not in ("ram", "main"):
        return False
    payload = json.dumps({
        "version": _LOGIN_VERSION,
        "saved_at": int(time.time()),
        "username": username,
        "password": password,
        "account_type": kind,
    }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    try:
        blob = _dpapi_transform_login(payload, True)
        path = login_file_path(profile_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        try:
            with open(tmp, "wb") as fh:
                fh.write(blob)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
        return True
    except Exception:
        return False


def load_login_credentials(profile_dir: str | Path) -> dict | None:
    """读取并解密本机保存的阿里云账号密码；缺失、损坏或格式不对返回 None。"""
    path = login_file_path(profile_dir)
    try:
        if not path.is_file():
            return None
        data = json.loads(_dpapi_transform_login(path.read_bytes(), False).decode("utf-8"))
        if int((data or {}).get("version") or 0) != _LOGIN_VERSION:
            return None
        username = str(data.get("username") or "").strip()
        password = str(data.get("password") or "")
        kind = str(data.get("account_type") or "ram").strip().lower()
        if not username or not password or kind not in ("ram", "main"):
            return None
        return {
            "username": username,
            "password": password,
            "account_type": kind,
            "saved_at": int(data.get("saved_at") or 0),
        }
    except Exception:
        return None


def has_saved_login(profile_dir: str | Path) -> bool:
    return bool(load_login_credentials(profile_dir))


def clear_login_credentials(profile_dir: str | Path) -> bool:
    """删除本机保存的阿里云账号密码；文件不存在也算成功。"""
    try:
        path = login_file_path(profile_dir)
        if path.exists():
            path.unlink()
        return True
    except Exception:
        return False


def _dpapi_transform_login(data: bytes, protect: bool) -> bytes:
    """账号密码文件使用独立熵做 DPAPI；失败抛出 CloudError。"""
    if os.name != "nt":
        raise CloudError("当前系统不支持用 Windows DPAPI 保存阿里云账号密码")

    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.c_void_p)]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    blob_ptr = ctypes.POINTER(_DataBlob)
    crypt32.CryptProtectData.argtypes = [
        blob_ptr, ctypes.c_wchar_p, blob_ptr, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_uint32, blob_ptr,
    ]
    crypt32.CryptProtectData.restype = ctypes.c_int
    crypt32.CryptUnprotectData.argtypes = [
        blob_ptr, ctypes.POINTER(ctypes.c_wchar_p), blob_ptr, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_uint32, blob_ptr,
    ]
    crypt32.CryptUnprotectData.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    raw = bytes(data or b"")
    in_buf = ctypes.create_string_buffer(raw, max(1, len(raw)))
    in_blob = _DataBlob(len(raw), ctypes.cast(in_buf, ctypes.c_void_p))
    ent_buf = ctypes.create_string_buffer(_LOGIN_ENTROPY, len(_LOGIN_ENTROPY))
    ent_blob = _DataBlob(len(_LOGIN_ENTROPY), ctypes.cast(ent_buf, ctypes.c_void_p))
    out_blob = _DataBlob()
    if protect:
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob), "DataProcessingWorkbench Aliyun login",
            ctypes.byref(ent_blob), None, None, 0x01, ctypes.byref(out_blob),
        )
    else:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, ctypes.byref(ent_blob),
            None, None, 0x01, ctypes.byref(out_blob),
        )
    if not ok:
        err = ctypes.get_last_error()
        raise CloudError(f"Windows DPAPI 处理阿里云账号密码失败（错误码 {err}）")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


_SMS_BENIGN_HINTS = (
    "请输入验证码", "请输入 6 位", "请输入6位", "请输入手机验证码",
    "验证码不能为空", "不能为空", "验证码格式", "请输入正确的验证码",
    "验证码已发送", "已发送验证码", "验证码发送成功",
)
_SMS_FAILURE_HINTS = (
    "发送失败", "发送验证码失败", "验证码发送失败", "无法发送", "频繁",
    "上限", "超过", "锁定", "禁用", "网络", "异常", "错误", "重试", "失败", "过期",
)


def _is_benign_sms_hint(text: str) -> bool:
    """短信发送期间输入框的“请输入验证码”等校验提示不是发送失败。"""
    s = str(text or "").strip()
    if not s:
        return True
    if any(k in s for k in _SMS_FAILURE_HINTS):
        return False
    return any(k in s for k in _SMS_BENIGN_HINTS) or ("验证码" in s and "请输入" in s)


def session_file_path(profile_dir: str | Path) -> Path:
    """保存阿里云登录 Cookie 快照的加密文件（位于专用 Chrome 配置目录）。"""
    return Path(profile_dir) / SESSION_FILE_NAME


def _is_aliyun_cookie_domain(domain: str) -> bool:
    d = str(domain or "").strip().lower().lstrip(".")
    if not d:
        return False
    return any(d == root or d.endswith("." + root) for root in _SESSION_COOKIE_DOMAINS)


def _dpapi_transform(data: bytes, protect: bool) -> bytes:
    """用当前 Windows 用户的 DPAPI 加密/解密数据，仅本机本用户可解密。"""
    if os.name != "nt":
        raise CloudError("当前系统不支持用 Windows DPAPI 保存阿里云登录态")

    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.c_void_p)]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    blob_ptr = ctypes.POINTER(_DataBlob)
    crypt32.CryptProtectData.argtypes = [
        blob_ptr, ctypes.c_wchar_p, blob_ptr, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_uint32, blob_ptr,
    ]
    crypt32.CryptProtectData.restype = ctypes.c_int
    crypt32.CryptUnprotectData.argtypes = [
        blob_ptr, ctypes.POINTER(ctypes.c_wchar_p), blob_ptr, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_uint32, blob_ptr,
    ]
    crypt32.CryptUnprotectData.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    raw = bytes(data or b"")
    in_buf = ctypes.create_string_buffer(raw, max(1, len(raw)))
    in_blob = _DataBlob(len(raw), ctypes.cast(in_buf, ctypes.c_void_p))
    ent_buf = ctypes.create_string_buffer(_SESSION_ENTROPY, len(_SESSION_ENTROPY))
    ent_blob = _DataBlob(len(_SESSION_ENTROPY), ctypes.cast(ent_buf, ctypes.c_void_p))
    out_blob = _DataBlob()
    if protect:
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob), "DataProcessingWorkbench Aliyun session",
            ctypes.byref(ent_blob), None, None, 0x01, ctypes.byref(out_blob),
        )
    else:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, ctypes.byref(ent_blob),
            None, None, 0x01, ctypes.byref(out_blob),
        )
    if not ok:
        err = ctypes.get_last_error()
        raise CloudError(f"Windows DPAPI 处理阿里云登录态失败（错误码 {err}）")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _clean_session_cookie(raw: dict) -> dict | None:
    """只保留恢复登录所需的阿里云 Cookie 字段，不保存浏览器内部元数据。"""
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "")
    domain = str(raw.get("domain") or "")
    if not name or not _is_aliyun_cookie_domain(domain):
        return None
    cookie = {
        "name": name,
        "value": str(raw.get("value") or ""),
        "domain": domain,
        "path": str(raw.get("path") or "/"),
        "secure": bool(raw.get("secure")),
        "httpOnly": bool(raw.get("httpOnly")),
    }
    same_site = str(raw.get("sameSite") or "")
    if same_site in ("Strict", "Lax", "None"):
        cookie["sameSite"] = same_site
    try:
        expires = float(raw.get("expires"))
    except (TypeError, ValueError):
        expires = -1.0
    if expires > 0:
        cookie["expires"] = expires
    return cookie


def _session_cookie_key(cookie: dict) -> tuple[str, str, str]:
    return (
        str(cookie.get("name") or ""),
        str(cookie.get("domain") or "").lower().lstrip("."),
        str(cookie.get("path") or "/"),
    )


def save_session_file(profile_dir: str | Path, cookies: list[dict]) -> bool:
    """把阿里云 Cookie 快照加密并原子写入专用配置目录；失败返回 False。"""
    clean = [c for c in (_clean_session_cookie(x) for x in (cookies or [])) if c]
    if not clean:
        return False
    payload = json.dumps({
        "version": _SESSION_VERSION,
        "saved_at": int(time.time()),
        "cookies": clean,
    }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    try:
        blob = _dpapi_transform(payload, True)
        path = session_file_path(profile_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        try:
            with open(tmp, "wb") as fh:
                fh.write(blob)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
        return True
    except Exception:
        return False


def load_session_cookies(profile_dir: str | Path) -> list[dict]:
    """读取并解密上次保存的阿里云 Cookie 快照；缺失或损坏时返回空列表。"""
    path = session_file_path(profile_dir)
    try:
        if not path.is_file():
            return []
        data = json.loads(_dpapi_transform(path.read_bytes(), False).decode("utf-8"))
        if int((data or {}).get("version") or 0) != _SESSION_VERSION:
            return []
        out: list[dict] = []
        for raw in data.get("cookies") or []:
            cookie = _clean_session_cookie(raw)
            if cookie:
                out.append(cookie)
        return out
    except Exception:
        return []


def has_saved_session(profile_dir: str | Path) -> bool:
    return bool(load_session_cookies(profile_dir))


def _cookie_to_cdp_param(cookie: dict) -> dict:
    """把保存的 Cookie 转成 Network.setCookies 参数。"""
    domain = str(cookie.get("domain") or "")
    host = domain.lstrip(".").lower()
    scheme = "https" if cookie.get("secure") else "http"
    param: dict = {
        "name": str(cookie.get("name") or ""),
        "value": str(cookie.get("value") or ""),
        "url": f"{scheme}://{host}/",
        "domain": domain,
        "path": str(cookie.get("path") or "/"),
        "secure": bool(cookie.get("secure")),
        "httpOnly": bool(cookie.get("httpOnly")),
    }
    same_site = str(cookie.get("sameSite") or "")
    if same_site in ("Strict", "Lax", "None"):
        param["sameSite"] = same_site
    try:
        expires = float(cookie.get("expires"))
    except (TypeError, ValueError):
        expires = -1.0
    if expires > 0:
        param["expires"] = expires
    return param


def default_config() -> dict:
    return {
        "config_version": 2,
        "instance_id": "",
        "region_id": "cn-shanghai",
        "product_key": "",
        "product_name": "",
        "device_name": "",
        "chrome_path": "",
        "profile_dir": default_profile_dir(),
        "port": 9222,
        "concurrency": 2,
        "max_rps": 8.0,
        "auto_start": False,
        "interval_sec": 300,
        "lookback_min": 15,
        "devices": [],
    }


def config_path(app_dir: str | Path) -> Path:
    return Path(app_dir) / "配置" / CONFIG_FILE_NAME


def _to_int(value: Any, default: int, low: int | None = None, high: int | None = None) -> int:
    try:
        v = int(float(value))
    except (TypeError, ValueError):
        v = default
    if low is not None:
        v = max(low, v)
    if high is not None:
        v = min(high, v)
    return v


def _to_float(value: Any, default: float, low: float | None = None, high: float | None = None) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = default
    if low is not None:
        v = max(low, v)
    if high is not None:
        v = min(high, v)
    return v


def _normalize_device(raw: dict, defaults: dict | None = None) -> dict:
    defaults = defaults or {}
    d = dict(raw or {})
    # 阿里云 GetCustomerLog 的 DeviceName 区分大小写（例如 PD01000000000002），
    # 这里必须保留用户输入/阿里云返回的原始大小写；_device_key 才用不区分
    # 大小写的键做去重与界面定位。
    d["device"] = str(d.get("device") or d.get("device_name") or "").strip()
    d["product_key"] = str(d.get("product_key") or defaults.get("product_key") or "").strip()
    d["product_name"] = str(d.get("product_name") or defaults.get("product_name") or "").strip()
    d["enabled"] = bool(d.get("enabled", True))
    d["interval_sec"] = _to_int(d.get("interval_sec"), _to_int(defaults.get("interval_sec"), 300), 5, 86400)
    d["lookback_min"] = _to_int(d.get("lookback_min"), _to_int(defaults.get("lookback_min"), 15), 1, 1440)
    for key in ("last_pull", "last_success", "last_error", "last_note"):
        d[key] = str(d.get(key) or "")
    d["last_added"] = _to_int(d.get("last_added"), 0, 0)
    d["last_fetched"] = _to_int(d.get("last_fetched"), 0, 0)
    d["last_end_ts"] = _to_int(d.get("last_end_ts"), 0, 0)
    d["last_lookback_min"] = _to_int(d.get("last_lookback_min"), 0, 0, 1440)
    return d


def _device_key(d: dict) -> str:
    return f"{str(d.get('product_key') or '').strip()}|{str(d.get('device') or '').strip().lower()}"


def _dict_items(value: Any) -> list[dict]:
    """把阿里云接口里可能为 dict/list/None 的数组字段规整为 dict 列表。"""
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [x for x in value if isinstance(x, dict)]
    return []


def normalize_config(raw: dict | None) -> dict:
    cfg = default_config()
    legacy_rps = 2.0
    legacy_version = 0
    if isinstance(raw, dict):
        legacy_rps = _to_float(raw.get("max_rps"), 2.0, 0.1, 10.0)
        legacy_version = _to_int(raw.get("config_version"), 0, 0)
        cfg.update({k: v for k, v in raw.items() if k != "devices"})
    # v2.12：旧版默认限速 2 次/秒且没有 config_version；首次加载自动迁移到
    # 官方接口允许的更高默认值 8 次/秒。用户主动选择 2 后（新版本会写
    # config_version=2）不再被覆盖。
    if legacy_version < 2 and abs(legacy_rps - 2.0) < 1e-9:
        cfg["max_rps"] = 8.0
    cfg["config_version"] = 2
    cfg["instance_id"] = str(cfg.get("instance_id") or "").strip()
    cfg["region_id"] = str(cfg.get("region_id") or "cn-shanghai").strip() or "cn-shanghai"
    cfg["product_key"] = str(cfg.get("product_key") or "").strip()
    cfg["product_name"] = str(cfg.get("product_name") or "").strip()
    cfg["device_name"] = str(cfg.get("device_name") or "").strip()
    cfg["chrome_path"] = str(cfg.get("chrome_path") or "").strip()
    cfg["profile_dir"] = str(cfg.get("profile_dir") or default_profile_dir()).strip() or default_profile_dir()
    cfg["port"] = _to_int(cfg.get("port"), 9222, 1024, 65535)
    cfg["concurrency"] = _to_int(cfg.get("concurrency"), 2, 1, 8)
    cfg["max_rps"] = _to_float(cfg.get("max_rps"), 8.0, 0.1, 10.0)
    cfg["auto_start"] = bool(cfg.get("auto_start", False))
    cfg["interval_sec"] = _to_int(cfg.get("interval_sec"), 300, 5, 86400)
    cfg["lookback_min"] = _to_int(cfg.get("lookback_min"), 15, 1, 1440)

    devices_raw = raw.get("devices") if isinstance(raw, dict) else None
    devices: list[dict] = []
    seen: set[str] = set()
    if isinstance(devices_raw, list):
        for item in devices_raw:
            if not isinstance(item, dict):
                continue
            dev = _normalize_device(item, cfg)
            if not dev["device"] or not dev["product_key"]:
                continue
            key = _device_key(dev)
            if key in seen:
                continue
            seen.add(key)
            devices.append(dev)
    if not devices and cfg["device_name"] and cfg["product_key"]:
        devices.append(_normalize_device({"device": cfg["device_name"],
                                          "product_key": cfg["product_key"]}, cfg))
    cfg["devices"] = devices
    return cfg


def load_config(app_dir: str | Path) -> dict:
    path = config_path(app_dir)
    raw: dict | None = None
    try:
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        raw = None
    return normalize_config(raw)


def save_config(app_dir: str | Path, cfg: dict) -> None:
    path = config_path(app_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = normalize_config(cfg)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def ensure_cloud_project(app_dir: str | Path, store: pm.ProjectStore | None = None) -> tuple[pm.ProjectStore, dict]:
    """取得或创建独立项目「阿里云采集」，不切换当前项目。"""
    store = store or pm.ProjectStore(Path(app_dir))
    rec = next((p for p in store.projects if p.get("name") == CLOUD_PROJECT_NAME), None)
    if rec is None:
        rec = store.create(CLOUD_PROJECT_NAME, kind="cloud")
    elif rec.get("kind") != "cloud":
        rec["kind"] = "cloud"
        try:
            store.save()
        except Exception:
            pass
    return store, rec


def cloud_parent_ids(store: pm.ProjectStore) -> set[str]:
    """识别阿里云根项目 id（兼容没有 kind 的旧注册表）。"""
    out: set[str] = set()
    for p in store.projects:
        if p.get("kind") == "cloud" or p.get("name") == CLOUD_PROJECT_NAME:
            if not p.get("parent_id"):
                out.add(str(p.get("id") or ""))
    return out


def cloud_migration_needed(app_dir: str | Path, store: pm.ProjectStore | None = None) -> bool:
    """启动时是否需要把旧云根库的历史数据拆到设备子项目（只读检查，不修改数据）。"""
    store = store or pm.ProjectStore(Path(app_dir))
    rec = next((p for p in store.projects
                if p.get("kind") == "cloud" or p.get("name") == CLOUD_PROJECT_NAME), None)
    if rec is None:
        return False
    src_db = pm.project_db_path(store.path_of(rec))
    if not src_db.is_file():
        return False
    conn = None
    try:
        conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True)
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='aliyun_message'").fetchone():
            return False
        meta = conn.execute("SELECT value FROM meta WHERE key='cloud_split_v28'").fetchone()
        if meta and str(meta[0]) == "1":
            return False
        return conn.execute("SELECT 1 FROM aliyun_message LIMIT 1").fetchone() is not None
    except Exception:
        return False
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass


def is_cloud_record(store: pm.ProjectStore | None, rec: dict | None) -> bool:
    """根项目、设备子项目都算阿里云项目（实时采集不得写入）。"""
    if not rec or store is None:
        return False
    if rec.get("kind") == "cloud" or rec.get("name") == CLOUD_PROJECT_NAME:
        return True
    parent = str(rec.get("parent_id") or "")
    if parent:
        if str(rec.get("kind") or "").startswith("cloud"):
            return True
        return parent in cloud_parent_ids(store)
    return False


def cloud_device_record(app_dir: str | Path, store: pm.ProjectStore,
                        parent: dict, device: str) -> tuple[dict, Path, Path, Path]:
    """取得/创建设备子项目，返回 (记录, 根目录, DB 路径, 原始 JSON 目录)。"""
    name = str(device or "").strip()
    if not name:
        raise CloudError("设备号不能为空")
    rec = store.ensure_child(str(parent.get("id") or ""), name, kind="cloud_device")
    root = pm.ensure_project_dirs(store.path_of(rec))
    db_path = pm.project_db_path(root)
    raw_dir = root / pm.DATA_DIR_NAME / RAW_DIR_NAME
    raw_dir.mkdir(parents=True, exist_ok=True)
    return rec, root, db_path, raw_dir


def migrate_cloud_to_subprojects(app_dir: str | Path,
                                 store: pm.ProjectStore | None = None,
                                 parent: dict | None = None) -> dict:
    """把旧版云根库中按设备记录的数据迁移到各设备子项目。

    - 备份旧根数据库一次到 云项目/备份/；子库核对通过后同盘移动原始 JSON（失败回退复制）；
    - 复制 board / 各 sample_XX / reply / aliyun_message / archive_keep 表；
    - 仅迁移能由审计记录明确归属单一设备的采集板，无法判断的留在根库；
    - 事务提交并核对子库数量后才删除根库行；重复调用幂等。
    """
    store = store or pm.ProjectStore(Path(app_dir))
    store, parent = (store, parent) if parent is not None else ensure_cloud_project(app_dir, store)
    parent_root = store.path_of(parent)
    src_db = pm.project_db_path(parent_root)
    src_raw = parent_root / pm.DATA_DIR_NAME / RAW_DIR_NAME
    result = {"migrated_devices": [], "boards": 0, "audit": 0,
              "samples": 0, "raw_files": 0, "skipped": [], "already": False}
    if not src_db.is_file():
        return result
    sconn = sqlite3.connect(str(src_db))
    sconn.row_factory = sqlite3.Row
    try:
        has_audit = sconn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='aliyun_message'"
        ).fetchone()
        if not has_audit:
            # 没有云审计表时无需拆分；只由 ensure_project 保证子项目存在
            return result
        meta = sconn.execute("SELECT value FROM meta WHERE key='cloud_split_v28'").fetchone()
        if meta and str(meta[0]) == "1":
            result["already"] = True
            return result
        try:
            _ensure_cloud_table(sconn)
        except Exception:
            pass
        audit_rows = sconn.execute(
            "SELECT message_id, lower(device_name) AS dev, board_no FROM aliyun_message"
        ).fetchall()
        if not audit_rows:
            # 空根库：标记迁移完成，后续只创建空子项目
            sconn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('cloud_split_v28','1')")
            sconn.commit()
            return result
        cfg = load_config(app_dir)
        display: dict[str, str] = {}
        for d in cfg.get("devices") or []:
            dn = str(d.get("device") or "").strip()
            if dn:
                display[dn.casefold()] = dn
        for r in audit_rows:
            dev = str(r["dev"] or "").strip()
            if dev and dev not in display:
                display[dev] = dev
        board_devs: dict[str, set[str]] = {}
        devs: list[str] = list(display.keys())
        for d in cfg.get("devices") or []:
            k = str(d.get("device") or "").strip().casefold()
            if k and k not in devs:
                devs.append(k)
        for r in audit_rows:
            dev = str(r["dev"] or "").strip()
            bn = str(r["board_no"] or "").strip()
            if dev and bn:
                board_devs.setdefault(bn, set()).add(dev)
        # 备份旧根库与注册表一次
        backup_dir = parent_root / "备份"
        backup_dir.mkdir(parents=True, exist_ok=True)
        bak_db = backup_dir / "v2.8迁移前_振弦库.db"
        if not bak_db.exists():
            # 用 SQLite 在线备份，确保 WAL 中尚未合并的数据也完整进入备份。
            bak_conn = sqlite3.connect(str(bak_db))
            try:
                sconn.backup(bak_conn)
            finally:
                bak_conn.close()
        reg_bak = backup_dir / "v2.8迁移前_项目列表.json"
        try:
            if not reg_bak.exists():
                shutil.copy2(store.reg_path, reg_bak)
        except Exception:
            pass
        sample_tables = [r[0] for r in sconn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'sample_%'"
        ).fetchall()]
        board_rows = {str(r["board_no"]): dict(r) for r in sconn.execute("SELECT * FROM board").fetchall()}
        for dev in devs:
            disp = display.get(dev) or dev
            rec, root, child_db, child_raw = cloud_device_record(
                app_dir, store, parent, disp)
            # 创建子库 schema
            tconn = db.connect(child_db)
            _ensure_cloud_table(tconn)
            tconn.close()
            # 提取本设备的审计、板号、样本、原始文件信息
            d_audit = [dict(r) for r in sconn.execute(
                "SELECT * FROM aliyun_message WHERE lower(device_name)=?", (dev,)).fetchall()]
            mids = [str(r.get("message_id") or "") for r in d_audit if r.get("message_id")]
            boards = sorted(bn for bn, owners in board_devs.items()
                            if owners == {dev} and bn in board_rows)
            ambiguous = sorted(bn for bn, owners in board_devs.items()
                               if dev in owners and len(owners) > 1)
            if ambiguous:
                result["skipped"].extend(ambiguous)
            # 计数（源）
            src_counts: dict[str, int] = {}
            board_ids = [int(board_rows[bn]["id"]) for bn in boards]
            if board_ids:
                qb = ",".join("?" * len(board_ids))
                for tbl in sample_tables:
                    try:
                        src_counts[tbl] = int(sconn.execute(
                            f"SELECT COUNT(*) FROM \"{tbl}\" WHERE board_id IN ({qb})", board_ids).fetchone()[0])
                    except Exception:
                        pass
            # 子库 schema 已建；在源连接里 ATTACH 子库按表复制
            sconn.execute("ATTACH DATABASE ? AS dst", (str(child_db),))
            try:
                # 复制板、样本、应答、归档保护标记
                if boards:
                    qb2 = ",".join("?" * len(boards))
                    sconn.execute(
                        f"INSERT OR IGNORE INTO dst.board SELECT * FROM main.board WHERE board_no IN ({qb2})", boards)
                    sconn.execute(
                        f"INSERT OR IGNORE INTO dst.reply SELECT * FROM main.reply WHERE board_no IN ({qb2})", boards)
                    sconn.execute(
                        f"INSERT OR IGNORE INTO dst.archive_keep SELECT * FROM main.archive_keep WHERE board_no IN ({qb2})", boards)
                    qids = ",".join("?" * len(board_ids))
                    for tbl in sample_tables:
                        try:
                            sconn.execute(
                                f"INSERT OR IGNORE INTO dst.\"{tbl}\" SELECT * FROM main.\"{tbl}\" "
                                f"WHERE board_id IN ({qids})", board_ids)
                        except Exception as exc:
                            result["skipped"].append(f"{disp}/{tbl}: {exc}")
                if mids:
                    qm = ",".join("?" * len(mids))
                    sconn.execute(
                        f"INSERT OR IGNORE INTO dst.aliyun_message SELECT * FROM main.aliyun_message "
                        f"WHERE message_id IN ({qm})", mids)
                    sconn.execute(
                        f"INSERT OR IGNORE INTO dst.archive_keep_message SELECT * FROM main.archive_keep_message "
                        f"WHERE message_id IN ({qm})", mids)
                sconn.commit()
                # 核对子库数量（允许多次迁移时子库已有更多）
                if boards:
                    qb2 = ",".join("?" * len(boards))
                    got_b = int(sconn.execute(
                        f"SELECT COUNT(*) FROM dst.board WHERE board_no IN ({qb2})", boards).fetchone()[0])
                    if got_b < len(boards):
                        raise RuntimeError(f"子项目 {disp} 板数据复制不完整")
                    qids = ",".join("?" * len(board_ids))
                    for tbl, n in src_counts.items():
                        got = int(sconn.execute(
                            f"SELECT COUNT(*) FROM dst.\"{tbl}\" WHERE board_id IN ({qids})", board_ids).fetchone()[0])
                        if got < n:
                            raise RuntimeError(f"子项目 {disp} {tbl} 样本复制不完整：{got}/{n}")
                if mids:
                    qm = ",".join("?" * len(mids))
                    got_a = int(sconn.execute(
                        f"SELECT COUNT(*) FROM dst.aliyun_message WHERE message_id IN ({qm})", mids).fetchone()[0])
                    if got_a < len(mids):
                        raise RuntimeError(f"子项目 {disp} 审计记录复制不完整：{got_a}/{len(mids)}")
                # 子库数据核对通过后再移动原始 JSON。子项目就在父项目目录下，
                # 同一磁盘内用 os.replace 只是改名（约 2.7 万个文件可明显缩短迁移耗时）；
                # 即使中途失败，文件也只会在源目录或目标目录之一，不会丢失，重跑可续。
                moved_raw = 0
                for mid in mids:
                    sp = src_raw / db._raw_file_name(mid)
                    if not sp.is_file():
                        continue
                    dp = child_raw / sp.name
                    if dp.exists():
                        sp.unlink()
                        moved_raw += 1
                        continue
                    dp.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        os.replace(sp, dp)
                    except OSError:
                        shutil.copy2(sp, dp)
                        sp.unlink()
                    moved_raw += 1
                # 删除根库中本设备数据
                if boards:
                    qb2 = ",".join("?" * len(boards))
                    qids = ",".join("?" * len(board_ids))
                    for tbl in sample_tables:
                        try:
                            sconn.execute(
                                f"DELETE FROM main.\"{tbl}\" WHERE board_id IN ({qids})", board_ids)
                        except Exception:
                            pass
                    sconn.execute("DELETE FROM main.reply WHERE board_no IN (%s)" % qb2, boards)
                    sconn.execute("DELETE FROM main.archive_keep WHERE board_no IN (%s)" % qb2, boards)
                    sconn.execute("DELETE FROM main.board WHERE board_no IN (%s)" % qb2, boards)
                if mids:
                    qm = ",".join("?" * len(mids))
                    sconn.execute(f"DELETE FROM main.aliyun_message WHERE message_id IN ({qm})", mids)
                    sconn.execute(f"DELETE FROM main.archive_keep_message WHERE message_id IN ({qm})", mids)
                sconn.commit()
            finally:
                try:
                    sconn.execute("DETACH DATABASE dst")
                except Exception:
                    pass
            result["migrated_devices"].append({"device": disp, "project_id": rec.get("id"),
                                               "boards": len(boards), "audit": len(mids),
                                               "samples": sum(src_counts.values()),
                                               "raw_files": moved_raw})
            result["boards"] += len(boards)
            result["audit"] += len(mids)
            result["samples"] += sum(src_counts.values())
            result["raw_files"] += moved_raw
        sconn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('cloud_split_v28','1')")
        sconn.commit()
        try:
            db._recompute_board_stats(sconn)
            sconn.commit()
        except Exception:
            pass
    finally:
        try:
            sconn.close()
        except Exception:
            pass
    return result


# ---------------------------------------------------------------------------
# 最小 WebSocket/CDP 客户端（仅使用标准库，免安装 Playwright/websocket-client）
# ---------------------------------------------------------------------------

class _WebSocket:
    def __init__(self, url: str, timeout: float = 15.0):
        u = urllib.parse.urlparse(url)
        if u.scheme != "ws" or not u.hostname:
            raise CloudError(f"不支持的 CDP 地址: {url}")
        self.host = u.hostname
        self.port = u.port or 80
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        self.sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self._buf = bytearray()
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        head = bytearray()
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CloudError("CDP WebSocket 握手时连接断开")
            head.extend(chunk)
            if len(head) > 65536:
                raise CloudError("CDP WebSocket 握手响应过长")
        idx = head.index(b"\r\n\r\n")
        header = bytes(head[:idx])
        self._buf.extend(head[idx + 4:])
        first = header.split(b"\r\n", 1)[0]
        if b" 101 " not in first:
            raise CloudError(f"CDP WebSocket 握手失败: {first.decode('latin1', 'replace')}")

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        n = len(payload)
        hdr = bytearray([0x80 | opcode])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", n))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", n))
        mask = os.urandom(4)
        hdr.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(hdr) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def _read_exact(self, n: int, deadline: float) -> bytes:
        while len(self._buf) < n:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("CDP 超时")
            self.sock.settimeout(max(0.05, rem))
            try:
                chunk = self.sock.recv(max(4096, n - len(self._buf)))
            except socket.timeout as exc:
                raise TimeoutError("CDP 超时") from exc
            if not chunk:
                raise CloudError("CDP 连接已断开")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def recv_text(self, timeout: float = 30.0) -> str:
        deadline = time.monotonic() + timeout
        data = bytearray()
        msg_op: int | None = None
        while True:
            b1, b2 = self._read_exact(2, deadline)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2, deadline))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8, deadline))[0]
            mask = self._read_exact(4, deadline) if masked else b""
            payload = self._read_exact(length, deadline) if length else b""
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x9:  # ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                raise CloudError("CDP 连接已关闭")
            if opcode in (0x1, 0x2):
                msg_op = opcode
                data = bytearray(payload)
            elif opcode == 0x0 and msg_op is not None:
                data.extend(payload)
            else:
                continue
            if fin:
                return data.decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


class _Cdp:
    def __init__(self, ws_url: str):
        self.ws = _WebSocket(ws_url)
        self._id = 0

    def send(self, method: str, params: dict | None = None) -> int:
        self._id += 1
        mid = self._id
        self.ws.send_text(json.dumps({"id": mid, "method": method, "params": params or {}}))
        return mid

    def recv(self, timeout: float = 30.0) -> dict:
        raw = self.ws.recv_text(timeout)
        return json.loads(raw)

    def call(self, method: str, params: dict | None = None, timeout: float = 30.0) -> dict:
        mid = self.send(method, params)
        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"CDP {method} 超时")
            msg = self.recv(rem)
            if msg.get("id") != mid:
                continue
            if "error" in msg:
                raise CloudError(f"CDP {method} 失败: {msg['error']}")
            return msg.get("result") or {}

    def close(self) -> None:
        self.ws.close()


def _find_chrome_exe(config: dict) -> str:
    direct = str(config.get("chrome_path") or "").strip().strip('"')
    if direct:
        p = Path(os.path.expandvars(os.path.expanduser(direct)))
        if p.is_file():
            return str(p)
        raise CloudError(f"Chrome 路径不存在: {direct}")
    candidates = [
        shutil.which("chrome"),
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for c in candidates:
        if c and Path(c).is_file():
            return str(c)
    raise CloudError("未找到 Chrome；请在配置中填写 chrome.exe 路径")


def _json_get(url: str, timeout: float = 3.0, method: str = "GET") -> Any:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, method=method)
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw.decode("utf-8", "replace"))


# ---------------------------------------------------------------------------
# 阿里云控制台 CDP 会话网关
# ---------------------------------------------------------------------------

class AliyunGateway:
    """调用运行中专用 Chrome 的 IoT 控制台接口。"""

    def __init__(self, config: dict):
        cfg = normalize_config(config)
        self.config = cfg
        self.port = int(cfg["port"])
        self.profile_dir = Path(cfg["profile_dir"])
        self.region = cfg["region_id"]
        self.instance_id = cfg["instance_id"]
        self._lock = threading.RLock()
        self._cdp: _Cdp | None = None
        self._template: dict | None = None
        self._page_url = ""
        self._last_req = 0.0
        self._sms_frame_id: str | None = None
        self._session_authenticated = False
        self._closing = False

    # ---- Chrome / CDP management ----
    def _base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _chrome_up(self) -> bool:
        try:
            _json_get(self._base() + "/json/version", timeout=1.5)
            return True
        except Exception:
            return False

    def _target_url(self) -> str:
        url = LOG_URL
        if self.instance_id:
            url += "?iotInstanceId=" + urllib.parse.quote(self.instance_id)
        return url

    def _browser_is_headless(self) -> bool:
        try:
            ver = _json_get(self._base() + "/json/version", timeout=2)
        except Exception:
            return False
        ua = str(ver.get("User-Agent") or ver.get("userAgent") or "")
        return "headlesschrome" in ua.lower() or "headless" in ua.lower()

    def _close_browser(self) -> None:
        """关闭专用配置目录的 Chrome（包括旧版可见窗口），为后台登录腾出 profile。"""
        try:
            self.save_session_state()
        except Exception:
            pass
        self._close_cdp()
        if not self._chrome_up():
            return
        try:
            ver = _json_get(self._base() + "/json/version", timeout=3)
            ws = str(ver.get("webSocketDebuggerUrl") or "")
            if ws:
                browser = _Cdp(ws)
                try:
                    try:
                        browser.call("Browser.close", timeout=5)
                    except Exception:
                        pass
                finally:
                    try:
                        browser.close()
                    except Exception:
                        pass
        except Exception:
            pass
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and self._chrome_up():
            time.sleep(0.2)
        time.sleep(0.5)

    def _launch_chrome(self) -> None:
        if self._closing:
            raise CloudError("采集已停止")
        exe = _find_chrome_exe(self.config)
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        args = [
            exe,
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            "--mute-audio",
            "--window-size=1280,900",
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-popup-blocking",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--disable-features=CalculateNativeWinOcclusion",
            "--remote-allow-origins=*",
            self._target_url(),
        ]
        flags = 0
        if os.name == "nt":
            flags = (getattr(subprocess, "DETACHED_PROCESS", 0)
                     | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        try:
            subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=flags)
        except Exception as exc:
            raise CloudError(f"启动 Chrome 失败: {exc}") from exc
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self._chrome_up():
                return
            time.sleep(0.4)
        raise CloudError(
            f"Chrome 调试端口 {self.port} 未就绪；请关闭占用该专用配置目录的 Chrome 窗口后重试"
        )

    def _ensure_chrome(self) -> None:
        if self._closing:
            raise CloudError("采集已停止")
        if self._chrome_up():
            if not self._browser_is_headless():
                # v1.47 由可见 Chrome 登录；升级后统一切换为后台无界面会话。
                self._close_browser()
                self._launch_chrome()
            return
        if not self._chrome_up():
            self._launch_chrome()

    def _list_pages(self) -> list[dict]:
        try:
            pages = _json_get(self._base() + "/json/list", timeout=5)
        except Exception as exc:
            raise CloudError(f"读取 Chrome 页面列表失败: {exc}") from exc
        return [p for p in (pages or []) if isinstance(p, dict) and p.get("type") == "page"]

    @staticmethod
    def _is_login_url(url: str) -> bool:
        u = str(url or "").lower()
        return ("signin.aliyun.com" in u or "passport.aliyun.com" in u
                or "login.aliyun.com" in u or "account.aliyun.com/login" in u)

    def _attach(self) -> None:
        self._ensure_chrome()
        pages = self._list_pages()
        target = None
        for p in pages:
            if str(p.get("url") or "").startswith("https://iot.console.aliyun.com"):
                target = p
                break
        if target is None:
            for p in pages:
                if self._is_login_url(str(p.get("url") or "")):
                    target = p
                    break
        if target is None:
            url = self._base() + "/json/new?" + urllib.parse.quote(self._target_url(), safe="")
            try:
                target = _json_get(url, timeout=10, method="PUT")
            except Exception:
                target = None
        if not target or not target.get("webSocketDebuggerUrl"):
            # 最后再取一次列表（/json/new 在部分版本需要先有窗口）
            pages = self._list_pages()
            target = pages[0] if pages else None
        if not target or not target.get("webSocketDebuggerUrl"):
            raise CloudError("无法创建阿里云控制台浏览器标签页")
        ws_url = target["webSocketDebuggerUrl"]
        if self._cdp is not None:
            try:
                self._cdp.close()
            except Exception:
                pass
        self._cdp = _Cdp(ws_url)
        self._page_url = str(target.get("url") or "")
        self._template = None
        try:
            self._cdp.call("Network.enable", {"maxPostDataSize": 65536})
            self._cdp.call("Page.enable")
            self._cdp.call("Runtime.enable")
            self._restore_session_cookies()
        except Exception:
            self._close_cdp()
            raise

    def _close_cdp(self) -> None:
        if self._cdp is not None:
            try:
                self._cdp.close()
            except Exception:
                pass
        self._cdp = None
        self._template = None

    def _restore_session_cookies(self) -> int:
        """把上次保存的会话 Cookie 补回当前 Chrome，只补缺失的，不覆盖浏览器较新的值。"""
        with self._lock:
            if self._cdp is None:
                return 0
            saved = load_session_cookies(self.profile_dir)
            if not saved:
                return 0
            try:
                res = self._cdp.call("Network.getAllCookies", timeout=10.0)
            except Exception:
                return 0
            existing = {
                _session_cookie_key(c)
                for c in (res.get("cookies") or []) if isinstance(c, dict)
            }
            now = time.time()
            params: list[dict] = []
            for cookie in saved:
                if _session_cookie_key(cookie) in existing:
                    continue
                try:
                    expires = float(cookie.get("expires"))
                except (TypeError, ValueError):
                    expires = -1.0
                if expires > 0 and expires < now + 5:
                    continue
                params.append(_cookie_to_cdp_param(cookie))
            if not params:
                return 0
            try:
                self._cdp.call("Network.setCookies", {"cookies": params}, timeout=15.0)
            except Exception:
                return 0
            return len(params)

    def save_session_state(self, force: bool = False) -> bool:
        """登录成功后保存阿里云相关 Cookie（DPAPI 加密，含会话 Cookie）。

        密码和短信验证码不在此列；未确认已登录时默认不写，避免把登录页
        的无会话状态覆盖掉上次可用的登录态。
        """
        with self._lock:
            if not force and not self._session_authenticated:
                return False
            if self._cdp is None:
                return False
            try:
                res = self._cdp.call("Network.getAllCookies", timeout=10.0)
            except Exception:
                return False
            cookies = [
                c for c in (res.get("cookies") or [])
                if isinstance(c, dict) and _is_aliyun_cookie_domain(str(c.get("domain") or ""))
            ]
            if not cookies:
                return False
            try:
                return save_session_file(self.profile_dir, cookies)
            except Exception:
                return False

    def _eval(self, expr: str, timeout: float = 30.0) -> Any:
        if self._cdp is None:
            raise CloudError("阿里云控制台会话未连接")
        res = self._cdp.call("Runtime.evaluate", {
            "expression": expr, "awaitPromise": True, "returnByValue": True,
        }, timeout=timeout)
        if res.get("exceptionDetails"):
            desc = (res["exceptionDetails"].get("exception") or {}).get("description") \
                or res["exceptionDetails"].get("text") or "JS 执行失败"
            raise CloudError(f"阿里云页面脚本错误: {desc}")
        return (res.get("result") or {}).get("value")

    def _location(self) -> dict:
        try:
            raw = self._eval(
                "JSON.stringify({href:location.href,title:document.title,ready:document.readyState})",
                timeout=8.0,
            )
            return json.loads(raw or "{}")
        except Exception:
            return {}

    def _frame_tree(self) -> list[dict]:
        if self._cdp is None:
            raise CloudError("阿里云控制台会话未连接")
        res = self._cdp.call("Page.getFrameTree", timeout=10.0)
        frames: list[dict] = []

        def walk(node: dict) -> None:
            fr = node.get("frame") or {}
            if fr.get("id"):
                frames.append(fr)
            for child in node.get("childFrames") or []:
                if isinstance(child, dict):
                    walk(child)

        walk(res.get("frameTree") or {})
        return frames

    def _eval_frame(self, frame_id: str, expr: str, timeout: float = 20.0) -> Any:
        """在指定 iframe（含跨域 iframe）内执行 JS。"""
        if self._cdp is None:
            raise CloudError("阿里云控制台会话未连接")
        world = self._cdp.call("Page.createIsolatedWorld", {
            "frameId": frame_id, "worldName": "dsw-login", "grantUniveralAccess": True,
        }, timeout=10.0)
        context_id = int(world.get("executionContextId") or 0)
        if not context_id:
            raise CloudError("无法访问阿里云登录页面框架")
        res = self._cdp.call("Runtime.evaluate", {
            "expression": expr, "contextId": context_id,
            "awaitPromise": True, "returnByValue": True,
        }, timeout=timeout)
        if res.get("exceptionDetails"):
            desc = (res["exceptionDetails"].get("exception") or {}).get("description") \
                or res["exceptionDetails"].get("text") or "JS 执行失败"
            raise CloudError(f"阿里云页面脚本错误: {desc}")
        return (res.get("result") or {}).get("value")

    def _find_frame(self, js: str, url_terms: tuple[str, ...] = (),
                    timeout: float = 20.0) -> str | None:
        """在页面及其所有 iframe 中寻找满足 JS 条件的 frameId。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                for fr in self._frame_tree():
                    url = str(fr.get("url") or "")
                    if url_terms and not any(term in url for term in url_terms):
                        continue
                    try:
                        if self._eval_frame(str(fr["id"]), js, timeout=6.0):
                            return str(fr["id"])
                    except Exception:
                        continue
            except Exception:
                pass
            time.sleep(0.35)
        return None

    @staticmethod
    def _js_fill(selector: str, value: str) -> str:
        return (
            "(() => {"
            f"const el=document.querySelector({json.dumps(selector)});"
            "if(!el) return false;"
            "const proto=el.tagName==='TEXTAREA'?HTMLTextAreaElement.prototype:HTMLInputElement.prototype;"
            "const setter=Object.getOwnPropertyDescriptor(proto,'value').set;"
            f"setter.call(el,{json.dumps(value)});"
            "el.dispatchEvent(new Event('input',{bubbles:true}));"
            "el.dispatchEvent(new Event('change',{bubbles:true}));"
            "el.focus();"
            "return true;"
            "})()"
        )

    @staticmethod
    def _js_click(selector: str) -> str:
        return (
            "(() => {"
            f"const el=document.querySelector({json.dumps(selector)});"
            "if(!el) return false; if(el.disabled) return false; el.click(); return true;"
            "})()"
        )

    @staticmethod
    def _js_error_text() -> str:
        return (
            "(() => {"
            "const out=[];"
            "const sels='[role=\"alert\"],.next-message,.next-message-content,.next-form-item-help,"
            ".fm-error,.error,[class*=\"error\"],[class*=\"Error\"]';"
            "const words=new RegExp('错误|失败|无效|不匹配|不正确|不存在|过期|锁定|格式|不能为空|请输入|请检查|验证码|安全验证|异常|已禁用|被禁用|上限|频繁|限制|次数|重试');"
            "const infoCls=new RegExp('next-message-(notice|success|info)');"
            "for(const el of document.querySelectorAll(sels)){"
            "const r=el.getBoundingClientRect();"
            "if(!r.width||!r.height) continue;"
            "const cs=getComputedStyle(el);"
            "if(cs.visibility==='hidden'||cs.display==='none'||parseFloat(cs.opacity||'1')===0) continue;"
            "const cls=String(el.className||'');"
            "if(infoCls.test(cls)) continue;"
            "if(el.closest('.next-message-notice,.next-message-success,.next-message-info')) continue;"
            "const t=(el.innerText||'').trim().replace(/\\s+/g,' ');"
            "if(!t||t.length>260) continue;"
            "if(/您的账号开启了(手机|邮箱)验证|开启了手机验证|开启了邮箱验证/.test(t)) continue;"
            "if(/获取验证码/.test(t)&&/不能为空/.test(t)) continue;"
            "if(/^(验证码|获取验证码|提交验证|安全认证|验证安全手机|安全手机|手机号码)$/.test(t)) continue;"
            "if(!words.test(t)) continue;"
            "if(!out.includes(t)) out.push(t);"
            "}"
            "return out.join('；').slice(0,300);"
            "})()"
        )

    @staticmethod
    def _js_captcha_visible() -> str:
        return (
            "(() => {"
            "const sels='#fm-login-checkcode,#nc_1_wrapper,.nc_wrapper,"
            "[id*=\"captcha\"],[class*=\"captcha\"],iframe[src*=\"captcha\"]';"
            "for(const el of document.querySelectorAll(sels)){"
            "const r=el.getBoundingClientRect();"
            "if(r.width<=0||r.height<=0) continue;"
            "const cs=getComputedStyle(el);"
            "if(cs.display==='none'||cs.visibility==='hidden') continue;"
            "return true;"
            "}"
            "return false;"
            "})()"
        )

    @staticmethod
    def _js_sms_visible() -> str:
        sel = 'input[placeholder="请输入 6 位数字验证码"]'
        return (
            "(() => {"
            f"const inp=document.querySelector({json.dumps(sel)});"
            "if(!inp) return false;"
            "const r=inp.getBoundingClientRect();"
            "if(r.width<=0||r.height<=0) return false;"
            "const cs=getComputedStyle(inp);"
            "if(cs.display==='none'||cs.visibility==='hidden'||parseFloat(cs.opacity||'1')===0) return false;"
            "return true;"
            "})()"
        )

    @staticmethod
    def _js_click_sms_send() -> str:
        sel = 'input[placeholder="请输入 6 位数字验证码"]'
        return (
            "(() => {"
            f"const inp=document.querySelector({json.dumps(sel)});"
            "const r=inp?inp.getBoundingClientRect():null;"
            "if(!inp||!r||r.width<=0||r.height<=0) return JSON.stringify({ok:false,reason:'未找到手机验证码页面'});"
            "const vis=b=>{const x=b.getBoundingClientRect();if(x.width<=0||x.height<=0) return false;"
            "const cs=getComputedStyle(b);return cs.display!=='none'&&cs.visibility!=='hidden';};"
            "const btns=[...document.querySelectorAll('button')].filter(vis);"
            "const b=btns.find(x=>/获取验证码/.test(x.innerText||''))||btns.find(x=>/后可重新发送/.test(x.innerText||''));"
            "if(!b) return JSON.stringify({ok:false,reason:'未找到发送验证码按钮'});"
            "const t=(b.innerText||'').trim();"
            "if(b.disabled||/后可重新发送/.test(t)) return JSON.stringify({ok:false,reason:'请等待 '+t.replace(/后可重新发送/,'')+' 后重新发送验证码'});"
            "b.click();return JSON.stringify({ok:true});"
            "})()"
        )

    @staticmethod
    def _js_sms_send_feedback() -> str:
        return (
            "(() => {"
            "const vis=el=>{const r=el.getBoundingClientRect();if(r.width<=0||r.height<=0) return false;"
            "const cs=getComputedStyle(el);return cs.display!=='none'&&cs.visibility!=='hidden'&&parseFloat(cs.opacity||'1')!==0;};"
            "let toast=false;"
            "for(const el of document.querySelectorAll('.next-message,.next-message-content')){"
            "if(!vis(el)) continue;"
            "if(/验证码发送成功/.test(el.innerText||'')){toast=true;break;}"
            "}"
            "const b=[...document.querySelectorAll('button')].find(x=>vis(x)&&/获取验证码|后可重新发送/.test(x.innerText||''));"
            "return JSON.stringify({toast:toast,text:b?(b.innerText||'').trim():'',disabled:b?!!b.disabled:false});"
            "})()"
        )

    @staticmethod
    def _js_click_sms_submit() -> str:
        return (
            "(() => {"
            "const vis=el=>{const r=el.getBoundingClientRect();if(r.width<=0||r.height<=0) return false;"
            "const cs=getComputedStyle(el);return cs.display!=='none'&&cs.visibility!=='hidden';};"
            "const b=[...document.querySelectorAll('button')].find(x=>vis(x)&&/提交验证/.test(x.innerText||''));"
            "if(!b||b.disabled) return false; b.click(); return true;"
            "})()"
        )

    def _login_error_text(self, frame_ids: tuple[str, ...] = ()) -> str:
        texts: list[str] = []
        try:
            val = self._eval(self._js_error_text(), timeout=5.0)
            if val:
                texts.append(str(val))
        except Exception:
            pass
        for fid in frame_ids:
            try:
                val = self._eval_frame(fid, self._js_error_text(), timeout=5.0)
                if val:
                    texts.append(str(val))
            except Exception:
                pass
        uniq: list[str] = []
        for text in texts:
            text = re.sub(r"\s*复制\s*$", "", text.strip()).strip()
            if text and text not in uniq:
                uniq.append(text)
        return "；".join(uniq)[:300]

    def _login_captcha_visible(self, frame_ids: tuple[str, ...] = ()) -> bool:
        try:
            if self._eval(self._js_captcha_visible(), timeout=5.0):
                return True
        except Exception:
            pass
        for fid in frame_ids:
            try:
                if self._eval_frame(fid, self._js_captcha_visible(), timeout=5.0):
                    return True
            except Exception:
                pass
        return False

    def _find_sms_frame(self, frame_ids: tuple[str, ...] = ()) -> str | None:
        """返回当前显示手机短信验证码表单的 frameId。"""
        for fid in frame_ids:
            try:
                if self._eval_frame(fid, self._js_sms_visible(), timeout=5.0):
                    return fid
            except Exception:
                pass
        try:
            frames = self._frame_tree()
        except Exception:
            frames = []
        for fr in frames:
            fid = str(fr.get("id") or "")
            if not fid or fid in frame_ids:
                continue
            try:
                if self._eval_frame(fid, self._js_sms_visible(), timeout=5.0):
                    return fid
            except Exception:
                continue
        return None

    def _navigate(self, url: str, timeout: float = 25.0) -> dict:
        if self._cdp is None:
            raise CloudError("阿里云控制台会话未连接")
        self._cdp.call("Page.navigate", {"url": url}, timeout=20.0)
        deadline = time.monotonic() + timeout
        info: dict = {}
        while time.monotonic() < deadline:
            if self._cdp is None:
                break
            info = self._location()
            href = str(info.get("href") or "")
            if self._is_login_url(href):
                return info
            if href.startswith("https://iot.console.aliyun.com") and info.get("ready") in ("interactive", "complete"):
                return info
            time.sleep(0.4)
        return info

    def _refresh_template(self) -> None:
        """重新加载控制台页面并抓取带登录令牌的请求表单模板。"""
        if self._cdp is None:
            self._attach()
        info = self._location()
        href = str(info.get("href") or self._page_url or "")
        if not href.startswith("https://iot.console.aliyun.com"):
            info = self._navigate(self._target_url())
            href = str(info.get("href") or "")
        if self._is_login_url(href):
            raise LoginRequired("阿里云未登录或登录已失效；请点击「账号密码登录」完成登录")
        if self._cdp is None:
            raise CloudError("阿里云控制台会话已断开")
        self._cdp.send("Page.reload", {"ignoreCache": False})
        deadline = time.monotonic() + 25.0
        captured: dict | None = None
        while time.monotonic() < deadline:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            try:
                msg = self._cdp.recv(min(rem, 2.0))
            except TimeoutError:
                continue
            method = msg.get("method") or ""
            params = msg.get("params") or {}
            if method == "Page.frameNavigated":
                url = str((params.get("frame") or {}).get("url") or "")
                if self._is_login_url(url):
                    raise LoginRequired("阿里云未登录或登录已失效；请点击「账号密码登录」完成登录")
            elif method == "Network.requestWillBeSent":
                req = params.get("request") or {}
                url = str(req.get("url") or "")
                if self._is_login_url(url):
                    raise LoginRequired("阿里云未登录或登录已失效；请点击「账号密码登录」完成登录")
                post = req.get("postData") or ""
                if "/data/api.json" in url and post:
                    try:
                        pairs = urllib.parse.parse_qsl(post, keep_blank_values=True)
                    except Exception:
                        pairs = []
                    d = dict(pairs)
                    if d.get("sec_token"):
                        captured = {"fields": d, "url": url}
                        break
        if captured is None:
            info = self._location()
            if self._is_login_url(str(info.get("href") or "")):
                raise LoginRequired("阿里云未登录或登录已失效；请点击「账号密码登录」完成登录")
            raise CloudError("未能从阿里云控制台获取会话令牌；请点击「账号密码登录」确认已登录")
        self._template = captured
        self._session_authenticated = True
        try:
            self.save_session_state()
        except Exception:
            pass

    def _ensure_template(self) -> None:
        if self._cdp is None:
            self._attach()
        if self._template is None:
            self._refresh_template()

    def _rate_wait(self) -> None:
        min_gap = 1.0 / max(0.1, float(self.config.get("max_rps") or 8.0))
        wait = min_gap - (time.monotonic() - self._last_req)
        if wait > 0:
            time.sleep(wait)
        self._last_req = time.monotonic()

    def _api_post(self, action: str, product: str, params: dict, allow_refresh: bool = True) -> dict:
        with self._lock:
            if self._closing:
                raise CloudError("采集已停止")
            self._ensure_template()
            self._rate_wait()
            fields = dict((self._template or {}).get("fields") or {})
            fields["action"] = action
            fields["product"] = product
            fields["params"] = json.dumps(params, ensure_ascii=False, separators=(",", ":"))
            fields.setdefault("region", self.region)
            pairs = [[k, v] for k, v in fields.items() if v is not None]
            expr = (
                "(async()=>{"
                f"const pairs={json.dumps(pairs, ensure_ascii=False)};"
                "const body=new URLSearchParams();"
                "for(const [k,v] of pairs) body.append(k, String(v));"
                f"const r=await fetch({json.dumps(API_URL)} + '?_action=' + encodeURIComponent({json.dumps(action)}),"
                "{method:'POST',credentials:'include',headers:{'content-type':'application/x-www-form-urlencoded;charset=UTF-8'},body:body.toString()});"
                "const text=await r.text();"
                "return JSON.stringify({status:r.status,text:text});"
                "})()"
            )
            try:
                raw = self._eval(expr, timeout=60.0)
            except (TimeoutError, OSError, CloudError) as exc:
                # 连接坏了就重连一次
                self._close_cdp()
                if self._closing:
                    raise CloudError("采集已停止") from exc
                if allow_refresh:
                    self._attach()
                    return self._api_post(action, product, params, allow_refresh=False)
                raise CloudError(f"调用阿里云接口失败({action}): {exc}") from exc
            if not raw:
                raise CloudError("阿里云控制台无响应")
            resp = json.loads(raw)
            status = int(resp.get("status") or 0)
            text = str(resp.get("text") or "")
            try:
                body = json.loads(text)
            except Exception as exc:
                raise CloudError(f"阿里云接口返回非 JSON（HTTP {status}）: {text[:200]}") from exc
            code = str(body.get("code") or "")
            message = str(body.get("message") or "")
            auth_bad = code in ("PostonlyOrTokenError", "InvalidSessionId", "InvalidSessionId.Expired",
                                "SessionExpired", "InvalidSecurityToken.Expired")
            if auth_bad or status == 401 or (body.get("successResponse") is False and
                                             ("登录" in message or "token" in message.lower() or "过期" in message)):
                if allow_refresh:
                    self._template = None
                    self._refresh_template()
                    return self._api_post(action, product, params, allow_refresh=False)
                info = self._location()
                if self._is_login_url(str(info.get("href") or "")):
                    raise LoginRequired("阿里云登录已失效；请点击「账号密码登录」重新登录")
                raise CloudError(f"阿里云登录状态已失效，请点击「账号密码登录」重新登录（{code or message}）")
            if status >= 400:
                raise CloudError(f"阿里云接口 HTTP {status}：{code} {message}".strip())
            if body.get("successResponse") is False:
                raise CloudError(f"阿里云接口错误({action})：{code} {message}".strip())
            if "data" not in body:
                raise CloudError(f"阿里云接口缺少 data（{action}）：{code} {message}".strip())
            return body.get("data") or {}

    # ---- public operations ----
    @staticmethod
    def _is_console_url(url: str) -> bool:
        return str(url or "").startswith("https://iot.console.aliyun.com")

    def _wait_ram_password(self, frame_id: str, timeout: float = 20.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                ready = self._eval_frame(
                    frame_id,
                    "(() => {const e=document.querySelector('#loginPassword');"
                    "if(!e) return false;const r=e.getBoundingClientRect();"
                    "return r.width>0 && r.height>0;})()",
                    timeout=5.0,
                )
                if ready:
                    return True
            except Exception:
                pass
            err = self._login_error_text((frame_id,))
            if err:
                raise CloudError(f"阿里云登录失败：{err}")
            if self._login_captcha_visible((frame_id,)):
                raise CloudError("阿里云登录需要图形验证码或其他安全验证，请稍后重试")
            time.sleep(0.35)
        return False

    def _await_login_result(self, frame_ids: tuple[str, ...] = (),
                            timeout: float = 30.0, detect_sms: bool = True,
                            timeout_msg: str | None = None) -> dict:
        deadline = time.monotonic() + timeout
        probe_after = time.monotonic() + 5.0
        probed = False
        while time.monotonic() < deadline:
            info = self._location()
            href = str(info.get("href") or "")
            if self._is_console_url(href):
                return info
            if detect_sms:
                sms_fid = self._find_sms_frame(frame_ids)
                if sms_fid:
                    return {"sms_required": True, "frame_id": sms_fid, "href": href}
            err = self._login_error_text(frame_ids)
            if err:
                raise CloudError(f"阿里云登录失败：{err}")
            if self._login_captcha_visible(frame_ids):
                raise CloudError("阿里云登录需要图形验证码或其他安全验证，请稍后重试")
            if not self._is_login_url(href) and "iot.console" in href:
                return info
            if not probed and time.monotonic() >= probe_after and self._is_login_url(href):
                # 登录成功但页面停留在中间页时，用目标页验证 Cookie 是否已生效。
                probed = True
                try:
                    info2 = self._navigate(self._target_url(), timeout=20.0)
                    if self._is_console_url(str(info2.get("href") or "")):
                        return info2
                except Exception:
                    pass
            time.sleep(0.4)
        raise CloudError(timeout_msg or "阿里云登录超时，请检查账号密码或网络（若需要短信/扫码/验证码，请稍后重试）")

    def login(self, username: str, password: str, account_type: str = "ram") -> dict:
        """在后台无界面 Chrome 中填写账号密码登录阿里云。

        account_type: 'ram'（RAM 用户，用户名@域名/企业别名）或 'main'（主账号）。
        密码只用于本次填写表单，不写入配置、日志或异常。
        """
        username = str(username or "").strip()
        password = str(password or "")
        kind = str(account_type or "ram").strip().lower()
        if kind not in ("ram", "main"):
            raise CloudError("不支持的阿里云账号类型")
        if not username:
            raise CloudError("请输入阿里云账号")
        if not password:
            raise CloudError("请输入阿里云密码")
        with self._lock:
            self._attach()
            self._sms_frame_id = None
            info = self._navigate(self._target_url())
            if self._is_console_url(str(info.get("href") or "")):
                self._template = None
                self._refresh_template()
                return {"ok": True, "already": True, "href": str(info.get("href") or "")}
            if kind == "main":
                # 直接访问 account.aliyun.com/login 会被站点偏好重定向到 RAM 域登录页；
                # changeSite.htm 会切到主账号登录页（账密登录 form 在 passport iframe 中）。
                info = self._navigate(MAIN_LOGIN_URL, timeout=30.0)
                if self._is_console_url(str(info.get("href") or "")):
                    self._template = None
                    self._refresh_template()
                    return {"ok": True, "already": True, "href": str(info.get("href") or "")}
                frame_id = self._find_frame(
                    "!!document.querySelector('#fm-login-id')",
                    ("aliyun_pc_pwd", "passport.aliyun.com"), timeout=25.0,
                )
                if frame_id is None:
                    raise CloudError("未找到阿里云主账号登录表单，请稍后重试")
                if not self._eval_frame(frame_id, self._js_fill("#fm-login-id", username), timeout=8.0):
                    raise CloudError("未能填写阿里云主账号用户名")
                if not self._eval_frame(frame_id, self._js_fill("#fm-login-password", password), timeout=8.0):
                    raise CloudError("未能填写阿里云主账号密码")
                clicked = self._eval_frame(
                    frame_id, self._js_click(".fm-submit.password-login"), timeout=8.0,
                )
                if not clicked:
                    raise CloudError("未能点击阿里云主账号登录按钮，请稍后重试")
                res = self._await_login_result((frame_id,), timeout=30.0)
                if (res or {}).get("sms_required"):
                    self._sms_frame_id = str(res.get("frame_id") or "") or frame_id
                    self._template = None
                    return {"ok": False, "sms_required": True, "href": str(res.get("href") or "")}
            else:
                url = RAM_LOGIN_URL + "?callback=" + urllib.parse.quote(self._target_url(), safe="")
                info = self._navigate(url, timeout=30.0)
                if self._is_console_url(str(info.get("href") or "")):
                    self._template = None
                    self._refresh_template()
                    return {"ok": True, "already": True, "href": str(info.get("href") or "")}
                frame_id = self._find_frame(
                    "!!document.querySelector('#loginName')",
                    ("signin.aliyun.com",), timeout=20.0,
                )
                if frame_id is None:
                    raise CloudError("未找到阿里云 RAM 用户登录表单；主账号请选择「主账号登录」")
                if not self._eval_frame(frame_id, self._js_fill("#loginName", username), timeout=8.0):
                    raise CloudError("未能填写阿里云 RAM 用户名")
                if not self._eval_frame(
                    frame_id, self._js_click('button[data-testid="login-submit"]'), timeout=8.0,
                ):
                    raise CloudError("未能点击阿里云 RAM 用户名下一步按钮")
                if not self._wait_ram_password(frame_id, timeout=20.0):
                    info2 = self._location()
                    if not self._is_console_url(str(info2.get("href") or "")):
                        raise CloudError("阿里云 RAM 登录未进入密码步骤，请检查用户名格式（如 用户名@公司别名）")
                if not self._eval_frame(frame_id, self._js_fill("#loginPassword", password), timeout=8.0):
                    raise CloudError("未能填写阿里云 RAM 密码")
                if not self._eval_frame(
                    frame_id, self._js_click('button[data-testid="login-submit"]'), timeout=8.0,
                ):
                    raise CloudError("未能点击阿里云 RAM 登录按钮")
                res = self._await_login_result((frame_id,), timeout=30.0)
                if (res or {}).get("sms_required"):
                    self._sms_frame_id = str(res.get("frame_id") or "") or frame_id
                    self._template = None
                    return {"ok": False, "sms_required": True, "href": str(res.get("href") or "")}
            info = self._navigate(self._target_url(), timeout=35.0)
            href = str(info.get("href") or "")
            if not self._is_console_url(href):
                if self._is_login_url(href):
                    err = self._login_error_text()
                    if err:
                        raise CloudError(f"阿里云登录失败：{err}")
                    raise CloudError("阿里云登录未完成，请检查账号、密码或是否需要短信/扫码/验证码等安全验证")
                raise CloudError(f"阿里云登录后未进入控制台：{href[:120]}")
            self._template = None
            self._refresh_template()
            return {"ok": True, "already": False, "href": href}

    def send_login_sms(self) -> dict:
        """在已处于短信验证阶段的登录页点击「获取验证码」。"""
        with self._lock:
            frame_id = self._sms_frame_id
            if not frame_id:
                raise CloudError("当前没有等待短信验证码的阿里云登录，请先输入账号密码登录")
            if not self._find_sms_frame((frame_id,)):
                self._sms_frame_id = None
                raise CloudError("阿里云短信验证页面已失效，请重新输入账号密码登录")
            try:
                raw = self._eval_frame(frame_id, self._js_click_sms_send(), timeout=8.0)
                clicked = json.loads(raw or "{}")
            except CloudError:
                raise
            except Exception as exc:
                raise CloudError(f"点击发送验证码失败：{exc}") from exc
            if not clicked.get("ok"):
                raise CloudError(str(clicked.get("reason") or "未能发送验证码，请稍后重试"))
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline:
                if self._login_captcha_visible((frame_id,)):
                    raise CloudError("发送验证码需要图形验证码或其他安全验证，当前无法自动完成")
                try:
                    fb = json.loads(self._eval_frame(
                        frame_id, self._js_sms_send_feedback(), timeout=5.0
                    ) or "{}")
                except Exception:
                    fb = {}
                if fb.get("toast") or "后可重新发送" in str(fb.get("text") or ""):
                    return {"ok": True, "message": "验证码已发送到手机，请查收短信并在 5 分钟内输入 6 位验证码"}
                err = self._login_error_text((frame_id,))
                if err and not _is_benign_sms_hint(err):
                    raise CloudError(f"发送验证码失败：{err}")
                time.sleep(0.35)
            return {"ok": True, "message": "已请求发送验证码，请查收手机短信（有效期 5 分钟）"}

    def verify_login_sms(self, code: str) -> dict:
        """填写手机收到的 6 位验证码并提交「提交验证」。"""
        code = re.sub(r"\s+", "", str(code or ""))
        if not re.fullmatch(r"\d{6}", code):
            raise CloudError("请输入 6 位数字验证码")
        with self._lock:
            frame_id = self._sms_frame_id
            if not frame_id:
                raise CloudError("当前没有等待短信验证码的阿里云登录，请先输入账号密码登录")
            if not self._find_sms_frame((frame_id,)):
                self._sms_frame_id = None
                raise CloudError("阿里云短信验证页面已失效，请重新输入账号密码登录")
            sel = 'input[placeholder="请输入 6 位数字验证码"]'
            try:
                filled = self._eval_frame(frame_id, self._js_fill(sel, code), timeout=8.0)
            except Exception as exc:
                raise CloudError(f"填写短信验证码失败：{exc}") from exc
            if not filled:
                raise CloudError("未能填写短信验证码，验证页面可能已失效，请重新登录")
            try:
                clicked = self._eval_frame(frame_id, self._js_click_sms_submit(), timeout=8.0)
            except Exception as exc:
                raise CloudError(f"提交短信验证码失败：{exc}") from exc
            if not clicked:
                raise CloudError("未能点击「提交验证」按钮，请检查验证码后重试")
            info = self._await_login_result(
                (frame_id,), timeout=30.0, detect_sms=False,
                timeout_msg="验证码验证超时，请检查验证码或网络后重试",
            )
            href = str(self._navigate(self._target_url(), timeout=35.0).get("href") or "")
            if not self._is_console_url(href):
                raise CloudError("阿里云短信验证已提交，但尚未进入控制台，请稍后重试")
            self._sms_frame_id = None
            self._template = None
            self._refresh_template()
            return {"ok": True, "already": False, "href": href}

    def open_login(self) -> dict:
        with self._lock:
            self._attach()
            info = self._navigate(self._target_url())
            try:
                if self._cdp is not None:
                    self._cdp.call("Page.bringToFront", timeout=5.0)
            except Exception:
                pass
            return info

    def check_login(self) -> bool:
        with self._lock:
            self._template = None
            self._refresh_template()
            return True

    def list_products(self, instance_id: str, region_id: str, page_size: int = 100,
                      progress: Callable[[int, int, int], None] | None = None) -> list[dict]:
        """分页读取实例下全部产品（QueryProductList），仅返回产品元数据。"""
        iid = str(instance_id or "").strip()
        if not iid:
            raise CloudError("请先设置实例 ID")
        region = str(region_id or "").strip() or "cn-shanghai"
        size = _to_int(page_size, 100, 1, 100)
        items: list[dict] = []
        page = 1
        total_pages = 1
        while page <= total_pages:
            data = self._api_post("QueryProductList", "iot", {
                "IotInstanceId": iid,
                "RegionId": region,
                "PageSize": size,
                "CurrentPage": page,
            })
            inner = data.get("Data") if isinstance(data.get("Data"), dict) else data
            total_pages = _to_int(inner.get("PageCount"), 1, 1, 5000)
            total = _to_int(inner.get("Total"), 0, 0)
            if total and total_pages <= 1:
                total_pages = max(1, (total + size - 1) // size)
            lst = inner.get("List") if isinstance(inner.get("List"), dict) else inner
            chunk = _dict_items(lst.get("ProductInfo") if isinstance(lst, dict) else None)
            for prod in chunk:
                pk = str(prod.get("ProductKey") or "").strip()
                if not pk:
                    continue
                items.append({
                    "product_key": pk,
                    "product_name": str(prod.get("ProductName") or "").strip(),
                    "node_type": str(prod.get("NodeType") or "").strip(),
                    "device_count": _to_int(prod.get("DeviceCount"), 0, 0),
                })
            if progress is not None:
                try:
                    progress(page, total_pages, len(items))
                except Exception:
                    pass
            if page >= total_pages or not chunk:
                break
            page += 1
        return items

    def list_devices(self, instance_id: str, region_id: str, product_key: str,
                     page_size: int = 100,
                     progress: Callable[[int, int, int], None] | None = None) -> list[dict]:
        """分页读取某个产品下的全部设备（QueryDevice），不返回 DeviceSecret。"""
        iid = str(instance_id or "").strip()
        if not iid:
            raise CloudError("请先设置实例 ID")
        pk = str(product_key or "").strip()
        if not pk:
            raise CloudError("ProductKey 不能为空")
        region = str(region_id or "").strip() or "cn-shanghai"
        size = _to_int(page_size, 100, 1, 100)
        items: list[dict] = []
        page = 1
        total_pages = 1
        while page <= total_pages:
            data = self._api_post("QueryDevice", "iot", {
                "IotInstanceId": iid,
                "RegionId": region,
                "ProductKey": pk,
                "PageSize": size,
                "CurrentPage": page,
            })
            total_pages = _to_int(data.get("PageCount"), 1, 1, 5000)
            total = _to_int(data.get("Total"), 0, 0)
            if total and total_pages <= 1:
                total_pages = max(1, (total + size - 1) // size)
            raw = data.get("Data")
            inner = raw if isinstance(raw, dict) else {}
            chunk = _dict_items(inner.get("DeviceInfo"))
            if not chunk and isinstance(raw, list):
                chunk = _dict_items(raw)
            for dev in chunk:
                name = str(dev.get("DeviceName") or "").strip()
                if not name:
                    continue
                items.append({
                    "device": name,
                    "product_key": str(dev.get("ProductKey") or pk).strip(),
                    "status": str(dev.get("DeviceStatus") or "").strip(),
                })
            if progress is not None:
                try:
                    progress(page, total_pages, len(items))
                except Exception:
                    pass
            if page >= total_pages or not chunk:
                break
            page += 1
        return items

    def list_all_devices(self, instance_id: str, region_id: str, progress=None,
                         product_page_size: int = 100,
                         device_page_size: int = 100) -> dict:
        """读取实例下全部产品与设备清单；只保留设备号/产品/在线状态。"""
        products = self.list_products(instance_id, region_id, product_page_size)
        devices: list[dict] = []
        total = len(products)
        for idx, prod in enumerate(products, start=1):
            pk = str(prod.get("product_key") or "").strip()
            pname = str(prod.get("product_name") or "").strip()
            count = _to_int(prod.get("device_count"), 0, 0)
            if pk and count > 0:
                for dev in self.list_devices(instance_id, region_id, pk, device_page_size):
                    dev["product_name"] = pname
                    devices.append(dev)
            if progress is not None:
                try:
                    progress(idx, total, len(devices), pname or pk)
                except Exception:
                    pass
        return {"products": products, "devices": devices}

    def fetch_logs(self, instance_id: str, region_id: str, product_key: str,
                   device: str, start_ts: int, end_ts: int, page_size: int = 50,
                   progress: Callable[[int, int, int], None] | None = None) -> list[dict]:
        """分页拉取 GetCustomerLog，返回全部日志项（列表项不含原始 MessageContent）。"""
        items: list[dict] = []
        page = 1
        total_pages = 1
        while page <= total_pages:
            params = {
                "RegionId": region_id,
                "AcceptLanguage": "zh-CN",
                "IotInstanceId": instance_id,
                "PageNo": page,
                "PageSize": int(page_size),
                "ProductKey": product_key,
                "Status": "",
                "BizCode": "uplink",
                "DeviceName": str(device).strip(),
                "StartTime": str(int(start_ts)),
                "EndTime": str(int(end_ts)),
            }
            data = self._api_post("GetCustomerLog", "iotprivate", params)
            cl = data.get("CustomerLog") or {}
            total_pages = _to_int(cl.get("TotalPage"), total_pages, 1, 5000)
            logs = cl.get("Logs") or {}
            chunk = logs.get("CustomerLogItem") if isinstance(logs, dict) else None
            if isinstance(chunk, dict):
                chunk = [chunk]
            if not chunk:
                break
            items.extend(x for x in chunk if isinstance(x, dict))
            if progress is not None:
                try:
                    progress(page, total_pages, len(items))
                except Exception:
                    pass
            if page >= total_pages:
                break
            page += 1
        return items

    def fetch_message(self, instance_id: str, region_id: str, message_id: str) -> dict:
        """按 MessageId 取完整原始报文（MessageContent 为 Base64）。"""
        params = {
            "RegionId": region_id,
            "AcceptLanguage": "zh-CN",
            "IotInstanceId": instance_id,
            "UniMsgId": str(message_id),
        }
        data = self._api_post("QueryMessageInfo", "iot", params)
        msg = data.get("Message") or {}
        if not isinstance(msg, dict):
            raise CloudError("QueryMessageInfo 返回结构异常")
        return msg

    def close(self) -> None:
        with self._lock:
            self._closing = True
            self._close_cdp()

    def shutdown_browser(self) -> None:
        """退出软件时先加密保存登录 Cookie，再关闭后台无界面 Chrome。"""
        with self._lock:
            self._closing = True
            self._close_browser()

# ---------------------------------------------------------------------------
# 原始报文解析
# ---------------------------------------------------------------------------

def _parse_cloud_layout(raw: bytes, prefix_len: int, allow_e1: bool,
                        fallback_ts: str | None) -> dict:
    """按一种头部布局解析；旧款无通讯模块前缀，PD01 多 3 字节通讯模块标识。"""
    board_off = 1 + prefix_len
    cmd_off = board_off + 7
    if len(raw) < cmd_off + 6:
        raise CloudParseError(f"报文过短（{len(raw)} 字节）")
    full = raw[board_off:cmd_off].hex().upper()
    code = int(full[:2], 16)
    cmd = raw[cmd_off]
    allowed_cmds = (0x31, 0xE1) if allow_e1 else (0x31,)
    if cmd not in allowed_cmds:
        raise CloudParseError(f"非定时采集帧（命令 0x{cmd:02X}）")
    if code not in ep.SENSORS:
        raise CloudParseError(f"未知板类型 0x{code:02X}（完整板号 {full}）")
    payload_len = int(ep.payload_len(full) or 0)
    if payload_len <= 0:
        raise CloudParseError(f"类型 0x{code:02X} 缺少协议 payload 定义")
    if raw[-1] != 0x03:
        raise CloudParseError(f"帧尾不是 0x03（实际 0x{raw[-1]:02X}）")
    module = raw[1:board_off].hex().upper() if prefix_len else ""
    body = raw[cmd_off + 1:-5]
    result = {
        "board_full": full,
        "board_no": full[-4:],
        "board_type": code,
        "cmd": cmd,
        "module": module,
        "raw_hex": raw.hex().upper(),
    }
    # 网关数据流开始/结束标记（DATASTART / DATAEND），不是传感器样本；
    # DATASTART 前可能带 16 字节流元数据，标记位于载荷末尾。
    if body.startswith(b"DATA") or body.endswith(b"DATASTART"):
        marker = body.decode("ascii", "ignore").strip("\x00")
        if marker in ("DATASTART", "DATAEND"):
            return {**result, "records": [], "control": marker}
        if body.endswith(b"DATASTART"):
            return {**result, "records": [], "control": "DATASTART"}

    step = 8 + payload_len
    if body and len(body) % step == 0:
        records: list[dict] = []
        timestamp_ok = True
        for off in range(0, len(body), step):
            chunk = body[off:off + step]
            ts = ep._bcd_time(chunk[:8])
            try:
                dt.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S.%f")
            except Exception:
                timestamp_ok = False
                break
            values = ep.parse_payload(full, chunk[8:8 + payload_len])
            if not isinstance(values, dict):
                raise CloudParseError("协议解析结果不是字典")
            if values.get("错误"):
                raise CloudParseError(str(values["错误"]))
            records.append({
                "ts": ts,
                "fields": values,
                "payload_hex": chunk[8:].hex().upper(),
            })
        if timestamp_ok and records:
            return {**result, "records": records}

    # PD01 加速度网关会把多组 9 字节加速度值批量上报：载荷为
    # 3B 流内偏移（24 位，随数据流递减/回绕）+ N×9B 加速度，没有逐条设备时间；用消息接收时间作为
    # 批次时间，同时间戳的多组读数由数据库按 seq 顺序完整保留。
    if (prefix_len == 3 and cmd == 0x31 and code == 0x05
            and payload_len == 9 and len(body) >= 12
            and (len(body) - 3) % 9 == 0):
        if not fallback_ts:
            raise CloudParseError("网关批量加速度帧缺少接收时间，无法确定采样时间")
        batch_records: list[dict] = []
        for off in range(3, len(body), 9):
            chunk = body[off:off + 9]
            values = ep.parse_payload(full, chunk)
            if not isinstance(values, dict):
                raise CloudParseError("加速度解析结果不是字典")
            if values.get("错误"):
                raise CloudParseError(str(values["错误"]))
            batch_records.append({
                "ts": fallback_ts,
                "fields": values,
                "payload_hex": chunk.hex().upper(),
            })
        return {
            **result,
            "records": batch_records,
            "gateway_batch": True,
            "gateway_addr": int.from_bytes(body[:3], "big"),
        }
    raise CloudParseError(
        f"报文内容与类型 0x{code:02X} 不匹配（命令 0x{cmd:02X}，载荷 {len(body)} 字节）"
    )


def parse_cloud_frame(raw: bytes, fallback_ts: str | None = None) -> dict:
    """解析阿里云下发的定时采集二进制帧。

    支持两种布局：
      旧款：02 + 7B完整主板号 + 命令 + N×(8B设备BCD时间 + payload) + 5B帧尾；
      PD01：02 + 3B通讯模块标识 + 7B完整主板号 + 命令 + 数据 + 5B帧尾。
    PD01 同时兼容 0x31/0xE1 两种数据命令，以及加速度网关的批量 9 字节采样帧
    （批量帧无逐条设备时间，使用消息接收时间 fallback_ts）。
    """
    raw = bytes(raw or b"")
    if len(raw) < 14:
        raise CloudParseError(f"报文过短（{len(raw)} 字节）")
    if raw[0] != 0x02:
        raise CloudParseError(f"报文头不是 0x02（实际 0x{raw[0]:02X}）")
    errors: list[CloudParseError] = []
    for prefix_len, allow_e1 in ((0, False), (3, True)):
        try:
            return _parse_cloud_layout(raw, prefix_len, allow_e1, fallback_ts)
        except CloudParseError as exc:
            errors.append(exc)
    legacy_cmd = raw[8] if len(raw) > 8 else -1
    pd01_cmd = raw[11] if len(raw) > 11 else -1
    if legacy_cmd == 0x31:
        raise errors[0]
    if pd01_cmd in (0x31, 0xE1):
        raise errors[1]
    raise errors[-1]


def _board_hint(raw: bytes) -> tuple[str, str, int, str]:
    """出错时尽量从原始字节提取板号/类型。"""
    raw = bytes(raw or b"")
    if len(raw) >= 8 and raw[0] == 0x02:
        full = raw[1:8].hex().upper()
        try:
            code = int(full[:2], 16)
        except Exception:
            code = 0
        return full, full[-4:], code, raw[8:9].hex().upper()
    return "", "", 0, ""


def _write_raw_archive(raw_dir: Path, entry: dict) -> None:
    """一条云端消息一个 JSON 文件；重复拉取时幂等覆盖/保留。"""
    raw_dir.mkdir(parents=True, exist_ok=True)
    mid = str(entry.get("message_id") or "")
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", mid)[:120]
    if not safe:
        safe = "unknown_" + str(int(time.time() * 1000))
    path = raw_dir / f"{safe}.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(entry, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


_AUDIT_COLUMNS = (
    "message_id", "trace_id", "device_name", "product_key", "topic",
    "generate_time_ms", "generate_time_utc", "message_ts",
    "raw_base64", "raw_hex", "parse_status", "parse_error",
    "board_full", "board_no", "board_type", "sample_count", "inserted_count",
    "parsed_json", "fetched_at",
)


def _ensure_cloud_table(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS aliyun_message (
            message_id TEXT PRIMARY KEY,
            trace_id TEXT,
            device_name TEXT,
            product_key TEXT,
            topic TEXT,
            generate_time_ms INTEGER,
            generate_time_utc TEXT,
            message_ts TEXT,
            raw_base64 TEXT,
            raw_hex TEXT,
            parse_status TEXT NOT NULL,
            parse_error TEXT,
            board_full TEXT,
            board_no TEXT,
            board_type INTEGER,
            sample_count INTEGER DEFAULT 0,
            inserted_count INTEGER DEFAULT 0,
            parsed_json TEXT,
            fetched_at TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_aliyun_msg_dev_time "
                 "ON aliyun_message(device_name, generate_time_ms)")
    conn.commit()


def _existing_message_ids(conn, ids: list[str]) -> set[str]:
    found: set[str] = set()
    for i in range(0, len(ids), 300):
        chunk = ids[i:i + 300]
        q = ",".join("?" * len(chunk))
        for row in conn.execute(f"SELECT message_id FROM aliyun_message WHERE message_id IN ({q})", chunk):
            found.add(str(row[0]))
    return found


def _local_now() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _utc_from_ms(ms: int) -> str:
    if ms <= 0:
        return ""
    try:
        return dt.datetime.fromtimestamp(ms / 1000.0, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def _local_from_ms(ms: int) -> str:
    """毫秒时间戳转本地时间（用于没有设备时间的网关批量帧）。"""
    if ms <= 0:
        return ""
    try:
        return dt.datetime.fromtimestamp(ms / 1000.0).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    except Exception:
        return ""


class AliyunCollector:
    """配置、调度、拉取、解析入库与原始留档的统一控制器。"""

    def __init__(self, app_dir: str | Path, store: pm.ProjectStore | None = None,
                 gateway_factory: Callable[[dict], AliyunGateway] | None = None):
        self.app_dir = Path(app_dir)
        self._store = store
        self._gateway_factory = gateway_factory or (lambda cfg: AliyunGateway(cfg))
        self._lock = threading.RLock()
        self.config = load_config(self.app_dir)
        self._gateway: AliyunGateway | None = None
        self._project_rec: dict | None = None
        self._db_path: Path | None = None
        self._raw_dir: Path | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._worker: threading.Thread | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._next_due: dict[str, float] = {}
        self._inflight: set[str] = set()
        self._running = False
        self._closed = False
        self._events: list[dict] = []
        self._event_seq = 0
        self._progress: dict[str, dict] = {}

    # ---- events/status ----
    def add_event(self, text: str) -> None:
        with self._lock:
            self._event_seq += 1
            self._events.append({
                "seq": self._event_seq,
                "time": _local_now(),
                "text": str(text),
            })
            if len(self._events) > 300:
                self._events = self._events[-200:]

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "config": json.loads(json.dumps(self.config, ensure_ascii=False)),
                "running": self._running,
                "events": list(self._events[-120:]),
                "inflight": sorted(self._inflight),
                "progress": {k: dict(v) for k, v in self._progress.items()},
                "db_path": str(self._db_path or ""),
                "raw_dir": str(self._raw_dir or ""),
            }

    def _set_progress(self, dev_key: str, device: str, percent: float,
                      phase: str, text: str) -> None:
        """更新单台设备的拉取进度（内存态，供 UI 每秒读取）。"""
        if self._closed:
            return
        with self._lock:
            try:
                pct = max(0.0, min(100.0, float(percent)))
            except (TypeError, ValueError):
                pct = 0.0
            self._progress[dev_key] = {
                "key": dev_key,
                "device": str(device or ""),
                "percent": round(pct, 2),
                "phase": str(phase),
                "text": str(text),
            }

    # ---- config ----
    def _reset_gateway_locked(self) -> None:
        gw = self._gateway
        self._gateway = None
        if gw is not None:
            saver = getattr(gw, "save_session_state", None)
            if callable(saver):
                try:
                    saver()
                except Exception:
                    pass
            try:
                gw.close()
            except Exception:
                pass

    def update_config(self, new_config: dict) -> dict:
        with self._lock:
            old = self.config
            cfg = normalize_config(new_config)
            conn_changed = any(old.get(k) != cfg.get(k) for k in _CONNECTION_KEYS)
            self.config = cfg
            save_config(self.app_dir, cfg)
            if conn_changed:
                self._reset_gateway_locked()
            # 新设备立即到期；删除的设备清掉调度状态
            keys = {_device_key(d) for d in cfg["devices"]}
            for k in list(self._next_due):
                if k not in keys:
                    self._next_due.pop(k, None)
            for k in list(self._progress):
                if k not in keys:
                    self._progress.pop(k, None)
            for d in cfg["devices"]:
                self._next_due.setdefault(_device_key(d), time.time())
        return cfg

    def _get_gateway(self) -> AliyunGateway:
        with self._lock:
            if self._closed:
                raise CloudError("采集已停止")
            if self._gateway is None:
                self._gateway = self._gateway_factory(self.config)
            return self._gateway

    def has_saved_session(self) -> bool:
        """是否存在可恢复的阿里云登录态（不代表阿里云服务器仍认可该会话）。"""
        try:
            return has_saved_session(self.config.get("profile_dir") or default_profile_dir())
        except Exception:
            return False

    def _login_profile_dir(self) -> Path:
        return Path(self.config.get("profile_dir") or default_profile_dir())

    def has_saved_login(self) -> bool:
        """是否已在本机加密保存阿里云账号密码。"""
        try:
            return has_saved_login(self._login_profile_dir())
        except Exception:
            return False

    def load_login_credentials(self) -> dict | None:
        try:
            return load_login_credentials(self._login_profile_dir())
        except Exception:
            return None

    def save_login_credentials(self, username: str, password: str,
                               account_type: str = "ram") -> bool:
        try:
            return save_login_credentials(
                self._login_profile_dir(), username, password, account_type)
        except Exception:
            return False

    def clear_login_credentials(self) -> bool:
        try:
            return clear_login_credentials(self._login_profile_dir())
        except Exception:
            return False

    def ensure_project(self, device: str | None = None) -> tuple[Path, Path]:
        """确保阿里云根项目与所有设备子项目存在。

        指定 device 时返回该设备子项目的 (DB 路径, 原始 JSON 目录)；
        不指定时仍返回根项目路径（兼容旧调用），同时保证设备子项目已创建。
        """
        with self._lock:
            store = self._store or pm.ProjectStore(self.app_dir)
            store, rec = ensure_cloud_project(self.app_dir, store)
            self._store = store
            self._project_rec = rec
            try:
                migrate_cloud_to_subprojects(self.app_dir, store, parent=rec)
            except Exception as exc:
                self.add_event(f"旧云数据迁移到设备子项目失败：{exc}")
            root = store.path_of(rec)
            parent_db = root / "数据库" / "振弦库.db"
            parent_raw = root / "数据" / RAW_DIR_NAME
            parent_raw.mkdir(parents=True, exist_ok=True)
            for d in self.config.get("devices") or []:
                name = str(d.get("device") or "").strip()
                if not name:
                    continue
                try:
                    cloud_device_record(self.app_dir, store, rec, name)
                except Exception:
                    pass
            if device:
                drec, _droot, ddb, draw = cloud_device_record(
                    self.app_dir, store, rec, device)
                self._device_rec = drec
                self._db_path = ddb
                self._raw_dir = draw
                return ddb, draw
            self._db_path = parent_db
            self._raw_dir = parent_raw
            return self._db_path, self._raw_dir

    # ---- scheduler ----
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def start(self) -> None:
        with self._lock:
            if self._closed:
                raise CloudError("采集已停止")
            if self._running:
                return
            self.ensure_project()
            if not any(d.get("enabled", True) for d in self.config["devices"]):
                raise CloudError("没有启用的设备，请先添加并勾选启用设备")
            self._stop.clear()
            now = time.time()
            self._next_due = {_device_key(d): now for d in self.config["devices"]
                              if d.get("enabled", True)}
            conc = _to_int(self.config.get("concurrency"), 2, 1, 8)
            self._executor = ThreadPoolExecutor(max_workers=conc, thread_name_prefix="aliyun")
            self._worker = threading.Thread(target=self._sched_loop, name="aliyun-sched", daemon=True)
            self._running = True
            self._worker.start()
        self.add_event("定时采集已启动")

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with self._lock:
            if not self._running and self._worker is None:
                return
            self._running = False
            w = self._worker
            ex = self._executor
            self._worker = None
            self._executor = None
        if w is not None and w.is_alive():
            w.join(timeout=2.0)
        if ex is not None:
            ex.shutdown(wait=False, cancel_futures=True)
        self.add_event("定时采集已停止")

    def _sched_loop(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            due: list[dict] = []
            next_wake = now + 1.0
            with self._lock:
                for d in self.config["devices"]:
                    if not d.get("enabled", True):
                        continue
                    key = _device_key(d)
                    if key in self._inflight:
                        continue
                    nxt = self._next_due.get(key, now)
                    next_wake = min(next_wake, nxt)
                    if nxt <= now:
                        due.append(dict(d))
                for d in due:
                    key = _device_key(d)
                    self._inflight.add(key)
                    self._next_due[key] = now + _to_int(d.get("interval_sec"), 300, 5, 86400)
                ex = self._executor
            for d in due:
                if ex is not None:
                    try:
                        fut = ex.submit(self._run_device_task, d)
                        fut.add_done_callback(
                            lambda _f, k=_device_key(d): self._release_device(k))
                    except RuntimeError:
                        with self._lock:
                            self._inflight.discard(_device_key(d))
            timeout = max(0.1, min(1.0, next_wake - time.time()))
            self._wake.wait(timeout)
            self._wake.clear()

    def _run_device_task(self, dev: dict) -> None:
        key = _device_key(dev)
        try:
            self.poll_device(key)
        except Exception as exc:
            if not self._closed:
                self.add_event(f"{dev.get('device')}: 拉取失败 {exc}")
        finally:
            self._release_device(key)

    def _claim_device(self, key: str) -> bool:
        """按设备占用拉取权；已占用返回 False。用于手动与定时任务互斥。"""
        with self._lock:
            if key in self._inflight:
                return False
            self._inflight.add(key)
            return True

    def _release_device(self, key: str) -> None:
        with self._lock:
            self._inflight.discard(key)

    def trigger_now(self) -> bool:
        """非阻塞立即拉取所有启用设备（即使调度器未启动）。"""
        if self._closed:
            raise CloudError("采集已停止")
        self.ensure_project()
        with self._lock:
            keys = [_device_key(d) for d in self.config["devices"] if d.get("enabled", True)]
            available = [k for k in keys if k not in self._inflight]
        if not keys:
            self.add_event("没有启用的设备，无法拉取")
            return False
        if not available:
            self.add_event("已有拉取任务在运行，已跳过重复手动拉取")
            return False

        def run() -> None:
            for k in keys:
                # 每台设备在真正开始前才占用，避免把可并行拉取的设备提前锁住；
                # 若调度器或另一手动任务已占用，就跳过该设备，避免同设备重复拉取。
                if not self._claim_device(k):
                    self.add_event(f"{k.split('|')[-1]}: 已有拉取任务在运行，跳过手动拉取")
                    continue
                try:
                    self.poll_device(k)
                except Exception as exc:
                    if not self._closed:
                        self.add_event(f"{k.split('|')[-1]}: 手动拉取失败 {exc}")
                finally:
                    self._release_device(k)

        try:
            threading.Thread(target=run, name="aliyun-manual", daemon=True).start()
        except Exception:
            raise
        skipped = [k for k in keys if k not in available]
        if skipped:
            names = "、".join(k.split("|")[-1] for k in skipped)
            self.add_event(f"已有拉取任务在运行，跳过：{names}")
        self.add_event("已提交手动拉取任务")
        return True

    def trigger_device(self, dev_key: str) -> bool:
        """非阻塞立即拉取单台设备（即使调度器未启动）。"""
        if self._closed:
            raise CloudError("采集已停止")
        if self._find_device(dev_key) is None:
            raise CloudError("设备不存在或已删除")
        self.ensure_project()
        if not self._claim_device(dev_key):
            self.add_event(f"{dev_key.split('|')[-1]}: 已有拉取任务在运行，已跳过重复手动拉取")
            return False

        def run() -> None:
            try:
                self.poll_device(dev_key)
            except Exception as exc:
                if not self._closed:
                    self.add_event(f"{dev_key.split('|')[-1]}: 手动拉取失败 {exc}")
            finally:
                self._release_device(dev_key)

        try:
            threading.Thread(target=run, name="aliyun-manual-one", daemon=True).start()
        except Exception:
            self._release_device(dev_key)
            raise
        self.add_event(f"已提交手动拉取任务：{dev_key.split('|')[-1]}")
        return True

    # ---- polling ----
    def _find_device(self, dev_key: str) -> dict | None:
        with self._lock:
            for d in self.config["devices"]:
                if _device_key(d) == dev_key:
                    return d
        return None

    def _update_device_fields(self, key: str, **fields) -> None:
        if self._closed:
            return
        with self._lock:
            for d in self.config["devices"]:
                if _device_key(d) == key:
                    d.update(fields)
                    break
            try:
                save_config(self.app_dir, self.config)
            except Exception:
                pass

    def _build_audit_row(self, mid: str, trace_id: str, device_name: str, product_key: str,
                         topic: str, gen_ms: int, raw_b64: str, raw_hex: str,
                         parse_status: str, parse_error: str, parsed: dict | None,
                         sample_count: int, inserted_count: int, fetched_at: str) -> dict:
        parsed = parsed or {}
        hint_full, hint_short, hint_code, _ = _board_hint(
            bytes.fromhex(raw_hex) if raw_hex and len(raw_hex) % 2 == 0 else b"")
        board_full = parsed.get("board_full") or hint_full
        board_no = parsed.get("board_no") or hint_short
        board_type = parsed.get("board_type") or hint_code
        records = parsed.get("records") or []
        message_ts = records[0]["ts"] if records else ""
        return {
            "message_id": mid,
            "trace_id": str(trace_id or ""),
            "device_name": str(device_name or "").lower(),
            "product_key": str(product_key or ""),
            "topic": str(topic or ""),
            "generate_time_ms": int(gen_ms or 0),
            "generate_time_utc": _utc_from_ms(int(gen_ms or 0)),
            "message_ts": message_ts,
            "raw_base64": raw_b64,
            "raw_hex": raw_hex,
            "parse_status": parse_status,
            "parse_error": str(parse_error or ""),
            "board_full": board_full,
            "board_no": board_no,
            "board_type": int(board_type or 0),
            "sample_count": int(sample_count),
            "inserted_count": int(inserted_count),
            "parsed_json": json.dumps(records, ensure_ascii=False) if parsed else "",
            "fetched_at": fetched_at,
        }

    @staticmethod
    def _insert_audit(conn, row: dict) -> None:
        cols = ",".join(_AUDIT_COLUMNS)
        ph = ",".join("?" * len(_AUDIT_COLUMNS))
        conn.execute(f"INSERT INTO aliyun_message({cols}) VALUES ({ph})",
                     [row.get(c) for c in _AUDIT_COLUMNS])

    def poll_device(self, dev_key: str, gateway: AliyunGateway | None = None) -> dict:
        """拉取一个设备的一轮回溯窗口，返回统计；异常会记录到设备并抛出。"""
        if self._closed:
            raise CloudError("采集已停止")
        dev = self._find_device(dev_key)
        if dev is None:
            raise CloudError("设备不存在或已删除")
        cfg = dict(self.config)
        device = str(dev.get("device") or "").strip()
        product_key = str(dev.get("product_key") or "").strip()
        instance = str(cfg.get("instance_id") or "").strip()
        region = str(cfg.get("region_id") or "cn-shanghai").strip()
        if not instance or not product_key or not device:
            raise CloudError("实例 ID / ProductKey / 设备号 不完整，请先保存配置")
        db_path, raw_dir = self.ensure_project(device)
        gw = gateway or self._get_gateway()
        now = time.time()
        lookback = _to_int(dev.get("lookback_min"), 15, 1, 1440)
        now_ts = int(now)
        full_start_ts = now_ts - lookback * 60
        end_ts = now_ts + 1
        start_ts = full_start_ts
        incremental = False
        last_end_ts = _to_int(dev.get("last_end_ts"), 0, 0)
        last_lookback = _to_int(dev.get("last_lookback_min"), 0, 0, 1440)
        if (last_end_ts > 0 and last_end_ts <= now_ts + 5
                and (last_lookback <= 0 or lookback <= last_lookback)):
            # 增量：从上次成功窗口的 end_ts 往前重叠 2 分钟，避免边界漏消息；
            # 回溯时间改大时自动退回完整窗口，避免漏掉用户要求的更早数据。
            start_ts = max(full_start_ts, last_end_ts - 120)
            if start_ts >= end_ts:
                start_ts = max(full_start_ts, now_ts - 60)
            incremental = True
        fetched = new_ids = skipped_dup = parse_errors = samples_new = control_frames = 0
        error_text = ""
        note_parts: list[str] = []
        conn = None
        touched_boards: set[str] = set()
        try:
            conn = db.connect(str(db_path))
            _ensure_cloud_table(conn)
            self._set_progress(dev_key, device, 0.0, "list", "准备获取日志列表")
            self._update_device_fields(
                dev_key, last_pull=_local_now(), last_error="",
                last_fetched=0, last_added=0,
                last_note=f"正在拉取（{'增量' if incremental else f'回溯 {lookback} 分钟'}，获取日志列表）…")
            if incremental:
                self.add_event(f"{device}: 开始增量拉取（回溯基准 {lookback} 分钟）")
            else:
                self.add_event(f"{device}: 开始拉取（回溯 {lookback} 分钟）")
            last_list_progress = 0.0

            def report_log_list(page: int, pages: int, count: int) -> None:
                nonlocal last_list_progress
                if self._closed:
                    return
                pages = max(1, int(pages or 1))
                page = max(1, min(int(page or 1), pages))
                self._set_progress(
                    dev_key, device, 10.0 * page / pages, "list",
                    f"日志列表 {page}/{pages} 页")
                now_m = time.monotonic()
                if now_m - last_list_progress < 0.5 and page < pages:
                    return
                last_list_progress = now_m
                self._update_device_fields(
                    dev_key, last_pull=_local_now(), last_error="",
                    last_note=f"正在获取日志列表 {page}/{pages}：已获取 {count} 条…")

            logs = gw.fetch_logs(
                instance, region, product_key, device, start_ts, end_ts, 50,
                progress=report_log_list)
            logs = [x for x in logs if isinstance(x, dict)]
            # 只处理本设备日志，防止接口返回旁路设备数据
            filtered = []
            for item in logs:
                dn = str(item.get("DeviceName") or item.get("deviceName") or "").strip()
                if dn and dn.casefold() != device.casefold():
                    continue
                filtered.append(item)
            logs = filtered
            fetched = len(logs)
            total_logs = fetched
            mids: list[str] = []
            for item in logs:
                mid = str(item.get("MessageId") or item.get("messageId") or "").strip()
                if mid and mid not in mids:
                    mids.append(mid)
            existing = _existing_message_ids(conn, mids) if mids else set()
            processed = 0
            last_progress = 0.0

            def report_progress(force: bool = False) -> None:
                nonlocal last_progress
                if self._closed:
                    return
                now_m = time.monotonic()
                if not force and now_m - last_progress < 1.0:
                    return
                last_progress = now_m
                if total_logs <= 0:
                    pct = 100.0
                else:
                    pct = 10.0 + 90.0 * processed / max(1, total_logs)
                self._set_progress(
                    dev_key, device, pct, "fetch",
                    f"已拉取 {processed}/{total_logs} 条")
                extra = f"，控制帧 {control_frames}" if control_frames else ""
                self._update_device_fields(
                    dev_key, last_pull=_local_now(), last_error="",
                    last_fetched=fetched, last_added=samples_new,
                    last_note=(
                        f"正在拉取 {processed}/{total_logs}：新增消息 {new_ids}，"
                        f"样本新增 {samples_new}，跳过重复 {skipped_dup}，"
                        f"解析错误 {parse_errors}{extra}"))

            report_progress(True)
            for item in logs:
                if self._closed:
                    raise CloudError("采集已停止")
                mid = str(item.get("MessageId") or item.get("messageId") or "").strip()
                if not mid:
                    skipped_dup += 1
                    processed += 1
                    report_progress()
                    continue
                if mid in existing:
                    skipped_dup += 1
                    processed += 1
                    report_progress()
                    continue
                existing.add(mid)
                # 列表项不含原始内容；必须按 MessageId 取详情
                detail = gw.fetch_message(instance, region, mid)
                raw_b64 = str(detail.get("MessageContent") or "").strip()
                gen_ms = _to_int(detail.get("GenerateTime") or item.get("GenerateTime"), 0, 0)
                trace_id = str(detail.get("TraceId") or item.get("TraceId") or "")
                topic = str(detail.get("TopicFullName") or item.get("TopicFullName") or "")
                dn = str(detail.get("DeviceName") or item.get("DeviceName") or device).strip()
                fetched_at = _local_now()
                raw = b""
                decode_err = ""
                if raw_b64:
                    try:
                        raw = base64.b64decode(raw_b64, validate=False)
                    except Exception as exc:
                        decode_err = f"MessageContent Base64 解码失败: {exc}"
                else:
                    decode_err = "云端未返回 MessageContent"
                raw_hex = raw.hex().upper()
                archive = {
                    "message_id": mid,
                    "trace_id": trace_id,
                    "device_name": dn,
                    "product_key": product_key,
                    "instance_id": instance,
                    "topic": topic,
                    "generate_time_ms": gen_ms,
                    "generate_time_utc": _utc_from_ms(gen_ms),
                    "message_content_base64": raw_b64,
                    "raw_hex": raw_hex,
                    "fetched_at": fetched_at,
                }
                _write_raw_archive(raw_dir, archive)
                parsed = None
                parse_err = decode_err
                if not parse_err:
                    try:
                        parsed = parse_cloud_frame(
                            raw,
                            fallback_ts=_local_from_ms(gen_ms) or _local_now(),
                        )
                    except Exception as exc:
                        parse_err = f"{type(exc).__name__}: {exc}"
                if parse_err or parsed is None:
                    parse_errors += 1
                    row = self._build_audit_row(
                        mid, trace_id, dn, product_key, topic, gen_ms,
                        raw_b64, raw_hex, "error", parse_err or "解析失败", None,
                        0, 0, fetched_at)
                    try:
                        self._insert_audit(conn, row)
                        conn.commit()
                    except Exception:
                        conn.rollback()
                    processed += 1
                    report_progress()
                    continue
                records = parsed.get("records") or []
                if not records and parsed.get("control"):
                    control_frames += 1
                    row = self._build_audit_row(
                        mid, trace_id, dn, product_key, topic, gen_ms,
                        raw_b64, raw_hex, "control", "", parsed,
                        0, 0, fetched_at)
                    try:
                        self._insert_audit(conn, row)
                        conn.commit()
                    except Exception:
                        conn.rollback()
                    processed += 1
                    report_progress()
                    continue
                board_no = parsed["board_no"]
                full = parsed["board_full"]
                code = int(parsed["board_type"])
                per_board = {
                    board_no: [
                        {"ts": r["ts"], "fields": r["fields"], "note": f"阿里云消息 {mid}"}
                        for r in records
                    ]
                }
                inserted = 0
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    res = db.upsert_records(
                        conn, per_board, src=RAW_SOURCE,
                        fulls={board_no: full}, modules={board_no: full[:6]},
                        kinds={board_no: code}, keep_duplicates=True, commit=False,
                        refresh_stats=False)
                    touched_boards.add(board_no)
                    inserted = int(res.get("new") or 0)
                    samples_new += inserted
                    row = self._build_audit_row(
                        mid, trace_id, dn, product_key, topic, gen_ms,
                        raw_b64, raw_hex, "ok", "", parsed,
                        len(records), inserted, fetched_at)
                    self._insert_audit(conn, row)
                    conn.commit()
                    new_ids += 1
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    raise
                processed += 1
                report_progress()
            note_parts.append(f"拉取 {fetched}，新增消息 {new_ids}，样本新增 {samples_new}，"
                              f"跳过重复 {skipped_dup}，解析错误 {parse_errors}"
                              + (f"，控制帧 {control_frames}" if control_frames else ""))
            self._update_device_fields(
                dev_key, last_pull=_local_now(), last_success=_local_now(),
                last_fetched=fetched, last_added=samples_new, last_error="",
                last_note="；".join(note_parts), last_end_ts=end_ts,
                last_lookback_min=lookback)
            self._set_progress(
                dev_key, device, 100.0, "done",
                f"已完成（新增消息 {new_ids}，样本新增 {samples_new}）")
            self.add_event(f"{device}: {'；'.join(note_parts)}")
            return {"fetched": fetched, "new_messages": new_ids, "samples_new": samples_new,
                    "skipped_dup": skipped_dup, "parse_errors": parse_errors,
                    "control_frames": control_frames}
        except LoginRequired as exc:
            error_text = str(exc)
            if not self._closed:
                self._update_device_fields(dev_key, last_pull=_local_now(), last_error=error_text)
                self._set_progress(dev_key, device, 0.0, "error", "拉取失败：登录失效")
                self.add_event(f"{device}: {error_text}")
            raise
        except Exception as exc:
            error_text = str(exc)
            if not self._closed:
                self._update_device_fields(dev_key, last_pull=_local_now(), last_error=error_text)
                self._set_progress(dev_key, device, 0.0, "error", "拉取失败")
                self.add_event(f"{device}: 拉取异常 {error_text}")
            raise
        finally:
            if conn is not None:
                if touched_boards:
                    try:
                        marks = ",".join("?" * len(touched_boards))
                        ids = [int(r[0]) for r in conn.execute(
                            f"SELECT id FROM board WHERE board_no IN ({marks})",
                            list(touched_boards)).fetchall()]
                        if ids:
                            db._recompute_board_stats(conn, ids)
                            conn.commit()
                    except Exception:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                try:
                    conn.close()
                except Exception:
                    pass

    def check_login(self) -> bool:
        gw = self._get_gateway()
        return gw.check_login()

    def login(self, username: str, password: str, account_type: str = "ram") -> dict:
        gw = self._get_gateway()
        res = gw.login(username, password, account_type=account_type)
        if res.get("ok"):
            self.add_event("阿里云后台登录成功" if not res.get("already") else "阿里云已处于登录状态")
        return res

    def send_login_sms(self) -> dict:
        gw = self._get_gateway()
        res = gw.send_login_sms()
        if res.get("ok"):
            self.add_event("阿里云短信验证码已发送到手机")
        return res

    def verify_login_sms(self, code: str) -> dict:
        gw = self._get_gateway()
        res = gw.verify_login_sms(code)
        if res.get("ok"):
            self.add_event("阿里云短信验证登录成功")
        return res

    def list_all_devices(self, progress=None) -> dict:
        """读取云端实例的全部产品和设备，供设备列表对话框勾选。"""
        gw = self._get_gateway()
        cfg = self.config
        res = gw.list_all_devices(
            str(cfg.get("instance_id") or ""), str(cfg.get("region_id") or "cn-shanghai"),
            progress=progress)
        self.add_event(
            f"读取云端设备列表：{len(res.get('products') or [])} 个产品，"
            f"{len(res.get('devices') or [])} 台设备")
        return res

    def open_login(self) -> dict:
        gw = self._get_gateway()
        return gw.open_login()

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            gw = self._gateway
        if gw is not None:
            # 先通知网关不要重连/重启 Chrome，避免等锁期间正在失败的请求重新拉起后台浏览器
            try:
                gw._closing = True
            except Exception:
                pass
        self.stop()
        gw = self._gateway
        with self._lock:
            self._reset_gateway_locked()
        if gw is not None:
            try:
                gw.shutdown_browser()
            except Exception:
                pass
