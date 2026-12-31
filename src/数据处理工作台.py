"""数据处理工作台 —— 一个窗口里做实时监测、分析、数据库与阿里云采集。

    python src/数据处理工作台.py            # 打开界面
    python src/数据处理工作台.py --demo 数据.csv   # 实时页回放一份 CSV（离线看效果）

三块功能：
  ① 实时监测：读串口（或回放 CSV），5 秒刷新双轴曲线，边收边存 CSV；
  ② 文件解析：拖入 .txt 数据文件 → 概览 + 明细表，一键导出 Excel / 交互 HTML / 分析图；
  ③ 多文件对比：挑几份文件 → 生成对比工作簿（接续检查、偏差曲线、同步相关）。
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import sys
import queue
import threading
import time
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
import tkinter as tk

SRC_DIR = Path(__file__).resolve().parent
# 打包成 exe 后 __file__ 指向 _MEIxxxx 临时目录（退出即删），数据/日志要落到 exe 旁边
APP_DIR = (Path(sys.executable).resolve().parent
           if getattr(sys, "frozen", False) else SRC_DIR.parent)
sys.path.insert(0, str(SRC_DIR))

# 版本号会同时显示在标题栏和底栏，方便一眼看出跑的是不是最新那份 exe
APP_NAME = "数据处理工作台"
APP_VERSION = "v2.13 · 2026-12-31"

# 常用选项（选择框；旧配置里列表外的值也会自动补进候选项并保留）
BAUD_OPTIONS = ["1200", "2400", "4800", "9600", "19200", "38400",
                "57600", "115200", "230400"]
ALIYUN_REGION_CHOICES = [
    ("cn-shanghai", "华东2（上海）"),
    ("cn-hangzhou", "华东1（杭州）"),
    ("cn-beijing", "华北2（北京）"),
    ("cn-shenzhen", "华南1（深圳）"),
    ("cn-qingdao", "华北1（青岛）"),
    ("cn-zhangjiakou", "华北3（张家口）"),
    ("cn-huhehaote", "华北5（呼和浩特）"),
    ("cn-chengdu", "西南1（成都）"),
    ("cn-hongkong", "中国香港"),
    ("ap-southeast-1", "新加坡"),
    ("ap-southeast-2", "澳大利亚（悉尼）"),
    ("ap-northeast-1", "日本（东京）"),
    ("us-west-1", "美国（硅谷）"),
    ("us-east-1", "美国（弗吉尼亚）"),
    ("eu-central-1", "德国（法兰克福）"),
    ("eu-west-1", "英国（伦敦）"),
]


def _region_display(code: str) -> str:
    code = str(code or "").strip() or "cn-shanghai"
    for item_code, label in ALIYUN_REGION_CHOICES:
        if item_code == code:
            return f"{item_code} · {label}"
    return code


def _region_code(text: str) -> str:
    raw = str(text or "").strip()
    if not raw:
        return "cn-shanghai"
    if " · " in raw:
        raw = raw.split(" · ", 1)[0].strip() or raw
    for item_code, label in ALIYUN_REGION_CHOICES:
        if raw == item_code or raw == label or raw.endswith(label):
            return item_code
    return raw


def _set_combo_value(cb: ttk.Combobox, values: list[str], value: object) -> None:
    """给只读 Combobox 填入候选项并选中 value；列表外的值保留在候选项最前面。"""
    opts: list[str] = []
    for item in values:
        s = str(item)
        if s not in opts:
            opts.append(s)
    chosen = str(value if value is not None else "").strip()
    if chosen and chosen not in opts:
        opts.insert(0, chosen)
    cb.configure(values=opts)
    cb.set(chosen)

import pandas as pd  # noqa: E402

import 振弦应变解析 as vz  # noqa: E402
import 采集监控台 as monitor  # noqa: E402
import 多设备整合 as multi  # noqa: E402
import 生成交互图表 as htmlgen  # noqa: E402
import 单文件分析图 as onefile  # noqa: E402
import debug_kit as dk
import e22_proto as ep
import 振弦数据库 as db
import ai_bridge  # noqa: E402
import eventlog  # noqa: E402
import 升级 as upg  # noqa: E402
import 功能测试 as ft  # noqa: E402
import 项目管理 as pm  # noqa: E402
import aliyun_cloud as cloud  # noqa: E402
import utc_bridge as ub  # noqa: E402

EVENT_LOG = eventlog.init(APP_DIR / "事件日志", app_name=APP_NAME, version=APP_VERSION)

# 当前项目目录（v1.40）：默认项目=APP_DIR（兼容旧版数据），
# 新建项目=APP_DIR/项目/<项目名>/；由 App 切换时更新。
PROJECT_DIR = APP_DIR
PROJECT_NAME = pm.DEFAULT_NAME
TEMP_PROJECT_NAME = "临时项目"


def _project_db() -> Path:
    """当前项目的数据库路径（项目目录/数据库/振弦库.db）。"""
    return PROJECT_DIR / "数据库" / "振弦库.db"


def _active_project_root() -> Path:
    """不依赖 App 的 CLI/自检用：读取注册表中的当前项目目录。"""
    try:
        return pm.ProjectStore(APP_DIR).active_path()
    except Exception:
        return APP_DIR

CH_COLORS = {"CH1": "#1F4E78", "CH2": "#C00000", "CH3": "#548235", "CH4": "#BF8F00"}
CH_TEMP = "#A9C6A2"
GENERIC_COLORS = ["#1F4E78", "#C00000", "#548235", "#BF8F00",
                  "#7C3AED", "#0E7490", "#B45309", "#BE185D"]
TYPE_VALUE_FIELDS = {
    0x01: [],
    0x02: ["风压(Pa)"],
    0x03: ["风速(m/s)", "风向(°)"],
    0x04: [],
    0x05: ["X", "Y", "Z"],
    0x06: ["激光(m)"],
    0x07: ["距离(mm)"],
    0x08: [],
    0x09: [],
    0x0A: ["风向(°)", "风速(m/s)"],
    0x0B: ["温度1(℃)", "温度2(℃)", "温度3(℃)"],
    0x0C: ["滚转X(°)", "俯仰Y(°)", "航向Z(°)"],
}
MIN_FREQ = vz.MIN_FREQ
GAP_S = 300
WINDOWS = [("5 分钟", 5), ("30 分钟", 30), ("1 小时", 60), ("3 小时", 180),
           ("12 小时", 720), ("全部", 0)]
BG, CARD, SUB, INK, GRID = "#F5F6F8", "#FFFFFF", "#6B7280", "#1F2937", "#E5E7EB"
UI = ("Microsoft YaHei UI", 9)


def nice_axis(lo: float, hi: float, pad: float = 0.08, ticks: int = 5):
    """返回 (下界, 上界, 步长)，边界与步长都是 1/2/2.5/5×10^k 的整数倍。"""
    if hi <= lo:
        hi = lo + max(abs(lo) * 0.01, 1.0)
    span = (hi - lo) * (1 + 2 * pad)
    exp = math.floor(math.log10(span / ticks)) if span > 0 else 0
    step = 10 ** exp
    for m in (1, 2, 2.5, 5, 10):
        if span / (step * m) <= ticks + 1:
            step *= m
            break
    return math.floor((lo - (hi - lo) * pad) / step) * step, \
        math.ceil((hi + (hi - lo) * pad) / step) * step, step


def pick_step(span_s: float) -> int:
    for s in (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 21600):
        if span_s / s <= 8:
            return s
    return 43200


def series_unit(label: str) -> str:
    """从字段名末尾的括号里取单位，如 '风速(m/s)' → 'm/s'。"""
    s = str(label or "")
    if s.endswith(")") and "(" in s:
        return s[s.rfind("(") + 1:-1].strip()
    return ""


def _series_noise_key(key: str) -> bool:
    return key in ("类型", "时间") or any(w in key for w in ("原始", "字节序", "校验", "错误"))


class App(tk.Tk):
    def __init__(self, demo: str | None = None):
        super().__init__()
        self.title(f"数据处理工作台 {APP_VERSION} —— 实时监测 / 分析 / 数据库")
        self.geometry("1360x840")
        self.minsize(1080, 700)
        self.configure(bg=BG)
        self.demo = demo

        # ---- 项目（v1.40）：左侧项目列表 + 每项目独立数据库/采集数据目录
        self.project_store = pm.ProjectStore(APP_DIR)
        self.projects = self.project_store.projects
        self.var_foot = tk.StringVar(value="就绪")
        self.var_foot_dir = tk.StringVar(value="")
        self.var_project = tk.StringVar(value="")
        self._expanded_projects: set[str] = set()
        # v2.8：启动时若已有旧版云根项目，先把历史数据迁移到设备子项目；
        # 迁移失败则保持旧数据不动，不能导致启动崩溃。
        try:
            has_cloud = bool(cloud.cloud_parent_ids(self.project_store)) or any(
                p.get("name") == cloud.CLOUD_PROJECT_NAME for p in self.project_store.projects)
            if has_cloud:
                if cloud.cloud_migration_needed(APP_DIR, self.project_store):
                    self._migrate_cloud_splash()
                else:
                    cloud.migrate_cloud_to_subprojects(APP_DIR, self.project_store)
                for cid in cloud.cloud_parent_ids(self.project_store):
                    if self.project_store.children(cid):
                        self._expanded_projects.add(cid)
                active = self.project_store.active_project()
                if str(active.get("id") or "") in cloud.cloud_parent_ids(self.project_store):
                    pick = self._preferred_cloud_child(str(active.get("id") or ""))
                    if pick is not None:
                        self.project_store.set_active(pick["id"])
        except Exception:
            pass
        self._set_project_globals(self.project_store.active_project())

        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", font=UI, background=BG)
        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure("TNotebook.Tab", padding=(18, 8), font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=CARD)
        style.configure("TLabel", background=BG, foreground=INK)
        style.configure("Sub.TLabel", background=BG, foreground=SUB)
        style.configure("TButton", padding=(10, 5))
        style.configure("Project.Treeview", background=CARD, fieldbackground=CARD,
                        foreground=INK, font=("Microsoft YaHei UI", 9), rowheight=26,
                        borderwidth=0)
        style.map("Project.Treeview", background=[("selected", "#1F4E78")],
                  foreground=[("selected", "white")])
        try:
            style.layout("Project.Treeview.Item", [
                ("Treeitem.padding", {"sticky": "nswe", "children": [
                    ("Treeitem.image", {"side": "left", "sticky": ""}),
                    ("Treeitem.focus", {"side": "left", "sticky": "", "children": [
                        ("Treeitem.text", {"side": "left", "sticky": ""})]})]})])
        except tk.TclError:
            pass

        bar = tk.Frame(self, bg=BG)
        bar.pack(fill="x", padx=14, pady=(8, 0))
        tk.Label(bar, text="事件日志、AI 接口与程序更新在右上角设置", bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 8)).pack(side="left")
        ttk.Button(bar, text="⚙ 设置", command=self.open_settings).pack(side="right")

        wrap = tk.Frame(self, bg=BG)
        wrap.pack(fill="both", expand=True, padx=10, pady=(6, 4))
        self._build_project_sidebar(wrap)
        nb = ttk.Notebook(wrap)
        nb.pack(side="left", fill="both", expand=True)

        foot = tk.Frame(self, bg=BG)
        foot.pack(fill="x", padx=14, pady=(0, 8))
        tk.Label(foot, text=APP_VERSION, bg=BG, fg="#0B5FA5", font=("Microsoft YaHei UI", 8, "bold")
                 ).pack(side="left", padx=(0, 10))
        tk.Label(foot, textvariable=self.var_foot, bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8)
                 ).pack(side="left")
        tk.Label(foot, textvariable=self.var_foot_dir, bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 8)).pack(side="right")

        self.tab_mon = MonitorTab(nb, self)
        self.tab_analysis = ttk.Frame(nb)
        self.analysis_nb = ttk.Notebook(self.tab_analysis)
        self.analysis_nb.pack(fill="both", expand=True)
        self.tab_parse = ParseTab(self.analysis_nb, self)
        self.tab_cmp = CompareTab(self.analysis_nb, self)
        self.tab_ai = AITab(self.analysis_nb, self)
        self.analysis_nb.add(self.tab_parse, text="文件解析")
        self.analysis_nb.add(self.tab_cmp, text="文件对比")
        self.analysis_nb.add(self.tab_ai, text="AI 分析")
        self.analysis_nb.bind("<<NotebookTabChanged>>", self._on_analysis_tab)
        self.tab_db = DatabaseTab(nb, self)
        self.tab_cloud = CloudTab(nb, self)
        nb.add(self.tab_mon, text="① 实时监测")
        nb.add(self.tab_analysis, text="② 分析")
        nb.add(self.tab_db, text="③ 数据库")
        nb.add(self.tab_cloud, text="④ 阿里云采集")
        nb.bind("<<NotebookTabChanged>>", self._on_tab)
        self.nb = nb
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.log_event("INFO", "app", "app.started",
                       f"数据处理工作台启动 {APP_VERSION}",
                       {"data_dir": str(APP_DIR), "frozen": bool(getattr(sys, "frozen", False)),
                        "python": sys.version.split()[0],
                        "project": PROJECT_NAME, "project_dir": str(PROJECT_DIR)})

    def _set_project_globals(self, rec: dict) -> None:
        """更新当前项目（模块级 PROJECT_DIR 供各页/采集/数据库路径使用）。"""
        global PROJECT_DIR, PROJECT_NAME
        self.current_project = rec
        PROJECT_DIR = self.project_store.path_of(rec)
        PROJECT_NAME = rec["name"]
        try:
            PROJECT_DIR.mkdir(parents=True, exist_ok=True)
            (PROJECT_DIR / "数据库").mkdir(parents=True, exist_ok=True)
            (PROJECT_DIR / "数据").mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        if hasattr(self, "var_foot_dir"):
            self.var_foot_dir.set(f"项目：{PROJECT_NAME}　目录：{PROJECT_DIR}")
        if hasattr(self, "var_project"):
            self.var_project.set(f"{PROJECT_NAME}\n{PROJECT_DIR}")

    def _preferred_cloud_child(self, parent_id: str) -> dict | None:
        """云根项目不直接承载数据时，优先切到配置中第一个启用的设备子项目。"""
        kids = self.project_store.children(parent_id)
        if not kids:
            return None
        try:
            cfg = cloud.load_config(APP_DIR)
            enabled = {str(d.get("device") or "").casefold()
                       for d in cfg.get("devices") or [] if d.get("enabled")}
            for k in kids:
                if str(k.get("name") or "").casefold() in enabled:
                    return k
        except Exception:
            pass
        return kids[0]

    def _migrate_cloud_splash(self) -> None:
        """首次升级 v2.8 时在启动画面里迁移旧云数据，保持界面可重绘并提示等待。"""
        old_title = f"数据处理工作台 {APP_VERSION} —— 实时监测 / 分析 / 数据库"
        self.title("数据处理工作台 — 正在整理阿里云历史数据…")
        box = tk.Frame(self, bg=CARD, highlightbackground=GRID, highlightthickness=1)
        box.place(relx=0.5, rely=0.5, anchor="center", width=620, height=150)
        tk.Label(box, text="正在把旧版阿里云采集整理到设备子项目",
                 bg=CARD, fg=INK, font=("Microsoft YaHei UI", 13, "bold")).pack(pady=(32, 8))
        tk.Label(box, text="历史数据较多时约需半分钟；原始文件不会丢失，完成前请勿关闭窗口。",
                 bg=CARD, fg=SUB, font=("Microsoft YaHei UI", 10)).pack()
        try:
            self.update_idletasks()
            self.update()
        except tk.TclError:
            return
        errors: list[Exception] = []

        def work() -> None:
            try:
                cloud.migrate_cloud_to_subprojects(APP_DIR, self.project_store)
            except Exception as exc:  # 迁移失败时保留旧数据，启动后仍可继续使用
                errors.append(exc)

        th = threading.Thread(target=work, name="cloud-migrate", daemon=True)
        th.start()
        while th.is_alive():
            try:
                self.update()
            except tk.TclError:
                return
            time.sleep(0.03)
        try:
            th.join(timeout=1.0)
        except Exception:
            pass
        try:
            box.destroy()
        except Exception:
            pass
        try:
            self.title(old_title)
        except Exception:
            pass

    def _build_project_sidebar(self, parent: tk.Misc) -> None:
        side = tk.Frame(parent, bg=BG, width=205)
        side.pack(side="left", fill="y", padx=(0, 8))
        side.pack_propagate(False)
        tk.Label(side, text="项目", bg=BG, fg=INK,
                 font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", pady=(2, 2))
        box = tk.Frame(side, bg=CARD, highlightbackground=GRID, highlightthickness=1)
        box.pack(fill="both", expand=True)
        tree_wrap = tk.Frame(box, bg=CARD)
        tree_wrap.pack(fill="both", expand=True, padx=2, pady=2)
        self.project_tree = ttk.Treeview(
            tree_wrap, style="Project.Treeview", show="tree",
            selectmode="browse", height=20)
        ysb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.project_tree.yview)
        self.project_tree.configure(yscrollcommand=ysb.set)
        self.project_tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        tree_wrap.rowconfigure(0, weight=1)
        tree_wrap.columnconfigure(0, weight=1)
        self.project_tree.tag_configure("active", font=("Microsoft YaHei UI", 9, "bold"))
        self.project_tree.tag_configure("kind", foreground="#0B3F6B")
        self.project_tree.tag_configure("archive", foreground="#8A8A8A")
        self.project_tree.bind("<Button-1>", self._project_tree_click)
        self.project_tree.bind("<Button-3>", self._project_tree_menu)
        # 兼容旧名字（部分脚本/冒烟仍引用），实际控件是 Treeview
        self.lb_projects = self.project_tree
        ttk.Button(side, text="＋ 新建项目", command=self.new_project).pack(fill="x", pady=(6, 2))
        ttk.Button(side, text="✎ 重命名项目", command=self.rename_project).pack(fill="x", pady=(0, 2))
        ttk.Button(side, text="打开项目目录", command=self.open_project_dir).pack(fill="x", pady=(0, 4))
        tk.Label(side, textvariable=self.var_project, bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 8), justify="left",
                 wraplength=198).pack(anchor="w", padx=2)
        self._reload_projects()

    @staticmethod
    def _type_node_text(code: int, name: str, count: int) -> str:
        return f"   {code:02X} {name}（{count} 块）"

    def _reload_projects(self) -> None:
        if not hasattr(self, "project_tree"):
            return
        self.project_tree.delete(*self.project_tree.get_children())
        # 当前项目的上级项目保持展开，确保子项目节点可见
        cur = self.project_store.get(self.current_project["id"])
        guard: set[str] = set()
        cloud_parents = cloud.cloud_parent_ids(self.project_store)
        while cur is not None and cur.get("parent_id") and cur["id"] not in guard:
            guard.add(cur["id"])
            # 云根是设备容器，允许用户收起；普通父子项目仍自动展开当前项目的上级。
            if cur.get("parent_id") not in cloud_parents:
                self._expanded_projects.add(cur["parent_id"])
            cur = self.project_store.get(cur["parent_id"])
        tops = [p for p in self.project_store.projects
                if not p.get("parent_id")
                or self.project_store.get(p["parent_id"]) is None]
        for p in tops:
            pid = p["id"]
            iid = f"proj:{pid}"
            expanded = pid in self._expanded_projects
            tags = ("active",) if pid == self.current_project["id"] else ()
            self.project_tree.insert(
                "", "end", iid=iid, text=("- " if expanded else "+ ") + p["name"],
                open=expanded, tags=tags)
            if expanded:
                self._populate_project_types(iid, p)
        self._sync_project_list()

    def _populate_project_types(self, iid: str, rec: dict) -> None:
        """展开项目时加载该项目的实际板类型（按完整主板号解析后统计）。"""
        for ch in self.project_tree.get_children(iid):
            self.project_tree.delete(ch)
        pid = rec["id"]
        db_file = pm.project_db_path(self.project_store.path_of(rec))
        try:
            conn = db.connect(db_file, recompute=False)
            try:
                codes = db.type_list(conn)
                rows = []
                for code in codes:
                    n = len(db.boards(conn, type_code=int(code)))
                    rows.append((int(code), n))
            finally:
                conn.close()
        except Exception:
            rows = []
        try:
            archives = db.list_archives(db_file)
        except Exception:
            archives = []
        children = self.project_store.children(pid)
        if children:
            for child in children:
                cid = child["id"]
                ciid = f"proj:{cid}"
                cexpanded = cid in self._expanded_projects
                ctags = ("active",) if cid == self.current_project["id"] else ()
                self.project_tree.insert(
                    iid, "end", iid=ciid,
                    text=("   - " if cexpanded else "   + ") + child["name"],
                    open=cexpanded, tags=ctags + ("child",))
                if cexpanded:
                    self._populate_project_types(ciid, child)
        if not rows and not archives and not children:
            empty_text = ("   （暂无设备子项目）"
                          if rec.get("kind") == "cloud"
                          or rec.get("name") == cloud.CLOUD_PROJECT_NAME
                          else "   （暂无板数据）")
            self.project_tree.insert(iid, "end", iid=f"empty:{pid}",
                                     text=empty_text, tags=("empty",))
            return
        for code, n in rows:
            label = self._type_node_text(code, db.type_schema(code).name, n)
            self.project_tree.insert(
                iid, "end", iid=f"kind:{pid}:{code}", text=label, tags=("kind",))
        for a in archives:
            name = str(a.get("name") or "")
            if not name:
                continue
            label = str(a.get("label") or name)
            self.project_tree.insert(
                iid, "end", iid=f"archproj:{pid}:{name}",
                text=f"   [归档] {label}（仅导入）", tags=("archive",))

    def _sync_project_list(self, select_iid: str | None = None) -> None:
        if not hasattr(self, "project_tree"):
            return
        active = self.current_project["id"]
        iid = f"proj:{active}"
        for p in self.project_store.projects:
            node = f"proj:{p['id']}"
            if self.project_tree.exists(node):
                tags = ("active",) if p["id"] == active else ()
                self.project_tree.item(node, tags=tags)
        target = select_iid
        if not target:
            sel = self.project_tree.selection()
            target = sel[0] if sel and self.project_tree.exists(sel[0]) else iid
        if self.project_tree.exists(target):
            self.project_tree.selection_set(target)
            self.project_tree.focus(target)
            self.project_tree.see(target)

    def _select_project_row(self, pid: str) -> None:
        if getattr(self, "_project_switching", False):
            return
        rec = self.project_store.get(pid)
        if rec is None:
            return
        if rec["id"] != self.current_project["id"]:
            self.switch_project(rec["id"])

    def _project_tree_click(self, event) -> str:
        iid = self.project_tree.identify_row(event.y)
        if not iid:
            return "break"
        self.project_tree.selection_set(iid)
        self.project_tree.focus(iid)
        if iid.startswith("proj:"):
            pid = iid.split(":", 1)[1]
            rec = self.project_store.get(pid)
            if rec is None:
                return "break"
            if pid in cloud.cloud_parent_ids(self.project_store):
                # 云根项目是设备子项目的容器：点击只展开/收起，不切到空壳根项目。
                if pid in self._expanded_projects:
                    self._expanded_projects.discard(pid)
                else:
                    self._expanded_projects.add(pid)
                self._reload_projects()
                self.project_tree.selection_set(f"proj:{pid}")
                self.project_tree.focus(f"proj:{pid}")
                self.project_tree.see(f"proj:{pid}")
                return "break"
            # 点击项目行：切换为当前项目，并展开/收起其板类型
            if pid in self._expanded_projects:
                self._expanded_projects.discard(pid)
                self._select_project_row(pid)
                self._reload_projects()
            else:
                self._expanded_projects.add(pid)
                self._select_project_row(pid)
                self._reload_projects()
            self.project_tree.selection_set(f"proj:{pid}")
            self.project_tree.focus(f"proj:{pid}")
            self.project_tree.see(f"proj:{pid}")
        elif iid.startswith("kind:"):
            parts = iid.split(":")
            if len(parts) == 3:
                self.open_project_type(parts[1], int(parts[2]))
        elif iid.startswith("archproj:"):
            parts = iid.split(":", 2)
            if len(parts) == 3:
                self.import_project_archive(parts[1], parts[2])
        return "break"

    def open_project_type(self, pid: str, code: int) -> None:
        """侧栏点击板类型：切到对应项目，并让数据库页只显示该类型主板。"""
        rec = self.project_store.get(pid)
        if rec is None:
            return
        self._expanded_projects.add(pid)
        cur = rec
        guard: set[str] = set()
        while cur is not None and cur.get("parent_id") and cur["id"] not in guard:
            guard.add(cur["id"])
            self._expanded_projects.add(cur["parent_id"])
            cur = self.project_store.get(cur["parent_id"])
        if pid != self.current_project["id"]:
            self.switch_project(pid)
        if not self.project_tree.exists(f"kind:{pid}:{code}"):
            self._reload_projects()
        try:
            self.tab_db.set_type(code)
            idx = self.nb.index(self.nb.select())
            if idx != 2:
                self.nb.select(2)
        except Exception:
            pass
        self._sync_project_list(select_iid=f"kind:{pid}:{code}")
        try:
            self.say(f"已打开项目「{rec['name']}」的 {code:02X} {db.type_schema(code).name} 主板")
        except Exception:
            pass

    def import_project_archive(self, pid: str, name: str) -> None:
        """从左侧项目树的归档节点进入导入确认（归档不能直接打开）。"""
        rec = self.project_store.get(pid)
        if rec is None:
            return
        if pid != self.current_project["id"]:
            self.switch_project(pid)
        self._expanded_projects.add(pid)
        cur = rec
        guard: set[str] = set()
        while cur is not None and cur.get("parent_id") and cur["id"] not in guard:
            guard.add(cur["id"])
            self._expanded_projects.add(cur["parent_id"])
            cur = self.project_store.get(cur["parent_id"])
        path = db.archive_dir_for_db(pm.project_db_path(self.project_store.path_of(rec))) / name
        try:
            self.nb.select(2)
        except Exception:
            pass
        try:
            self.tab_db.import_archive(path=str(path))
        except Exception as exc:
            messagebox.showerror("导入归档", str(exc), parent=self)

    def _project_tree_menu(self, event) -> None:
        iid = self.project_tree.identify_row(event.y)
        if not iid:
            return
        self.project_tree.selection_set(iid)
        self.project_tree.focus(iid)
        menu = tk.Menu(self, tearoff=0)
        if iid.startswith("proj:"):
            pid = iid.split(":", 1)[1]
            menu.add_command(label="重命名项目…", command=lambda: self.rename_project(pid))
            menu.add_command(label="打开项目目录", command=self.open_project_dir)
        elif iid.startswith("kind:"):
            parts = iid.split(":")
            if len(parts) == 3:
                menu.add_command(label="打开该板类型",
                                 command=lambda: self.open_project_type(parts[1], int(parts[2])))
        elif iid.startswith("archproj:"):
            parts = iid.split(":", 2)
            if len(parts) == 3:
                menu.add_command(
                    label="导入此归档…",
                    command=lambda p=parts[1], n=parts[2]: self.import_project_archive(p, n))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass

    def _project_selected(self, _event=None) -> None:
        """兼容入口（旧代码/脚本）：切到当前选中的项目节点。"""
        try:
            sel = self.project_tree.selection()
            if sel and sel[0].startswith("proj:"):
                self._select_project_row(sel[0].split(":", 1)[1])
        except Exception:
            pass

    def switch_project(self, pid: str) -> None:
        """切换当前项目：先停采集并落盘，再切换数据库/数据目录并刷新各页。"""
        rec = self.project_store.get(pid)
        if rec is None or rec["id"] == self.current_project["id"]:
            return
        self._project_switching = True
        try:
            if getattr(self.tab_mon, "worker", None) is not None:
                self.tab_mon.stop_worker()
            self.project_store.set_active(pid)
            old = self.current_project
            self._set_project_globals(rec)
            self._reload_projects()
            try:
                self.tab_mon._db_count_cache = None
            except Exception:
                pass
            try:
                self.tab_db.set_project_db(_project_db())
            except Exception:
                pass
            self.say(f"已切换到项目：{PROJECT_NAME}（{PROJECT_DIR}）")
            self.log_event("INFO", "project", "project.switch",
                           f"切换项目：{PROJECT_NAME}",
                           {"from": old.get("name"), "project": PROJECT_NAME,
                            "dir": str(PROJECT_DIR), "database": str(_project_db())})
        finally:
            self._project_switching = False
            self._sync_project_list()

    def new_project(self) -> None:
        name = simpledialog.askstring(
            "新建项目", "输入项目名称：\n（将创建独立目录、数据库和采集数据目录）",
            parent=self)
        if name is None:
            return
        try:
            rec = self.project_store.create(name)
        except Exception as exc:
            messagebox.showwarning("新建项目", str(exc), parent=self)
            return
        self.projects = self.project_store.projects
        self._expanded_projects.add(rec["id"])
        self._reload_projects()
        self.switch_project(rec["id"])
        self.log_event("INFO", "project", "project.create",
                       f"新建项目：{rec['name']}",
                       {"project": rec["name"], "dir": str(self.project_store.path_of(rec))})

    def ensure_temp_project(self) -> dict:
        """取得或创建「临时项目」：实时采集的暂存目标，之后可在数据库页归类。"""
        rec = next((p for p in self.project_store.projects
                    if str(p.get("name") or "").strip().lower() == TEMP_PROJECT_NAME.lower()), None)
        if rec is not None:
            return rec
        rec = self.project_store.create(TEMP_PROJECT_NAME)
        self.projects = self.project_store.projects
        self._expanded_projects.add(rec["id"])
        self._reload_projects()
        self.log_event("INFO", "project", "project.create",
                       f"新建临时项目：{rec['name']}",
                       {"project": rec["name"], "dir": str(self.project_store.path_of(rec)),
                        "purpose": "temporary"})
        return rec

    def rename_project(self, pid: str | None = None) -> None:
        rec = self.project_store.get(pid or self.current_project["id"])
        if rec is None:
            return
        name = simpledialog.askstring(
            "重命名项目", f"输入新的项目名称（原名称：{rec['name']}）：",
            initialvalue=rec["name"], parent=self)
        if name is None:
            return
        try:
            rec = self.project_store.rename(rec["id"], name)
        except Exception as exc:
            messagebox.showwarning("重命名项目", str(exc), parent=self)
            return
        self.projects = self.project_store.projects
        if rec["id"] == self.current_project["id"]:
            self._set_project_globals(rec)
        self._reload_projects()
        self.say(f"项目已重命名为：{rec['name']}")
        self.log_event("INFO", "project", "project.rename",
                       f"重命名项目：{rec['name']}",
                       {"project": rec["name"], "dir": str(self.project_store.path_of(rec))})

    def open_project_dir(self) -> None:
        try:
            PROJECT_DIR.mkdir(parents=True, exist_ok=True)
            os.startfile(str(PROJECT_DIR))
        except Exception as exc:
            messagebox.showerror("打开项目目录", str(exc), parent=self)

    def _on_tab(self, _event=None) -> None:
        try:
            idx = self.nb.index(self.nb.select())
            if idx == 2:
                self.tab_db.refresh()
            elif idx == 1:
                self._on_analysis_tab()
            elif idx == 3:
                self.tab_cloud.on_shown()
        except Exception:
            pass

    def _on_close(self) -> None:
        try:
            self.tab_db.shutdown()
        except Exception:
            pass
        try:
            self.tab_cloud.shutdown()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass

    def _on_analysis_tab(self, _event=None) -> None:
        try:
            sub = self.analysis_nb.index(self.analysis_nb.select())
            if sub == 2:
                self.tab_ai.refresh()
        except Exception:
            pass

    def log_event(self, level: str, category: str, event: str, message: str,
                  detail="", **ctx) -> None:
        """写一条分级事件日志（线程安全；界面订阅后自动刷新）。"""
        try:
            EVENT_LOG.log(level, category, event, message, detail, **ctx)
        except Exception:                       # noqa: BLE001
            pass

    def build_event_context(self) -> dict:
        """导出事件包时一起带上的现场状态（不含 API Key）。"""
        ctx: dict = {
            "app_version": APP_VERSION,
            "data_dir": str(APP_DIR),
            "project": {"name": PROJECT_NAME, "dir": str(PROJECT_DIR),
                        "database": str(_project_db())},
            "event_log_dir": str(EVENT_LOG.log_dir),
        }
        try:
            mon = self.tab_mon
            ctx["serial"] = {
                "port": mon.var_port.get(),
                "baud": mon.var_baud.get(),
                "bytesize": mon.var_dbits.get() if hasattr(mon, "var_dbits") else "",
                "parity": mon.var_parity.get() if hasattr(mon, "var_parity") else "",
                "stopbits": mon.var_stop.get() if hasattr(mon, "var_stop") else "",
                "flow": mon.var_flow.get() if hasattr(mon, "var_flow") else "",
                "state": mon.var_state.get() if hasattr(mon, "var_state") else "",
            }
            ctx["device"] = {
                "code": mon.var_code.get() if hasattr(mon, "var_code") else "",
                "module": mon.var_module.get() if hasattr(mon, "var_module") else "",
                "board": mon.var_board.get() if hasattr(mon, "var_board") else "",
                "name": mon.var_name.get() if hasattr(mon, "var_name") else "",
                "sensor_type": mon.var_sensor_type.get() if hasattr(mon, "var_sensor_type") else "",
            }
            rec = getattr(mon, "rec", None)
            if rec is not None:
                rows = rec.snapshot()
                ctx["receiver"] = {
                    "status": getattr(rec, "status", ""),
                    "bytes_in": getattr(rec, "bytes_in", 0),
                    "frames_ok": getattr(rec, "frames_ok", 0),
                    "bad": getattr(rec, "bad", 0),
                    "resync_bytes": getattr(rec, "resync_bytes", 0),
                    "rec_drop": getattr(rec, "rec_drop", 0),
                    "db_written": getattr(rec, "db_written", 0),
                    "rows": len(rows),
                    "last_row": {k: v for k, v in (rows[-1] if rows else {}).items()
                                 if k != "ts"},
                    "last_ts": (rows[-1]["ts"].isoformat() if rows else ""),
                }
        except Exception as exc:                 # noqa: BLE001
            ctx["state_error"] = f"{type(exc).__name__}: {exc}"
        try:
            cfg_path = APP_DIR / "ai_config.json"
            if cfg_path.exists():
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                ctx["ai_config"] = eventlog.redact(cfg)
        except Exception:                        # noqa: BLE001
            pass
        try:
            conn = db.connect(str(_project_db()))
            try:
                boards = [dict(r) for r in conn.execute(
                    "SELECT board_no, board_type, module, n_rows, first_ts, last_ts "
                    "FROM board ORDER BY n_rows DESC LIMIT 30")]
            finally:
                conn.close()
            ctx["database"] = {"path": str(_project_db()),
                               "boards": boards}
        except Exception:                        # noqa: BLE001
            pass
        return ctx

    def recent_raw_logs(self, limit: int = 3) -> list[Path]:
        out = APP_DIR / "输出"
        try:
            files = sorted(out.glob("收发_*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        except Exception:                        # noqa: BLE001
            files = []
        return files[:limit]

    def select_tab(self, index: int) -> None:
        self.nb.select(index)

    def select_analysis_tab(self, index: int = 0) -> None:
        """切到「② 分析」并选中内部页：0 文件解析 / 1 文件对比 / 2 AI 分析。"""
        self.nb.select(1)
        self.analysis_nb.select(index)
        self._on_tab()

    def refresh_db(self) -> None:
        """实时采集写库后，让数据库页跟着刷新。"""
        try:
            self.tab_db.refresh()
        except Exception:
            pass

    def open_settings(self, page: str | None = None) -> None:
        SettingsDialog(self, APP_DIR / "ai_config.json",
                       on_saved=self._settings_saved, app_dir=APP_DIR,
                       page=page)

    def open_upgrade(self) -> None:
        """兼容旧调用：升级入口已并入设置窗口。"""
        self.open_settings()

    def _settings_saved(self) -> None:
        try:
            self.tab_ai.reload_cfg()
        except Exception:
            pass
        try:
            self.tab_mon._refresh_quick_buttons()
        except Exception:
            pass
        try:
            self.tab_cloud.reload_config()
        except Exception:
            pass
        self.say("设置已保存")

    def say(self, text: str) -> None:
        if hasattr(self, "var_foot"):
            self.var_foot.set(text)


class MonitorTab(ttk.Frame):
    """实时监测页：串口 / 回放 + 双轴曲线。"""

    def __init__(self, master, app: App):
        super().__init__(master, style="TFrame")
        self.app = app
        self.rec = None
        self.worker = None
        self._serial_source = ""      # console / utc / replay（v1.41 共享串口）
        self._serial_transport = ""   # serial / utc_bridge / replay（v1.42）
        self._hover = None
        self._tx_queue: list[bytes] = []
        self._tx_total = 0
        self._tx_done = 0

        self.var_port = tk.StringVar(value="COM4")
        self.var_baud = tk.StringVar(value="38400")
        self.var_win = tk.StringVar(value="30 分钟")
        dcfg = dk.load_display_cfg(APP_DIR / "配置" / "显示参数.json")
        self.var_disp_min = tk.StringVar(value=str(dcfg["win_min"]))
        self.var_disp_max = tk.StringVar(value=str(dcfg["win_max"]))
        self._disp_job: str = ""
        self.var_dev = tk.StringVar(value="")
        self.var_series: dict[str, tk.BooleanVar] = {}
        self._series_defs: list[dict] = []
        self._series_sig = None
        self.var_state = tk.StringVar(value="未开始")
        self.var_meta = tk.StringVar(value="")
        self._follow_sig = None

        bar = tk.Frame(self, bg=CARD, height=52)
        bar.pack(fill="x", pady=(0, 8))
        bar.pack_propagate(False)

        def lab(t):
            return tk.Label(bar, text=t, bg=CARD, fg=SUB, font=UI)

        lab("串口").pack(side="left", padx=(14, 4), pady=12)
        self.cb_port = ttk.Combobox(bar, textvariable=self.var_port, width=10)
        self.cb_port.pack(side="left")
        ttk.Button(bar, text="刷新", width=5, command=self.list_ports).pack(side="left", padx=4)

        lab("波特率").pack(side="left", padx=(10, 4))
        self.cb_baud = ttk.Combobox(bar, textvariable=self.var_baud,
                                    values=BAUD_OPTIONS, width=8)
        self.cb_baud.pack(side="left")

        lab("窗口").pack(side="left", padx=(10, 4))
        self.cb_win = ttk.Combobox(bar, textvariable=self.var_win,
                                   values=[w[0] for w in WINDOWS],
                                   width=9, state="readonly")
        self.cb_win.pack(side="left")
        self.cb_win.bind("<<ComboboxSelected>>", lambda _e: self._on_view_changed())

        lab("最小显示").pack(side="left", padx=(10, 4))
        tk.Spinbox(bar, textvariable=self.var_disp_min, from_=1, to=5760, width=4,
                   bg=CARD, font=UI).pack(side="left")
        lab("最大显示").pack(side="left", padx=(10, 4))
        tk.Spinbox(bar, textvariable=self.var_disp_max, from_=1, to=5760, width=4,
                   bg=CARD, font=UI).pack(side="left")
        for _v in (self.var_disp_min, self.var_disp_max):
            _v.trace_add("write", self._on_disp_changed)

        lab("设备").pack(side="left", padx=(10, 4))
        self.cb_dev = ttk.Combobox(bar, textvariable=self.var_dev, width=13, state="readonly")
        self.cb_dev.pack(side="left")
        self.cb_dev.bind("<<ComboboxSelected>>", lambda _e: self._on_view_changed())

        self.var_db = tk.BooleanVar(value=True)
        tk.Checkbutton(bar, text="写入数据库", variable=self.var_db, bg=CARD, fg="#1F4E78",
                       activebackground=CARD, selectcolor=CARD, font=UI).pack(side="left", padx=(10, 2))

        self.btn = tk.Button(bar, text="开始采集", command=self.toggle, width=10,
                             bg="#1F4E78", fg="white", relief="flat",
                             font=("Microsoft YaHei UI", 9, "bold"))
        self.btn.pack(side="right", padx=(6, 14))
        ttk.Button(bar, text="回放 CSV", command=self.replay).pack(side="right")
        self.dot = tk.Label(bar, text="●", bg=CARD, fg="#9CA3AF",
                            font=("Microsoft YaHei UI", 12))
        self.dot.pack(side="right", padx=(0, 4))
        tk.Label(bar, textvariable=self.var_state, bg=CARD, fg=SUB, font=UI
                 ).pack(side="right", padx=(0, 6))

        self.series_frame = tk.Frame(self, bg=CARD)
        self.series_frame.pack(fill="x", pady=(0, 8))

        self._build_kpi()

        # v1.45：曲线图与右侧操作面板并排；收发栏独立在下方，可上下拖动扩大视图
        self.body_paned = ttk.Panedwindow(self, orient="vertical")
        self.body_paned.pack(fill="both", expand=True)
        self.work = tk.Frame(self.body_paned, bg=BG)
        self.chart_holder = tk.Frame(self.work, bg=CARD)
        self.chart_holder.pack(side="left", fill="both", expand=True)
        self.canvas = tk.Canvas(self.chart_holder, bg=CARD, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Motion>", self.on_move)
        self.canvas.bind("<Leave>", lambda e: self.redraw())
        self.bottom = tk.Frame(self.body_paned, bg=CARD)
        self.body_paned.add(self.work, weight=5)
        self.body_paned.add(self.bottom, weight=4)

        self._build_tools()

        tk.Label(self, textvariable=self.var_meta, bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 8)).pack(fill="x", pady=(6, 0))

        self.list_ports()
        self.after(600, self.refresh)
        self.after(500, self._auto_follow_tick)

    # ---------- 顶部信息卡（v1.22）：把「当前在看的这台设备」讲清楚
    def _build_kpi(self) -> None:
        strip = tk.Frame(self, bg=BG)
        strip.pack(fill="x", pady=(0, 8))
        self.kpi: dict[str, tk.StringVar] = {}
        self.kpi_sub: dict[str, tk.StringVar] = {}
        self.kpi_title: dict[str, tk.Label] = {}
        cards = [("dev", "接收设备", "类型"),
                 ("board", "设备编码", "通讯号 / 库内记录"),
                 ("data", "本次数据", "最新 / 间隔"),
                 ("frame", "收包", "重同步 / 字节"),
                 ("chan", "四通道（窗口首→末）", "CH1 ~ CH4")]
        for i, (key, title, sub) in enumerate(cards):
            card = tk.Frame(strip, bg=CARD)
            card.pack(side="left", fill="both", expand=True, padx=(0 if i == 0 else 6, 0))
            tl = tk.Label(card, text=title, bg=CARD, fg=SUB,
                          font=("Microsoft YaHei UI", 8))
            tl.pack(anchor="w", padx=10, pady=(6, 0))
            self.kpi_title[key] = tl
            v = tk.StringVar(value="—")
            self.kpi[key] = v
            tk.Label(card, textvariable=v, bg=CARD, fg=INK,
                     font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w", padx=10)
            sv = tk.StringVar(value=sub)
            self.kpi_sub[key] = sv
            tk.Label(card, textvariable=sv, bg=CARD, fg=SUB,
                     font=("Microsoft YaHei UI", 8)).pack(anchor="w", padx=10, pady=(0, 6))

    def _board_meta(self) -> tuple[str, str, str]:
        """(设备名, 类型名, 完整板号)；板号还没填时都返回空串。"""
        try:
            raw = self.board_bytes()
        except Exception:                       # noqa: BLE001
            raw = b""
        if len(raw) < 7:
            return "", "", ""
        full = ep.board_hex(raw)
        code, name = ep.type_of(full)
        dev = f"{raw[5]:02X}{raw[6]:02X}"
        return dev, f"{name} (0x{code:02X})", full

    @staticmethod
    def _device_key(rec: dict) -> str:
        """设备分组键：有完整 7 字节板号就用它（不同板型同尾号也能分开），否则退回短号。"""
        full = (rec.get("dev_full") or "").strip().upper()
        if len(full) == 14:
            return full
        code = rec.get("type_code")
        dev = str(rec.get("dev") or "").strip().upper()
        if code is not None:
            try:
                return f"{int(code):02X}-{dev}"
            except (TypeError, ValueError):
                pass
        return dev

    def _db_count(self, dev: str) -> int:
        """库内这台设备的条数（缓存 30 秒，别每 5 秒查一次库）。"""
        now = time.time()
        cache = getattr(self, "_db_count_cache", None)
        if cache and cache[0] == dev and now - cache[1] < 30:
            return cache[2]
        n = 0
        key = (dev or "").strip().upper()
        full = key if len(key) == 14 else ""
        try:
            conn = db.connect(str(_project_db()))
            row = conn.execute(
                "SELECT COALESCE(SUM(n_rows),0) FROM board WHERE board_no=? OR board_full=?",
                (key, full)).fetchone()
            n = int(row[0]) if row else 0
            conn.close()
        except Exception:                       # noqa: BLE001
            n = 0
        self._db_count_cache = (dev, now, n)
        return n

    def _rx_meta(self) -> dict:
        """当前接收/选中的设备信息（来自收到的帧，不看下方发送目标）。"""
        rows = self.rows() if self.rec else []
        if not rows and self.rec:
            rows = self.rec.snapshot()
        if not rows:
            return {}
        last = rows[-1]
        full = (last.get("dev_full") or "").strip().upper()
        short = (last.get("dev") or "").strip().upper().replace("0X", "")
        if len(full) != 14 and short:
            try:
                conn = db.connect(str(_project_db()))
                try:
                    full = (db.board_full_id(conn, short) or "").strip().upper()
                finally:
                    conn.close()
            except Exception:                   # noqa: BLE001
                full = ""
        if len(full) == 14:
            short = short or full[10:]
        code = last.get("type_code")
        if code is None and len(full) == 14:
            try:
                code = int(full[:2], 16)
            except ValueError:
                code = None
        tname = str(last.get("type_name") or "").strip()
        if not tname and len(full) == 14:
            try:
                _, tname = ep.type_of(full)
            except Exception:                   # noqa: BLE001
                tname = ""
        mod = (last.get("mod") or "").strip().upper()
        if not mod and (full or short):
            try:
                conn = db.connect(str(_project_db()))
                try:
                    row = conn.execute(
                        "SELECT module FROM board WHERE board_full=? OR board_no=? LIMIT 1",
                        (full, short)).fetchone()
                finally:
                    conn.close()
                if row and row[0]:
                    mod = str(row[0]).replace(" ", "").upper()
            except Exception:                   # noqa: BLE001
                pass
        if len(mod) == 6:
            mod = " ".join(mod[i:i + 2] for i in range(0, 6, 2))
        return {"full": full, "short": short, "mod": mod,
                "type_code": code, "type_name": tname, "record": last}

    def _copy_rx_target(self) -> None:
        """用户主动点「取当前」时，才把上方接收设备填入下方发送目标。"""
        rx = self._rx_meta()
        if not rx or not rx.get("full"):
            messagebox.showinfo("发送目标", "当前还没有收到设备数据")
            return
        self.var_code.set(rx["full"])
        self.var_sensor_type.set("自动识别")
        self.var_module.set(rx.get("mod") or "")
        self._fill_module()
        self.log("info", f"发送目标已取当前接收设备：{rx.get('short', '')}　"
                         f"通讯号 {self.var_module.get()}")

    def _update_kpi(self) -> None:
        if not hasattr(self, "kpi"):
            return
        rows = self.rows() if self.rec else []
        rx = self._rx_meta() if rows else {}
        dev = rx.get("short", "")
        full = rx.get("full", "")
        tname = rx.get("type_name", "")
        code = rx.get("type_code")
        type_short = tname or ""
        self.kpi["dev"].set(f"{dev}  {type_short}" if dev else "未设置")
        type_line = tname or "—"
        if code is not None:
            try:
                type_line = f"{type_line} (0x{int(code):02X})"
            except (TypeError, ValueError):
                pass
        self.kpi_sub["dev"].set(f"类型 {type_line}")
        mod = rx.get("mod") or "—"
        self.kpi["board"].set(full or "—")
        self.kpi_sub["board"].set(
            f"通讯号 {mod}" + (f"　库内 {self._db_count(full or dev):,} 条"
                              if (full or dev) else "　库内 —"))
        if not rows:
            self.kpi["data"].set("0 条")
            self.kpi_sub["data"].set("等待数据…")
            self.kpi["frame"].set("—")
            self.kpi_sub["frame"].set("未开始")
            self.kpi["chan"].set("—")
            return

        last = rows[-1]
        gaps = [(rows[i]["ts"] - rows[i - 1]["ts"]).total_seconds()
                for i in range(1, len(rows))]
        med = f"{sorted(gaps)[len(gaps) // 2]:.1f} 秒" if gaps else "—"
        self.kpi["data"].set(f"{len(rows):,} 条")
        self.kpi_sub["data"].set(f"最新 {last['ts']:%m-%d %H:%M:%S}　间隔 {med}")

        rec = self.rec
        frames = len(rows) if getattr(rec, "replay", False) else rec.frames_ok
        self.kpi["frame"].set(f"{frames:,} 帧")
        self.kpi_sub["frame"].set(
            f"坏 {rec.bad}　重同步 {rec.resync_bytes} 字节　收 {rec.bytes_in:,} 字节")

        last_code = rows[-1].get("type_code")
        strain_like = last_code in ep.STRAIN_TYPES or any(
            any(v is not None for v in (r.get("f") or [])) for r in rows)
        if not strain_like:
            self.kpi_title["chan"].configure(text="曲线参数（窗口首→末）")
            vals = last.get("values") or {}
            defs = [d for d in getattr(self, "_series_defs", [])
                    if d.get("field") == "values"]
            chosen = [d for d in defs
                      if self.var_series.get(d["id"]) is None
                      or self.var_series[d["id"]].get()]
            keys = [d["key"] for d in (chosen or defs)]
            if not keys:
                keys = [k for k in vals if not _series_noise_key(k)]
            items = []
            for k in keys[:3]:
                v = vals.get(k)
                if v is None:
                    continue
                items.append(f"{k} {v:g}" if isinstance(v, (int, float)) and not isinstance(v, bool)
                             else f"{k} {v}")
            self.kpi["chan"].set("  ".join(items[:3]) if items else "—")
            self.kpi_sub["chan"].set(str(last.get("type_name") or "非振弦传感器"))
            return
        self.kpi_title["chan"].configure(text="四通道（窗口首→末）")
        parts = []
        for k, ch in enumerate(CH_COLORS):
            first = next((r["f"][k] for r in rows if len(r.get("f") or []) > k), None)
            cur = next((r["f"][k] for r in reversed(rows)
                        if len(r.get("f") or []) > k), None)
            if cur is None:
                parts.append(f"{ch} —")
            else:
                d = (cur - first) if first is not None else 0
                parts.append(f"{ch} {cur:,.0f}({d:+.0f})")
        self.kpi["chan"].set("   ".join(parts))
        temps = []
        for k in range(4):
            cur = next((r["t"][k] for r in reversed(rows)
                        if len(r.get("t") or []) > k), None)
            temps.append("—" if cur is None else f"{cur:g}")
        self.kpi_sub["chan"].set("温度 " + " / ".join(temps) + " ℃")

    # ---------- 收发工具（串口调试那套）
    def _build_tools(self) -> None:
        """v1.45：左侧曲线 + 右侧操作面板；下方收发栏可上下拖动扩大。"""
        self.var_dbits = tk.StringVar(value="8")
        self.var_parity = tk.StringVar(value="None")
        self.var_stop = tk.StringVar(value="1")
        self.var_flow = tk.StringVar(value="None")
        self.var_hex = tk.BooleanVar(value=True)       # HEX 发送
        self.var_shown = tk.BooleanVar(value=True)     # 显示收发栏
        self.var_timer = tk.BooleanVar(value=False)    # 定时发送
        self.var_interval = tk.StringVar(value="1000")
        self._timer_job = None

        # ---- 调试台（v1.16）：快捷指令 / 自动应答 / 文本标记 / 变量
        cfg_dir = APP_DIR / "配置"
        self.f_snip = cfg_dir / "快捷指令.json"
        self.f_rules = cfg_dir / "自动应答.json"
        self.f_marks = cfg_dir / "文本标记.json"
        self.snippets = dk.load_snippets(self.f_snip)
        self.rules = dk.load_rules(self.f_rules)
        self.marks = dk.load_marks(self.f_marks)
        self.auto = dk.AutoReply(self.rules, cooldown=1.0)
        self.ctx: dict = {}
        self.var_autolog = tk.BooleanVar(value=True)
        self._auto_log = None
        self._console = None

        # ---- 曲线图右侧：可滚动的操作面板（发送目标 / 快捷按钮 / 指令 / 手动发送）
        panel_wrap = tk.Frame(self.work, bg=CARD, width=416)
        panel_wrap.pack(side="right", fill="y", padx=(8, 0))
        panel_wrap.pack_propagate(False)
        panel_canvas = tk.Canvas(panel_wrap, bg=CARD, highlightthickness=0, width=398)
        psb = ttk.Scrollbar(panel_wrap, orient="vertical", command=panel_canvas.yview)
        panel_canvas.configure(yscrollcommand=psb.set)
        psb.pack(side="right", fill="y")
        panel_canvas.pack(side="left", fill="both", expand=True)
        panel = tk.Frame(panel_canvas, bg=CARD)
        pwin = panel_canvas.create_window((0, 0), window=panel, anchor="nw")
        panel.bind("<Configure>", lambda _e: panel_canvas.configure(scrollregion=panel_canvas.bbox("all")))
        panel_canvas.bind("<Configure>", lambda e: panel_canvas.itemconfigure(pwin, width=e.width))
        self.ops_panel = panel
        self.ops_canvas = panel_canvas
        inner = tk.Frame(panel, bg=CARD)
        inner.pack(fill="both", expand=True, padx=8, pady=8)

        head = tk.Frame(inner, bg=CARD)
        head.pack(fill="x")
        tk.Label(head, text="操作面板", bg=CARD, fg=INK,
                 font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
        tk.Checkbutton(head, text="显示收发栏", variable=self.var_shown, bg=CARD, fg=SUB,
                       activebackground=CARD, selectcolor=CARD, font=UI,
                       command=self._toggle_log).pack(side="right")

        # 发送目标（与上方接收设备分开，不会随串口数据自动改写）
        r1 = tk.Frame(inner, bg=CARD)
        r1.pack(fill="x", pady=(6, 4))
        tk.Label(r1, text="设备编码", bg=CARD, fg=SUB, font=UI).pack(side="left", padx=(0, 4))
        self.var_code = tk.StringVar(value="")
        ent_code = ttk.Entry(r1, textvariable=self.var_code, width=16, font=("Consolas", 9))
        ent_code.pack(side="left")
        ent_code.bind("<KeyRelease>", lambda _e: self._code_changed())
        ent_code.bind("<FocusOut>", lambda _e: self._code_changed())
        tk.Label(r1, text="通讯号", bg=CARD, fg=SUB, font=UI).pack(side="left", padx=(8, 4))
        self.var_module = tk.StringVar(value="")
        ttk.Entry(r1, textvariable=self.var_module, width=11,
                  font=("Consolas", 9)).pack(side="left")

        r2 = tk.Frame(inner, bg=CARD)
        r2.pack(fill="x", pady=(0, 4))
        tk.Label(r2, text="主板号", bg=CARD, fg=SUB, font=UI).pack(side="left", padx=(0, 4))
        self.var_board = tk.StringVar(value="")
        tk.Label(r2, textvariable=self.var_board, bg=CARD, fg=INK,
                 font=("Consolas", 9)).pack(side="left")
        tk.Label(r2, text="名称", bg=CARD, fg=SUB, font=UI).pack(side="left", padx=(8, 4))
        self.var_name = tk.StringVar(value="")
        tk.Label(r2, textvariable=self.var_name, bg=CARD, fg="#166534",
                 font=("Consolas", 10, "bold"), width=5, anchor="w").pack(side="left")
        tk.Label(r2, text="类型", bg=CARD, fg=SUB, font=UI).pack(side="left", padx=(6, 4))
        self.var_sensor_type = tk.StringVar(value="自动识别")
        self.var_broadcast = tk.BooleanVar(value=False)
        self.cb_sensor = ttk.Combobox(r2, textvariable=self.var_sensor_type,
                                      values=ep.sensor_choices(), width=11, state="readonly")
        self.cb_sensor.pack(side="left")
        self.cb_sensor.bind("<<ComboboxSelected>>", lambda _e: self._sensor_type_changed())

        # 快捷按钮区（v1.34）：按 配置\主页快捷按钮.json 渲染，可再 ⚙ 设置里增删
        self._quick_btns_frame = tk.Frame(inner, bg=CARD)
        self._quick_btns_frame.pack(fill="x", pady=(2, 2))
        self._quick_btns: list[tk.Button] = []
        self._refresh_quick_buttons()

        # 功能测试 / 定时采集 / 取当前
        act = tk.Frame(inner, bg=CARD)
        act.pack(fill="x", pady=(2, 4))
        tk.Button(act, text="功能测试…", command=self.open_func_test, width=9,
                  bg="#0E7490", fg="white", relief="flat",
                  font=("Microsoft YaHei UI", 9, "bold")).pack(side="left", padx=(0, 4))
        tk.Button(act, text="定时采集…", command=self.open_timer, width=10,
                  bg="#7C3AED", fg="white", relief="flat",
                  font=("Microsoft YaHei UI", 9, "bold")).pack(side="left", padx=(0, 4))
        tk.Button(act, text="取当前", command=self._copy_rx_target, width=6,
                  relief="flat", bg="#EEF2FF", fg="#1E3A8A",
                  font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")

        tk.Label(inner, text="指令下发", bg=CARD, fg="#1E3A8A",
                 font=("Microsoft YaHei UI", 9, "bold")).pack(anchor="w", pady=(6, 2))
        cmdrow = tk.Frame(inner, bg=CARD)
        cmdrow.pack(fill="x", pady=(0, 4))
        tk.Label(cmdrow, text="指令", bg=CARD, fg=SUB, font=UI).pack(side="left", padx=(0, 4))
        self.var_home_cmd = tk.StringVar(value="")
        self.cb_home_cmd = ttk.Combobox(cmdrow, textvariable=self.var_home_cmd,
                                        state="readonly", width=18)
        self.cb_home_cmd.pack(side="left")
        self.cb_home_cmd.bind("<<ComboboxSelected>>", lambda _e: self._home_cmd_picked())
        tk.Label(cmdrow, text="参数(HEX)", bg=CARD, fg=SUB, font=UI).pack(side="left", padx=(8, 4))
        self.var_home_param = tk.StringVar(value="")
        self.ent_home_param = ttk.Entry(cmdrow, textvariable=self.var_home_param,
                                        width=10, font=("Consolas", 9))
        self.ent_home_param.pack(side="left", fill="x", expand=True)
        self.ent_home_param.bind("<KeyRelease>", lambda _e: self._home_cmd_hint())
        self.ent_home_param.bind("<Return>", lambda _e: self.send_command())

        act2 = tk.Frame(inner, bg=CARD)
        act2.pack(fill="x", pady=(0, 4))
        tk.Button(act2, text="发送指令", command=self.send_command, width=9,
                  bg="#1F4E78", fg="white", relief="flat",
                  font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
        tk.Checkbutton(act2, text="广播", variable=self.var_broadcast,
                       bg=CARD, fg="#B45309", activebackground=CARD,
                       selectcolor=CARD,
                       command=self._home_broadcast_changed).pack(side="left", padx=(8, 0))
        self.var_home_cmd_hint = tk.StringVar(value="")
        tk.Label(inner, textvariable=self.var_home_cmd_hint, bg=CARD, fg=SUB,
                 font=("Microsoft YaHei UI", 8), anchor="w", justify="left",
                 wraplength=372).pack(fill="x", pady=(0, 4))

        tk.Label(inner, text="手动发送", bg=CARD, fg="#1E3A8A",
                 font=("Microsoft YaHei UI", 9, "bold")).pack(anchor="w", pady=(4, 2))
        srow = tk.Frame(inner, bg=CARD)
        srow.pack(fill="x", pady=(0, 4))
        tk.Label(srow, text="发送", bg=CARD, fg=SUB, font=UI).pack(side="left", padx=(0, 4))
        self.var_send = tk.StringVar(value="")
        self.ent_send = ttk.Entry(srow, textvariable=self.var_send, font=("Consolas", 9))
        self.ent_send.pack(side="left", fill="x", expand=True)
        self.ent_send.bind("<Return>", lambda _e: self.send_now())
        self.btn_send = tk.Button(srow, text="发送", command=self.send_now, width=6,
                                  bg="#1F4E78", fg="white", relief="flat",
                                  font=("Microsoft YaHei UI", 9, "bold"))
        self.btn_send.pack(side="left", padx=(6, 4))
        tk.Checkbutton(srow, text="HEX 发送", variable=self.var_hex, bg=CARD, fg=INK,
                       activebackground=CARD, selectcolor=CARD, font=UI).pack(side="left")

        # ---- 底部收发栏：串口参数 / 日志操作按钮 / 加大的收发视图
        tb1 = tk.Frame(self.bottom, bg=CARD)
        tb1.pack(fill="x", padx=10, pady=(6, 2))

        def lab(t, pad=(0, 4)):
            tk.Label(tb1, text=t, bg=CARD, fg=SUB, font=UI).pack(side="left", padx=pad)

        lab("数据位", (4, 4))
        ttk.Combobox(tb1, textvariable=self.var_dbits, values=["5", "6", "7", "8"],
                     width=3, state="readonly").pack(side="left")
        lab("校验", (10, 4))
        ttk.Combobox(tb1, textvariable=self.var_parity,
                     values=["None", "Even", "Odd", "Mark", "Space"],
                     width=6, state="readonly").pack(side="left")
        lab("停止位", (10, 4))
        ttk.Combobox(tb1, textvariable=self.var_stop, values=["1", "1.5", "2"],
                     width=4, state="readonly").pack(side="left")
        lab("流控", (10, 4))
        ttk.Combobox(tb1, textvariable=self.var_flow, values=["None", "RTS/CTS", "XON/XOFF"],
                     width=8, state="readonly").pack(side="left")
        tk.Checkbutton(tb1, text="定时发送", variable=self.var_timer, bg=CARD, fg=INK,
                       activebackground=CARD, selectcolor=CARD, font=UI,
                       command=self.toggle_timer).pack(side="left", padx=(12, 2))
        ttk.Entry(tb1, textvariable=self.var_interval, width=6).pack(side="left")
        tk.Label(tb1, text="ms/次", bg=CARD, fg=SUB, font=UI).pack(side="left", padx=(2, 4))

        tb2 = tk.Frame(self.bottom, bg=CARD)
        tb2.pack(fill="x", padx=10, pady=(0, 4))
        tk.Label(tb2, text="收发栏", bg=CARD, fg=INK,
                 font=("Microsoft YaHei UI", 9, "bold")).pack(side="left", padx=(4, 8))
        ttk.Button(tb2, text="清空", width=5, command=self.clear_log).pack(side="left")
        ttk.Button(tb2, text="保存日志…", command=self.save_log).pack(side="left", padx=(6, 0))
        ttk.Button(tb2, text="诊断", width=6, command=self.diagnose).pack(side="left", padx=(6, 0))
        tk.Button(tb2, text="串口调试台…", command=self.open_console, relief="flat",
                  bg="#EEF2FF", fg="#1E3A8A", font=("Microsoft YaHei UI", 9, "bold"),
                  padx=8).pack(side="left", padx=(6, 0))
        tk.Checkbutton(tb2, text="自动落盘", variable=self.var_autolog, bg=CARD, fg=SUB,
                       activebackground=CARD, selectcolor=CARD, font=UI
                       ).pack(side="left", padx=(8, 0))

        self.log_frame = tk.Frame(self.bottom, bg=CARD)
        self.log_frame.pack(fill="both", expand=True, padx=10, pady=(0, 8))
        self.log_text = tk.Text(self.log_frame, height=11, wrap="none",
                                font=("Consolas", 9), bg="#0F172A", fg="#D1D5DB",
                                insertbackground="#D1D5DB", relief="flat")
        ys = ttk.Scrollbar(self.log_frame, orient="vertical", command=self.log_text.yview)
        xs = ttk.Scrollbar(self.log_frame, orient="horizontal", command=self.log_text.xview)
        self.log_text.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        ys.pack(side="right", fill="y")
        xs.pack(side="bottom", fill="x")
        self.log_text.pack(side="left", fill="both", expand=True)
        self.log_text.tag_configure("TX", foreground="#7DD3FC")
        self.log_text.tag_configure("RX", foreground="#D1D5DB")
        self.log_text.tag_configure("REPLY", foreground="#FDE68A")
        self.log_text.tag_configure("TIME", foreground="#6B7280")
        self.log("info", "收发窗口：勾「HEX 发送」按十六进制发（空格/逗号都行），"
                        "不勾则按文本发。先点右上「开始采集」打开串口。")
        self._home_refresh_cmd()

    # ---------- 收发：日志 / 发送 / 定时发送
    def log(self, kind: str, text: str) -> None:
        """往收发窗口写一行；kind = RX / TX / info。命中「文本标记」就整行变色。"""
        stamp = dt.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        tag = {"RX": "RX", "TX": "TX", "reply": "REPLY"}.get(kind, "TIME")
        label = {"RX": "RX", "TX": "TX", "reply": "回答"}.get(kind, "--")
        hit, color = dk.mark_line(text, self.marks)
        if hit:
            tag = f"MK{color}"          # 每个颜色一个 tag，首次用到时创建
            try:
                self.log_text.tag_configure(tag, foreground=color)
            except Exception:
                tag = "TIME"
        try:
            self.log_text.insert("end", f"[{stamp}] {label}  ", "TIME")
            self.log_text.insert("end", text + "\n", tag)
            lines = int(self.log_text.index("end-1c").split(".")[0])
            if lines > 2000:                      # 只留最近 2000 行
                self.log_text.delete("1.0", f"{lines - 2000}.0")
            self.log_text.see("end")
        except Exception:
            pass
        if kind in ("TX", "RX"):
            try:
                self.app.log_event("DEBUG", "serial", f"serial.{kind.lower()}",
                                   f"{kind} {text[:160]}{'…' if len(text) > 160 else ''}",
                                   text)
            except Exception:                     # noqa: BLE001
                pass
        self._write_auto_log(kind, text)

    def diagnose(self) -> None:
        """把当前接收状况写一份诊断，用来判断数据是不是真的丢了。"""
        rec = self.rec
        if not rec:
            messagebox.showinfo("诊断", "还没开始采集。先点「开始采集」跑一会儿再诊断。")
            return
        rows = rec.snapshot()
        span = 0.0
        if len(rows) > 1:
            span = (rows[-1]["ts"] - rows[0]["ts"]).total_seconds()
        gaps = []
        for a, b in zip(rows, rows[1:]):
            d = (b["ts"] - a["ts"]).total_seconds()
            if d > 0:
                gaps.append(d)
        gaps.sort()
        med = gaps[len(gaps) // 2] if gaps else 0
        big = sum(1 for g in gaps if g > max(60.0, med * 3))
        lines = [
            f"时间           : {dt.datetime.now():%Y-%m-%d %H:%M:%S}",
            f"版本           : {APP_VERSION}",
            f"串口           : {self.var_port.get()} @ {self.var_baud.get()} "
            f"{self.var_dbits.get()}{self.var_parity.get()[:1]}{self.var_stop.get()} "
            f"流控 {self.var_flow.get()}",
            f"已收字节       : {rec.bytes_in:,}",
            f"切出整帧       : {rec.frames_ok:,}（解码失败 {rec.bad}）",
            f"重同步丢弃字节 : {rec.resync_bytes:,}",
            f"时间戳无效丢记录: {rec.rec_drop:,}",
            f"接收缓冲峰值   : {rec.max_buf:,} 字节",
            f"入库条数       : {rec.db_written:,}",
            f"记录条数       : {len(rows):,}（跨度 {span / 60:.1f} 分钟）",
            f"采样间隔中位   : {med:.2f} s，超过 3 倍的断档 {big} 处",
        ]
        if rec.bytes_in and rec.frames_ok:
            avg = rec.bytes_in / rec.frames_ok
            lines.append(f"平均每帧字节   : {avg:.1f}（64 字节包≈64，155 字节块≈155）")
        text = "\n".join(lines)
        out_dir = APP_DIR / "输出"
        try:
            out_dir.mkdir(exist_ok=True)
        except Exception:
            out_dir = APP_DIR
        path = out_dir / f"诊断_{dt.datetime.now():%Y%m%d_%H%M%S}.txt"
        try:
            path.write_text(text, encoding="utf-8")
            lines.append(f"已保存         : {path}")
        except Exception as exc:
            lines.append(f"（写文件失败：{exc}）")
        for ln in lines:
            self.log("info", ln)
        messagebox.showinfo("诊断结果", text + f"\n\n（已写入 {path.name}）")

    def _on_serial_io(self, direction: str, data: bytes) -> None:
        """串口线程回调：把收发字节格式化后丢回界面线程（并触发自动应答）。"""
        # 0x36 区间读（155 字节）等数据块必须完整落盘，否则事后无法从日志解析；
        # 界面只显示最近 2000 行，完整 HEX 行不会无限占用控件。
        text = " ".join(f"{b:02X}" for b in data)
        try:
            self.after(0, lambda: self.log(direction, text))
        except Exception:                               # noqa: BLE001
            pass
        if direction == "RX" and self.rules:
            try:
                self.after(0, lambda: self._feed_auto(data))
            except Exception:                           # noqa: BLE001
                pass

    def clear_log(self) -> None:
        self.log_text.delete("1.0", "end")

    def save_log(self) -> None:
        text = self.log_text.get("1.0", "end-1c")
        if not text.strip():
            return
        out_dir = APP_DIR / "输出"
        try:
            out_dir.mkdir(exist_ok=True)
        except Exception:
            out_dir = APP_DIR
        out = filedialog.asksaveasfilename(
            title="保存收发日志", defaultextension=".txt",
            initialdir=str(out_dir),
            initialfile=f"收发日志_{dt.datetime.now():%Y%m%d_%H%M%S}.txt",
            filetypes=[("文本文件", "*.txt")])
        if not out:
            return
        Path(out).write_text(text, encoding="utf-8")
        self.app.say(f"收发日志已保存：{out}")

    def _toggle_log(self) -> None:
        if self.var_shown.get():
            if not self.log_frame.winfo_manager():
                self.log_frame.pack(fill="both", expand=True, padx=10, pady=(0, 8))
            try:
                if str(self.bottom) not in self.body_paned.panes():
                    self.body_paned.add(self.bottom, weight=4)
            except Exception:
                pass
        else:
            self.log_frame.pack_forget()
            try:
                self.body_paned.forget(self.bottom)
            except Exception:
                pass

    def _parse_send(self, text: str | None = None) -> bytes:
        raw = self.var_send.get() if text is None else text
        if not self.var_hex.get():
            return raw.encode("utf-8")
        t = raw.replace(",", " ").replace("0x", " ").replace("0X", " ")
        t = "".join(t.split())
        if not t:
            raise ValueError("发送框是空的")
        if len(t) % 2:
            raise ValueError("十六进制位数是奇数，检查一下")
        return bytes.fromhex(t)

    def send_now(self, data: bytes | None = None) -> bool:
        if not (self.worker and self.worker.is_alive()):
            messagebox.showwarning("还没打开串口", "先点右上角「开始采集」打开串口，再发送。")
            return False
        try:
            if data is not None:
                payload = data
            else:
                raw = self.var_send.get()
                if "${" in raw:                      # 自定义变量：${mod} / ${bid} / ${f1} …
                    raw = dk.apply_vars(raw, self.ctx_now())
                    self.var_send.set(raw)
                payload = self._parse_send(raw)
        except ValueError as exc:
            messagebox.showwarning("发送内容有误", str(exc))
            return False
        # v1.36：一次塞进来多条协议帧时，按「设置 → 命令间隔」逐帧发送
        frames = dk.split_command_frames(payload)
        if len(frames) > 1:
            self._send_frames(frames)
            return True
        self._send_frame(payload)
        return True

    def _send_frame(self, payload: bytes) -> None:
        self.worker.send(payload)
        try:
            lvl = "DEBUG" if self.var_timer.get() else "INFO"
            self.app.log_event(lvl, "serial", "serial.tx_user",
                               f"发送 {len(payload)} 字节", payload.hex(" ").upper())
        except Exception:                         # noqa: BLE001
            pass
        self.app.say(f"已发送 {len(payload)} 字节")

    def _send_frames(self, frames: list[bytes]) -> None:
        """多条协议帧：从上一条发出算起，等它配置的间隔到了再发下一条（v1.36）。"""
        self._tx_queue = list(frames)
        self._tx_total = len(self._tx_queue)
        self._tx_done = 0
        self._tx_tick()

    def _tx_tick(self) -> None:
        if not self._tx_queue:
            return
        if not (self.worker and self.worker.is_alive()):
            self._tx_queue = []
            self.log("warn", "串口已关闭，剩余指令未发送")
            return
        frame = self._tx_queue.pop(0)
        self._tx_done += 1
        self.worker.send(frame)
        try:
            self.app.log_event("INFO", "serial", "serial.tx_user",
                               f"连续发送 {self._tx_done}/{self._tx_total}：{len(frame)} 字节",
                               frame.hex(" ").upper())
        except Exception:                         # noqa: BLE001
            pass
        self.app.say(f"已发送 {self._tx_done}/{self._tx_total} 条")
        if not self._tx_queue:
            return
        cmd = frame[14] if len(frame) > 14 else None   # 帧内指令码：mod(3)+02+mod(3)+bid(7)+cmd
        intv = dk.load_cmd_intervals(APP_DIR / "配置" / "命令间隔.json")
        self.after(dk.cmd_interval_ms(intv, cmd), self._tx_tick)

    def toggle_timer(self) -> None:
        if self.var_timer.get():
            try:
                ms = int(self.var_interval.get())
                if ms < 20:
                    raise ValueError
            except ValueError:
                messagebox.showwarning("间隔不对", "定时发送的间隔要是 ≥20 的整数（毫秒）")
                self.var_timer.set(False)
                return
            if not (self.worker and self.worker.is_alive()):
                messagebox.showwarning("还没打开串口", "先点「开始采集」打开串口。")
                self.var_timer.set(False)
                return
            self.log("info", f"定时发送开始：每 {ms} ms 一次")
            self._timer_tick()
        else:
            if self._timer_job:
                self.after_cancel(self._timer_job)
                self._timer_job = None
            self.log("info", "定时发送已停止")

    def _timer_tick(self) -> None:
        if not self.var_timer.get():
            return
        if not (self.worker and self.worker.is_alive()):
            self.var_timer.set(False)
            self.log("info", "串口已关闭，定时发送停止")
            return
        if not self.send_now():
            # 发送框空着 / 串口刚断：别每 100 ms 弹一次提示，直接把定时发送关掉
            self.var_timer.set(False)
            self._timer_job = None
            return
        try:
            ms = max(20, int(self.var_interval.get()))
        except ValueError:
            ms = 1000
        self._timer_job = self.after(ms, self._timer_tick)

    # ---------- 设备编码 → 唤醒 / 采集数据
    @staticmethod
    def _hex_bytes(text: str) -> bytes:
        t = text.replace(",", " ").replace("0x", " ").replace("0X", " ")
        t = "".join(t.split())
        if len(t) % 2:
            raise ValueError("十六进制位数是奇数")
        return bytes.fromhex(t)

    def _chosen_sensor_type(self) -> int | None:
        pick = self.var_sensor_type.get().strip()
        if pick and pick != "自动识别":
            return ep.type_code_of_label(pick)
        return None

    def _code_text(self) -> str:
        text = "".join(self.var_code.get().replace(",", " ").split())
        if len(text) % 2:                     # 少写一位时按 0 补齐：3CF → 03CF
            text = "0" + text
        return text

    def _db_type_of_short(self, short_hex: str) -> int | None:
        """库里用短号（板号最后 2 字节）反查唯一的完整板号类型。"""
        try:
            conn = db.connect(str(_project_db()))
            try:
                rows = conn.execute(
                    "SELECT DISTINCT board_type FROM board WHERE board_no=?",
                    (short_hex,)).fetchall()
            finally:
                conn.close()
            codes = {int(r[0]) for r in rows if r and r[0] is not None}
            if len(codes) == 1:
                return codes.pop()
        except Exception:                       # noqa: BLE001
            pass
        return None

    def board_bytes(self, sensor_type: int | None = None) -> bytes:
        """把「设备编码」解析成 7 字节主板号。

        · 完整 7 字节：首字节就是类型，原样使用；
        · 短写（尾号）：用 sensor_type 参数，其次用界面上的「类型」下拉，
          再其次到库里按短号反查；都没有就报错，不再默认 04。
        """
        raw = self._hex_bytes(self._code_text())
        if not raw:
            raise ValueError("先填设备编码，例如 09000000000001 或 0001")
        if len(raw) > 7:
            raise ValueError("设备编码最多 7 字节（14 位十六进制）")
        if len(raw) < 7:
            st = sensor_type if sensor_type is not None else self._chosen_sensor_type()
            if st is None:
                st = self._db_type_of_short(f"{raw[-2]:02X}{raw[-1]:02X}" if len(raw) >= 2 else
                                            f"{raw[-1]:02X}")
            if st is None:
                raise ValueError("短写设备编码时要先在上面选「类型」，或在库里已有该板，"
                                 "或直接填 7 字节完整编码")
            raw = ep.normalize_board(raw, sensor_type=st)
        return raw

    def _db_module(self, board: bytes) -> str:
        """库里存过这块板就用它的通讯模块，省得猜第 3 字节。"""
        try:
            conn = db.connect(str(_project_db()))
            try:
                row = conn.execute(
                    "SELECT module FROM board WHERE board_full=?", (board.hex().upper(),)
                ).fetchone()
            finally:
                conn.close()
            if row and row["module"]:
                return str(row["module"]).replace(" ", "").upper()
        except Exception:
            pass
        return ""

    def _fill_module(self) -> None:
        # 设备名称 = 板号尾号（最后两字节），例 09 00 … 00 01 → 0001、03CF → 03CF
        try:
            raw = self._hex_bytes(self._code_text())
        except ValueError:
            raw = b""
        # 名称取用户输入编码的尾号（最后 2 字节，不足补 00），例 0001/03CF → 0001/03CF，
        # 完整 7 字节 09 00 00 00 00 00 01 → 0001
        self.var_name.set(raw[-2:].hex().upper().rjust(4, "0") if raw else "")
        try:
            board = self.board_bytes()
        except ValueError:
            self.var_board.set("")
            self._home_refresh_cmd()
            return
        self.var_board.set(" ".join(f"{b:02X}" for b in board))
        if not self.var_module.get().strip():
            self.var_module.set(self._db_module(board))   # 查不到就留空，乱猜模块会把帧发错
        self._home_refresh_cmd()

    def module_bytes(self) -> bytes:
        raw = self._hex_bytes(self.var_module.get())
        if len(raw) != 3:
            raise ValueError("通讯号要 3 字节，例如 04 D9 17")
        return raw

    def _cmd_frame(self, tail: str) -> bytes:
        """兼容旧调用：把 tail 里的（指令码 + 参数 + 尾）原样拼上。"""
        board = self.board_bytes()
        mod = self.module_bytes()
        return mod + b"\x02" + mod + board + self._hex_bytes(tail)

    def send_wake(self) -> None:
        """唤醒：按协议注册表组帧（支持任意传感器类型）。"""
        bc = self.var_broadcast.get()
        try:
            frame = ep.wake(self.module_bytes(), self.board_bytes(),
                            self._chosen_sensor_type(), broadcast=bc)
        except ValueError as exc:
            messagebox.showwarning("设备编码/通讯号有误", str(exc))
            return
        self.var_send.set(" ".join(f"{b:02X}" for b in frame))
        self.log("info", f"唤醒帧（{'广播' if bc else '设备 ' + (self.var_name.get() or '?')}，"
                         f"{len(frame)} 字节）：{self.var_send.get()}")
        self.send_now(frame)

    def send_sample(self) -> None:
        """采集数据：按协议注册表的默认参数组帧。"""
        bc = self.var_broadcast.get()
        try:
            frame = ep.build_command(self.module_bytes(), self.board_bytes(),
                                     0x0A, None, sensor_type=self._chosen_sensor_type(),
                                     broadcast=bc)
        except ValueError as exc:
            messagebox.showwarning("设备编码/通讯号有误", str(exc))
            return
        self.var_send.set(" ".join(f"{b:02X}" for b in frame))
        self.log("info", f"采集帧（{'广播' if bc else '设备 ' + (self.var_name.get() or '?')}，"
                         f"{len(frame)} 字节）：{self.var_send.get()}")
        self.send_now(frame)

    def open_timer(self) -> None:
        """主页「定时采集…」：先校验设备编码/通讯号，再打开参数对话框。"""
        try:
            board = self.board_bytes()
            self.module_bytes()
            st = self._chosen_sensor_type()
            if st is None:
                st = board[0] if board else None
            if st is None:
                raise ValueError("请先在主页选择「类型」或填写 7 字节完整设备编码")
        except ValueError as exc:
            messagebox.showwarning("设备编码/通讯号有误", str(exc))
            return
        TimerDialog(self, self)

    def _code_changed(self) -> None:
        self._fill_module()
        self._home_refresh_cmd()

    def _sensor_type_changed(self) -> None:
        self._fill_module()
        self._home_refresh_cmd()

    # ---------- 主页快捷按钮（v1.34：配置\主页快捷按钮.json 驱动）
    def _refresh_quick_buttons(self) -> None:
        """按 配置\\主页快捷按钮.json 重建主页快捷按钮（⚙ 设置里改了就会重画）。"""
        if not hasattr(self, "_quick_btns_frame"):
            return
        for b in self._quick_btns:
            b.destroy()
        self._quick_btns = []
        items = dk.load_home_buttons(APP_DIR / "配置" / "主页快捷按钮.json")
        cols = 4
        for col in range(cols):
            self._quick_btns_frame.grid_columnconfigure(col, weight=1)
        for idx, spec in enumerate(items):
            txt = spec.get("label") or spec.get("code", "")
            if len(txt) > 6:
                txt = txt[:5] + "…"
            btn = tk.Button(self._quick_btns_frame, text=txt, width=8,
                            command=lambda s=dict(spec): self._run_home_button(s),
                            bg="#0B5FA5", fg="white", relief="flat",
                            font=("Microsoft YaHei UI", 9, "bold"))
            btn.grid(row=idx // cols, column=idx % cols, sticky="ew",
                     padx=(0, 4), pady=(0, 4))
            self._quick_btns.append(btn)

    def _run_home_button(self, spec: dict) -> None:
        """按配置条目组帧并发送：params 留空 = 用协议默认参数。"""
        bc = self.var_broadcast.get()
        try:
            code = int(spec.get("code", ""), 16)
            params = dk.parse_hex((spec.get("params") or "").strip()) or None
            frame = ep.build_command(self.module_bytes(), self.board_bytes(), code,
                                     params, sensor_type=self._chosen_sensor_type(),
                                     broadcast=bc)
        except (ValueError, KeyError) as exc:
            messagebox.showwarning("设备编码/通讯号有误", str(exc))
            return
        name = spec.get("label") or f"0x{code:02X}"
        self.var_send.set(" ".join(f"{b:02X}" for b in frame))
        self.log("info", f"{name}帧（{'广播' if bc else '设备 ' + (self.var_name.get() or '?')}，"
                         f"{len(frame)} 字节）：{self.var_send.get()}")
        self.send_now(frame)

    def open_func_test(self) -> None:
        """主页「功能测试…」：按当前设备一键跑一组安全指令，报告归档到 输出\\。"""
        if not (self.worker and self.worker.is_alive()):
            messagebox.showwarning("还没打开串口",
                                   "先点右上角「开始采集」打开串口，再跑功能测试。")
            return
        if not self.rec:
            messagebox.showwarning("还没有接收设备",
                                   "先开始采集、收到过一帧数据，再跑功能测试。")
            return
        try:
            board = self.board_bytes()
            mod = self.module_bytes()
        except ValueError as exc:
            messagebox.showwarning("设备编码/通讯号有误", str(exc))
            return
        TestDialog(self, self, board, mod)

    def _home_sensor_code(self) -> int | None:
        """主页当前生效的传感器类型：手动选的优先，其次完整板号首字节。"""
        st = self._chosen_sensor_type()
        if st is not None:
            return st
        try:
            raw = self.board_bytes()
        except Exception:                       # noqa: BLE001
            raw = b""
        return raw[0] if len(raw) >= 7 else None

    def _home_refresh_cmd(self) -> None:
        """按当前传感器类型刷新主页指令下拉；保留当前选中项（若仍适用）。"""
        if not hasattr(self, "cb_home_cmd"):
            return
        code = self._home_sensor_code()
        specs = ep.commands_for(code, broadcast=self.var_broadcast.get())
        labels = [s.label() for s in specs]
        self.cb_home_cmd.configure(values=labels)
        cur = ep.command_code_of_label(self.var_home_cmd.get())
        valid = {s.code for s in specs}
        if cur not in valid and specs:
            pick = next((s for s in specs if s.code == 0x0A), specs[0])
            self.var_home_cmd.set(pick.label())
            params = ep.default_params_for(pick.code)
            self.var_home_param.set(" ".join(f"{b:02X}" for b in params) if params else "")
            self._home_cmd_hint()

    def _home_broadcast_changed(self) -> None:
        self._home_refresh_cmd()
        self._home_cmd_hint()

    def _home_cmd_picked(self) -> None:
        code = ep.command_code_of_label(self.var_home_cmd.get())
        if code is None:
            return
        params = ep.default_params_for(code)
        self.var_home_param.set(" ".join(f"{b:02X}" for b in params) if params else "")
        self._home_cmd_hint()

    def _home_cmd_hint(self) -> None:
        code = ep.command_code_of_label(self.var_home_cmd.get())
        if code is None:
            self.var_home_cmd_hint.set("")
            return
        text = self.var_home_param.get().strip()
        try:
            params = dk.parse_hex(text) if text else ep.default_params_for(code)
        except Exception as exc:                # noqa: BLE001
            self.var_home_cmd_hint.set(f"参数 HEX 有误：{exc}")
            return
        self.var_home_cmd_hint.set(
            f"0x{code:02X} {ep.command(code).name if ep.command(code) else ''} → "
            f"{ep.describe_params(code, params, sensor_type=self._home_sensor_code())}")
        if self.var_broadcast.get():
            self.var_home_cmd_hint.set(
                "广播（ID=FFFFFFFFFFFFFF，RFM=FFFFCH）　" + self.var_home_cmd_hint.get())

    def send_command(self) -> None:
        """按主页选中的指令 + 参数编辑框组帧并直接发送。"""
        code = ep.command_code_of_label(self.var_home_cmd.get())
        if code is None:
            messagebox.showwarning("指令", "先在主页选一条指令")
            return
        text = self.var_home_param.get().strip()
        try:
            params = dk.parse_hex(text) if text else ep.default_params_for(code)
        except Exception as exc:                # noqa: BLE001
            messagebox.showwarning("参数有误", str(exc))
            return
        st = self._home_sensor_code()
        err = ep.param_error(code, params, sensor_type=st)
        if err:
            messagebox.showwarning("参数有误", err)
            return
        try:
            frame = ep.build_command(self.module_bytes(), self.board_bytes(st), code, params,
                                     sensor_type=st, broadcast=self.var_broadcast.get())
        except ValueError as exc:
            messagebox.showwarning("设备编码/通讯号有误", str(exc))
            return
        self.var_send.set(" ".join(f"{b:02X}" for b in frame))
        self.log("info", f"指令 {ep.command_label(code)}："
                         f"{ep.describe_params(code, params, sensor_type=st)}"
                         f"{'（广播）' if self.var_broadcast.get() else ''}")
        self.send_now(frame)

    # ---------- 串口
    def _choose_realtime_target(self) -> bool:
        """实时采集前明确目标项目；禁止写入阿里云采集项目，支持暂存到临时项目。"""
        app = self.app
        current = app.current_project
        current_allowed = not cloud.is_cloud_record(app.project_store, current)
        others = [p for p in app.project_store.projects
                  if p.get("id") != current.get("id")
                  and not cloud.is_cloud_record(app.project_store, p)]

        dlg = tk.Toplevel(self)
        dlg.title("选择实时采集数据存放项目")
        dlg.transient(app)
        dlg.resizable(False, False)
        frame = tk.Frame(dlg, bg=CARD, padx=20, pady=16)
        frame.pack(fill="both", expand=True)
        tk.Label(frame, text="请选择本次实时采集数据的存放项目：", bg=CARD,
                 fg=INK, font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", pady=(0, 10))
        if not current_allowed:
            tk.Label(frame, text="「阿里云采集」项目只用于云端拉取，不能写入实时采集数据；\n"
                                 "请选择其他已有项目，或先暂存到临时项目。",
                     bg=CARD, fg="#B45309", justify="left",
                     font=UI).pack(anchor="w", pady=(0, 8))
        choice = tk.StringVar(
            value="current" if current_allowed else ("other" if others else "temp"))
        other_var = tk.StringVar(value=others[0]["name"] if others else "")

        if current_allowed:
            tk.Radiobutton(frame, text=f"当前项目：{current.get('name', '')}",
                           variable=choice, value="current", bg=CARD,
                           activebackground=CARD, selectcolor=CARD,
                           font=UI).pack(anchor="w", pady=4)
        row_other = tk.Frame(frame, bg=CARD)
        row_other.pack(fill="x", pady=4)
        rb_other = tk.Radiobutton(row_other, text="其他已有项目：", variable=choice,
                                  value="other", bg=CARD, activebackground=CARD,
                                  selectcolor=CARD, font=UI,
                                  state="normal" if others else "disabled")
        rb_other.pack(side="left")
        cb_other = ttk.Combobox(row_other, textvariable=other_var, width=24,
                                values=[p.get("name", "") for p in others],
                                state="readonly" if others else "disabled")
        cb_other.pack(side="left", padx=(4, 0))
        if others:
            cb_other.bind("<<ComboboxSelected>>", lambda _e: choice.set("other"))
        if not others:
            tk.Label(row_other, text="（暂无其他项目）", bg=CARD, fg=SUB,
                     font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(6, 0))

        tk.Radiobutton(frame, text="临时项目（暂存；稍后可在「数据库」页归类到已有项目）",
                       variable=choice, value="temp", bg=CARD,
                       activebackground=CARD, selectcolor=CARD,
                       font=UI).pack(anchor="w", pady=4)
        tk.Label(frame, text="实时数据只写入所选项目的数据库；切换项目会在采集开始前完成。",
                 bg=CARD, fg=SUB, font=("Microsoft YaHei UI", 8)).pack(anchor="w", pady=(8, 10))

        result = {"ok": False}
        btns = tk.Frame(frame, bg=CARD)
        btns.pack(anchor="e")

        def confirm() -> None:
            if choice.get() == "other" and not other_var.get():
                messagebox.showwarning("选择项目", "请选择一个已有项目。", parent=dlg)
                return
            result["ok"] = True
            dlg.destroy()

        def cancel() -> None:
            dlg.destroy()

        tk.Button(btns, text="取消", width=8, command=cancel, bg="#E5E7EB",
                  fg=INK, relief="flat", font=UI).pack(side="left", padx=(0, 8))
        tk.Button(btns, text="确定", width=8, command=confirm, bg="#1F4E78",
                  fg="white", relief="flat", font=UI).pack(side="left")
        dlg.bind("<Return>", lambda _e: confirm())
        dlg.bind("<Escape>", lambda _e: cancel())
        dlg.update_idletasks()
        try:
            x = app.winfo_rootx() + max(40, (app.winfo_width() - dlg.winfo_width()) // 2)
            y = app.winfo_rooty() + max(40, (app.winfo_height() - dlg.winfo_height()) // 3)
            dlg.geometry(f"+{x}+{y}")
        except Exception:
            pass
        dlg.grab_set()
        dlg.wait_window()
        if not result["ok"]:
            return False

        mode = choice.get()
        if mode == "current":
            rec = current
        elif mode == "other":
            rec = next((p for p in app.project_store.projects
                        if p.get("name") == other_var.get()), None)
        else:
            rec = app.ensure_temp_project()
        if rec is None:
            messagebox.showerror("选择项目", "没有找到目标项目，请重试。")
            return False
        if cloud.is_cloud_record(app.project_store, rec):
            messagebox.showwarning("不能写入阿里云采集项目",
                                   "「阿里云采集」项目只用于云端拉取，不能写入实时采集数据。")
            return False
        if rec["id"] != app.current_project["id"]:
            app.switch_project(rec["id"])
        try:
            self.app.log_event("INFO", "project", "project.realtime_target",
                               f"实时采集目标项目：{PROJECT_NAME}",
                               {"project": PROJECT_NAME, "database": str(_project_db())})
        except Exception:
            pass
        self.log("info", f"实时采集目标项目：{PROJECT_NAME}（数据库：{_project_db()}）")
        return True

    def _auto_follow_latest(self) -> None:
        """有新样本时把设备下拉与曲线切到刚收到数据的那台设备。"""
        if not self.rec:
            return
        rows = self.rec.snapshot()
        if not rows:
            return
        last = rows[-1]
        key = self._device_key(last)
        sig = (id(self.rec), len(rows), last.get("ts"), key)
        if sig == getattr(self, "_follow_sig", None):
            return
        self._follow_sig = sig
        self.rows()                      # 先刷新设备标签和下拉框可选值
        label = next((lbl for lbl, k in getattr(self, "_dev_labels", {}).items()
                      if k == key), key)
        if self.var_dev.get() != label:
            self.var_dev.set(label)
            self._on_view_changed()
            self.log("info", f"自动跟随最新数据设备：{label}")

    def _auto_follow_tick(self) -> None:
        try:
            self._auto_follow_latest()
        except Exception:
            pass
        try:
            if self.winfo_exists():
                self.after(500, self._auto_follow_tick)
        except Exception:
            pass

    def list_ports(self) -> None:
        ports = []
        try:
            from serial.tools import list_ports as lp
            ports = [p.device for p in lp.comports()]
        except Exception:
            pass
        self.cb_port["values"] = ports
        if ports and self.var_port.get() not in ports:
            self.var_port.set(ports[0])
        self.app.say(f"检测到串口：{', '.join(ports) if ports else '（无）'}")

    def toggle(self) -> None:
        if self.worker and self.worker.is_alive():
            self.stop_worker()
            return
        # 线程已经退出（打开失败 / 被设备拔线），但状态没复位 —— 先清干净再开
        if self.worker is not None:
            self.stop_worker()
        self.start_serial()

    def stop_worker(self) -> None:
        """停采集：先让线程退出并 join，再关 Recorder，最后复位按钮。"""
        if self._timer_job:                       # 定时发送跟着停，否则会对着关掉的串口发
            try:
                self.after_cancel(self._timer_job)
            except Exception:
                pass
            self._timer_job = None
            self.var_timer.set(False)
        w, rec = self.worker, self.rec
        self.worker = None
        if w is not None:
            w.stop_flag.set()
            try:
                w.join(timeout=3.0)
            except Exception:
                pass
            if w.is_alive():
                self.log("info", "收包线程 3 秒内没退出，强制继续关闭（数据可能少最后几条）")
        if rec is not None:
            rec.status = "已停止"
            try:
                rec.flush_db()
            except Exception:
                pass
            try:
                rec.close()
            except Exception as exc:
                self.log("info", f"关闭存盘时出错：{exc}")
            self.rec = None
            try:
                self.app.refresh_db()
            except Exception:
                pass
        self._close_auto_log()
        self.btn.configure(text="开始采集", bg="#1F4E78")
        self.var_state.set("已停止")
        self.dot.configure(fg="#9CA3AF")
        self.update_meta()
        self._serial_source = ""
        self._serial_transport = ""
        self.app.say("已停止采集")

    def _port_error(self, err: str) -> None:
        self.btn.configure(text="开始采集", bg="#1F4E78")
        self.var_state.set(f"打开失败：{err}")
        self.dot.configure(fg="#DC2626")
        self.log("info", f"打开串口失败：{err}")
        messagebox.showerror(
            "打不开串口",
            f"{err}\n\n常见原因：\n"
            "· 串口被别的程序占着（UTC 软件 / 另一个窗口）——关掉占用程序后重试；\n"
            "  或让 UTC 软件先打开该串口，本软件会自动改为桥接 UTC 软件收发\n"
            "· 设备没插好或驱动没装（设备管理器里看 COM 号）\n"
            "· 选的 COM 号和实际不一致，点「刷新」重选")

    def _new_recorder(self, prefix: str = "采集", db_enabled: bool | None = None) -> monitor.Recorder:
        out_dir = PROJECT_DIR / "数据"
        out_dir.mkdir(parents=True, exist_ok=True)
        csv_path = out_dir / f"{prefix}_{dt.datetime.now():%Y%m%d_%H%M%S}.csv"
        use_db = bool(self.var_db.get()) if db_enabled is None else bool(db_enabled)
        db_path = str(_project_db()) if use_db else None
        self.rec = monitor.Recorder(str(csv_path), db_path=db_path)
        self._follow_sig = None
        return self.rec

    def _serial_event(self, level: str, category: str, event: str, message: str,
                      detail="", **ctx) -> None:
        """SerialWorker 线程回调：只写线程安全的 EventLogger，不碰 Tk 控件。"""
        self.app.log_event(level, category, event, message, detail, **ctx)

    def _serial_reply(self, reply: dict) -> None:
        """串口线程收到设备应答：所有指令回答（唤醒/休眠/读时钟/采集等）都在收发窗口显示。"""
        cmd = reply.get("cmd")
        code = f"0x{int(cmd):02X}" if cmd is not None else "未知指令"
        text = f"回答 {code} {reply.get('cmd_name', '')}｜{reply.get('summary', '')}"
        try:
            self.after(0, lambda: self.log("reply", text))
        except Exception:                         # noqa: BLE001
            pass

    def send_raw(self, payload: bytes, *, source: str = "UTC") -> bool:
        """UTC 页/高级调用：原样发送一包字节（不按协议帧拆分）到当前共享串口。"""
        if not (self.worker and self.worker.is_alive()):
            return False
        self.worker.send(payload)
        try:
            self.app.log_event("INFO", "serial", "serial.tx_user",
                               f"发送 {len(payload)} 字节（{source}）",
                               payload.hex(" ").upper())
        except Exception:                           # noqa: BLE001
            pass
        self.app.say(f"已发送 {len(payload)} 字节")
        return True

    def _launch_serial(self, port: str, baud: int, dbits: int, parity: str,
                       stop: float, flow: str, *, dtr: bool | None = None,
                       rts: bool | None = None, source: str = "console",
                       prefix: str = "采集",
                       db_enabled: bool | None = None) -> bool:
        """打开共享串口（v1.42：若 UTC 软件已打开串口，则桥接 UTC 软件收发）。"""
        if cloud.is_cloud_record(getattr(self.app, "project_store", None),
                                 getattr(self.app, "current_project", None)):
            messagebox.showwarning(
                "实时采集目标不允许",
                "「阿里云采集」项目只用于云端拉取，不能写入实时采集数据。\n"
                "请切换到其他项目，或选择临时项目后再开始采集。")
            return False
        bridge_info = None
        try:
            bridge_info = ub.find_open_bridge()
        except Exception:                       # noqa: BLE001
            bridge_info = None
        if bridge_info is not None:
            return self._launch_bridge(bridge_info, source=source, prefix=prefix,
                                       db_enabled=db_enabled)
        rec = self._new_recorder(prefix=prefix, db_enabled=db_enabled)
        self._serial_source = source
        self._serial_transport = "serial"
        self.app.log_event("INFO", "serial", "serial.connect_requested",
                           f"开始连接串口 {port} @ {baud} {dbits}{parity}{stop:g}",
                           {"port": port, "baud": baud, "bytesize": dbits,
                            "parity": parity, "stopbits": stop,
                            "flow": flow, "dtr": dtr, "rts": rts, "source": source})
        self.worker = monitor.SerialWorker(rec, port, baud, bytesize=dbits,
                                           parity=parity, stopbits=stop,
                                           rtscts=(flow == "RTS/CTS"),
                                           xonxoff=(flow == "XON/XOFF"),
                                           dtr=dtr, rts=rts,
                                           log=self._on_serial_io,
                                           event_cb=self._serial_event,
                                           reply_cb=self._serial_reply)
        self.btn.configure(text="停止", bg="#C00000")
        self._open_auto_log()
        self.var_state.set("连接中…")
        self.dot.configure(fg="#F59E0B")
        self.worker.start()
        # 等它把端口真正打开（成功或失败都会 set），失败就当场回滚，别留个假"停止"按钮
        if not self.worker.opened.wait(3.0):
            self.stop_worker()
            self.app.log_event("ERROR", "serial", "serial.open_timeout",
                               f"打开串口 {port} 超时（3 秒内没打开端口）", port=port)
            self._port_error("超时（3 秒内没打开端口）")
            return False
        if self.worker.error:
            err = self.worker.error
            self.stop_worker()
            self._port_error(err)          # 放在 stop_worker 之后，免得被"已停止"覆盖
            return False
        if source == "utc":
            self.var_state.set(f"UTC 已连接 {port}")
        else:
            self.var_state.set(self.rec.status if self.rec else "已连接")
        self.dot.configure(fg="#16A34A")
        mode_txt = "（UTC 配置模式）" if source == "utc" else ""
        self.log("info", f"打开串口 {port}{mode_txt} @ {baud} {dbits}{parity}{stop:g}"
                         f" 流控 {flow}，存盘 {os.path.basename(rec.csv_path)}")
        self.app.say(f"{'UTC 配置端口已打开' if source == 'utc' else '开始采集'} {port} @ {baud}，"
                     f"存盘 {rec.csv_path}")
        return True

    def _launch_bridge(self, info, *, source: str = "console", prefix: str = "采集",
                       db_enabled: bool | None = None) -> bool:
        """经已打开串口的 UTC 软件（UTC SET.exe）桥接收发（v1.42）。"""
        rec = self._new_recorder(prefix=prefix, db_enabled=db_enabled)
        self._serial_source = source
        self._serial_transport = "utc_bridge"
        actual_port = info.port or "UTC SET"
        self.app.log_event("INFO", "serial", "serial.connect_requested",
                           f"检测到 UTC 软件已打开 {actual_port}，改为桥接 UTC 软件收发",
                           {"bridge": True, "utc_hwnd": info.hwnd, "port": actual_port,
                            "source": source})
        self.worker = monitor.UtcBridgeWorker(rec, log=self._on_serial_io,
                                              event_cb=self._serial_event,
                                              reply_cb=self._serial_reply)
        self.btn.configure(text="停止", bg="#C00000")
        self._open_auto_log()
        self.var_state.set("连接 UTC 软件中…")
        self.dot.configure(fg="#F59E0B")
        self.worker.start()
        if not self.worker.opened.wait(3.0):
            self.stop_worker()
            self.app.log_event("ERROR", "serial", "serial.open_timeout",
                               "桥接 UTC 软件超时（3 秒）", {"bridge": True})
            self._port_error("桥接 UTC 软件超时（3 秒）")
            return False
        if self.worker.error:
            err = self.worker.error
            self.stop_worker()
            self._port_error(err)
            return False
        self.var_state.set(self.rec.status if self.rec else "已连接 UTC 软件")
        self.dot.configure(fg="#7C3AED")
        self.log("info", f"已桥接 UTC 软件 {actual_port}（不直接打开 COM 口；"
                         f"收发经 UTC 软件的串口调试窗口转发，存盘 "
                         f"{os.path.basename(rec.csv_path)}）")
        self.app.say(f"已连接 UTC 软件桥接 {actual_port}，收发经 UTC 软件转发")
        return True

    def start_serial(self) -> bool:
        """控制台「开始采集」：按主页串口参数打开（采集模式）。"""
        port = self.var_port.get().strip()
        try:
            baud = int(self.var_baud.get())
        except ValueError:
            messagebox.showerror("参数错误", "波特率要是整数")
            self.app.log_event("ERROR", "serial", "serial.params_invalid",
                               "串口参数错误：波特率不是整数", {"baud": self.var_baud.get()})
            return False
        parity_name = self.var_parity.get()
        parity = {"None": "N", "Even": "E", "Odd": "O", "Mark": "M", "Space": "S"}.get(parity_name)
        try:
            dbits = int(self.var_dbits.get())
            stop = float(self.var_stop.get())
        except ValueError:
            messagebox.showerror("参数错误", "数据位/停止位不对")
            self.app.log_event("ERROR", "serial", "serial.params_invalid",
                               "串口参数错误：数据位/停止位不对",
                               {"dbits": self.var_dbits.get(), "stop": self.var_stop.get()})
            return False
        if parity is None:
            messagebox.showerror("参数错误", "校验位选项不对")
            return False
        if not port:
            messagebox.showwarning("没选串口", "先在下拉框里选一个 COM 口（没有就点「刷新」）。")
            self.app.log_event("WARNING", "serial", "serial.port_empty", "没有选择串口端口")
            return False
        if not self._choose_realtime_target():
            return False
        return self._launch_serial(port, baud, dbits, parity, stop,
                                   self.var_flow.get(), source="console")

    def replay(self) -> None:
        path = filedialog.askopenfilename(title="选择要回放的 CSV",
                                          filetypes=[("CSV", "*.csv"), ("全部", "*.*")])
        if path:
            self.replay_file(Path(path))

    def replay_file(self, path: Path) -> None:
        if self.worker is not None:
            self.stop_worker()          # 先把手上的串口/回放停干净，别两个 worker 抢一个 Recorder
        rec = self._new_recorder()
        rec.replay = True               # 回放没有帧统计，用记录数顶上
        self._serial_source = "replay"
        self._serial_transport = "replay"
        self.worker = monitor.DemoWorker(rec, str(path))
        self.worker.start()
        self.btn.configure(text="停止", bg="#C00000")
        self.app.say(f"回放 {path.name}")

    # ---------- 调试台（快捷指令 / 自动应答 / 标记 / 变量）
    def ctx_now(self) -> dict:
        """当前可用的 ${变量}：设备/通讯号/主板号 + 最近一帧的 4 频率 4 温度。"""
        ctx: dict = {}
        mod = (self.var_module.get() or "").strip().upper()
        if mod:
            ctx["mod"] = " ".join(mod[i:i + 2] for i in range(0, len(mod), 2))
        try:
            bid = self.board_bytes()
            ctx["bid"] = " ".join(f"{b:02X}" for b in bid)
        except Exception:
            pass
        if self.var_name.get():
            ctx["dev"] = self.var_name.get()
        rows = self.rec.snapshot() if self.rec else []
        if rows:
            last = rows[-1]
            for i, v in enumerate(last["f"], start=1):
                ctx[f"f{i}"] = "" if v is None else str(int(v))
            for i, v in enumerate(last["t"], start=1):
                ctx[f"t{i}"] = "" if v is None else f"{v:g}"
            ctx.setdefault("dev", last.get("dev", ""))
            ctx["ts"] = last["ts"].strftime("%Y-%m-%d %H:%M:%S")
        self.ctx = ctx
        return ctx

    def _feed_auto(self, data: bytes) -> None:
        """收到一包：按规则匹配并回发（在界面线程里跑，发送本身是入队）。"""
        try:
            ctx = self.ctx_now()
            hits = self.auto.feed(data, time.time(), ctx)
            for rule, reply in hits:
                name = rule.get("name") or "规则"
                if self.worker and self.worker.is_alive():
                    self.worker.send(reply)
                    self.log("TX", " ".join(f"{b:02X}" for b in reply))
                    self.log("info", f"自动应答「{name}」→ {len(reply)} 字节")
                else:
                    self.log("info", f"自动应答「{name}」命中，但串口已关，没发出去")
        except Exception as exc:
            self.log("info", f"自动应答出错：{exc}")

    def _write_auto_log(self, kind: str, text: str) -> None:
        if not self.var_autolog.get() or self._auto_log is None:
            return
        try:
            self._auto_log.write(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S.%f}"
                                 f"  {kind:4s} {text}\n")
            self._auto_log.flush()
        except Exception:
            pass

    def _open_auto_log(self) -> None:
        self._close_auto_log()
        if not self.var_autolog.get():
            return
        out_dir = APP_DIR / "输出"
        try:
            out_dir.mkdir(exist_ok=True)
        except Exception:
            out_dir = APP_DIR
        path = out_dir / f"收发_{dt.datetime.now():%Y%m%d_%H%M%S}.log"
        try:
            self._auto_log = open(path, "a", encoding="utf-8")
            self.log("info", f"自动落盘：{path.name}")
        except Exception as exc:
            self.log("info", f"自动落盘打不开：{exc}")
            self._auto_log = None

    def _close_auto_log(self) -> None:
        if self._auto_log is not None:
            try:
                self._auto_log.close()
            except Exception:
                pass
            self._auto_log = None

    def save_debug_cfg(self) -> None:
        dk.save_snippets(self.f_snip, self.snippets)
        dk.save_rules(self.f_rules, self.rules)
        dk.save_marks(self.f_marks, self.marks)
        self.auto.rules = self.rules

    def open_console(self) -> None:
        if self._console is not None and self._console.winfo_exists():
            self._console.lift()
            return
        self._console = DebugConsole(self)

    # ---------- 刷新
    def refresh(self) -> None:
        try:
            # 线程自己退出了（拔线、驱动报错、打开失败后残留）→ 收拾干净并提示
            if self.worker is not None and not self.worker.is_alive():
                reason = getattr(self.worker, "error", "") or "串口连接已断开"
                self.stop_worker()
                self.var_state.set(f"已断开：{reason}")
                self.dot.configure(fg="#DC2626")
                self.log("info", f"采集线程已退出：{reason}")
                self.app.say("串口已断开，按钮已复位")
            self._auto_follow_latest()
            self._refresh_series_controls()
            self.redraw()
            self.update_meta()
            self._update_kpi()
        except Exception:
            with open(APP_DIR / "工作台错误.log", "a", encoding="utf-8") as fh:
                fh.write(dt.datetime.now().isoformat() + "\n" + traceback.format_exc() + "\n")
            self.app.log_event("CRITICAL", "app", "monitor.refresh_failed",
                               "实时监测刷新时出现异常", traceback.format_exc())
        self.after(5000, self.refresh)

    def _autofill_from_rx(self) -> None:
        """收到数据但设备编码还空着 → 用这一帧的板号自动填上（手填过就不动）。"""
        if not self.rec:
            return
        # 用户手填过（和上次自动填的不一样）就别覆盖
        if self.var_code.get().strip() and self.var_name.get() != getattr(
                self, "_autofill_dev", None):
            return
        if self.var_module.get().strip() and self.var_name.get() != getattr(
                self, "_autofill_dev", None):
            return
        rows = self.rows() or self.rec.snapshot()
        if not rows:
            return
        last = rows[-1]
        full = (last.get("dev_full") or "").strip().upper()
        if len(full) != 14:
            # 回放 CSV 里没有完整板号，只有短号 → 去库里查一次
            short = (last.get("dev") or "").strip().upper().replace("0X", "")
            if not short:
                return
            try:
                conn = db.connect(str(_project_db()))
                full = (db.board_full_id(conn, short) or "").upper()
                conn.close()
            except Exception:               # noqa: BLE001
                full = ""
        try:
            bytes.fromhex(full)
        except ValueError:
            return
        self.var_code.set(full)
        self.var_sensor_type.set("自动识别")
        mod = (last.get("mod") or "").strip().upper()
        if len(mod) == 6:
            self.var_module.set(" ".join(mod[i:i + 2] for i in range(0, 6, 2)))
        self._fill_module()
        self._autofill_dev = self.var_name.get()
        self.log("info", f"自动识别：设备 {self.var_name.get()}　主板号 {self.var_board.get()}　"
                          f"通讯号 {self.var_module.get()}")

    def update_meta(self) -> None:
        if not self.rec:
            self.var_meta.set("点「开始采集」读串口，或「回放 CSV」看历史数据")
            return
        rows = self.rec.snapshot()
        self.var_state.set(self.rec.status)
        ok = "已连接" in self.rec.status
        self.dot.configure(fg="#16A34A" if ok else
                           ("#2563EB" if "回放" in self.rec.status else "#9CA3AF"))
        if not rows:
            self.var_meta.set(f"等待数据…（存盘 {os.path.basename(self.rec.csv_path)}）")
            return
        self.var_meta.set(
            f"存盘 {os.path.basename(self.rec.csv_path)}　｜　入 库 {self.rec.db_written:,} 条　｜　"
        f"每 5 秒刷新一次，项目 {PROJECT_NAME}　数据目录 {PROJECT_DIR}")

    def rows(self) -> list[dict]:
        if not self.rec:
            return []
        rows = self.rec.snapshot()
        if not rows:
            return []
        # 同尾号 0001 的不同类型板（06 激光 / 09 裂缝）必须分开：用完整板号做分组键，
        # 下拉框显示成 "06-0001" / "09-0001"，映射回完整板号。
        labels: dict[str, str] = {}
        for r in rows:
            key = self._device_key(r)
            code = r.get("type_code")
            if code is None and len(key) == 14:
                try:
                    code = int(key[:2], 16)
                except ValueError:
                    code = None
            if code is not None:
                label = f"{int(code):02X}-{key[-4:]}"
            else:
                label = key
            prev = labels.get(label)
            if prev and prev != key:
                labels[label] = key if len(key) == 14 else prev
            else:
                labels[label] = key
        self._dev_labels = labels
        devs = list(labels.keys())
        if list(self.cb_dev["values"]) != devs:
            self.cb_dev["values"] = devs
            if self.var_dev.get() not in devs:
                self.var_dev.set(devs[0])
        target_label = self.var_dev.get() or devs[0]
        target_key = labels.get(target_label, target_label)
        rows = [r for r in rows if self._device_key(r) == target_key] or rows
        mins = dict(WINDOWS)[self.var_win.get()]
        if mins:
            t_end = rows[-1]["ts"]
            rows = [r for r in rows if (t_end - r["ts"]).total_seconds() <= mins * 60]
        rows.sort(key=lambda r: r["ts"])
        return rows

    def on_move(self, ev) -> None:
        self._hover = (ev.x, ev.y)
        self.redraw()

    # ---------- 曲线参数（v1.32：按设备类型动态勾选）
    def _on_view_changed(self) -> None:
        self._refresh_series_controls()
        self.redraw()
        self._update_kpi()

    # ---------- 固定显示窗口（v1.35：任务管理器式 X 轴）
    def _disp_mins(self, var, default: int) -> int:
        try:
            v = int(str(var.get()).strip() or default)
        except ValueError:
            v = default
        return min(max(v, 1), 5760)

    def _axis_span(self, rows: list[dict]) -> tuple:
        """X 轴固定窗口（任务管理器式）：右端 = 最新数据时刻；
        跨度 = clamp(窗口选择或自然跨度, 最小显示, 最大显示) 分钟，左侧允许留白。"""
        t1 = rows[-1]["ts"]
        mins = dict(WINDOWS)[self.var_win.get()]
        natural = mins * 60 if mins else max((t1 - rows[0]["ts"]).total_seconds(), 1.0)
        lo = self._disp_mins(self.var_disp_min, 5) * 60
        hi = self._disp_mins(self.var_disp_max, 180) * 60
        if hi < lo:
            hi = lo
        span = min(max(natural, lo), hi)
        return t1 - dt.timedelta(seconds=span), t1, span

    def _on_disp_changed(self, *_a) -> None:
        """最小/最大显示时间变更：自动持久化 + 防抖重画。"""
        self._save_disp_cfg()
        if getattr(self, "_disp_job", ""):
            self.after_cancel(self._disp_job)
        self._disp_job = self.after(150, self.redraw)

    def _save_disp_cfg(self) -> None:
        try:
            dk.save_display_cfg(APP_DIR / "配置" / "显示参数.json",
                               {"win_min": self._disp_mins(self.var_disp_min, 5),
                                "win_max": self._disp_mins(self.var_disp_max, 180)})
        except Exception:
            pass

    def _series_defs_for(self, rows: list[dict], type_code: int | None = None) -> list[dict]:
        code = type_code
        if code is None and rows:
            code = rows[-1].get("type_code")
        if code is None:
            try:
                code = self._home_sensor_code()
            except Exception:                       # noqa: BLE001
                code = None
        strain = code in ep.STRAIN_TYPES or any(
            any(v is not None for v in (r.get("f") or [])) for r in rows)
        if strain:
            defs = []
            has_f = [any(len(r.get("f") or []) > i and r["f"][i] is not None
                         for r in rows) for i in range(4)]
            has_t = [any(len(r.get("t") or []) > i and r["t"][i] is not None
                         for r in rows) for i in range(4)]
            for i, (ch, col) in enumerate(CH_COLORS.items()):
                if has_f[i]:
                    defs.append({"id": f"f{i}", "label": f"频率 {ch}", "legend": ch,
                                 "unit": "计数", "color": col, "field": "f",
                                 "index": i, "width": 2, "dash": None})
            for i, (ch, col) in enumerate(CH_COLORS.items()):
                if has_t[i]:
                    defs.append({"id": f"t{i}", "label": f"温度 CH{i + 1}",
                                 "legend": f"T{i + 1}", "unit": "℃", "color": col,
                                 "field": "t", "index": i, "width": 1,
                                 "dash": (4, 2)})
            if not defs:
                for i, (ch, col) in enumerate(CH_COLORS.items()):
                    defs.append({"id": f"f{i}", "label": f"频率 {ch}", "legend": ch,
                                 "unit": "计数", "color": col, "field": "f",
                                 "index": i, "width": 2, "dash": None})
                for i, (ch, col) in enumerate(CH_COLORS.items()):
                    defs.append({"id": f"t{i}", "label": f"温度 CH{i + 1}",
                                 "legend": f"T{i + 1}", "unit": "℃", "color": col,
                                 "field": "t", "index": i, "width": 1,
                                 "dash": (4, 2)})
            return defs
        keys: list[str] = []
        for r in rows:
            for k, v in (r.get("values") or {}).items():
                if (isinstance(v, (int, float)) and not isinstance(v, bool)
                        and not _series_noise_key(k) and k not in keys):
                    keys.append(k)
        if not keys:
            keys = list(TYPE_VALUE_FIELDS.get(code if code is not None else -1, []))
        defs = []
        for i, k in enumerate(keys[:8]):
            defs.append({"id": f"v:{k}", "label": k, "legend": k,
                         "unit": series_unit(k),
                         "color": GENERIC_COLORS[i % len(GENERIC_COLORS)],
                         "field": "values", "key": k, "width": 2, "dash": None})
        return defs

    def _refresh_series_controls(self) -> None:
        if not hasattr(self, "series_frame"):
            return
        rows = self.rows() if self.rec else []
        defs = self._series_defs_for(rows)
        sig = tuple((d["id"], d["label"], d["color"], d["field"],
                     d.get("index"), d.get("key"), d.get("dash"), d.get("unit"))
                    for d in defs)
        if sig == getattr(self, "_series_sig", None):
            return
        old = {k: v.get() for k, v in getattr(self, "var_series", {}).items()}
        self._series_defs = defs
        self._series_sig = sig
        for w in self.series_frame.winfo_children():
            w.destroy()
        tk.Label(self.series_frame, text="曲线参数", bg=CARD, fg="#1E3A8A",
                 font=("Microsoft YaHei UI", 9, "bold")).pack(
                     side="left", padx=(14, 8), pady=6)
        self.var_series = {}
        if not defs:
            tk.Label(self.series_frame, text="收到数据后按设备类型列出可勾选的参数",
                     bg=CARD, fg=SUB, font=UI).pack(side="left", pady=6)
            return
        for d in defs:
            var = tk.BooleanVar(value=old.get(d["id"], True))
            self.var_series[d["id"]] = var
            tk.Checkbutton(self.series_frame, text=d["label"], variable=var,
                           bg=CARD, fg=d["color"], activebackground=CARD,
                           activeforeground=d["color"], selectcolor=CARD,
                           font=("Microsoft YaHei UI", 9, "bold"),
                           command=self.redraw).pack(side="left", padx=(0, 8), pady=6)

    def _selected_series(self) -> list[dict]:
        out = []
        for d in getattr(self, "_series_defs", []):
            var = getattr(self, "var_series", {}).get(d["id"])
            if var is None or var.get():
                out.append(d)
        return out

    @staticmethod
    def _series_value(d: dict, r: dict):
        if d["field"] == "f":
            arr = r.get("f") or []
            return arr[d["index"]] if len(arr) > d["index"] else None
        if d["field"] == "t":
            arr = r.get("t") or []
            return arr[d["index"]] if len(arr) > d["index"] else None
        return (r.get("values") or {}).get(d["key"])

    @staticmethod
    def _fmt_series(d: dict, v) -> str:
        if v is None:
            return "—"
        if d["field"] == "f":
            return f"{v:,.0f}"
        if d["field"] == "t":
            return f"{v:g}"
        if isinstance(v, bool):
            return str(v)
        if isinstance(v, (int, float)):
            return f"{v:g}"
        return str(v)

    def _draw_segments(self, c, pts, color: str, width: int, dash) -> None:
        opts = {"fill": color, "width": width, "smooth": False}
        if dash:
            opts["dash"] = dash
        seg = []
        for p in pts + [None]:
            if p is None:
                if len(seg) > 1:
                    c.create_line(*[q for xy in seg for q in xy], **opts)
                elif len(seg) == 1:
                    sx, sy = seg[0]
                    c.create_oval(sx - 2, sy - 2, sx + 2, sy + 2, fill=color, outline="")
                seg = []
            else:
                seg.append(p)

    def _plot_series(self, c, rows, d: dict, ymap, px) -> None:
        pts, prev = [], None
        for r in rows:
            v = self._series_value(d, r)
            if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
                prev = None
                continue
            if d["field"] == "f" and v < MIN_FREQ:
                prev = None
                continue
            if prev is not None and (r["ts"] - prev).total_seconds() > GAP_S:
                pts.append(None)
            pts.append((px(r["ts"]), ymap(float(v))))
            prev = r["ts"]
        self._draw_segments(c, pts, d["color"], d.get("width", 2), d.get("dash"))

    def _draw_time_axis(self, c, t0, t1, px, span, x0, x1, y0, y1, h) -> None:
        """时间轴对齐 t0~t1（固定窗口；跨度大时自动带日期）。"""
        step = pick_step(span)
        fmt = ("%H:%M:%S" if span <= 3600
               else "%H:%M" if span <= 21600 else "%m-%d %H:%M")
        t, ticks = t0, []
        while t <= t1 and len(ticks) < 12:
            ticks.append(t)
            t += dt.timedelta(seconds=step)
        for t in ticks:
            x = px(t)
            c.create_line(x, y0, x, y1, fill="#F3F4F6")
            c.create_text(x, y1 + 14, text=t.strftime(fmt), fill=SUB,
                          font=("Microsoft YaHei UI", 8))
        c.create_text((x0 + x1) / 2, h - 12, text="时间", fill=SUB,
                      font=("Microsoft YaHei UI", 9))

    def _hover_series(self, c, rows, sel, px, ymaps, x0, x1, y0, y1, t0, span) -> None:
        hov = self._hover
        if not (hov and x0 <= hov[0] <= x1) or not rows:
            return
        frac = (hov[0] - x0) / max(x1 - x0, 1)
        target = t0 + dt.timedelta(seconds=frac * span)
        if target < rows[0]["ts"] - dt.timedelta(seconds=1):
            return  # 落在左侧留白区（固定窗口比数据长）不显示提示框
        r = min(rows, key=lambda x: abs((x["ts"] - target).total_seconds()))
        x = px(r["ts"])
        c.create_line(x, y0, x, y1, fill="#9CA3AF", dash=(4, 3))
        lines = [f"{r['ts']:%m-%d %H:%M:%S}  {r.get('dev', '')}"]
        if r.get("type_name") and not any(d["field"] == "f" for d in sel):
            lines[0] += f"  {r.get('type_name')}"
        for d in sel:
            v = self._series_value(d, r)
            if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
                continue
            if d["field"] == "f" and v < MIN_FREQ:
                continue
            y = ymaps[d["id"]](float(v))
            c.create_oval(x - 4, y - 4, x + 4, y + 4, outline=d["color"], width=2, fill=CARD)
            if d["field"] in ("f", "t"):
                unit = f" {d['unit']}" if d.get("unit") else ""
                lines.append(f"{d['label']}   {self._fmt_series(d, v)}{unit}")
            else:
                lines.append(f"{d['label']}   {self._fmt_series(d, v)}")
        if len(lines) == 1:
            lines.append("（所选参数在该点没有数值）")
        from tkinter import font as tkfont
        fnt = tkfont.Font(family="Microsoft YaHei UI", size=8, weight="bold")
        tw = max(fnt.measure(t) for t in lines) + 24
        th = 20 * len(lines) + 14
        bx = x + 12 if x + 12 + tw < x1 else x - 12 - tw
        by = y0 + 10
        c.create_rectangle(bx, by, bx + tw, by + th, fill="#FFFFFF", outline="#D1D5DB")
        for i, text in enumerate(lines):
            c.create_text(bx + 12, by + 12 + i * 20, text=text, anchor="w", fill=INK,
                          font=("Microsoft YaHei UI", 8, "bold" if i == 0 else "normal"))

    @staticmethod
    def _axis_title(sel, axis: int, unit: str) -> str:
        ds = [d for d in sel if d.get("axis", 0) == axis]
        if not ds:
            return ""
        if len(ds) == 1:
            return ds[0]["label"]
        if unit == "℃":
            return "温度（℃）"
        if unit == "°":
            return "角度（°）"
        if unit:
            return unit
        return " / ".join(d["label"] for d in ds)

    # ---------- 画图
    def redraw(self) -> None:
        c, w, h = self.canvas, self.canvas.winfo_width(), self.canvas.winfo_height()
        c.delete("all")
        if w < 240 or h < 160:
            return
        rows = self.rows()
        if not rows:
            c.create_text(w / 2, h / 2, text="还没有数据 —— 点右上角「开始采集」",
                          fill=SUB, font=("Microsoft YaHei UI", 12))
            return
        t0, t1, span = self._axis_span(rows)
        plot_rows = [r for r in rows if t0 <= r["ts"] <= t1] or rows
        self._refresh_series_controls()
        sel = self._selected_series()
        if not sel:
            c.create_text(w / 2, h / 2,
                          text="在上方「曲线参数」里勾选要显示的参数",
                          fill=SUB, font=("Microsoft YaHei UI", 12))
            return
        code = rows[-1].get("type_code")
        strain_like = code in ep.STRAIN_TYPES or any(
            any(v is not None for v in (r.get("f") or [])) for r in rows)
        if not strain_like:
            self._redraw_generic(rows, sel)
            return
        fsel = [d for d in sel if d["field"] == "f"]
        tsel = [d for d in sel if d["field"] == "t"]
        if not fsel and not tsel:
            c.create_text(w / 2, h / 2, text="勾选的参数不适用于当前设备",
                          fill=SUB, font=("Microsoft YaHei UI", 12))
            return

        fv = [v for d in fsel for r in plot_rows for v in [self._series_value(d, r)]
              if isinstance(v, (int, float)) and not isinstance(v, bool)
              and v >= MIN_FREQ] or [0, 1]
        tv = [v for d in tsel for r in plot_rows for v in [self._series_value(d, r)]
              if isinstance(v, (int, float)) and not isinstance(v, bool)] or [0, 1]
        flo, fhi, fstep = nice_axis(min(fv), max(fv))
        tlo, thi, tstep = nice_axis(min(tv), max(tv), pad=0.15, ticks=4)
        L, T, B = 74, 52, 46
        has_right = bool(fsel and tsel)
        R = 78 if has_right else 30
        x0, x1, y0, y1 = L, w - R, T, h - B

        def px(ts):
            return x0 + (ts - t0).total_seconds() / span * (x1 - x0)

        def pyf(v):
            return y1 - (v - flo) / (fhi - flo) * (y1 - y0)

        def pyt(v):
            return y1 - (v - tlo) / (thi - tlo) * (y1 - y0)

        if fsel:
            lo0, hi0, step0 = flo, fhi, fstep
            primary = pyf
            left_title, left_color = "频率（计数）", INK
        else:
            lo0, hi0, step0 = tlo, thi, tstep
            primary = pyt
            left_title, left_color = "温度（℃）", "#6E8C63"
        dec = 0 if step0 >= 1 else (2 if step0 < 0.5 else 1)
        v = lo0
        while v <= hi0 + 1e-9:
            y = primary(v)
            c.create_line(x0, y, x1, y, fill=GRID)
            c.create_text(x0 - 8, y, text=f"{v:,.{dec}f}", anchor="e", fill=SUB,
                          font=("Microsoft YaHei UI", 8))
            v += step0
        if has_right:
            tdec = 2 if tstep < 0.5 else 1
            v = tlo
            while v <= thi + 1e-9:
                c.create_text(x1 + 8, pyt(v), text=f"{v:.{tdec}f}", anchor="w",
                              fill="#6E8C63", font=("Microsoft YaHei UI", 8))
                v += tstep

        self._draw_time_axis(c, t0, t1, px, span, x0, x1, y0, y1, h)
        for d in sel:
            ymap = pyf if d["field"] == "f" else pyt
            self._plot_series(c, plot_rows, d, ymap, px)
        c.create_text(x0 - 8, y0 - 10, text=left_title, anchor="sw",
                      fill=left_color, font=("Microsoft YaHei UI", 9, "bold"))
        if has_right:
            c.create_text(x1 + 8, y0 - 10, text="温度（℃）", anchor="se",
                          fill="#6E8C63", font=("Microsoft YaHei UI", 9, "bold"))

        lx = x0 + 6
        for d in sel:
            dash = d.get("dash")
            kw = {"dash": dash} if dash else {}
            c.create_line(lx, y0 - 32, lx + 18, y0 - 32, fill=d["color"],
                          width=d.get("width", 2), **kw)
            c.create_text(lx + 22, y0 - 32, text=d["legend"], anchor="w", fill=SUB,
                          font=("Microsoft YaHei UI", 8))
            lx += max(48, 12 * len(d["legend"]) + 32)
        self._hover_series(c, plot_rows, sel, px,
                           {d["id"]: (pyf if d["field"] == "f" else pyt) for d in sel},
                           x0, x1, y0, y1, t0, span)

    def _redraw_generic(self, rows: list[dict], sel: list[dict] | None = None) -> None:
        """非应力应变/裂缝类型：只画勾选的数值字段；按单位最多分成左右两轴。"""
        c, w, h = self.canvas, self.canvas.winfo_width(), self.canvas.winfo_height()
        if sel is None:
            sel = self._selected_series()
        if not sel:
            c.create_text(w / 2, h / 2,
                          text="在上方「曲线参数」里勾选要显示的参数",
                          fill=SUB, font=("Microsoft YaHei UI", 12))
            return
        units: list[str] = []
        for d in sel:
            u = d.get("unit") or ""
            if u not in units:
                units.append(u)
        axis_count = 1 if len(units) <= 1 else 2
        for d in sel:
            u = d.get("unit") or ""
            d["axis"] = 1 if (axis_count == 2 and u != units[0]) else 0

        t0, t1, span = self._axis_span(rows)
        plot_rows = [r for r in rows if t0 <= r["ts"] <= t1] or rows
        vals: dict[int, list[float]] = {0: [], 1: []}
        for d in sel:
            for r in plot_rows:
                v = self._series_value(d, r)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    vals[d["axis"]].append(float(v))
        if not vals[0] and not vals[1]:
            last = plot_rows[-1]
            c.create_text(w / 2, h / 2,
                          text=f"{last.get('type_name') or '传感器'}：所选参数没有数值\n"
                               f"{last.get('values') or ''}",
                          fill=SUB, font=("Microsoft YaHei UI", 11), justify="center")
            return

        specs: dict[int, tuple[float, float, float]] = {}
        for ax in (0, 1):
            if ax == 1 and axis_count < 2:
                continue
            arr = vals[ax]
            if not arr:
                specs[ax] = (0.0, 1.0, 0.1)
                continue
            u = units[0] if ax == 0 else next(
                (d.get("unit") or "" for d in sel if d["axis"] == ax), "")
            pad = 0.15 if u in ("℃", "°") else 0.08
            specs[ax] = nice_axis(min(arr), max(arr), pad=pad,
                                  ticks=4 if pad == 0.15 else 5)

        L, T, B = 74, 52, 46
        R = 78 if axis_count == 2 else 30
        x0, x1, y0, y1 = L, w - R, T, h - B

        def px(ts):
            return x0 + (ts - t0).total_seconds() / span * (x1 - x0)

        def makepy(ax):
            lo, hi, _step = specs[ax]
            return lambda v: y1 - (v - lo) / (hi - lo) * (y1 - y0)

        py0 = makepy(0)
        py1 = makepy(1) if 1 in specs else py0

        lo0, hi0, step0 = specs[0]
        dec = 0 if step0 >= 1 else (2 if step0 < 0.5 else 1)
        v = lo0
        while v <= hi0 + 1e-9:
            y = py0(v)
            c.create_line(x0, y, x1, y, fill=GRID)
            c.create_text(x0 - 8, y, text=f"{v:,.{dec}f}", anchor="e", fill=SUB,
                          font=("Microsoft YaHei UI", 8))
            v += step0
        if 1 in specs:
            lo1, hi1, step1 = specs[1]
            dec1 = 0 if step1 >= 1 else (2 if step1 < 0.5 else 1)
            v = lo1
            while v <= hi1 + 1e-9:
                c.create_text(x1 + 8, py1(v), text=f"{v:,.{dec1}f}", anchor="w",
                              fill="#6E8C63", font=("Microsoft YaHei UI", 8))
                v += step1

        self._draw_time_axis(c, t0, t1, px, span, x0, x1, y0, y1, h)
        for d in sel:
            self._plot_series(c, plot_rows, d, py0 if d["axis"] == 0 else py1, px)
        left_title = self._axis_title(sel, 0, units[0] if units else "")
        c.create_text(x0 - 8, y0 - 10, text=left_title or "数值", anchor="sw",
                      fill=INK, font=("Microsoft YaHei UI", 9, "bold"))
        if axis_count == 2:
            right_title = self._axis_title(sel, 1, units[1] if len(units) > 1 else "")
            c.create_text(x1 + 8, y0 - 10, text=right_title or "数值", anchor="se",
                          fill="#6E8C63", font=("Microsoft YaHei UI", 9, "bold"))

        lx = x0 + 6
        for d in sel:
            c.create_line(lx, y0 - 32, lx + 18, y0 - 32, fill=d["color"],
                          width=d.get("width", 2))
            c.create_text(lx + 22, y0 - 32, text=d["label"], anchor="w", fill=SUB,
                          font=("Microsoft YaHei UI", 8))
            lx += max(70, 12 * len(d["label"]) + 34)
        self._hover_series(c, plot_rows, sel, px,
                           {d["id"]: (py0 if d["axis"] == 0 else py1) for d in sel},
                           x0, x1, y0, y1, t0, span)


class ParseTab(ttk.Frame):
    """文件解析页：一份数据文件 → 概览 / 明细 / 三种导出。"""

    def __init__(self, master, app: App):
        super().__init__(master, style="TFrame")
        self.app = app
        self.path: Path | None = None
        self.df: pd.DataFrame | None = None
        self.meta: dict = {}
        self.busy = False

        top = tk.Frame(self, bg=CARD)
        top.pack(fill="x", pady=(0, 8))
        ttk.Button(top, text="选择数据文件…", command=self.pick).pack(side="left", padx=12, pady=10)
        self.var_file = tk.StringVar(value="（未选择）")
        tk.Label(top, textvariable=self.var_file, bg=CARD, fg=SUB, font=UI
                 ).pack(side="left", padx=(0, 12))
        self.btn_xlsx = ttk.Button(top, text="导出 Excel", command=lambda: self.export("xlsx"))
        self.btn_html = ttk.Button(top, text="导出交互 HTML", command=lambda: self.export("html"))
        self.btn_png = ttk.Button(top, text="出分析图", command=lambda: self.export("png"))
        for b in (self.btn_xlsx, self.btn_html, self.btn_png):
            b.pack(side="right", padx=(0, 8), pady=10)
            b.state(["disabled"])

        # 第二行：设备时钟校正（设备 RTC 走偏时把整段时间平移）
        row2 = tk.Frame(self, bg=CARD)
        row2.pack(fill="x", pady=(0, 8))
        tk.Label(row2, text="时钟校正(小时)", bg=CARD, fg=SUB, font=UI
                 ).pack(side="left", padx=(12, 4))
        self.var_shift = tk.StringVar(value="0")
        tk.Entry(row2, textvariable=self.var_shift, width=8, font=UI,
                 relief="flat", bg="#F2F6FB").pack(side="left", ipady=3)
        ttk.Button(row2, text="重新解析", command=self.reparse).pack(side="left", padx=8)
        self.btn_auto = ttk.Button(row2, text="按保存时间校正…", command=self.auto_shift)
        self.btn_auto.pack(side="left")
        self.btn_auto.state(["disabled"])
        self.var_hint = tk.StringVar(value="")
        tk.Label(row2, textvariable=self.var_hint, bg=CARD, fg="#B45F06", font=UI
                 ).pack(side="left", padx=10)

        panes = ttk.Panedwindow(self, orient="horizontal")
        panes.pack(fill="both", expand=True)

        left = tk.Frame(panes, bg=CARD)
        self.txt = tk.Text(left, width=52, wrap="word", bg=CARD, relief="flat",
                           font=("Microsoft YaHei UI", 9), padx=12, pady=10)
        self.txt.pack(fill="both", expand=True)
        panes.add(left, weight=1)

        right = tk.Frame(panes, bg=CARD)
        cols = ("no", "ts", "f1", "f2", "f3", "f4", "t1", "t2")
        heads = ("#", "时间", "CH1", "CH2", "CH3", "CH4", "T1", "T2")
        widths = (44, 132, 62, 62, 62, 62, 50, 50)
        self.tree = ttk.Treeview(right, columns=cols, show="headings", height=20)
        for c, hd, w in zip(cols, heads, widths):
            self.tree.heading(c, text=hd)
            self.tree.column(c, width=w, anchor="e" if c != "ts" else "w")
        sb = ttk.Scrollbar(right, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        panes.add(right, weight=2)

        self.summary("选一份 .txt 数据文件（155 字节块或 64 字节包都行），这里会列出采集板、时段、通道概况。\n")

    def summary(self, text: str) -> None:
        self.txt.delete("1.0", "end")
        self.txt.insert("1.0", text)

    def pick(self) -> None:
        path = filedialog.askopenfilename(title="选择数据文件",
                                          filetypes=[("数据文件", "*.txt"), ("全部", "*.*")])
        if not path:
            return
        self.open_path(Path(path))

    def open_path(self, path: Path) -> None:
        """直接打开指定文件（也用于命令行参数 / 拖进去的路径）。"""
        self.path = Path(path)
        self.var_file.set(self.path.name)
        self.summary(f"正在解析 {self.path.name} …\n")
        self.app.say(f"解析 {self.path.name}")
        # 时钟校正在主线程读好再交给后台线程：Tk 变量不能跨线程访问
        threading.Thread(target=self._parse, args=(self._shift(),), daemon=True).start()

    def _parse(self, shift: float = 0.0) -> None:
        try:
            df, meta = onefile.load(self.path, shift_hours=shift)
            self.app.log_event("INFO", "parse", "parse.file_loaded",
                               f"文件解析成功：{self.path.name}（{len(df):,} 条）",
                               {"path": str(self.path), "records": len(df),
                                "devices": meta.get("devices"),
                                "format": meta.get("fmt")})
            self.after(0, lambda: self.show(df, meta))
        except Exception as exc:
            msg = f"解析失败：{exc}\n\n{traceback.format_exc()}"
            self.app.log_event("ERROR", "parse", "parse.file_failed",
                               f"文件解析失败：{self.path.name}：{exc}",
                               {"path": str(self.path), "traceback": traceback.format_exc()})
            self.after(0, lambda: self.summary(msg))

    def _shift(self) -> float:
        try:
            return float(self.var_shift.get() or 0)
        except ValueError:
            return 0.0

    def reparse(self) -> None:
        if self.path is not None:
            self.open_path(self.path)

    def auto_shift(self) -> None:
        """按"文件保存时间 − 末条时间戳"估算设备时钟偏差并应用。"""
        if self.path is None or self.df is None:
            return
        saved = dt.datetime.fromtimestamp(self.path.stat().st_mtime)
        last = self.df.ts.max().to_pydatetime()
        diff = (saved - last).total_seconds() / 3600
        if abs(diff) < 0.05:
            self.var_hint.set("设备时钟与文件保存时间基本一致，无需校正")
            return
        self.var_shift.set(f"{diff:.2f}")
        self.reparse()

    def show(self, df: pd.DataFrame, meta: dict) -> None:
        self.df, self.meta = df, meta
        for b in (self.btn_xlsx, self.btn_html, self.btn_png):
            b.state(["!disabled"])

        t0, t1 = df.ts.iloc[0], df.ts.iloc[-1]
        hours = (t1 - t0).total_seconds() / 3600
        devices = meta.get("devices") or []
        if len(devices) > 1:
            types = meta.get("device_types") or {}
            modules = meta.get("device_modules") or {}
            board_txt = "　".join(
                f"{vz.board_label({'device': d, 'board_type': types.get(d)})}"
                f"（{int(g.shape[0]):,} 条，模块 {modules.get(d, '—')}）"
                for d, g in df.groupby("Device", sort=False))
        else:
            board_txt = (f"板 {vz.board_label(meta)}"
                         f"（类型 {meta.get('board_type', '?')}）　模块 {meta.get('module', '—')}")
        lines = [
            f"文件：{meta['name']}",
            f"格式：{meta.get('fmt', '?')}　{board_txt}",
            f"记录：{len(df):,} 条　时段：{t0:%Y-%m-%d %H:%M:%S} → {t1:%m-%d %H:%M:%S}（{hours:.1f} 小时）",
            f"采样：间隔中位 {df.Interval.median():.2f} s　最大间隔 {df.Interval.max():.1f} s",
            f"零值 / 异常：{int((df['Note'] != '').sum())} 条",
            "",
        ]
        # 多块板混在一个文件里时，统计必须按板分开算，否则 CH1 在 7,820 与 11,222
        # 之间来回跳，范围会被拉成一条没意义的宽带
        groups = (list(df.groupby("Device", sort=False)) if len(devices) > 1
                  else [(None, df)])
        for dev, sub in groups:
            if dev:
                lines.append(f"—— 板 {dev}：{len(sub):,} 条 "
                             f"{sub.ts.iloc[0]:%m-%d %H:%M:%S} → {sub.ts.iloc[-1]:%m-%d %H:%M:%S}")
            lines.append("通道        首值        末值      变化        范围            σ")
            for ch in vz.CHANNELS:
                s = sub[f"Freq_{ch}"].astype(float).where(lambda x: x >= MIN_FREQ).dropna()
                if not len(s):
                    lines.append(f"{ch}    ——  未接入")
                    continue
                # σ 用"剔除单点离群后"的口径，否则一次接触不良就把标准差拉到几百
                keep = (s - s.median()).abs() <= vz.OUTLIER_COUNTS
                lines.append(
                    f"{ch}   {s.iloc[0]:>9,.0f} {s.iloc[-1]:>9,.0f} {s.iloc[-1] - s.iloc[0]:>+8,.0f}  "
                    f"{s.min():>7,.0f}~{s.max():<7,.0f} {s[keep].std():>6.2f}")
            lines.append("")
            for ch in vz.CHANNELS:
                s = sub[f"Temp_{ch}"].astype(float).where(lambda x: x > 0).dropna()
                if len(s):
                    lines.append(f"温度 {ch}：{s.iloc[0]:.2f} → {s.iloc[-1]:.2f} ℃"
                                 f"（{s.min():.2f}~{s.max():.2f}）")
            lines.append("")
        check = meta.get("checks", {})
        if check:
            lines.append("")
            lines.append("校验：" + "　".join(f"{k}={'✓' if v else '✗'}" for k, v in check.items()))
        self.summary("\n".join(lines) + "\n")

        self.tree.delete(*self.tree.get_children())
        for row in df.head(500).itertuples(index=False):
            self.tree.insert("", "end", values=(
                row.No, f"{row.ts:%m-%d %H:%M:%S}",
                int(row.Freq_CH1) if row.Freq_CH1 == row.Freq_CH1 else "",
                int(row.Freq_CH2) if row.Freq_CH2 == row.Freq_CH2 else "",
                int(row.Freq_CH3) if row.Freq_CH3 == row.Freq_CH3 else "",
                int(row.Freq_CH4) if row.Freq_CH4 == row.Freq_CH4 else "",
                f"{row.Temp_CH1:.2f}" if row.Temp_CH1 == row.Temp_CH1 else "",
                f"{row.Temp_CH2:.2f}" if row.Temp_CH2 == row.Temp_CH2 else "",
            ))
        self.app.say(f"{meta['name']}：{len(df):,} 条已解析")

    def export(self, kind: str) -> None:
        if self.df is None or self.busy:
            return
        stem = self.path.stem
        if kind == "xlsx":
            out = filedialog.asksaveasfilename(defaultextension=".xlsx",
                                               initialfile=f"{stem}_解析.xlsx",
                                               filetypes=[("Excel", "*.xlsx")])
            if not out:
                return
            fn = lambda: vz.write_workbook(self.df, self.meta, Path(out))  # noqa: E731
            label = "Excel"
        elif kind == "html":
            out = filedialog.asksaveasfilename(defaultextension=".html",
                                               initialfile=f"{stem}_交互图.html",
                                               filetypes=[("HTML", "*.html")])
            if not out:
                return
            fn = lambda: htmlgen.build(self.path, Path(out))  # noqa: E731
            label = "交互 HTML"
        else:
            out = filedialog.asksaveasfilename(defaultextension=".png",
                                               initialfile=f"{stem}_分析图.png",
                                               filetypes=[("PNG", "*.png")])
            if not out:
                return
            fn = lambda: onefile.render(self.df, self.meta, Path(out),  # noqa: E731
                                        f"{vz.board_label(self.meta)} 单文件分析")
            label = "分析图"

        self.busy = True
        self.app.say(f"正在导出 {label} …")

        def work():
            try:
                fn()
                self.after(0, lambda: self.app.say(f"{label} 已保存：{out}"))
            except Exception as exc:
                err = f"{exc}\n\n{traceback.format_exc()}"
                self.after(0, lambda: messagebox.showerror("导出失败", err))
                self.after(0, lambda: self.app.say(f"{label} 导出失败"))
            finally:
                self.after(0, lambda: setattr(self, "busy", False))

        threading.Thread(target=work, daemon=True).start()


class CompareTab(ttk.Frame):
    """多文件对比页：挑几份文件 → 生成对比工作簿。"""

    def __init__(self, master, app: App):
        super().__init__(master, style="TFrame")
        self.app = app
        self.files: list[Path] = []

        top = tk.Frame(self, bg=CARD)
        top.pack(fill="x", pady=(0, 8))
        ttk.Button(top, text="添加文件…", command=self.add).pack(side="left", padx=12, pady=10)
        ttk.Button(top, text="移除选中", command=self.remove).pack(side="left", padx=4)
        ttk.Button(top, text="清空", command=self.clear).pack(side="left", padx=4)
        ttk.Button(top, text="生成对比工作簿", command=self.build).pack(side="right", padx=12)

        body = ttk.Panedwindow(self, orient="horizontal")
        body.pack(fill="both", expand=True)
        left = tk.Frame(body, bg=CARD)
        self.lb = tk.Listbox(left, bg=CARD, relief="flat", font=UI, activestyle="none",
                             selectmode="extended", highlightthickness=0)
        self.lb.pack(fill="both", expand=True, padx=8, pady=8)
        body.add(left, weight=1)

        right = tk.Frame(body, bg=CARD)
        self.log = tk.Text(right, bg=CARD, relief="flat", font=("Consolas", 9),
                           padx=12, pady=10, wrap="word")
        self.log.pack(fill="both", expand=True)
        body.add(right, weight=2)
        self.note("把要对比的几份 .txt 加进来（顺序就是并排顺序），这里会显示每份文件的摘要和生成结果。\n")

    def note(self, text: str) -> None:
        self.log.insert("end", text + ("\n" if not text.endswith("\n") else ""))
        self.log.see("end")

    def add(self) -> None:
        paths = filedialog.askopenfilenames(title="选择数据文件",
                                            filetypes=[("数据文件", "*.txt"), ("全部", "*.*")])
        for p in paths:
            path = Path(p)
            if path in self.files:
                continue
            self.files.append(path)
            self.lb.insert("end", f"{len(self.files):02d}  {path.name}")
        self.app.say(f"已加入 {len(self.files)} 份文件")

    def remove(self) -> None:
        for i in reversed(self.lb.curselection()):
            self.lb.delete(i)
            del self.files[i]

    def clear(self) -> None:
        self.lb.delete(0, "end")
        self.files.clear()

    def build(self) -> None:
        if len(self.files) < 1:
            messagebox.showinfo("提示", "先添加至少一份数据文件")
            return
        out = filedialog.asksaveasfilename(defaultextension=".xlsx",
                                           initialfile="多设备整合数据.xlsx",
                                           filetypes=[("Excel", "*.xlsx")])
        if not out:
            return
        paths = list(self.files)
        self.note(f"开始处理 {len(paths)} 份文件…")
        self.app.say("正在生成对比工作簿…")
        self.app.log_event("INFO", "compare", "compare.start",
                           f"开始生成多文件对比工作簿（{len(paths)} 份）",
                           {"paths": paths, "output": out})

        def work():
            try:
                entries = multi.load(paths)
                for e in entries:
                    self.after(0, lambda e=e: self.note(
                        f"  · {e['name']}　{e['device']}（类型 {e['meta'].get('board_type', '?')}）"
                        f"　{len(e['df']):,} 条　{e['start']:%m-%d %H:%M} → {e['end']:%m-%d %H:%M}"))
                multi.build(entries, Path(out))
                self.app.log_event("INFO", "compare", "compare.built",
                                   f"多文件对比工作簿生成完成：{out}",
                                   {"output": out, "files": len(entries)})
                self.after(0, lambda: self.note(f"完成：{out}"))
                self.after(0, lambda: self.app.say(f"对比工作簿已保存：{out}"))
            except Exception as exc:
                err = f"{exc}\n\n{traceback.format_exc()}"
                self.app.log_event("ERROR", "compare", "compare.build_failed",
                                   f"生成对比工作簿失败：{exc}",
                                   {"paths": paths, "traceback": traceback.format_exc()})
                self.after(0, lambda: self.note(err))
                self.after(0, lambda: messagebox.showerror("生成失败", err))

        threading.Thread(target=work, daemon=True).start()


class DatabaseTab(ttk.Frame):
    """数据库页：以主板号为主键，把解析结果并进 SQLite；可导出「时间戳为列」的宽表。"""

    def __init__(self, master, app: "App"):
        super().__init__(master, padding=10)
        self.app = app
        self.db_path = _project_db()
        try:
            self.conn = db.connect(self.db_path)
        except Exception as exc:
            self.conn = None
            messagebox.showerror("数据库打不开", f"{self.db_path}\n\n{exc}")
        self._closing = False
        self._archive_busy = False
        self._archive_after_id = None
        self._visible_archives: dict[str, dict] = {}
        self._ui_queue: list = []
        self._ui_after_id = None

        self.var_stat = tk.StringVar(value="…")
        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=(0, 8))
        ttk.Button(bar, text="导入数据文件…", command=self.import_files).pack(side="left")
        ttk.Button(bar, text="刷新", command=self.refresh).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="合并所选板…", command=self.merge_selected).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="删除所选板…", command=self.drop_board).pack(side="left", padx=(6, 0))
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Button(bar, text="导出数据包…", command=self.export_pack).pack(side="left")
        ttk.Button(bar, text="导入数据包…", command=self.import_pack).pack(side="left", padx=(6, 0))
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Button(bar, text="导出宽表（时间戳为列）", command=self.export_wide).pack(side="left")
        ttk.Button(bar, text="导出长表 CSV", command=self.export_long).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="导出筛选结果…", command=self.export_filtered).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="导出原始报文…", command=self.export_raw).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="高级导出…", command=self.open_adv_export).pack(side="left", padx=(6, 0))
        ttk.Label(bar, textvariable=self.var_stat, style="Sub.TLabel").pack(side="right")

        body = ttk.Panedwindow(self, orient="horizontal")
        body.pack(fill="both", expand=True)

        left = ttk.Frame(body)
        tk.Label(left, text="板类型（按完整主板号解析）").pack(anchor="w", pady=(0, 2))
        self.var_type = tk.StringVar(value="（选择板类型）")
        self._type_labels: dict[str, int | None] = {
            "（选择板类型）": None, "全部类型": -1,
        }
        self.cb_type = ttk.Combobox(left, textvariable=self.var_type, state="readonly", width=18,
                                    values=list(self._type_labels))
        self.cb_type.pack(fill="x", pady=(0, 2))
        self.cb_type.bind("<<ComboboxSelected>>", lambda _e: self._on_type_changed())
        ttk.Label(left, text="也可在左侧项目树中展开项目，点击板类型直接打开",
                  style="Sub.TLabel", wraplength=180, justify="left").pack(anchor="w", pady=(0, 4))
        ttk.Button(left, text="转移到其他项目…", command=self.transfer_selected).pack(
            fill="x", pady=(0, 4))
        cols = ("board", "type", "n", "first", "last")
        self.tree = ttk.Treeview(left, columns=cols, show="headings", height=14,
                                 selectmode="extended")
        for c, t, w in (("board", "主板号", 108), ("type", "类型", 112),
                        ("n", "记录数", 64), ("first", "首条", 124), ("last", "末条", 124)):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="center")
        self.tree.pack(fill="both", expand=True)
        self.tree.tag_configure("archive", foreground="#8A8A8A", background="#F3F3F3")
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        arch_bar = ttk.Frame(left)
        arch_bar.pack(fill="x", pady=(4, 0))
        ttk.Button(arch_bar, text="导入归档…", command=self.import_archive_via_dialog).pack(side="left")
        ttk.Button(arch_bar, text="立即归档过期数据",
                   command=self.run_archive_now).pack(side="left", padx=(6, 0))
        ttk.Label(left, text="灰色行为超过 7 天的归档包：不可直接打开，只能导入查看。",
                  style="Sub.TLabel", wraplength=260, justify="left").pack(anchor="w", pady=(4, 0))
        body.add(left, weight=1)

        right = ttk.Frame(body)

        # ---- 分页工具条：每页 100/200 条，可翻页、跳转首末页
        pager = ttk.Frame(right)
        pager.pack(fill="x", pady=(0, 6))
        ttk.Label(pager, text="每页").pack(side="left")
        self.var_size = tk.StringVar(value="100")
        cb_size = ttk.Combobox(pager, textvariable=self.var_size,
                               values=("100", "200", "500", "1000"),
                               width=5, state="readonly")
        cb_size.pack(side="left", padx=(4, 2))
        cb_size.bind("<<ComboboxSelected>>", lambda _e: self.first_page())
        ttk.Label(pager, text="条").pack(side="left")

        ttk.Separator(pager, orient="vertical").pack(side="left", fill="y", padx=10)
        self.btn_first = ttk.Button(pager, text="首页", width=6, command=self.first_page)
        self.btn_prev = ttk.Button(pager, text="◀ 上一页", width=9, command=self.prev_page)
        self.btn_next = ttk.Button(pager, text="下一页 ▶", width=9, command=self.next_page)
        self.btn_last = ttk.Button(pager, text="末页", width=6, command=self.last_page)
        for b in (self.btn_first, self.btn_prev, self.btn_next, self.btn_last):
            b.pack(side="left", padx=2)

        self.var_page = tk.StringVar(value="第 0 / 0 页")
        ttk.Label(pager, textvariable=self.var_page, style="Sub.TLabel").pack(side="left", padx=10)
        ttk.Label(pager, text="跳至").pack(side="left")
        self.var_jump = tk.StringVar()
        ent = ttk.Entry(pager, textvariable=self.var_jump, width=5)
        ent.pack(side="left", padx=(4, 2))
        ent.bind("<Return>", lambda _e: self.jump_page())
        ttk.Button(pager, text="Go", width=4, command=self.jump_page).pack(side="left")
        ttk.Label(pager, text="页").pack(side="left", padx=(2, 0))

        self.var_tip = tk.StringVar(value="选中左边一块板（或「（全部）」）查看全部读数。")
        self.var_meta = tk.StringVar(value="")
        ttk.Label(right, textvariable=self.var_meta, style="Sub.TLabel",
                  wraplength=520, justify="left").pack(anchor="w", pady=(0, 2))

        # ---- 筛选条：时间 + 某个通道的数值区间（留空表示不限）
        flt = ttk.LabelFrame(right, text=" 筛选（时间窗 + 任意多条数值条件，条件之间是「且」） ",
                             padding=(8, 4))
        flt.pack(fill="x", pady=(0, 6))
        top = ttk.Frame(flt)
        top.pack(fill="x")
        ttk.Label(top, text="时间").pack(side="left")
        self.var_t0 = tk.StringVar()
        self.var_t1 = tk.StringVar()
        e0 = ttk.Entry(top, textvariable=self.var_t0, width=19)
        e0.pack(side="left", padx=(4, 2))
        ttk.Label(top, text="至").pack(side="left")
        e1 = ttk.Entry(top, textvariable=self.var_t1, width=19)
        e1.pack(side="left", padx=(2, 10))
        for w in (e0, e1):
            w.bind("<Return>", lambda _e: self.apply_filter())
        ttk.Button(top, text="＋ 条件", width=7, command=self.add_cond).pack(side="left")
        ttk.Button(top, text="应用", width=5, command=self.apply_filter).pack(side="left", padx=(8, 4))
        ttk.Button(top, text="清除", width=5, command=self.clear_filter).pack(side="left")

        self.cond_box = ttk.Frame(flt)
        self.cond_box.pack(fill="x", pady=(4, 0))
        self.conds: list[dict] = []
        self.add_cond()          # 默认给一条空条件，可直接填

        ttk.Label(right, textvariable=self.var_tip, style="Sub.TLabel",
                  wraplength=620, justify="left").pack(anchor="w", pady=(0, 6))

        pv_wrap = ttk.Frame(right)
        pv_wrap.pack(fill="both", expand=True)
        self.pv = ttk.Treeview(pv_wrap, columns=("board", "ts", "note"),
                               show="headings", height=18)
        ysb = ttk.Scrollbar(pv_wrap, orient="vertical", command=self.pv.yview)
        xsb = ttk.Scrollbar(pv_wrap, orient="horizontal", command=self.pv.xview)
        self.pv.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        self.pv.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        pv_wrap.rowconfigure(0, weight=1)
        pv_wrap.columnconfigure(0, weight=1)
        self._pv_value_cols: list[str] = []
        self._configure_preview_columns([])
        # 键盘也能翻页
        self.pv.bind("<Next>", lambda _e: self.next_page())
        self.pv.bind("<Prior>", lambda _e: self.prev_page())
        body.add(right, weight=3)

        self.page = 1
        self.total = 0
        self.filt = {"t0": None, "t1": None, "conds": []}
        self.refresh()
        self._archive_after_id = self.after(30000, self._archive_tick)
        self._ui_schedule_poll()

    # ---------------------------------------------------------------- 动作
    def set_project_db(self, db_path) -> None:
        """v1.40：切换项目时重连到该项目自己的数据库并刷新界面。"""
        try:
            if self.conn is not None:
                self.conn.close()
        except Exception:
            pass
        self.db_path = Path(db_path)
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = db.connect(self.db_path)
        except Exception as exc:
            self.conn = None
            messagebox.showerror("数据库打不开", f"{self.db_path}\n\n{exc}", parent=self)
            return
        self.var_type.set("（选择板类型）")
        self.filt = {"t0": None, "t1": None, "conds": []}
        self._reset_conditions()
        self.refresh()

    def merge_selected(self) -> None:
        """把选中的多块板并成一块（同一块板换了模块/固件，板号写法不同时用）。

        合并后在目标板号下保留全部读数：同一时间戳的不同读数按序号追加，完全相同的重复行跳过。
        """
        if self._block_archive_action():
            return
        if self.conn is None:
            return
        sel = [self.tree.item(i, "values")[0] for i in self.tree.selection()]
        names = [s for s in sel if s and s != "（全部）"]
        if len(names) < 2:
            messagebox.showinfo(
                "合并所选板",
                "先在左边按住 Ctrl 选中至少两块板（「（全部）」不算）。\n\n"
                "用途：同一块采集板换了通讯模块/重新烧号后，库里出现多个板号，"
                "把它们并成一块。")
            return

        fulls = {n: db.board_full_id(self.conn, n) for n in names}
        distinct_full = {v for v in fulls.values() if v}
        default = names[0]
        hint = "\n".join(
            f"  {n}：{db.count_samples(self.conn, n):,} 条"
            f"（完整板号 {fulls[n] or '未知'}）" for n in names)
        if len(distinct_full) > 1:
            hint += ("\n\n注意：这些板的**完整板号不完全相同**。"
                     "如果它们其实是不同的板，合并没有意义；确认是同一块板再继续。")

        target = simpledialog.askstring(
            "合并主板号",
            f"要把下面 {len(names)} 块板并成一块：\n{hint}\n\n"
            f"合并后的主板号（可直接用默认，也可改成已有板号）：",
            initialvalue=default, parent=self)
        if not target:
            return
        target = target.strip()
        if not target:
            return

        total = sum(db.count_samples(self.conn, n) for n in names)
        if not messagebox.askyesno(
                "确认合并",
                f"目标板号：{target}\n"
                f"来源：{'、'.join(names)}\n"
                f"合计 {total:,} 条读数（全部保留：同时间戳不同读数按序号记录，完全相同才跳过）\n\n"
                f"确定合并吗？原始 .txt 文件不受影响，但库里的操作不可撤销。"):
            return

        try:
            r = db.merge_boards(self.conn, names, target)
        except Exception as exc:
            messagebox.showerror("合并失败", str(exc))
            return
        self.filt = {"t0": None, "t1": None, "conds": []}
        self.refresh()
        self._sync_project_sidebar()
        self.select_board(r["target"])
        self.app.say(f"已合并到 {r['target']}：搬入 {r['moved']:,} 条，"
                     f"跳过完全相同 {r['dropped']:,} 条，现共 {r['total']:,} 条")

    def drop_board(self) -> None:
        """删掉选中的板（连样本）。用于导错文件、板号被并成假板号时清理。"""
        if self._block_archive_action():
            return
        if self.conn is None:
            return
        board = self._selected()
        if not board:
            messagebox.showinfo("删除所选板", "先在左边选中一块具体的板（「（全部）」不能删）。")
            return
        n = db.count_samples(self.conn, board)
        if not messagebox.askyesno(
                "删除所选板",
                f"确定删除主板号「{board}」及其 {n:,} 条读数吗？\n\n"
                f"这只影响数据库，原始 .txt 文件不动。删完可以重新导入。"):
            return
        try:
            gone = db.delete_board(self.conn, board)
        except Exception as exc:
            messagebox.showerror("删除失败", str(exc))
            return
        self.filt = {"t0": None, "t1": None, "conds": []}
        self.refresh()
        self._sync_project_sidebar()
        self.app.say(f"已删除板 {board}（{gone:,} 条）")

    def transfer_selected(self) -> None:
        """把左侧多选的采集板（连同样本和应答）转移到另一个项目。"""
        if self._block_archive_action():
            return
        if self.conn is None:
            return
        sel = [self.tree.item(i, "values")[0] for i in self.tree.selection()]
        names = []
        for s in sel:
            if s and s != "（全部）" and s not in names:
                names.append(s)
        if not names:
            messagebox.showinfo(
                "转移到其他项目",
                "先在左边按住 Ctrl/Shift 选中至少一块具体的采集板（「（全部）」不算）。",
                parent=self)
            return
        current_id = str(getattr(self.app, "current_project", {}).get("id") or "")
        targets = [p for p in self.app.project_store.projects
                   if str(p.get("id") or "") != current_id]
        if not targets:
            messagebox.showinfo(
                "转移到其他项目",
                "当前只有这一个项目。请先在左侧新建一个项目，再回来转移。",
                parent=self)
            return
        counts = {n: db.count_samples(self.conn, n) for n in names}
        dlg = tk.Toplevel(self)
        dlg.title("转移到其他项目")
        dlg.transient(self.winfo_toplevel())
        dlg.resizable(False, False)
        box = ttk.Frame(dlg, padding=14)
        box.pack(fill="both", expand=True)
        ttk.Label(
            box,
            text=f"将把下列 {len(names)} 块采集板从项目「{PROJECT_NAME}」转移到：\n"
                 + "、".join(f"{n}（{counts[n]:,} 条）" for n in names[:8])
                 + ("…" if len(names) > 8 else ""),
            justify="left", wraplength=440).pack(anchor="w")
        ttk.Label(box, text="目标项目：").pack(anchor="w", pady=(12, 2))
        var_target = tk.StringVar(value=targets[0]["name"])
        cb = ttk.Combobox(box, textvariable=var_target, state="readonly",
                          values=[p["name"] for p in targets], width=38)
        cb.pack(fill="x")
        ttk.Label(
            box,
            text="所选板的样本与应答报文会一起移动；目标项目里已有相同主板号或完整板号时会被拒绝。",
            style="Sub.TLabel", justify="left", wraplength=440).pack(anchor="w", pady=(8, 0))
        chosen = {"rec": None}

        def confirm() -> None:
            name = var_target.get().strip()
            rec = next((p for p in targets if p.get("name") == name), None)
            if rec is None:
                messagebox.showwarning("转移到其他项目", "请选择目标项目。", parent=dlg)
                return
            chosen["rec"] = rec
            dlg.destroy()

        btns = ttk.Frame(box)
        btns.pack(anchor="e", pady=(14, 0))
        ttk.Button(btns, text="取消", command=dlg.destroy).pack(side="right")
        ttk.Button(btns, text="转移…", command=confirm).pack(side="right", padx=(0, 6))
        dlg.bind("<Return>", lambda _e: confirm())
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        dlg.update_idletasks()
        try:
            x = self.winfo_toplevel().winfo_rootx() + 160
            y = self.winfo_toplevel().winfo_rooty() + 120
            dlg.geometry(f"+{x}+{y}")
        except Exception:
            pass
        dlg.grab_set()
        try:
            cb.focus_set()
        except Exception:
            pass
        self.wait_window(dlg)
        target = chosen["rec"]
        if target is None:
            return
        total = sum(counts.values())
        if not messagebox.askyesno(
                "确认转移采集板",
                f"来源项目：{PROJECT_NAME}\n目标项目：{target['name']}\n"
                f"采集板：{'、'.join(names)}\n合计读数：{total:,} 条\n\n"
                "读数、板信息和应答报文会从来源项目移动到目标项目（不可撤销），"
                "原始 .txt/.csv 文件不受影响。\n\n确定继续吗？",
                parent=self):
            return
        try:
            dst_path = pm.project_db_path(self.app.project_store.path_of(target))
            dst_conn = db.connect(dst_path)
            try:
                r = db.transfer_boards(self.conn, dst_conn, names)
            finally:
                try:
                    dst_conn.close()
                except Exception:
                    pass
        except Exception as exc:
            messagebox.showerror("转移失败", str(exc), parent=self)
            return
        self.filt = {"t0": None, "t1": None, "conds": []}
        self.refresh()
        self._sync_project_sidebar()
        try:
            self.app.refresh_db()
        except Exception:
            pass
        text = (f"已把 {r['boards']} 块采集板（{r['moved']:,} 条读数、{r.get('replies', 0):,} 条应答）"
                f"转移到项目「{target['name']}」")
        self.app.say(text)
        messagebox.showinfo("转移完成", text, parent=self)

    def _sync_project_sidebar(self) -> None:
        try:
            self.app._reload_projects()
        except Exception:
            pass

    def refresh(self) -> None:
        if self.conn is None:
            return
        self._visible_archives = {}
        keep = self._selected()
        try:
            labels: dict[str, int | None] = {"（选择板类型）": None, "全部类型": -1}
            for code in db.type_list(self.conn):
                labels[self._type_label(code)] = int(code)
            cur = self.var_type.get()
            self._type_labels = labels
            self.cb_type.configure(values=list(labels))
            if cur not in labels:
                self.var_type.set("（选择板类型）")
        except Exception:
            pass
        self._update_cond_choices()
        if not self._type_selected():
            for iid in self.tree.get_children():
                self.tree.delete(iid)
            self._clear_preview()
            self.var_meta.set("")
            self.var_stat.set(
                f"项目「{PROJECT_NAME}」 — 请在左侧项目树中选择板类型，或在上方选择板类型")
            self.var_tip.set(
                "尚未选择板类型：请先点击左侧项目树中的板类型（例如 06 激光位移 / 0C 倾角），"
                "或在上方下拉框选择；也可以选「全部类型」查看整个项目。")
            self.var_page.set("第 0 / 0 页")
            self.total = 0
            self.page = 1
            for b in (self.btn_first, self.btn_prev, self.btn_next, self.btn_last):
                b.state(["disabled"])
            return
        tcode = self._type_code()
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        try:
            df = db.boards(self.conn, type_code=tcode)
        except Exception as exc:
            self.var_stat.set(f"读库失败：{exc}")
            return
        st = db.stats(self.conn, type_code=tcode)
        first = str(st.get("first") or "—")[:19]
        last = str(st.get("last") or "—")[:19]
        # 「（全部）」这一行用来翻看当前类型（或整个项目）的全部读数，不分板
        all_item = self.tree.insert("", "end", values=(
            "（全部）", "—", f"{st['rows']:,}", first, last))
        self.tree.item(all_item, tags=("all",))
        self.tree.tag_configure("all", background="#F2F2F2")
        sel_iid = all_item
        for r in df.itertuples(index=False):
            t = r.类型
            if t is None or (isinstance(t, float) and t != t):
                t_txt = "—"
            else:
                try:
                    t_txt = self._type_label(int(t))
                except Exception:
                    t_txt = str(int(t))
            iid = self.tree.insert("", "end", values=(r.主板号, t_txt, f"{int(r.记录数):,}",
                                                      str(r.首条)[:19], str(r.末条)[:19]))
            if keep == r.主板号:
                sel_iid = iid
        shown_archives = 0
        try:
            archives = db.list_archives(self.db_path)
        except Exception:
            archives = []
        for a in archives:
            name = str(a.get("name") or "")
            if not name:
                continue
            aboards = a.get("boards") or []
            if tcode is not None:
                sub = [b for b in aboards if int(b.get("board_type") or 0) == int(tcode)]
                if not sub:
                    continue
                rows = sum(int(b.get("n_rows") or 0) for b in sub)
                firsts = [str(b.get("first_ts")) for b in sub if b.get("first_ts")]
                lasts = [str(b.get("last_ts")) for b in sub if b.get("last_ts")]
            else:
                rows = int(a.get("rows") or 0)
                firsts = [str(b.get("first_ts")) for b in aboards if b.get("first_ts")]
                lasts = [str(b.get("last_ts")) for b in aboards if b.get("last_ts")]
            self._visible_archives[name] = a
            label = str(a.get("label") or name).replace(" 之前", "")
            self.tree.insert("", "end", iid=f"arch:{name}", values=(
                f"【归档】{label}", "仅导入", f"{rows:,}",
                min(firsts)[:19] if firsts else "—", max(lasts)[:19] if lasts else "—"),
                tags=("archive",))
            shown_archives += 1
        scope = "（全部类型）" if tcode is None else f"（{self.var_type.get()}）"
        self.var_stat.set(
            f"项目「{PROJECT_NAME}」　{st['boards']} 块板 / {st['rows']:,} 条　"
            f"{first} → {last}{scope}")
        if shown_archives:
            self.var_stat.set(self.var_stat.get() +
                              f"　另有 {shown_archives} 个归档包（仅导入）")
        # 程序选中当前板时不再触发一次 preview()，否则同一页会重复查询/刷新。
        self._skip_preview_for = (sel_iid,)
        self.tree.selection_set(sel_iid)
        self.tree.focus(sel_iid)
        self.page = 1
        self.sync_range()
        self.load_page()

    def import_files(self) -> None:
        paths = filedialog.askopenfilenames(
            title="选择要入库的数据文件（.txt 原始包 / .csv 实时采集，可多选）",
            filetypes=[("数据与采集文件", "*.txt *.csv"), ("全部", "*.*")])
        if not paths or self.conn is None:
            return
        self.var_stat.set(f"正在导入 {len(paths)} 个文件…")
        threading.Thread(target=self._import, args=(list(paths),), daemon=True).start()

    def _import(self, paths: list[str]) -> None:
        # sqlite 连接不能跨线程用，工作线程自己开一个（WAL 模式下多连接并发没问题）
        total_new = 0
        lines = []
        conn = db.connect(self.db_path)
        try:
            for p in paths:
                try:
                    if Path(p).suffix.lower() == ".csv":
                        r = db.import_monitor_csv(conn, p)
                        total_new += r["new"]
                        lines.append(f"{Path(p).name}：{r['boards']} 台设备共 {r['total']:,} 条，"
                                     f"新增 {r['new']:,}，重复 {r['dup']:,}")
                    else:
                        df, meta = onefile.load(Path(p))
                        r = db.import_frames(conn, df, meta, src=Path(p).name)
                        total_new += r["new"]
                        if r.get("boards", 1) > 1:
                            detail = "；".join(f"{x['board']} {x['total']:,} 条"
                                              for x in r.get("results", []))
                            lines.append(f"{Path(p).name}：{r['boards']} 块板（{detail}），"
                                         f"新增 {r['new']:,}，重复 {r['dup']:,}")
                        else:
                            lines.append(f"{Path(p).name}：{r['board']} 共 {r['total']:,} 条，"
                                         f"新增 {r['new']:,}，重复 {r['dup']:,}")
                    self.app.log_event("INFO", "db", "db.import_file",
                                       f"导入数据库成功：{Path(p).name}",
                                       {"path": p, "new": r.get("new"),
                                        "dup": r.get("dup"), "total": r.get("total")})
                except Exception as exc:
                    lines.append(f"{Path(p).name}：失败 —— {exc}")
                    self.app.log_event("ERROR", "db", "db.import_failed",
                                       f"导入数据库失败：{Path(p).name}：{exc}",
                                       {"path": p, "traceback": traceback.format_exc()})
        finally:
            conn.close()
        self.after(0, self.refresh)
        self.after(0, self._sync_project_sidebar)
        self.after(0, lambda: self.var_tip.set("导入完成：\n" + "\n".join(lines)))
        self.after(0, lambda: self.app.say(f"入库完成，共新增 {total_new:,} 条"))

    def _on_tree_select(self, _event=None) -> None:
        self.preview()

    def _archive_selected(self) -> dict | None:
        sel = self.tree.selection()
        if not sel:
            return None
        iid = str(sel[0])
        if not iid.startswith("arch:"):
            return None
        return (getattr(self, "_visible_archives", {}) or {}).get(iid.split(":", 1)[1])

    def _block_archive_action(self) -> bool:
        a = self._archive_selected()
        if a is None:
            return False
        messagebox.showinfo(
            "归档数据（仅导入）",
            f"归档包：{a.get('label') or a.get('name')}\n\n"
            "归档数据不可以直接打开或操作；请点击「导入归档…」导入后再查看。",
            parent=self)
        return True

    def shutdown(self) -> None:
        self._closing = True
        for attr in ("_archive_after_id", "_ui_after_id"):
            aid = getattr(self, attr, None)
            if aid:
                try:
                    self.after_cancel(aid)
                except Exception:
                    pass
            setattr(self, attr, None)
        self._archive_after_id = None

    def _ui_schedule_poll(self) -> None:
        if getattr(self, "_closing", False) or getattr(self, "_ui_after_id", None):
            return
        try:
            self._ui_after_id = self.after(80, self._ui_poll)
        except Exception:
            self._ui_after_id = None

    def _ui_poll(self) -> None:
        self._ui_after_id = None
        if getattr(self, "_closing", False):
            return
        while self._ui_queue:
            fn = self._ui_queue.pop(0)
            try:
                fn()
            except Exception:
                try:
                    self.app.log_event("ERROR", "db", "ui_callback_failed",
                                       "数据库页后台回调失败",
                                       {"traceback": traceback.format_exc()})
                except Exception:
                    pass
        self._ui_schedule_poll()

    def _post_ui(self, fn) -> None:
        """后台线程只入队，由主线程 `_ui_poll` 执行，避免跨线程直接调用 Tk。"""
        self._ui_queue.append(fn)

    def _selected(self) -> str | None:
        """返回选中的主板号；「（全部）」或未选中时返回 None（表示全部板）。"""
        sel = self.tree.selection()
        if not sel:
            return None
        name = self.tree.item(sel[0], "values")[0]
        return None if name in ("（全部）", "") else name

    def select_board(self, name: str) -> None:
        """按板号把左边的选择定位到某一行（合并/刷新后用）。"""
        for iid in self.tree.get_children():
            if self.tree.item(iid, "values")[0] == name:
                self.tree.selection_set(iid)
                self.tree.focus(iid)
                self.tree.see(iid)
                return

    # ---------------------------------------------------------------- 分页
    def _size(self) -> int:
        try:
            return max(10, min(1000, int(self.var_size.get())))
        except Exception:
            self.var_size.set("100")
            return 100

    def _type_key(self) -> int | None:
        return self._type_labels.get(self.var_type.get(), None)

    def _type_selected(self) -> bool:
        return self._type_key() is not None

    def _type_code(self) -> int | None:
        key = self._type_key()
        if key is None or key == -1:
            return None
        return int(key)

    def _type_label(self, code: int) -> str:
        code = int(code)
        return f"{code:02X} {db.type_schema(code).name}"

    def set_type(self, code: int | None) -> None:
        """由侧栏项目树/外部调用：设置当前板类型并刷新。"""
        if code is None:
            self.var_type.set("（选择板类型）")
        else:
            label = self._type_label(int(code))
            self._type_labels[label] = int(code)
            self.var_type.set(label)
        self._on_type_changed()

    def _on_type_changed(self) -> None:
        self._reset_conditions()
        self.filt = {"t0": None, "t1": None, "conds": []}
        self.page = 1
        self.refresh()

    def _channel_choices(self) -> list[str]:
        code = self._type_code()
        if code is not None:
            return ["（选通道）"] + [f.label for f in db.type_schema(code).fields]
        out = ["（选通道）"]
        for c, s in db.SCHEMAS.items():
            if c == 0:
                continue
            for f in s.fields:
                if f.label not in out:
                    out.append(f.label)
        return out

    def _update_cond_choices(self) -> None:
        choices = self._channel_choices()
        for it in getattr(self, "conds", []):
            cb = it.get("cb")
            if cb is not None:
                cb.configure(values=choices)
            if it["ch"].get() not in choices:
                it["ch"].set("（选通道）")

    def _reset_conditions(self) -> None:
        for it in list(getattr(self, "conds", [])):
            try:
                it["frame"].destroy()
            except Exception:
                pass
        if hasattr(self, "conds"):
            self.conds.clear()
            self.add_cond()

    def _configure_preview_columns(self, value_cols: list[str]) -> None:
        cols = ["board", "ts"] + [f"v{i}" for i in range(len(value_cols))] + ["note"]
        self._pv_value_cols = list(value_cols)
        self.pv.configure(columns=cols)
        self.pv.heading("board", text="主板号")
        self.pv.column("board", width=134, anchor="center", stretch=False)
        self.pv.heading("ts", text="时间")
        self.pv.column("ts", width=176, anchor="center", stretch=False)
        for i, label in enumerate(value_cols):
            c = f"v{i}"
            self.pv.heading(c, text=label)
            w = max(78, min(168, len(str(label)) * 15 + 30))
            self.pv.column(c, width=w, anchor="center", stretch=False)
        self.pv.heading("note", text="备注")
        self.pv.column("note", width=220, anchor="w", stretch=True)

    def _clear_preview(self) -> None:
        for iid in self.pv.get_children():
            self.pv.delete(iid)

    @staticmethod
    def _display_value(label: str, v) -> str:
        if v is None:
            return ""
        try:
            if pd.isna(v):
                return ""
        except Exception:
            pass
        if isinstance(v, str):
            return v
        try:
            if any(k in label for k in ("频率", "计数")):
                return _fmt(v, 0)
            if "℃" in label or "°" in label or "m/s" in label:
                return _fmt(v, 2)
            if "激光" in label:
                return f"{float(v):.4f}".rstrip("0").rstrip(".")
            if "Pa" in label:
                return _fmt(v, 1)
            if "mm" in label:
                return _fmt(v, 0)
            if label in ("X", "Y", "Z"):
                return _fmt(v, 3)
            if label in ("原始值",):
                return str(v)
            return _fmt(v, 3)
        except Exception:
            return str(v)

    def load_page(self) -> None:
        if self._archive_selected() is not None:
            return
        if self.conn is None or not self._type_selected():
            return
        board = self._selected()
        size = self._size()
        f = getattr(self, "filt", {}) or {}
        tcode = self._type_code()
        try:
            total = db.count_samples(self.conn, board, f.get("t0"), f.get("t1"),
                                     conds=f.get("conds") or [], type_code=tcode)
        except Exception as exc:
            self.var_tip.set(f"读库失败：{exc}")
            return
        pages = max(1, (total + size - 1) // size)
        self.page = min(max(1, self.page), pages)
        self.total = total
        try:
            df = db.query(self.conn, board, f.get("t0"), f.get("t1"),
                          limit=size, offset=(self.page - 1) * size,
                          conds=f.get("conds") or [], type_code=tcode)
        except Exception as exc:
            self.var_tip.set(f"读库失败：{exc}")
            return
        self._clear_preview()
        if len(df):
            value_cols = [c for c in df.columns if c not in ("主板号", "时间", "备注", "来源")]
        elif tcode is not None:
            value_cols = [f.label for f in db.type_schema(tcode).fields]
        else:
            value_cols = [f.label for c, s in db.SCHEMAS.items() if c != 0 for f in s.fields]
            value_cols = list(dict.fromkeys(value_cols))
        self._configure_preview_columns(value_cols)
        for rec in df.to_dict("records"):
            note = rec.get("备注")
            note = "" if note is None or (isinstance(note, float) and note != note) else str(note)
            if len(note) > 40:
                note = note[:39] + "…"
            vals = [str(rec.get("主板号", "")), str(rec.get("时间", ""))[:23]]
            vals += [self._display_value(label, rec.get(label)) for label in value_cols]
            vals.append(note)
            self.pv.insert("", "end", values=vals)
        if len(df):
            self.pv.see(self.pv.get_children()[0])

        self.var_page.set(f"第 {self.page} / {pages} 页 · 共 {total:,} 条")
        self.btn_first.state(["!disabled"] if self.page > 1 else ["disabled"])
        self.btn_prev.state(["!disabled"] if self.page > 1 else ["disabled"])
        self.btn_next.state(["!disabled"] if self.page < pages else ["disabled"])
        self.btn_last.state(["!disabled"] if self.page < pages else ["disabled"])
        who = board or ("（全部类型）" if tcode is None else "（全部）")
        span = ""
        if len(df):
            span = f"　本页 {str(df['时间'].iloc[0])[:23]} → {str(df['时间'].iloc[-1])[:23]}"
        cond = self._filter_text(getattr(self, "filt", {}) or {})
        head = f"{who}：每页 {size} 条{span}"
        if cond:
            head += f"\n筛选：{cond}（共 {total:,} 条命中）"
        self.var_tip.set(head)

    def first_page(self) -> None:
        self.page = 1
        self.load_page()

    def last_page(self) -> None:
        size = self._size()
        self.page = max(1, (self.total + size - 1) // size)
        self.load_page()

    def prev_page(self) -> None:
        if self.page > 1:
            self.page -= 1
            self.load_page()

    def next_page(self) -> None:
        size = self._size()
        pages = max(1, (self.total + size - 1) // size)
        if self.page < pages:
            self.page += 1
            self.load_page()

    def jump_page(self) -> None:
        try:
            p = int(self.var_jump.get())
        except Exception:
            return
        self.page = max(1, p)
        self.var_jump.set("")
        self.load_page()

    def preview(self) -> None:
        """左侧换板时：时间框重新按这块板的实际范围预填，回到第 1 页。"""
        a = self._archive_selected()
        if a is not None:
            self._skip_preview_for = None
            self._clear_preview()
            self._block_archive_action()
            label = a.get("label") or a.get("name")
            self.var_meta.set(f"归档包：{label}（仅导入）")
            self.var_tip.set("归档数据不可以直接打开。请点击下方「导入归档…」导入后再查看。")
            self.var_page.set("归档 · 只能导入")
            for b in (self.btn_first, self.btn_prev, self.btn_next, self.btn_last):
                b.state(["disabled"])
            return
        if not self._type_selected():
            return
        if getattr(self, "_skip_preview_for", None) == tuple(self.tree.selection()):
            self._skip_preview_for = None
            return
        self._skip_preview_for = None
        self.page = 1
        self.filt = {"t0": None, "t1": None, "conds": []}
        self.sync_range()
        self._show_board_meta()
        self.load_page()

    def _show_board_meta(self) -> None:
        """选中具体板时，单独一行显示完整板号与通讯模块（合并前核对用）。"""
        board = self._selected()
        if not board or self.conn is None:
            self.var_meta.set("")
            return
        full = db.board_full_id(self.conn, board) or "未记录（重新导入一次即可补上）"
        row = self.conn.execute(
            "SELECT module FROM board WHERE board_no=?", (board,)).fetchone()
        module = (row["module"] if row and row["module"] else "—")
        kind = db.board_code(self.conn, board)
        kind_txt = "—" if not kind else self._type_label(int(kind))
        self.var_meta.set(
            f"当前板 {board}　类型 {kind_txt}　模块 {module}　"
            f"完整板号 {full}　（Ctrl 多选后可合并）")

    # ---------------------------------------------------------------- 筛选
    def add_cond(self, ch: str = "", vmin: str = "", vmax: str = "") -> None:
        """加一条数值条件：通道 + 下限 + 上限，条件之间取「且」。"""
        row = ttk.Frame(self.cond_box)
        row.pack(fill="x", pady=1)
        choices = self._channel_choices()
        var_ch = tk.StringVar(value=ch if ch in choices else "（选通道）")
        cb = ttk.Combobox(row, textvariable=var_ch, state="readonly", width=18,
                          values=choices)
        cb.pack(side="left")
        ttk.Label(row, text="∈").pack(side="left", padx=(6, 2))
        var_lo = tk.StringVar(value=vmin)
        var_hi = tk.StringVar(value=vmax)
        e_lo = ttk.Entry(row, textvariable=var_lo, width=8)
        e_lo.pack(side="left")
        ttk.Label(row, text="~").pack(side="left", padx=2)
        e_hi = ttk.Entry(row, textvariable=var_hi, width=8)
        e_hi.pack(side="left")
        ttk.Label(row, text="（留空=不限）", style="Sub.TLabel").pack(side="left", padx=(6, 0))
        item = {"frame": row, "ch": var_ch, "vmin": var_lo, "vmax": var_hi, "cb": cb}
        ttk.Button(row, text="删除", width=5,
                   command=lambda: self.del_cond(item)).pack(side="left", padx=(10, 0))
        for w in (cb, e_lo, e_hi):
            w.bind("<Return>", lambda _e: self.apply_filter())
        self.conds.append(item)

    def del_cond(self, item: dict) -> None:
        """删掉一条条件；至少保留一行，方便继续填。"""
        if item in self.conds:
            item["frame"].destroy()
            self.conds.remove(item)
        if not self.conds:
            self.add_cond()

    def sync_range(self) -> None:
        """把时间框预填成当前所选板（或全库）的首末时间。"""
        if self._archive_selected() is not None:
            return
        if self.conn is None or not self._type_selected():
            return
        try:
            first, last = db.span(self.conn, self._selected(), self._type_code())
        except Exception:
            return
        self.var_t0.set(first[:19])
        self.var_t1.set(last[:19])

    def _current_filter(self) -> dict:
        """读筛选条 → dict(t0, t1, conds)；空/非法一律当"不限"。"""
        def num(var, label):
            text = var.get().strip()
            if not text:
                return None
            try:
                return float(text)
            except Exception:
                raise ValueError(f"{label} 的「{text}」不是数字")

        t0 = self.var_t0.get().strip() or None
        t1_raw = self.var_t1.get().strip() or None
        t1 = t1_raw
        # 结束时间补到这一秒/这一分钟的末尾，否则 ts 里带毫秒的最后一条会被漏掉；
        # t1_raw 保留原样，提示行里不显示补出来的 .999
        if t1:
            if len(t1) == 16:
                t1 = t1 + ":59.999"
            elif len(t1) == 19:
                t1 = t1 + ".999"

        conds = []
        for it in self.conds:
            ch = it["ch"].get()
            if ch in ("", "（选通道）"):
                continue
            lo = num(it["vmin"], ch)
            hi = num(it["vmax"], ch)
            if lo is None and hi is None:
                continue          # 只选了通道没填数，等于不限制
            conds.append({"ch": ch, "vmin": lo, "vmax": hi})
        return {"t0": t0, "t1": t1, "t1_show": t1_raw, "conds": conds}

    def _filter_text(self, f: dict) -> str:
        parts = []
        if f.get("t0") or f.get("t1"):
            parts.append(f"时间 {f['t0'] or '不限'} → {f.get('t1_show') or f['t1'] or '不限'}")
        for c in f.get("conds") or []:
            lo = "不限" if c["vmin"] is None else f"{c['vmin']:g}"
            hi = "不限" if c["vmax"] is None else f"{c['vmax']:g}"
            if c["vmin"] is not None and c["vmax"] is not None:
                parts.append(f"{c['ch']} 在 {lo} ~ {hi}")
            elif c["vmin"] is not None:
                parts.append(f"{c['ch']} ≥ {lo}")
            else:
                parts.append(f"{c['ch']} ≤ {hi}")
        return "；".join(parts)

    def apply_filter(self) -> None:
        if self._block_archive_action():
            return
        try:
            self.filt = self._current_filter()
        except ValueError as exc:
            messagebox.showwarning("筛选条件有误", str(exc))
            return
        self.page = 1
        self.load_page()

    def clear_filter(self) -> None:
        if self._block_archive_action():
            return
        self._reset_conditions()
        self.filt = {"t0": None, "t1": None, "conds": []}
        self.page = 1
        self.sync_range()
        self.load_page()

    # ---------------------------------------------------------------- 原始报文 / 高级导出（v1.38）
    def export_raw(self) -> None:
        """把库里的原始报文反导出成 .txt（回复帧 + 按读数重编码的 0x36 存储帧）。"""
        if self._block_archive_action():
            return
        if self.conn is None:
            return
        try:
            f = self._current_filter()
        except ValueError as exc:
            messagebox.showwarning("筛选条件有误", str(exc))
            return
        board = self._selected()
        out = filedialog.asksaveasfilename(
            title="导出原始报文（反导出）", defaultextension=".txt",
            initialdir=str(APP_DIR / "输出"),
            initialfile=f"原始报文_{board or '全部'}_{dt.datetime.now():%Y%m%d_%H%M%S}.txt",
            filetypes=[("文本（十六进制帧）", "*.txt")])
        if not out:
            return
        tcode = self._type_code() or None
        self.var_tip.set("正在反导出原始报文…")

        def work():
            conn = db.connect(self.db_path)
            try:
                r = db.export_raw_frames(conn, out, board, f["t0"], f["t1"],
                                         conds=f["conds"], type_code=tcode)
            finally:
                conn.close()
            self.after(0, lambda: self.var_tip.set(
                f"原始报文已导出：{r['out']}\n回复帧 {r['reply_frames']:,} 条 + "
                f"重编码存储帧 {r['sample_frames']:,} 条，共 {r['total']:,} 行"))
            self.after(0, lambda: self.app.say(
                f"已反导出原始报文 {r['total']:,} 帧"))
            self.after(0, lambda: self.app.log_event(
                "INFO", "db", "db.export_raw", "反导出原始报文",
                {"out": r["out"], "reply_frames": r["reply_frames"],
                 "sample_frames": r["sample_frames"], "total": r["total"],
                 "board": board, "type_code": tcode}))
        threading.Thread(target=work, daemon=True).start()

    def open_adv_export(self) -> None:
        """高级导出：高自由度定义导出的数据类型、范围、通道、格式。"""
        if self._block_archive_action():
            return
        if self.conn is None:
            return
        try:
            f = self._current_filter()
        except ValueError as exc:
            messagebox.showwarning("筛选条件有误", str(exc))
            return
        ExportDialog(self, self, f)

    def export_filtered(self) -> None:
        if self._block_archive_action():
            return
        if self.conn is None:
            return
        try:
            f = self._current_filter()
        except ValueError as exc:
            messagebox.showwarning("筛选条件有误", str(exc))
            return
        cond = self._filter_text(f)
        out = filedialog.asksaveasfilename(
            title="导出筛选结果", defaultextension=".xlsx",
            initialdir=str(APP_DIR / "输出"), initialfile="振弦数据库_筛选结果.xlsx",
            filetypes=[("Excel 工作簿", "*.xlsx"), ("CSV", "*.csv")])
        if not out:
            return
        board = self._selected()
        tcode = self._type_code()
        self.var_tip.set("正在导出筛选结果…")

        def work():
            conn = db.connect(self.db_path)
            try:
                if out.lower().endswith(".csv"):
                    p = db.export_long_csv(conn, out, board, f["t0"], f["t1"],
                                           conds=f["conds"], type_code=tcode)
                else:
                    p = db.export_rows_workbook(conn, out, board, f["t0"], f["t1"],
                                                cond_text=cond or "（未设筛选条件，导出全部）",
                                                conds=f["conds"], type_code=tcode)
                self.after(0, lambda: self.var_tip.set(f"已导出：{p}\n条件：{cond or '无'}"))
                self.after(0, lambda: self.app.say(f"筛选结果已导出：{Path(p).name}"))
            except Exception as exc:
                err = f"{exc}\n\n{traceback.format_exc()}"
                self.after(0, lambda: self.var_tip.set("导出失败：\n" + err))
            finally:
                conn.close()

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------ 数据包（换电脑搬库）
    def export_pack(self) -> None:
        if self._block_archive_action():
            return
        if self.conn is None:
            return
        default = f"振弦数据库_{dt.datetime.now():%Y%m%d}.vwpkg.zip"
        out = filedialog.asksaveasfilename(
            title="导出数据包（整个数据库打成一个文件）", defaultextension=".zip",
            initialdir=str(APP_DIR / "输出"), initialfile=default,
            filetypes=[("振弦数据包", "*.vwpkg.zip"), ("Zip 文件", "*.zip")])
        if not out:
            return
        note = simpledialog.askstring("备注（可留空）", "给这个数据包写个备注，例如「11 月现场数据」：",
                                      parent=self)
        if note is None:
            return
        self.var_tip.set("正在打包数据库…")
        threading.Thread(target=self._export_pack, args=(out, note or ""), daemon=True).start()

    def _export_pack(self, out: str, note: str) -> None:
        conn = db.connect(self.db_path)
        try:
            r = db.export_package(conn, out, note=note, app_version=APP_VERSION)
            msg = (f"数据包已生成：{r['path']}\n"
                   f"{len(r['boards'])} 块板 / {r['rows']:,} 条 / "
                   f"{r['size'] / 1024 / 1024:.1f} MB\n\n"
                   "拷到另一台电脑，用「导入数据包…」即可恢复。")
            self.after(0, lambda: self.var_tip.set(msg))
            self.after(0, lambda: self.app.say(f"数据包已导出：{r['path']}"))
            self.after(0, lambda: messagebox.showinfo("导出数据包", msg))
        except Exception as exc:
            err = f"{exc}\n\n{traceback.format_exc()}"
            self.after(0, lambda: self.var_tip.set("打包失败：\n" + err))
            self.after(0, lambda: messagebox.showerror("打包失败", str(exc)))
        finally:
            conn.close()

    def import_pack(self) -> None:
        if self.conn is None:
            return
        path = filedialog.askopenfilename(
            title="导入数据包", filetypes=[("振弦数据包", "*.zip"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            info = db.read_package(path)
        except Exception as exc:
            messagebox.showerror("这个文件打不开", f"{Path(path).name}\n\n{exc}")
            return
        if info.get("archive"):
            self._confirm_archive_import(path, info)
            return
        boards = info.get("boards") or []
        lines = "\n".join(
            f"    {b['board_no']}　{b.get('n_rows') or 0:,} 条" for b in boards[:8])
        more = "" if len(boards) <= 8 else f"\n    …共 {len(boards)} 块板"
        msg = (f"数据包里：{len(boards)} 块板 / {info.get('rows', 0):,} 条\n"
               f"导出时间：{info.get('exported_at', '未知')}　版本：{info.get('app_version', '—')}\n"
               f"备注：{info.get('note') or '（无）'}\n\n{lines}{more}\n\n"
               "导入会把两边合并：同一块板同一时间戳的不同读数按序号全部保留，"
               "只有完全相同的重复行才跳过，不会清空现有数据。继续吗？")
        if not messagebox.askyesno("导入数据包", msg):
            return
        self.var_tip.set("正在导入数据包…")
        threading.Thread(target=self._import_pack, args=(path,), daemon=True).start()

    def _import_pack(self, path: str) -> None:
        conn = db.connect(self.db_path)
        try:
            r = db.import_package(conn, path)
            msg = (f"导入完成：{r['boards']} 块板，包里 {r['src_rows']:,} 条\n"
                   f"新增 {r['new']:,} 条，已存在跳过 {r['dup']:,} 条\n"
                   f"库内现有 {r['total']:,} 条。")
            self.after(0, lambda: self.var_tip.set(msg))
            self.after(0, lambda: self.app.say(f"数据包已导入：新增 {r['new']:,} 条"))
            self.after(0, lambda: messagebox.showinfo("导入数据包", msg))
            self.after(0, self.refresh)
            self.after(0, self._sync_project_sidebar)
        except Exception as exc:
            err = f"{exc}\n\n{traceback.format_exc()}"
            self.after(0, lambda: self.var_tip.set("导入失败：\n" + err))
            self.after(0, lambda: messagebox.showerror("导入失败", str(exc)))
        finally:
            conn.close()

    # ---------------------------------------------------------------- 归档（仅导入）
    def _confirm_archive_import(self, path: str, info: dict) -> None:
        label = info.get("label") or Path(path).name
        boards = info.get("boards") or []
        firsts = [str(b.get("first_ts")) for b in boards if b.get("first_ts")]
        lasts = [str(b.get("last_ts")) for b in boards if b.get("last_ts")]
        first = info.get("first") or (min(firsts) if firsts else "—")
        last = info.get("last") or (max(lasts) if lasts else "—")
        msg = (
            f"自动归档包：{label}\n"
            f"时间范围：{first} → {last}\n"
            f"打包内容：{len(boards)} 块板 / {int(info.get('rows') or 0):,} 条读数 / "
            f"{int(info.get('audit_rows') or 0):,} 条阿里云审计 / "
            f"{int(info.get('raw_files') or 0):,} 个原始 JSON\n\n"
            "导入会把归档数据合并回当前活动库（相同的行自动跳过），"
            "归档里的数据不会再次被自动归档。继续导入吗？")
        if not messagebox.askyesno("导入归档", msg, parent=self):
            return
        self.var_tip.set("正在导入归档…")
        threading.Thread(target=self._import_archive_worker, args=(path,), daemon=True).start()

    def import_archive_via_dialog(self) -> None:
        if self.conn is None:
            return
        adir = db.archive_dir_for_db(self.db_path)
        path = filedialog.askopenfilename(
            title="导入归档（仅导入查看）",
            initialdir=str(adir if adir.is_dir() else self.db_path.parent),
            filetypes=[("自动归档包", "*.vwarc.zip"), ("Zip 文件", "*.zip"),
                       ("所有文件", "*.*")])
        if path:
            self.import_archive(path)

    def import_archive(self, path: str) -> None:
        if self.conn is None:
            return
        try:
            info = db.read_package(path)
        except Exception as exc:
            messagebox.showerror("这个文件打不开", f"{Path(path).name}\n\n{exc}",
                                 parent=self)
            return
        if not info.get("archive") or info.get("kind") != "archive":
            messagebox.showwarning(
                "不是自动归档包",
                f"{Path(path).name}\n\n这是普通数据包，请用「导入数据包…」导入。",
                parent=self)
            return
        info.setdefault("name", Path(path).name)
        self._confirm_archive_import(path, info)

    def _import_archive_worker(self, path: str) -> None:
        conn = None
        result = None
        err = None
        try:
            conn = db.connect(self.db_path, recompute=False)
            result = db.import_archive(conn, path)
        except Exception as exc:
            err = f"{exc}\n\n{traceback.format_exc()}"
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        if err:
            self._post_ui(lambda: self.var_tip.set("导入归档失败：\n" + err))
            self._post_ui(lambda: messagebox.showerror(
                "导入归档失败", err.splitlines()[0] if err else "未知错误", parent=self))
            self._post_ui(lambda: self.app.log_event(
                "ERROR", "db", "db.import_archive_failed", "导入自动归档失败",
                {"path": path, "traceback": err}))
            return
        r = result or {}
        msg = (
            f"归档导入完成：{r.get('boards', 0)} 块板 / 包内 {r.get('src_rows', 0):,} 条\n"
            f"新增 {r.get('new', 0):,} 条，已存在跳过 {r.get('dup', 0):,} 条，"
            f"库内现有 {r.get('total', 0):,} 条\n"
            f"恢复审计 {r.get('audit_new', 0):,} 条，恢复原始 JSON {r.get('raw_restored', 0):,} 个；"
            f"已记录 {r.get('keep_ranges', 0)} 个不重复归档范围和 {r.get('keep_msgs', 0)} 条审计标记。")
        self._post_ui(lambda: self.var_tip.set(msg))
        self._post_ui(lambda: self.app.say(
            f"归档已导入：新增 {r.get('new', 0):,} 条"))
        self._post_ui(lambda: messagebox.showinfo("导入归档", msg, parent=self))
        self._post_ui(lambda: self.app.log_event(
            "INFO", "db", "db.import_archive", f"导入自动归档：{Path(path).name}",
            {"path": path, "boards": r.get("boards"), "new": r.get("new"),
             "dup": r.get("dup"), "audit_new": r.get("audit_new"),
             "raw_restored": r.get("raw_restored")}))
        self._post_ui(self.refresh)
        self._post_ui(self._sync_project_sidebar)

    def run_archive_now(self) -> None:
        if self._archive_busy:
            messagebox.showinfo("立即归档", "归档正在进行中，请稍候。", parent=self)
            return
        days = db.ARCHIVE_DEFAULT_DAYS
        if not messagebox.askyesno(
                "立即归档过期数据",
                f"把当前项目「{PROJECT_NAME}」中超过 {days} 天的读数、阿里云审计和原始 JSON "
                "打包到项目的「归档」目录，并从活动库移除。\n\n"
                "归档包会显示为灰色，不能直接打开；需要时点「导入归档…」导入查看。\n"
                "继续吗？",
                parent=self):
            return
        self._archive_worker(auto=False)

    def _archive_tick(self) -> None:
        self._archive_after_id = None
        if getattr(self, "_closing", False):
            return
        self._archive_worker(auto=True)
        if not getattr(self, "_closing", False):
            try:
                self._archive_after_id = self.after(600000, self._archive_tick)
            except Exception:
                self._archive_after_id = None

    def _archive_worker(self, auto: bool) -> None:
        if getattr(self, "_archive_busy", False) or getattr(self, "_closing", False):
            return
        if self.conn is None:
            return
        self._archive_busy = True
        dbp = Path(self.db_path)

        def work() -> None:
            conn = None
            res = None
            err = None
            try:
                conn = db.connect(dbp, recompute=False)
                res = db.archive_older_than(
                    conn, dbp, days=db.ARCHIVE_DEFAULT_DAYS,
                    app_version=APP_VERSION)
            except Exception as exc:
                err = f"{exc}\n\n{traceback.format_exc()}"
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
            self._post_ui(lambda: self._archive_finished(dbp, res, err, auto))

        threading.Thread(target=work, name="db-archive", daemon=True).start()

    def _archive_finished(self, dbp: Path, res: dict | None, err: str | None,
                         auto: bool) -> None:
        self._archive_busy = False
        if getattr(self, "_closing", False):
            return
        if err:
            first = (err.splitlines() or ["未知错误"])[0]
            self.app.log_event("ERROR", "db", "db.archive_failed",
                               f"自动归档失败：{first}", {"traceback": err, "auto": auto})
            if auto:
                self.app.say("自动归档失败，稍后自动重试")
            else:
                self.var_tip.set("归档失败：\n" + err)
                messagebox.showerror("归档失败", first, parent=self)
            return
        r = res or {}
        if not r.get("created"):
            if not auto:
                msg = f"没有超过 {db.ARCHIVE_DEFAULT_DAYS} 天的数据需要归档。"
                self.var_tip.set(msg)
                messagebox.showinfo("立即归档", msg, parent=self)
            return
        msg = (
            f"已归档 {r.get('rows', 0):,} 条读数、{r.get('audit_rows', 0):,} 条阿里云审计、"
            f"{r.get('raw_files', 0):,} 个原始 JSON（{r.get('label', '')}）\n"
            f"归档包：{r.get('path', '')}\n\n"
            "归档包已显示为灰色，不能直接打开；需要时点「导入归档…」导入查看。")
        self.app.log_event(
            "INFO", "db", "db.archive",
            f"自动归档 {r.get('rows', 0):,} 条读数：{Path(str(r.get('path', ''))).name}",
            {"path": r.get("path"), "rows": r.get("rows"),
             "audit_rows": r.get("audit_rows"), "raw_files": r.get("raw_files"),
             "boards": r.get("boards"), "cutoff": r.get("cutoff"), "auto": auto})
        if Path(dbp) == Path(self.db_path):
            self.var_tip.set(msg)
            self.refresh()
        self._sync_project_sidebar()
        if auto:
            self.app.say(f"自动归档 {r.get('rows', 0):,} 条：{Path(str(r.get('path', ''))).name}")
        else:
            messagebox.showinfo("归档完成", msg, parent=self)

    def export_wide(self) -> None:
        if self._block_archive_action():
            return
        if self.conn is None:
            return
        try:
            f = self._current_filter()
        except ValueError as exc:
            messagebox.showwarning("筛选条件有误", str(exc))
            return
        out = filedialog.asksaveasfilename(
            title="导出宽表（时间戳为列）", defaultextension=".xlsx",
            initialdir=str(APP_DIR / "输出"), initialfile="振弦数据库_宽表.xlsx",
            filetypes=[("Excel 工作簿", "*.xlsx")])
        if not out:
            return
        only = [self._selected()] if self._selected() else None
        tcode = self._type_code()
        self.var_tip.set("正在导出宽表…")
        threading.Thread(target=self._export_wide, args=(out, only, f, tcode), daemon=True).start()

    def _export_wide(self, out: str, only: list[str] | None, f: dict | None = None,
                     type_code: int | None = None) -> None:
        f = f or {}
        conn = db.connect(self.db_path)
        try:
            p = db.export_matrix_workbook(conn, out, only=only,
                                          t0=f.get("t0"), t1=f.get("t1"),
                                          conds=f.get("conds"), type_code=type_code)
            self.after(0, lambda: self.var_tip.set(f"宽表已保存：{p}"))
            self.after(0, lambda: self.app.say(f"宽表已保存：{p}"))
        except Exception as exc:
            err = f"{exc}\n\n{traceback.format_exc()}"
            self.after(0, lambda: self.var_tip.set("导出失败：\n" + err))
        finally:
            conn.close()

    def export_long(self) -> None:
        if self._block_archive_action():
            return
        if self.conn is None:
            return
        try:
            f = self._current_filter()
        except ValueError as exc:
            messagebox.showwarning("筛选条件有误", str(exc))
            return
        out = filedialog.asksaveasfilename(
            title="导出长表 CSV（不含来源列）", defaultextension=".csv",
            initialdir=str(APP_DIR / "输出"), initialfile="振弦数据库_长表.csv",
            filetypes=[("CSV", "*.csv")])
        if not out:
            return
        try:
            tcode = self._type_code()
            p = db.export_long_csv(self.conn, out, self._selected(), f["t0"], f["t1"],
                                   conds=f["conds"], type_code=tcode)
            self.var_tip.set(f"长表已保存：{p}\n条件：{self._filter_text(f) or '无'}")
            self.app.say(f"长表已保存：{p}")
        except Exception as exc:
            self.var_tip.set(f"导出失败：{exc}")


def _fmt(v, nd: int = 0) -> str:
    try:
        if v is None or pd.isna(v):
            return ""
        return f"{float(v):,.{nd}f}"
    except Exception:
        return ""


def _batch_import(paths: list[str]) -> int:
    """无界面批量入库：把结果写到 导入日志.txt，方便定时任务或脚本调用。"""
    proj_root = _active_project_root()
    db_file = pm.project_db_path(proj_root)
    conn = db.connect(db_file)
    lines, new_total = [], 0
    try:
        for p in paths:
            try:
                if Path(p).suffix.lower() == ".csv":
                    r = db.import_monitor_csv(conn, p)
                    lines.append(f"{Path(p).name}: {r['boards']} 台 / 共 {r['total']} 条，"
                                 f"新增 {r['new']}，重复 {r['dup']}")
                else:
                    df, meta = onefile.load(Path(p))
                    r = db.import_frames(conn, df, meta, src=Path(p).name)
                    if r.get("boards", 1) > 1:
                        detail = "；".join(f"{x['board']} {x['total']} 条"
                                          for x in r.get("results", []))
                        lines.append(f"{Path(p).name}: {r['boards']} 块板（{detail}），"
                                     f"新增 {r['new']}，重复 {r['dup']}")
                    else:
                        lines.append(f"{Path(p).name}: {r['board']} 共 {r['total']} 条，"
                                     f"新增 {r['new']}，重复 {r['dup']}")
                new_total += r["new"]
            except Exception as exc:
                lines.append(f"{Path(p).name}: 失败 —— {exc}")
    finally:
        conn.close()
    st = {}
    conn = db.connect(db_file)
    try:
        st = db.stats(conn)
    finally:
        conn.close()
    txt = (f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} 批量导入 {len(paths)} 个文件（项目目录 {proj_root}），"
           f"新增 {new_total} 条；库内 {st.get('boards')} 块板 / {st.get('rows')} 条\n"
           + "\n".join(lines) + "\n")
    with open(APP_DIR / "导入日志.txt", "a", encoding="utf-8") as fh:
        fh.write(txt)
    return 0


def _uninstall() -> int:
    """安装包注册到「应用和功能」后，点卸载就走这里。

    只删程序文件、快捷方式和注册表项；数据库留在原处由用户决定（会提示路径）。
    """
    import shutil
    import subprocess
    from tkinter import messagebox

    root = tk.Tk()
    root.withdraw()
    db_file = pm.project_db_path(APP_DIR)
    keep_db = True
    if db_file.exists():
        keep_db = messagebox.askyesno(
            "卸载数据处理工作台",
            f"要卸载数据处理工作台（{APP_DIR}）吗？\n\n"
            f"数据库里现在有你的历史数据：\n{db_file}\n\n"
            "点「是」＝只删程序，数据库/数据/项目目录保留（推荐，重装后还能接着用）。\n"
            "点「否」＝取消卸载。")
    else:
        keep_db = messagebox.askyesno("卸载数据处理工作台", f"要卸载数据处理工作台（{APP_DIR}）吗？")
    if not keep_db:
        root.destroy()
        return 0

    # 快捷方式
    desktop = Path(os.path.expanduser("~")) / "Desktop"
    start_menu = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs"
    for lnk in (desktop / "数据处理工作台.lnk", start_menu / "数据处理工作台.lnk",
                start_menu / "数据处理工作台" / "数据处理工作台.lnk"):
        try:
            lnk.unlink(missing_ok=True)
        except OSError:
            pass

    # 注册表（应用和功能）
    try:
        import winreg
        key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\数据处理工作台"
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
    except OSError:
        pass

    messagebox.showinfo("卸载", "程序文件正在删除，窗口会自动关闭。\n数据库已保留在原处。")
    root.destroy()

    # 自己删自己：写一个 bat，等本进程退出后删掉程序，保留数据库与项目/采集数据
    import tempfile
    target = str(APP_DIR)
    bat = Path(tempfile.gettempdir()) / "vw_uninstall.bat"
    bat.write_text(
        "@echo off\r\n"
        "timeout /t 2 >nul\r\n"
        f'attrib -r -h -s "{target}\\*" /s /d >nul 2>&1\r\n'
        f'for /d %%d in ("{target}\\*") do if /i not "%%~nxd"=="数据库" if /i not "%%~nxd"=="项目" if /i not "%%~nxd"=="数据" rd /s /q "%%d"\r\n'
        f'del /f /q "{target}\\*" >nul 2>&1\r\n'
        f'del /f /q "%~f0"\r\n',
        encoding="gbk")
    subprocess.Popen(["cmd", "/c", str(bat)], creationflags=0x08000000)
    return 0


class ExportDialog(tk.Toplevel):
    """高级导出（v1.38）：高自由度定义导出的数据类型、范围、通道与格式。"""

    def __init__(self, master: tk.Misc, tab: "DatabaseTab", f: dict) -> None:
        super().__init__(master)
        self.title("高级导出")
        self.configure(bg=BG)
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()
        self.tab = tab
        self.f = f or {"t0": None, "t1": None, "conds": []}
        try:
            self.conn = db.connect(tab.db_path)
        except Exception as exc:
            messagebox.showerror("数据库", f"打不开数据库：{exc}", parent=self)
            self.destroy()
            raise

        wrap = tk.Frame(self, bg=BG, padx=18, pady=14)
        wrap.pack(fill="both", expand=True)
        lab = lambda t: tk.Label(wrap, text=t, bg=BG, fg=INK, font=("Microsoft YaHei UI", 9, "bold"))
        sub = lambda t: tk.Label(wrap, text=t, bg=BG, fg=SUB, font=("Microsoft YaHei UI", 9))

        # ---------- 范围
        lab("范围").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        tk.Label(wrap, text="主板号（留空=全部）", bg=BG, fg=SUB).grid(row=1, column=0, sticky="w", padx=(14, 0))
        self.var_board = tk.StringVar(value=tab._selected() or "")
        tk.Entry(wrap, textvariable=self.var_board, width=20).grid(row=1, column=1, sticky="w", padx=(8, 0))
        tk.Label(wrap, text="板类型（按完整主板号解析）", bg=BG, fg=SUB).grid(row=2, column=0, sticky="w", padx=(14, 0))
        self.var_type = tk.StringVar(value=tab.var_type.get())
        self.cb_type = ttk.Combobox(wrap, textvariable=self.var_type, width=18, state="readonly",
                                    values=list(tab._type_labels))
        self.cb_type.grid(row=2, column=1, sticky="w", padx=(8, 0))
        self.cb_type.bind("<<ComboboxSelected>>", lambda _e: self._populate_channels())
        tk.Label(wrap, text="开始时间", bg=BG, fg=SUB).grid(row=3, column=0, sticky="w", padx=(14, 0))
        self.var_t0 = tk.StringVar(value=self.f.get("t0") or "")
        tk.Entry(wrap, textvariable=self.var_t0, width=20).grid(row=3, column=1, sticky="w", padx=(8, 0))
        tk.Label(wrap, text="结束时间", bg=BG, fg=SUB).grid(row=4, column=0, sticky="w", padx=(14, 0))
        self.var_t1 = tk.StringVar(value=self.f.get("t1_show") or self.f.get("t1") or "")
        tk.Entry(wrap, textvariable=self.var_t1, width=20).grid(row=4, column=1, sticky="w", padx=(8, 0))
        self.var_cond = tk.StringVar(value=tab._filter_text(self.f) or "（无）")
        tk.Label(wrap, text="数值条件", bg=BG, fg=SUB).grid(row=5, column=0, sticky="w", padx=(14, 0))
        tk.Label(wrap, textvariable=self.var_cond, bg=BG, fg=INK, anchor="w", justify="left",
                 wraplength=420).grid(row=5, column=1, sticky="w", padx=(8, 0))
        ttk.Button(wrap, text="同步数据库页筛选", command=self._sync_filter).grid(row=6, column=1, sticky="w", padx=(8, 0))

        # ---------- 通道
        lab("通道（长表按通道分文件；宽表/图表按通道导出）").grid(row=7, column=0, columnspan=2, sticky="w", pady=(12, 6))
        chrow = tk.Frame(wrap, bg=BG)
        chrow.grid(row=8, column=0, columnspan=2, sticky="w", padx=(14, 0))
        self.chrow = chrow
        self.ch_vars: dict[str, tk.BooleanVar] = {}
        self._populate_channels()

        # ---------- 内容
        lab("内容").grid(row=9, column=0, columnspan=2, sticky="w", pady=(12, 6))
        crow = tk.Frame(wrap, bg=BG)
        crow.grid(row=10, column=0, columnspan=2, sticky="w", padx=(14, 0))
        self.c_raw, self.c_wide, self.c_stat, self.c_frame, self.c_chart = \
            tk.BooleanVar(value=True), tk.BooleanVar(value=True), tk.BooleanVar(value=True), \
            tk.BooleanVar(value=True), tk.BooleanVar(value=False)
        tk.Checkbutton(crow, text="原始数据（长表）", variable=self.c_raw, bg=BG, fg=INK,
                       activebackground=BG, selectcolor="white").pack(side="left")
        tk.Checkbutton(crow, text="处理数据（宽表）", variable=self.c_wide, bg=BG, fg=INK,
                       activebackground=BG, selectcolor="white").pack(side="left", padx=(10, 0))
        tk.Checkbutton(crow, text="统计摘要", variable=self.c_stat, bg=BG, fg=INK,
                       activebackground=BG, selectcolor="white").pack(side="left", padx=(10, 0))
        tk.Checkbutton(crow, text="原始报文（反导出）", variable=self.c_frame, bg=BG, fg=INK,
                       activebackground=BG, selectcolor="white").pack(side="left", padx=(10, 0))
        tk.Checkbutton(crow, text="交互图表（HTML）", variable=self.c_chart, bg=BG, fg=INK,
                       activebackground=BG, selectcolor="white").pack(side="left", padx=(10, 0))
        self.var_replies = tk.BooleanVar(value=True)
        tk.Checkbutton(crow, text="原始报文含回复帧", variable=self.var_replies, bg=BG, fg=SUB,
                       activebackground=BG, selectcolor="white").pack(side="left", padx=(16, 0))
        # 长表格式
        frow = tk.Frame(wrap, bg=BG)
        frow.grid(row=11, column=0, columnspan=2, sticky="w", padx=(14, 0), pady=(6, 0))
        tk.Label(frow, text="长表格式：", bg=BG, fg=SUB).pack(side="left")
        self.var_fmt = tk.StringVar(value="xlsx")
        for text in ("xlsx", "csv"):
            tk.Radiobutton(frow, text=text, value=text, variable=self.var_fmt, bg=BG, fg=INK,
                           activebackground=BG, selectcolor="white").pack(side="left", padx=(0, 8))
        self.var_split = tk.BooleanVar(value=False)
        tk.Checkbutton(frow, text="按板类型分目录归档", variable=self.var_split, bg=BG, fg=SUB,
                       activebackground=BG, selectcolor="white").pack(side="left", padx=(16, 0))

        # ---------- 输出目录
        lab("输出目录").grid(row=12, column=0, columnspan=2, sticky="w", pady=(12, 6))
        orow = tk.Frame(wrap, bg=BG)
        orow.grid(row=13, column=0, columnspan=2, sticky="ew", padx=(14, 0))
        self.var_out = tk.StringVar(
            value=str(APP_DIR / "输出" / f"导出_{dt.datetime.now():%Y%m%d_%H%M%S}"))
        tk.Entry(orow, textvariable=self.var_out, width=56).pack(side="left")
        ttk.Button(orow, text="浏览…", command=self._browse).pack(side="left", padx=(8, 0))

        btns = tk.Frame(wrap, bg=BG)
        btns.grid(row=14, column=0, columnspan=2, sticky="ew", pady=(14, 0))
        self.var_status = tk.StringVar(value="")
        tk.Label(wrap, textvariable=self.var_status, bg=BG, fg="#0B5FA5",
                 font=("Microsoft YaHei UI", 8), anchor="w", justify="left").grid(
            row=15, column=0, columnspan=2, sticky="w", padx=(14, 0))
        ttk.Button(btns, text="开始导出", command=self.start).pack(side="left")
        ttk.Button(btns, text="取消", command=self.destroy).pack(side="left", padx=(10, 0))

        self.update_idletasks()
        x = master.winfo_rootx() + max(0, (master.winfo_width() - self.winfo_width()) // 2)
        y = master.winfo_rooty() + 60
        self.geometry(f"+{x}+{y}")

    # ------------------------------------------------------------- 交互
    def _channel_labels(self) -> list[str]:
        key = self.tab._type_labels.get(self.var_type.get(), None)
        if key is not None and key != -1:
            return [f.label for f in db.type_schema(int(key)).fields]
        out: list[str] = []
        for c, s in db.SCHEMAS.items():
            if c == 0:
                continue
            for f in s.fields:
                if f.label not in out:
                    out.append(f.label)
        return out

    def _populate_channels(self) -> None:
        old_checked = {ch for ch, v in self.ch_vars.items() if v.get()}
        labels = self._channel_labels()
        keep = old_checked & set(labels)
        if not keep:
            keep = set(labels)
        for w in self.chrow.winfo_children():
            w.destroy()
        self.ch_vars = {}
        for ch in labels:
            v = tk.BooleanVar(value=ch in keep)
            self.ch_vars[ch] = v
            tk.Checkbutton(self.chrow, text=ch, variable=v, bg=BG, fg=INK, activebackground=BG,
                           selectcolor="white").pack(side="left", padx=(0, 8))

    def _sync_filter(self) -> None:
        try:
            self.f = self.tab._current_filter()
        except ValueError as exc:
            messagebox.showwarning("筛选条件有误", str(exc), parent=self)
            return
        self.var_t0.set(self.f.get("t0") or "")
        self.var_t1.set(self.f.get("t1_show") or self.f.get("t1") or "")
        self.var_cond.set(self.tab._filter_text(self.f) or "（无）")

    def _browse(self) -> None:
        d = filedialog.askdirectory(initialdir=str(APP_DIR / "输出"), title="选择导出目录")
        if d:
            self.var_out.set(d)

    def _channels(self) -> list[str]:
        return [ch for ch, v in self.ch_vars.items() if v.get()]

    def _cond_ok(self) -> dict | None:
        """校验时间/条件 → (t0, t1, conds)；出错弹窗返回 None。"""
        t0 = self.var_t0.get().strip() or None
        t1 = self.var_t1.get().strip() or None
        for label, text in (("开始时间", t0), ("结束时间", t1)):
            if text:
                try:
                    dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    try:
                        dt.datetime.strptime(text, "%Y-%m-%d %H:%M")
                    except ValueError:
                        messagebox.showwarning("时间有误", f"{label}「{text}」格式不对，要 YYYY-MM-DD HH:MM:SS", parent=self)
                        return None
        if t1:
            if len(t1) == 16:
                t1 = t1 + ":59.999"
            elif len(t1) == 19:
                t1 = t1 + ".999"
        return t0, t1, self.f.get("conds") or []

    def start(self) -> None:
        if getattr(self, "_busy", False):
            return
        self._busy = True
        got = self._cond_ok()
        if got is None:
            self._busy = False
            return
        t0, t1, conds = got
        board = self.var_board.get().strip() or None
        type_label = self.var_type.get()
        tkey = self.tab._type_labels.get(type_label, None)
        if tkey is None:
            self._busy = False
            messagebox.showwarning("板类型", "请先选择板类型（或「全部类型」）。", parent=self)
            return
        tcode = None if tkey == -1 else int(tkey)
        channels = self._channels()
        if not (self.c_raw.get() or self.c_wide.get() or self.c_stat.get()
                or self.c_frame.get() or self.c_chart.get()):
            self._busy = False
            messagebox.showwarning("内容", "至少勾选一种导出内容。", parent=self)
            return
        if self.c_wide.get() and not channels:
            self._busy = False
            messagebox.showwarning("通道", "宽表导出至少要选一个通道。", parent=self)
            return
        out_root = Path(self.var_out.get().strip())
        self.var_status.set("正在导出…")
        self.start_btn = None
        meta = {"board": board, "type": tcode, "t0": t0, "t1": t1, "out": str(out_root),
                "split": self.var_split.get(),
                "content": [k for k, v in
                            (("raw", self.c_raw.get()), ("wide", self.c_wide.get()),
                             ("stat", self.c_stat.get()), ("frame", self.c_frame.get()),
                             ("chart", self.c_chart.get())) if v]}
        threading.Thread(
            target=self._work,
            args=(out_root, board, tcode, t0, t1, conds, channels, meta),
            daemon=True).start()

    # ------------------------------------------------------------- 导出执行（工作线程）
    def _scope_boards(self, conn, board: str | None, tcode: int | None) -> list[str]:
        if board:
            return [board]
        df = db.boards(conn, type_code=tcode)
        if df.empty:
            return []
        return df["主板号"].astype(str).tolist()

    def _board_type(self, conn, board: str) -> int:
        try:
            return int(db.board_code(conn, board) or 0)
        except Exception:
            return 0

    def _dir_for(self, out_root: Path, conn, board: str, split: bool) -> Path:
        if not split:
            return out_root
        code = self._board_type(conn, board)
        name = ep.TYPE_NAMES.get(code, f"0x{code:02X}")
        d = out_root / f"{code:02X}_{name}"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _work(self, out_root, board, tcode, t0, t1, conds, channels, meta) -> None:
        conn = db.connect(self.tab.db_path)
        made: list[str] = []
        err: str | None = None
        try:
            out_root.mkdir(parents=True, exist_ok=True)
            boards = self._scope_boards(conn, board, tcode)
            if not boards:
                err = "这个范围里没有主板号数据。"
                return
            for b in boards:
                d = self._dir_for(out_root, conn, b, self.var_split.get())
                d.mkdir(parents=True, exist_ok=True)
                kind = self._board_type(conn, b)
                schema_labels = [f.label for f in db.type_schema(kind).fields]
                b_channels = [ch for ch in channels if ch in schema_labels]
                # 原始数据（长表）
                if self.c_raw.get():
                    raw_channels = b_channels if b_channels else ([] if channels else [None])
                    for ch in raw_channels:
                        name = f"原始数据_{b}" + (f"_{ch}" if ch else "")
                        if self.var_fmt.get() == "csv":
                            p = d / f"{name}.csv"
                            db.export_long_csv(conn, p, b, t0, t1, ch=ch, conds=conds)
                        else:
                            p = d / f"{name}.xlsx"
                            db.export_rows_workbook(conn, p, b, t0, t1, ch=ch,
                                                    conds=conds)
                        made.append(str(p))
                # 处理数据（宽表，每通道一本）
                if self.c_wide.get() and b_channels:
                    for ch in b_channels:
                        p = d / f"处理数据_宽表_{b}_{ch}.xlsx"
                        db.export_matrix_workbook(conn, p, only=[b], t0=t0, t1=t1,
                                                  ch=ch, conds=conds)
                        made.append(str(p))
                # 统计摘要
                if self.c_stat.get():
                    p = d / f"统计摘要_{b}.xlsx"
                    self._export_stat(conn, p, [b], t0, t1, conds)
                    made.append(str(p))
                # 原始报文（反导出）
                if self.c_frame.get():
                    p = d / f"原始报文_{b}.txt"
                    r = db.export_raw_frames(conn, p, b, t0, t1, conds=conds,
                                             include_replies=self.var_replies.get(),
                                             include_samples=True)
                    made.append(f"{p}（回复 {r['reply_frames']:,} + 存储帧 {r['sample_frames']:,}）")
                # 交互图表：反导出样本帧 → 复用 生成交互图表.build
                if self.c_chart.get():
                    if kind not in (0x04, 0x09):
                        made.append(f"（图表暂不支持 {b}：{kind:02X}，已跳过）")
                        continue
                    import 生成交互图表 as htmlgen
                    tmp = d / f"_tmp_{b}.txt"
                    db.export_raw_frames(conn, tmp, b, t0, t1, conds=conds,
                                         include_replies=False, include_samples=True)
                    p = d / f"交互图表_{b}.html"
                    try:
                        htmlgen.build(tmp, p)
                        made.append(str(p))
                    except Exception as exc:
                        made.append(f"（图表失败 {b}：{exc}）")
                    finally:
                        try:
                            tmp.unlink(missing_ok=True)
                        except Exception:
                            pass
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
        finally:
            conn.close()
        self.after(0, lambda: self._done(made, err, meta))

    def _export_stat(self, conn, out: Path, boards: list[str], t0, t1, conds) -> None:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
        wb = Workbook()
        ws = wb.active
        ws.title = "统计摘要"
        head_font = Font(name=vz.FONT_CN, size=9, bold=True, color="FFFFFF")
        head_fill = PatternFill("solid", fgColor="1F4E78")
        body_font = Font(name=vz.FONT_CN, size=9)
        thin = Side(style="thin", color="D9D9D9")
        border = Border(left=thin, right=thin, top=thin, bottom=thin)
        headers = ["主板号", "记录数", "首条", "末条"]
        for c, h in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=c, value=h)
            cell.font, cell.fill, cell.border = head_font, head_fill, border
            cell.alignment = Alignment(horizontal="center")
        r = 1
        for b in boards:
            n = db.count_samples(conn, b, t0, t1, conds=conds)
            first, last = ("—", "—")
            try:
                first, last = db.span(conn, b)
            except Exception:
                pass
            r += 1
            for c, v in enumerate([b, n, str(first)[:19], str(last)[:19]], start=1):
                cell = ws.cell(row=r, column=c, value=v)
                cell.font = body_font
                cell.border = border
        for c, w in enumerate([14, 12, 24, 24], start=1):
            ws.column_dimensions[get_column_letter(c)].width = w
        wb.save(out)

    def _done(self, made: list[str], err: str | None, meta: dict) -> None:
        self._busy = False
        if err:
            self.var_status.set(f"导出失败：{err}")
            messagebox.showerror("高级导出", f"导出失败：{err}", parent=self)
            return
        text = f"完成：导出 {len(made)} 个文件到 {meta['out']}"
        self.var_status.set(text)
        try:
            self.tab.app.say(f"高级导出完成：{len(made)} 个文件")
            self.tab.app.log_event("INFO", "db", "db.export_adv", "高级导出完成",
                                   {"n": len(made), **meta})
        except Exception:
            pass
        messagebox.showinfo("高级导出", f"{text}\n\n" + "\n".join(made[:12])
                            + ("\n…" if len(made) > 12 else ""), parent=self)


class TimerDialog(tk.Toplevel):
    """「定时采集…」：先对时，再按当前传感器类型发送 0x31 定时参数。

    普通板用 9 字节 MON,D,H,M,S,RPT,N,M,C；
    风压(0x02)/加速度(0x05) 用 13 字节 MON,D,H,M,S,RPT,N,CJF(2B),CJCH/M/L(3B),M。
    """

    ACC_OPTIONS = {f"{code:04X} · {hz:g} Hz": code
                   for code, hz in ep.ACC_FREQ_TABLE.items()}
    START_MODE_CLOCK = "指定时间点"
    START_MODE_OFFSET = "多少分钟后"

    @staticmethod
    def _make_date_options(days: int = 60) -> list[str]:
        today = dt.date.today()
        weeks = "一二三四五六日"
        out: list[str] = []
        for i in range(days):
            d = today + dt.timedelta(days=i)
            suffix = "（今天）" if i == 0 else ("（明天）" if i == 1 else "")
            out.append(f"{d:%Y-%m-%d} 周{weeks[d.weekday()]}{suffix}")
        return out

    def __init__(self, master, monitor_tab: "MonitorTab") -> None:
        super().__init__(master)
        self.title("定时采集设置")
        self.configure(bg=BG)
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()
        self.monitor = monitor_tab
        self.sensor: int | None = None
        self.board = b""
        self.module = b""
        try:
            self.board = monitor_tab.board_bytes()
            self.module = monitor_tab.module_bytes()
            self.sensor = (monitor_tab._home_sensor_code()
                           if monitor_tab._home_sensor_code() is not None
                           else (self.board[0] if self.board else None))
        except ValueError:
            self.destroy()
            raise

        self.var_return = tk.BooleanVar(value=True)
        self.var_save = tk.BooleanVar(value=True)
        self.var_n = tk.StringVar(value="10")
        self.var_unit = tk.StringVar(value="分钟")
        self.var_offset = tk.StringVar(value="2")
        self.var_count = tk.StringVar(value="1")
        self.var_mode = tk.StringVar(value="")
        default_start = (dt.datetime.now().replace(microsecond=0)
                         + dt.timedelta(minutes=1)).replace(second=0)
        self.var_start_mode = tk.StringVar(value=self.START_MODE_CLOCK)
        self.var_date = tk.StringVar(value=default_start.strftime("%Y-%m-%d"))
        self.var_hour = tk.StringVar(value=f"{default_start.hour:02d}")
        self.var_min = tk.StringVar(value=f"{default_start.minute:02d}")
        self.var_sec = tk.StringVar(value=f"{default_start.second:02d}")
        special = self.sensor in ep.TIMER_SPECIAL_TYPES
        if special and self.sensor == 0x05:
            self.var_freq = tk.StringVar(value=next(iter(self.ACC_OPTIONS)))
        else:
            self.var_freq = tk.StringVar(value="1000" if self.sensor == 0x02 else "")

        # v1.37：打开时自动套用该板类型上次保存的定时设置（同类型所有板共用）
        self._timer_cfg = dk.load_timer_cfg(APP_DIR / "配置" / "定时采集.json",
                                            self.sensor)
        self._apply_timer_cfg()

        wrap = tk.Frame(self, bg=BG, padx=18, pady=14)
        wrap.pack(fill="both", expand=True)
        tk.Label(wrap, text="定时采集", bg=BG, fg=INK,
                 font=("Microsoft YaHei UI", 11, "bold")).grid(
                     row=0, column=0, columnspan=4, sticky="w")
        info = (f"设备 {monitor_tab.var_name.get() or '?'} · "
                f"{ep.TYPE_NAMES.get(self.sensor, '未知')} (0x{self.sensor or 0:02X}) · "
                f"板号 {self.board.hex(' ').upper()} · 通讯号 {self.module.hex(' ').upper()}")
        tk.Label(wrap, text=info, bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 8)).grid(
                     row=1, column=0, columnspan=4, sticky="w", pady=(2, 10))

        # 采集模式：两个开关 → 文档 0x31 的 M 参数
        tk.Label(wrap, text="采集模式", bg=BG, fg=SUB, font=UI).grid(
            row=2, column=0, sticky="w", pady=4)
        mf = tk.Frame(wrap, bg=BG)
        mf.grid(row=2, column=1, columnspan=3, sticky="w")
        tk.Checkbutton(mf, text="回传数据（设备把数据发回来）", variable=self.var_return,
                       bg=BG, activebackground=BG, selectcolor=BG, font=UI,
                       command=self._update_preview).pack(side="left")
        tk.Checkbutton(mf, text="保存到设备存储（本地保存）", variable=self.var_save,
                       bg=BG, activebackground=BG, selectcolor=BG, font=UI,
                       command=self._update_preview).pack(side="left", padx=(14, 0))

        # 开始时间：指定具体日期时间，或兼容原来的“对时后 N 分钟”
        tk.Label(wrap, text="开始时间", bg=BG, fg=SUB, font=UI).grid(
            row=3, column=0, sticky="w", pady=4)
        tf = tk.Frame(wrap, bg=BG)
        tf.grid(row=3, column=1, columnspan=3, sticky="w")
        top_line = tk.Frame(tf, bg=BG)
        top_line.pack(anchor="w")
        tk.Label(top_line, text="先对时（0x2C，用电脑当前时间）；开始方式",
                 bg=BG, fg=SUB, font=UI).pack(side="left")
        self.cb_start_mode = ttk.Combobox(
            top_line, textvariable=self.var_start_mode,
            values=[self.START_MODE_CLOCK, self.START_MODE_OFFSET],
            width=11, state="readonly")
        self.cb_start_mode.pack(side="left", padx=(5, 0))
        self.cb_start_mode.bind("<<ComboboxSelected>>", self._on_start_mode_changed)
        self.clock_panel = tk.Frame(tf, bg=BG)
        self.offset_panel = tk.Frame(tf, bg=BG)
        tk.Label(self.clock_panel, text="日期", bg=BG, fg=SUB, font=UI).pack(side="left")
        self.cb_date = ttk.Combobox(
            self.clock_panel, textvariable=self.var_date,
            values=self._make_date_options(), width=21, state="readonly")
        self.cb_date.pack(side="left", padx=(4, 8))
        tk.Label(self.clock_panel, text="时间", bg=BG, fg=SUB, font=UI).pack(side="left")
        self.cb_hour = ttk.Combobox(
            self.clock_panel, textvariable=self.var_hour,
            values=[f"{i:02d}" for i in range(24)], width=3, state="readonly")
        self.cb_hour.pack(side="left", padx=(4, 1))
        tk.Label(self.clock_panel, text=":", bg=BG, fg=SUB, font=UI).pack(side="left")
        self.cb_min = ttk.Combobox(
            self.clock_panel, textvariable=self.var_min,
            values=[f"{i:02d}" for i in range(60)], width=3, state="readonly")
        self.cb_min.pack(side="left", padx=(1, 1))
        tk.Label(self.clock_panel, text=":", bg=BG, fg=SUB, font=UI).pack(side="left")
        self.cb_sec = ttk.Combobox(
            self.clock_panel, textvariable=self.var_sec,
            values=[f"{i:02d}" for i in range(60)], width=3, state="readonly")
        self.cb_sec.pack(side="left", padx=(1, 6))
        tk.Label(self.clock_panel, text="时:分:秒，到点开始第一次采集",
                 bg=BG, fg=SUB, font=UI).pack(side="left")
        tk.Label(self.offset_panel, text="再等", bg=BG, fg=SUB, font=UI).pack(side="left")
        ttk.Combobox(self.offset_panel, textvariable=self.var_offset,
                     values=["1", "2", "5", "10", "15", "30", "60"], width=5
                     ).pack(side="left", padx=4)
        tk.Label(self.offset_panel, text="分钟后开始第一次采集",
                 bg=BG, fg=SUB, font=UI).pack(side="left")

        # 定时间隔
        tk.Label(wrap, text="定时间隔", bg=BG, fg=SUB, font=UI).grid(
            row=4, column=0, sticky="w", pady=4)
        rf = tk.Frame(wrap, bg=BG)
        rf.grid(row=4, column=1, columnspan=3, sticky="w")
        tk.Label(rf, text="每", bg=BG, fg=SUB, font=UI).pack(side="left")
        ttk.Combobox(rf, textvariable=self.var_n,
                     values=["1", "2", "5", "10", "15", "30", "60"], width=5
                     ).pack(side="left", padx=4)
        ttk.Combobox(rf, textvariable=self.var_unit, values=["分钟", "小时"],
                     width=6, state="readonly").pack(side="left", padx=(0, 4))
        tk.Label(rf, text="采集一次（RPT=0x1C/0x18）", bg=BG, fg=SUB, font=UI).pack(side="left")

        # 次数 / 特殊板采集频率
        row = 5
        if special:
            tk.Label(wrap, text=("采集频率 CJF" if self.sensor == 0x02 else "采集频率档位"),
                     bg=BG, fg=SUB, font=UI).grid(row=row, column=0, sticky="w", pady=4)
            ff = tk.Frame(wrap, bg=BG)
            ff.grid(row=row, column=1, columnspan=3, sticky="w")
            if self.sensor == 0x05:
                ttk.Combobox(ff, textvariable=self.var_freq, values=list(self.ACC_OPTIONS),
                             width=20, state="readonly").pack(side="left")
                tk.Label(ff, text=" 加速度板频率档位（0001..0009）", bg=BG, fg=SUB,
                         font=UI).pack(side="left")
            else:
                ttk.Entry(ff, textvariable=self.var_freq, width=10).pack(side="left")
                tk.Label(ff, text=" 风压板采集间隔（数值 ×0.001 = 秒）", bg=BG,
                         fg=SUB, font=UI).pack(side="left")
            row += 1
            tk.Label(wrap, text="采集次数", bg=BG, fg=SUB, font=UI).grid(
                row=row, column=0, sticky="w", pady=4)
            cf = tk.Frame(wrap, bg=BG)
            cf.grid(row=row, column=1, columnspan=3, sticky="w")
            ttk.Combobox(cf, textvariable=self.var_count,
                         values=["1", "2", "3", "5", "10", "20", "50", "100"],
                         width=10).pack(side="left")
            tk.Label(cf, text=" 次（CJCH/CJCM/CJCL 三字节）", bg=BG, fg=SUB,
                     font=UI).pack(side="left")
        else:
            tk.Label(wrap, text="采集次数 C", bg=BG, fg=SUB, font=UI).grid(
                row=row, column=0, sticky="w", pady=4)
            cf = tk.Frame(wrap, bg=BG)
            cf.grid(row=row, column=1, columnspan=3, sticky="w")
            ttk.Combobox(cf, textvariable=self.var_count,
                         values=["1", "2", "3", "5", "10", "20", "50", "100"],
                         width=10).pack(side="left")
            tk.Label(cf, text=" 次；每次采 3 条，共 3×C 条", bg=BG, fg=SUB,
                     font=UI).pack(side="left")

        self.var_mode = tk.StringVar(value="")
        tk.Label(wrap, textvariable=self.var_mode, bg=BG, fg="#166534",
                 font=("Microsoft YaHei UI", 9)).grid(
                     row=row + 1, column=0, columnspan=4, sticky="w", pady=(6, 2))
        self.var_mode.set("")

        self.txt_preview = tk.Text(wrap, height=8, width=86, wrap="word",
                                   font=("Consolas", 9), bg="#F8FAFC",
                                   fg=INK, relief="solid", borderwidth=1)
        self.txt_preview.grid(row=row + 2, column=0, columnspan=4, sticky="ew", pady=(4, 8))
        self.txt_preview.configure(state="disabled")

        btns = tk.Frame(wrap, bg=BG)
        btns.grid(row=row + 3, column=0, columnspan=4, sticky="ew")
        self.btn_send = ttk.Button(btns, text="发送（对时 + 定时）", command=self.send)
        self.btn_send.pack(side="left")
        ttk.Button(btns, text="刷新预览", command=self._update_preview).pack(
            side="left", padx=(8, 0))
        ttk.Button(btns, text="关闭", command=self.destroy).pack(side="right")
        self.var_status = tk.StringVar(value="")
        tk.Label(wrap, textvariable=self.var_status, bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 8)).grid(
                     row=row + 4, column=0, columnspan=4, sticky="w", pady=(6, 0))

        for v in (self.var_return, self.var_save, self.var_n, self.var_unit,
                  self.var_offset, self.var_count, self.var_freq,
                  self.var_start_mode, self.var_date, self.var_hour,
                  self.var_min, self.var_sec):
            try:
                v.trace_add("write", lambda *_a: self._update_preview())
            except Exception:                       # noqa: BLE001
                pass

        self.update_idletasks()
        x = master.winfo_rootx() + max(0, (master.winfo_width() - self.winfo_width()) // 2)
        y = master.winfo_rooty() + 80
        self.geometry(f"+{x}+{y}")
        self._sync_date_choices()
        self._update_preview()
        self._on_start_mode_changed()

    def _sync_date_choices(self) -> None:
        cb = getattr(self, "cb_date", None)
        if cb is None:
            return
        try:
            _set_combo_value(cb, self._make_date_options(), self.var_date.get())
        except Exception:                           # noqa: BLE001
            pass

    def _on_start_mode_changed(self, *_args) -> None:
        if not hasattr(self, "clock_panel") or not hasattr(self, "offset_panel"):
            return
        try:
            self.clock_panel.pack_forget()
            self.offset_panel.pack_forget()
            if self.var_start_mode.get() == self.START_MODE_OFFSET:
                self.offset_panel.pack(anchor="w", pady=(2, 0))
            else:
                self.clock_panel.pack(anchor="w", pady=(2, 0))
        except Exception:                           # noqa: BLE001
            pass
        self._update_preview()

    # ---------------------------------------------------------------- 参数
    def _make_frames(self):
        try:
            n = int(self.var_n.get())
            count = int(self.var_count.get())
        except ValueError:
            raise ValueError("间隔、采集次数都要填整数")
        if n <= 0:
            raise ValueError("定时间隔必须大于 0")
        if count <= 0:
            raise ValueError("采集次数必须大于 0")
        unit = self.var_unit.get()
        rpt = ep.TIMER_RPT_MINUTE if unit == "分钟" else ep.TIMER_RPT_HOUR
        mode = ep.timer_mode(self.var_return.get(), self.var_save.get())
        freq: int | None = None
        if self.sensor in ep.TIMER_SPECIAL_TYPES:
            if self.sensor == 0x05:
                freq = self.ACC_OPTIONS.get(self.var_freq.get())
                if freq is None:
                    raise ValueError("选择加速度采集频率档位")
            else:
                try:
                    freq = int(self.var_freq.get())
                except ValueError:
                    raise ValueError("风压采集间隔要填整数 ms")
        now = dt.datetime.now().replace(microsecond=0)
        if self.var_start_mode.get() == self.START_MODE_OFFSET:
            try:
                offset = int(self.var_offset.get())
            except ValueError:
                raise ValueError("开始分钟数要填整数")
            if offset < 0:
                raise ValueError("开始时间偏移不能为负数")
            start = now + dt.timedelta(minutes=offset)
            start_label = f"对时后 {offset} 分钟"
        else:
            try:
                date_text = (self.var_date.get() or "").strip().split()[0]
                d = dt.datetime.strptime(date_text, "%Y-%m-%d").date()
                hh = int(self.var_hour.get())
                mm = int(self.var_min.get())
                ss = int(self.var_sec.get())
                start = dt.datetime(d.year, d.month, d.day, hh, mm, ss)
            except (ValueError, IndexError):
                raise ValueError("请选择具体的开始日期和时分秒")
            if start <= now:
                raise ValueError("指定开始时间必须晚于当前时间")
            start_label = f"指定时间 {start:%Y-%m-%d %H:%M:%S}"
        params = ep.build_timer_params(self.sensor, start, rpt, n, mode, count, freq)
        bc = bool(self.monitor.var_broadcast.get())
        clock_frame = ep.set_clock(self.module, self.board, now,
                                   sensor_type=self.sensor, broadcast=bc)
        timer_frame = ep.build_command(self.module, self.board, 0x31, params,
                                       sensor_type=self.sensor, broadcast=bc)
        return clock_frame, timer_frame, params, now, start, start_label, unit

    def _update_preview(self) -> None:
        if not hasattr(self, "txt_preview"):
            return
        try:
            clock_frame, timer_frame, params, now, start, start_label, unit = self._make_frames()
            mode = ep.timer_mode(self.var_return.get(), self.var_save.get())
            mode_txt = ep._MODE_TEXT.get(mode, "不保存不返回")
            self.var_mode.set(f"采集模式 M=0x{mode:02X} → {mode_txt}")
            expl = ep.describe_params(0x31, params, sensor_type=self.sensor)
            text = (
                f"{'广播模式：ID=FFFFFFFFFFFFFF，RFM=FFFFCH' if self.monitor.var_broadcast.get() else ''}\n"
                f"对时时间（0x2C）：{now:%Y-%m-%d %H:%M:%S}\n"
                f"定时开始（0x31）：{start:%Y-%m-%d %H:%M:%S}（{start_label}）\n"
                f"定时间隔：每 {self.var_n.get()} {unit}；{expl}\n\n"
                f"0x2C 对时帧（{len(clock_frame)} 字节）：\n"
                f"  {clock_frame.hex(' ').upper()}\n"
                f"0x31 定时帧（{len(timer_frame)} 字节）：\n"
                f"  {timer_frame.hex(' ').upper()}")
            self.var_status.set("预览已更新（发送时先发对时帧，再发定时帧）")
        except Exception as exc:                    # noqa: BLE001
            text = f"参数有误：{exc}"
            self.var_status.set(str(exc))
        self.txt_preview.configure(state="normal")
        self.txt_preview.delete("1.0", "end")
        self.txt_preview.insert("1.0", text)
        self.txt_preview.configure(state="disabled")

    def send(self) -> None:
        try:
            clock_frame, timer_frame, params, now, start, start_label, unit = self._make_frames()
        except ValueError as exc:
            messagebox.showwarning("参数有误", str(exc), parent=self)
            return
        if not (self.monitor.worker and self.monitor.worker.is_alive()):
            messagebox.showwarning("还没打开串口",
                                   "先点右上角「开始采集」打开串口，再发送定时设置。", parent=self)
            return
        mode = ep.timer_mode(self.var_return.get(), self.var_save.get())
        self.var_status.set("正在发送对时帧…")
        bc = bool(self.monitor.var_broadcast.get())
        self.monitor.log("info", f"定时采集：对时 0x2C"
                                 f"{'（广播）' if bc else ''} → {now:%Y-%m-%d %H:%M:%S}")
        self.monitor.log("info", f"定时采集 0x31：{ep.describe_params(0x31, params, sensor_type=self.sensor)}")
        self.monitor.var_send.set(" ".join(f"{b:02X}" for b in clock_frame))
        if not self.monitor.send_now(clock_frame):
            self.var_status.set("发送失败")
            return

        def send_timer():
            self.monitor.var_send.set(" ".join(f"{b:02X}" for b in timer_frame))
            self.monitor.log("info", f"定时帧（{len(timer_frame)} 字节）："
                                     f"{timer_frame.hex(' ').upper()}")
            if self.monitor.send_now(timer_frame):
                self.var_status.set(f"已发送：对时 {now:%H:%M:%S}，"
                                    f"定时开始 {start:%Y-%m-%d %H:%M:%S}，"
                                    f"模式 0x{mode:02X}")
                self._save_timer_cfg(params, mode, start)
                try:
                    self.monitor.app.log_event(
                        "INFO", "serial", "timer.set",
                        f"设备 {self.monitor.var_name.get()} 定时开始 {start:%Y-%m-%d %H:%M:%S}",
                        f"间隔={self.var_n.get()}{unit} 模式=0x{mode:02X} "
                        f"{params.hex(' ').upper()}")
                except Exception:                   # noqa: BLE001
                    pass
            else:
                self.var_status.set("定时帧发送失败")
        intv = dk.load_cmd_intervals(APP_DIR / "配置" / "命令间隔.json")
        self.monitor.after(dk.cmd_interval_ms(intv, 0x2C), send_timer)

    # -------------------------------------------------- v1.34 定时设置持久化
    def _apply_timer_cfg(self) -> None:
        cfg = self._timer_cfg
        # v1.37：按板类型保存/套用（同类型所有板共用一份），不再要求板号匹配
        had = bool(str(cfg.get("sent_at") or "").strip())
        try:
            self.var_return.set(bool(cfg.get("return", True)))
            self.var_save.set(bool(cfg.get("save", True)))
            if cfg.get("n"):
                self.var_n.set(str(cfg["n"]))
            if cfg.get("unit"):
                self.var_unit.set(str(cfg["unit"]))
            if cfg.get("offset"):
                self.var_offset.set(str(cfg["offset"]))
            if cfg.get("count"):
                self.var_count.set(str(cfg["count"]))
            mode = str(cfg.get("start_mode") or self.START_MODE_CLOCK)
            if mode not in (self.START_MODE_CLOCK, self.START_MODE_OFFSET):
                mode = self.START_MODE_CLOCK
            self.var_start_mode.set(mode)
            start_time = str(cfg.get("start_time") or "").strip()
            if start_time:
                try:
                    st = dt.datetime.strptime(start_time, "%Y-%m-%d %H:%M:%S")
                    if st <= dt.datetime.now().replace(microsecond=0):
                        st = (dt.datetime.now().replace(microsecond=0)
                              + dt.timedelta(minutes=1)).replace(second=0)
                    self.var_date.set(st.strftime("%Y-%m-%d"))
                    self.var_hour.set(f"{st.hour:02d}")
                    self.var_min.set(f"{st.minute:02d}")
                    self.var_sec.set(f"{st.second:02d}")
                except Exception:                   # noqa: BLE001
                    pass
            freq = str(cfg.get("freq") or "")
            if self.sensor in ep.TIMER_SPECIAL_TYPES and freq:
                self.var_freq.set(freq)
            if had:
                self.monitor.log("info", "定时采集：已套用类型 "
                                 f"{self.sensor:02X} 上次保存的设置（配置\\定时采集.json）")
        except Exception:                          # noqa: BLE001
            pass

    def _save_timer_cfg(self, params: bytes, mode: int,
                        start: dt.datetime | None = None) -> None:
        cfg = dict(dk.DEFAULT_TIMER_CFG)
        start = start or (dt.datetime.now().replace(microsecond=0)
                          + dt.timedelta(minutes=1)).replace(second=0)
        cfg.update({
            "sensor": f"{self.sensor:02X}" if self.sensor else "",
            "return": bool(mode & 0x01), "save": bool(mode & 0x02),
            "n": self.var_n.get(), "unit": self.var_unit.get(),
            "offset": self.var_offset.get(), "count": self.var_count.get(),
            "freq": self.var_freq.get() if self.sensor in ep.TIMER_SPECIAL_TYPES else "",
            "start_mode": self.var_start_mode.get(),
            "start_time": start.strftime("%Y-%m-%d %H:%M:%S"),
            "sent_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
        try:
            dk.save_timer_cfg(APP_DIR / "配置" / "定时采集.json",
                              f"{self.sensor:02X}" if self.sensor else "00", cfg)
            self.monitor.log("info", "定时采集设置已保存（类型 "
                             f"{self.sensor:02X}，下次打开自动套用）")
        except Exception as exc:                   # noqa: BLE001
            self.monitor.log("warn", f"定时采集设置保存失败：{exc}")


class TestDialog(tk.Toplevel):
    """主页「功能测试…」：按当前发送目标一键跑一组安全指令，结果归档到 输出\\。

    只走 功能测试.build_plan 的白名单（唤醒/读版本/读时钟/采集/读最近三组/读当前地址，
    可选对时），绝不触碰 0x00/0x35/0x28/0x1B 等危险指令。
    """

    def __init__(self, master, monitor_tab: "MonitorTab", board: bytes,
                 module: bytes) -> None:
        super().__init__(master)
        self.monitor = monitor_tab
        self.board = board
        self.module = module
        try:
            self.sensor = monitor_tab._home_sensor_code()
        except Exception:                        # noqa: BLE001
            self.sensor = None
        self.title("功能测试（安全指令自检）")
        self.configure(bg=BG)
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()

        # v1.37：检测超时 / 发送间隔 / 广播 按板类型记忆（同类型所有板共用一份）
        self._ftest_cfg = dk.load_ftest_cfg(APP_DIR / "配置" / "功能测试.json", self.sensor)
        self.var_timeout = tk.DoubleVar(value=float(self._ftest_cfg.get("timeout_s", 5.0)))
        self.var_interval = tk.StringVar(value=str(self._ftest_cfg.get("interval_ms", 150)))
        self.var_broadcast = tk.BooleanVar(value=bool(self._ftest_cfg.get("broadcast", False)))
        self._checkboxes: list[tuple[str, tk.BooleanVar]] = []

        wrap = tk.Frame(self, bg=BG, padx=16, pady=12)
        wrap.pack(fill="both", expand=True)
        tk.Label(wrap, text="功能测试", bg=BG, fg=INK,
                 font=("Microsoft YaHei UI", 11, "bold")).grid(row=0, column=0, sticky="w")
        tk.Label(wrap, text="按当前发送目标跑一组安全指令；每步超时；"
                            "结果自动归档到 输出\\功能测试_*.txt。",
                 bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8)).grid(
            row=1, column=0, sticky="w", pady=(2, 8))
        try:
            tname = ep.TYPE_NAMES.get(self.sensor, "") if self.sensor else "自动识别"
        except Exception:                       # noqa: BLE001
            tname = "自动识别"
        tk.Label(wrap, text=f"目标：{monitor_tab.var_name.get() or '(未命名)'}　"
                            f"编码 {self.board.hex(' ').upper()}　"
                            f"通讯号 {self.module.hex().upper()}　类型 {tname}",
                 bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8)).grid(
            row=2, column=0, sticky="w", pady=(0, 8))

        list_box = tk.LabelFrame(wrap, text=" 测试步骤（白名单，全部安全） ",
                                 bg=BG, fg=SUB, padx=8, pady=6)
        list_box.grid(row=3, column=0, sticky="ew", pady=(0, 6))
        for key, text, default in [
                ("wake", "唤醒（0x18，设备休眠时先叫醒）", True),
                ("version", "读版本（0x11）", True),
                ("clock", "读时钟（0x2B）", True),
                ("collect", "采集（0x0A，模式 03 保存并返回，N=2）", True),
                ("recent", "读最近三组（0x0E）", True),
                ("addr", "读当前地址（0x03）", True),
                ("time_sync", "对时（0x2C + 读回 0x2B 校验）", False),
        ]:
            v = tk.BooleanVar(value=default)
            tk.Checkbutton(list_box, text=text, variable=v, bg=BG,
                           activebackground=BG, selectcolor=BG, font=UI,
                           anchor="w").grid(row=len(self._checkboxes), column=0,
                                            sticky="w")
            self._checkboxes.append((key, v))

        row_cfg = tk.Frame(wrap, bg=BG)
        row_cfg.grid(row=4, column=0, sticky="ew", pady=(0, 8))
        tk.Label(row_cfg, text="检测超时", bg=BG, fg=INK, font=UI).pack(side="left")
        ttk.Combobox(row_cfg, textvariable=self.var_timeout,
                     values=[1.0, 2.0, 3.0, 5.0, 10.0, 30.0], width=6).pack(side="left",
                                                                           padx=(4, 0))
        tk.Label(row_cfg, text="秒/步", bg=BG, fg=SUB, font=UI).pack(side="left", padx=2)
        tk.Label(row_cfg, text="发送间隔", bg=BG, fg=INK, font=UI).pack(
            side="left", padx=(16, 0))
        ttk.Combobox(row_cfg, textvariable=self.var_interval,
                     values=["0", "50", "100", "150", "200", "300", "500", "1000"],
                     width=7).pack(side="left", padx=(4, 0))
        tk.Label(row_cfg, text="ms（两条指令之间，0=紧接着发）", bg=BG, fg=SUB,
                 font=UI).pack(side="left", padx=2)
        tk.Checkbutton(row_cfg, text="广播模式", variable=self.var_broadcast,
                       bg=BG, activebackground=BG, selectcolor=BG,
                       font=UI).pack(side="left", padx=(16, 0))

        self.txt_result = tk.Text(wrap, height=10, width=74, wrap="word",
                                  font=("Consolas", 9), bg="#F8FAFC",
                                  fg=INK, relief="solid", borderwidth=1)
        self.txt_result.grid(row=5, column=0, sticky="ew", pady=(0, 8))
        self.txt_result.configure(state="disabled")

        btns = tk.Frame(wrap, bg=BG)
        btns.grid(row=6, column=0, sticky="ew")
        self.btn_run = ttk.Button(btns, text="开始测试", command=self.run_test)
        self.btn_run.pack(side="left")
        ttk.Button(btns, text="关闭", command=self._cancel).pack(side="right")

        self._runner: ft.TestRunner | None = None
        self._poll_job = None
        self.protocol("WM_DELETE_WINDOW", self._cancel)

        self.update_idletasks()
        x = master.winfo_rootx() + max(0, (master.winfo_width() - self.winfo_width()) // 2)
        y = master.winfo_rooty() + 120
        self.geometry(f"+{x}+{y}")

    # ------------------------------------------------------------ 文本区
    def _print(self, text: str) -> None:
        self.txt_result.configure(state="normal")
        self.txt_result.insert("end", text + "\n")
        self.txt_result.see("end")
        self.txt_result.configure(state="disabled")

    def _cancel(self) -> None:
        if self._runner and self._runner.running:
            self._runner.stop()
        self._clear_poll()
        self.destroy()

    def _clear_poll(self) -> None:
        if self._poll_job:
            try:
                self.after_cancel(self._poll_job)
            except Exception:                     # noqa: BLE001
                pass
            self._poll_job = None

    # ------------------------------------------------------------ 测试执行
    def run_test(self) -> None:
        if self._runner and self._runner.running:
            return
        if not (self.monitor.worker and self.monitor.worker.is_alive()):
            messagebox.showwarning("还没打开串口",
                                   "先点右上角「开始采集」打开串口，再跑功能测试。",
                                   parent=self)
            return
        try:
            timeout_s = float(self.var_timeout.get())
            if timeout_s <= 0:
                raise ValueError
        except (TypeError, ValueError):
            messagebox.showwarning("参数有误", "检测超时要填大于 0 的秒数。", parent=self)
            return
        try:
            interval_ms = int(str(self.var_interval.get()).strip() or "0")
        except ValueError:
            interval_ms = -1
        if not (0 <= interval_ms <= 60000):
            messagebox.showwarning("参数有误", "发送间隔要填 0~60000 的毫秒数。", parent=self)
            return
        # v1.37：本次用到的 检测超时/发送间隔/广播 按板类型保存（下次打开即上次配置）
        try:
            dk.save_ftest_cfg(APP_DIR / "配置" / "功能测试.json", self.sensor,
                              {"timeout_s": timeout_s, "interval_ms": interval_ms,
                               "broadcast": bool(self.var_broadcast.get())})
        except Exception as exc:                 # noqa: BLE001
            self._print(f"（功能测试配置保存失败：{exc}）")
        selected = [k for k, v in self._checkboxes if v.get()]
        if "wake" not in selected:
            selected.insert(0, "wake")
        preset = "quick" if "collect" not in selected else "full"
        try:
            steps = ft.build_plan(self.module, self.board, sensor_code=self.sensor,
                                  broadcast=self.var_broadcast.get(),
                                  preset=preset,
                                  include_time_sync="time_sync" in selected)
        except Exception as exc:                 # noqa: BLE001
            messagebox.showwarning("组测试计划失败", str(exc), parent=self)
            return
        # 白名单过滤：只保留勾选项对应的步骤（唤醒强制保留）
        wanted = {k for k, v in self._checkboxes if v.get()}
        label_map = {"wake": "唤醒", "version": "读版本", "clock": "读时钟",
                     "collect": "采集", "recent": "读最近三组", "addr": "读当前地址"}
        keep = {label_map[k] for k in wanted if k in label_map}
        keep |= {"对时(本机)", "对时验证"} if "time_sync" in wanted else set()
        keep.add("唤醒")
        steps = [s for s in steps if s.label in keep]
        if not steps:
            self._print("没有可用的测试步骤。")
            return
        self._print(f"共 {len(steps)} 步，开始测试…（检测超时 {timeout_s:g} 秒/步，"
                    f"发送间隔 {interval_ms} ms）")
        transport = LiveTransport(self, self.module, self.board, self.sensor,
                                  self.var_broadcast.get())
        runner = ft.TestRunner(steps, transport,
                               timeout=timeout_s,
                               on_step=self._on_step, on_done=self._on_done,
                               interval_ms=lambda code: interval_ms)
        self._runner = runner
        try:
            self.monitor.app.log_event("INFO", "serial", "test.run",
                                       f"功能测试开始（{len(steps)} 步）",
                                       f"目标 {self.board.hex().upper()}")
        except Exception:                        # noqa: BLE001
            pass
        runner.start()
        self._poll_job = self.after(50, self._poll)
        self.btn_run.configure(state="disabled")

    def _on_step(self, idx: int, step, status: str) -> None:
        mark = {"pass": "✓ 通过", "fail": "✗ 失败", "timeout": "✗ 超时"}.get(status, status)
        detail = ""
        if self._runner and self._runner.results:
            detail = self._runner.results[-1].get("detail") or ""
        self._print(f"  {mark} {step.label}：{detail}")

    def _on_done(self, rows: list[dict]) -> None:
        self._clear_poll()
        self.btn_run.configure(state="normal")
        ok = sum(1 for r in rows if r["status"] == "pass")
        self._print(f"\n测试完成：{ok}/{len(rows)} 通过"
                    + ("" if ok == len(rows) else "（有失败项，见上方明细）"))
        try:
            report = ft.archive_report(
                {"time": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 "device": self.monitor.var_name.get(),
                 "type": ep.TYPE_NAMES.get(self.sensor, "") if self.sensor else "自动识别",
                 "broadcast": self.var_broadcast.get(),
                 "preset": "full" if len(rows) > 5 else "quick",
                 "board": self.board.hex().upper(),
                 "module": self.module.hex().upper(),
                 "sensor": f"0x{self.sensor:02X}" if self.sensor else "自动"},
                rows, APP_DIR / "输出")
            self._print(f"报告已归档：{report}")
            self.monitor.app.log_event("INFO", "serial", "test.done",
                                       f"功能测试 {ok}/{len(rows)} 通过", str(report))
        except Exception as exc:                 # noqa: BLE001
            self._print(f"报告归档失败：{exc}")

    def _poll(self) -> None:
        self._poll_job = None
        if not self._runner or not self._runner.running:
            return
        self._runner.poll()
        self._poll_job = self.after(50, self._poll)


class LiveTransport:
    """功能测试的活设备传输层：帧从监控台 send_now 发，应答从 Recorder.replies 增量取。

    replies 是尾部 500 条的环形缓冲：用 recv_time（字符串时间戳）记录已见位置，
    每次 drain 只解析新游标之后的行；指令码匹配保证只认当前设备的回答。
    """

    def __init__(self, dialog: "TestDialog", module: bytes, board: bytes,
                 sensor: int | None, broadcast: bool) -> None:
        self._dialog = dialog
        self._board_short = board[5:7].hex().upper() if len(board) >= 7 else ""
        self._broadcast = broadcast
        self._cursor = ""

    def send(self, frame: bytes) -> None:
        mon = self._dialog.monitor
        mon.var_send.set(" ".join(f"{b:02X}" for b in frame))
        mon.log("info", f"功能测试发送 {len(frame)} 字节：{mon.var_send.get()}")
        if not mon.send_now(frame):
            raise RuntimeError("串口发送失败（worker 已断开？）")

    def drain(self) -> list[dict]:
        out: list[dict] = []
        rec = self._dialog.monitor.rec
        if not rec:
            return out
        with rec.lock:
            rows = [dict(r) for r in rec.replies]
        for row in rows:
            t = str(row.get("recv_time") or "")
            if self._cursor and t <= self._cursor:
                continue
            if t:
                self._cursor = t
            try:
                parsed = ep.parse_reply(bytes.fromhex(str(row.get("raw_hex", "")).replace(" ", "")))
            except Exception:                     # noqa: BLE001
                parsed = dict(row)
            if not self._dialog.var_broadcast.get():
                # dev_full 是 14 位主板号 HEX；后 4 位 = 7 字节板号的 5..6 字节
                full = str(parsed.get("dev_full", "") or "").upper()
                if self._board_short and len(full) >= 14 \
                        and full[10:14] != self._board_short:
                    continue
            out.append(parsed)
        return out

class UpgradeDialog(tk.Toplevel):
    """升级工作台程序：本地安装程序/升级包，或 GitHub Release 自动检查。

    只替换程序文件（exe 与 _internal），数据库、数据、事件日志、输出、配置原地保留。
    """

    def __init__(self, master, app_dir: Path) -> None:
        super().__init__(master)
        self.app = master
        self.app_dir = Path(app_dir)
        self.title("升级工作台")
        self.configure(bg=BG)
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()
        self._busy = False
        self.release: dict | None = None
        self.asset: dict | None = None
        cfg = upg.load_config(self.app_dir)

        wrap = tk.Frame(self, bg=BG, padx=18, pady=14)
        wrap.pack(fill="both", expand=True)
        tk.Label(wrap, text="升级工作台", bg=BG, fg=INK,
                 font=("Microsoft YaHei UI", 11, "bold")).grid(row=0, column=0, columnspan=3, sticky="w")
        tk.Label(wrap, text=f"当前版本 {APP_VERSION}　｜　升级只替换程序文件，"
                            f"数据库 / 数据 / 事件日志 / 输出 / 配置保持原位置不动。",
                 bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8)
                 ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(2, 10))

        box = tk.LabelFrame(wrap, text=" 从文件升级（安装程序 .exe 或升级包 .zip） ",
                            bg=BG, fg=SUB, padx=10, pady=8)
        box.grid(row=2, column=0, columnspan=3, sticky="ew")
        self.var_file = tk.StringVar()
        ttk.Entry(box, textvariable=self.var_file, width=58).grid(row=0, column=0, sticky="ew")
        ttk.Button(box, text="选择文件…", command=self.pick_file).grid(row=0, column=1, padx=(6, 0))
        self.btn_local = ttk.Button(box, text="从文件升级", command=self.upgrade_local)
        self.btn_local.grid(row=0, column=2, padx=(6, 0))
        box.columnconfigure(0, weight=1)

        box2 = tk.LabelFrame(wrap, text=" 从 GitHub 检查更新 ",
                             bg=BG, fg=SUB, padx=10, pady=8)
        box2.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(10, 0))
        tk.Label(box2, text="仓库", bg=BG, fg=SUB, font=UI).grid(row=0, column=0, sticky="w")
        self.var_repo = tk.StringVar(value=cfg.get("repo", ""))
        ttk.Entry(box2, textvariable=self.var_repo, width=36).grid(row=0, column=1, sticky="w", padx=(6, 0))
        self.btn_check = ttk.Button(box2, text="检查更新", command=self.check_update)
        self.btn_check.grid(row=0, column=2, padx=(6, 0))
        tk.Label(box2, text="格式 owner/repo，例如 yourname/zhenxian-workbench",
                 bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8)
                 ).grid(row=1, column=1, sticky="w", padx=(6, 0), pady=(2, 0))
        self.var_release = tk.StringVar(value="填好仓库后点「检查更新」")
        tk.Label(box2, textvariable=self.var_release, bg=BG, fg=INK,
                 font=("Microsoft YaHei UI", 9), wraplength=560, justify="left"
                 ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self.btn_download = ttk.Button(box2, text="下载并升级", command=self.download_and_upgrade,
                                       state="disabled")
        self.btn_download.grid(row=3, column=2, sticky="e", pady=(6, 0))

        self.var_restart = tk.BooleanVar(value=True)
        ttk.Checkbutton(wrap, text="升级完成后自动重启工作台", variable=self.var_restart
                        ).grid(row=4, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self.var_status = tk.StringVar(value="")
        tk.Label(wrap, textvariable=self.var_status, bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 8), wraplength=600, justify="left"
                 ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(6, 0))

        btns = tk.Frame(wrap, bg=BG)
        btns.grid(row=6, column=0, columnspan=3, sticky="ew", pady=(10, 0))
        ttk.Button(btns, text="关闭", command=self.destroy).pack(side="right")

        self.update_idletasks()
        x = master.winfo_rootx() + max(0, (master.winfo_width() - self.winfo_width()) // 2)
        y = master.winfo_rooty() + 90
        self.geometry(f"+{x}+{y}")

    def _run(self, fn, done, label: str) -> None:
        if self._busy:
            return
        self._busy = True
        self.btn_check.configure(state="disabled")
        self.btn_local.configure(state="disabled")
        self.btn_download.configure(state="disabled")
        self.var_status.set(label)
        holder: dict = {}

        def work():
            try:
                holder["r"] = fn()
            except Exception as exc:  # noqa: BLE001
                holder["r"] = {"__error__": f"{type(exc).__name__}: {exc}"}

        threading.Thread(target=work, daemon=True).start()

        def poll():
            if "r" not in holder:
                self.after(150, poll)
                return
            self._busy = False
            self.btn_check.configure(state="normal")
            self.btn_local.configure(state="normal")
            r = holder["r"]
            if isinstance(r, dict) and "__error__" in r:
                self.var_status.set("✗ " + r["__error__"])
                self.app.log_event("ERROR", "update", "update.failed", r["__error__"])
            else:
                done(r)

        self.after(150, poll)

    def pick_file(self) -> None:
        p = filedialog.askopenfilename(
            title="选择升级文件",
            filetypes=[("安装程序或升级包", "*.exe *.zip"), ("全部", "*.*")])
        if p:
            self.var_file.set(p)

    def check_update(self) -> None:
        repo = self.var_repo.get().strip()
        if not repo:
            self.var_status.set("先填 GitHub 仓库 owner/repo")
            return

        def done(rel: dict):
            cfg = upg.load_config(self.app_dir)
            cfg["repo"] = repo
            upg.save_config(self.app_dir, cfg)
            self.release = rel
            self.asset = upg.pick_asset(rel)
            tag = rel.get("tag_name") or rel.get("name") or "?"
            notes = (rel.get("body") or "").strip()
            if self.asset and upg.is_newer(tag, APP_VERSION):
                txt = f"发现新版本 {tag}，资产：{self.asset['name']}\n{notes[:500]}"
                self.btn_download.configure(state="normal")
                self.var_status.set("有新版本，点「下载并升级」")
                self.app.log_event("INFO", "update", "update.available", f"发现新版本 {tag}")
            elif self.asset:
                txt = f"当前已是最新（远端 {tag}）。"
                self.btn_download.configure(state="disabled")
                self.var_status.set("已是最新版本")
            else:
                txt = f"Release {tag} 没有可用的 .exe/.zip 资产。"
                self.btn_download.configure(state="disabled")
            self.var_release.set(txt)

        self._run(lambda: upg.fetch_latest_release(repo), done, "正在检查 GitHub 更新…")

    def download_and_upgrade(self) -> None:
        if not self.asset:
            return
        name = self.asset.get("name") or "upgrade.exe"
        url = self.asset.get("browser_download_url") or ""
        if not url:
            self.var_status.set("这个资产没有下载地址")
            return
        dest = self.app_dir / "升级缓存" / name
        expected = self.asset.get("digest") or ""

        def done(path):
            self._do_upgrade(Path(path), f"已下载 {Path(path).name}")

        self._run(
            lambda: upg.download_file(url, dest, expected_sha256=expected,
                                      progress=lambda got, total: self.after(
                                          0, lambda: self.var_status.set(
                                              f"正在下载 {name}… {got // 1024 // 1024} MB"
                                              + (f" / {total // 1024 // 1024} MB" if total else "")))),
            done, f"正在下载 {name}…")

    def upgrade_local(self) -> None:
        p = self.var_file.get().strip()
        if not p:
            self.var_status.set("先选择安装程序 .exe 或升级包 .zip")
            return
        try:
            path = Path(p)
            if not path.exists():
                raise FileNotFoundError(p)
            if path.suffix.lower() == ".zip":
                upg.validate_zip(path)
            elif path.suffix.lower() != ".exe":
                raise ValueError("只支持 .exe 安装程序或 .zip 升级包")
            self._do_upgrade(path, f"使用本地文件 {path.name}")
        except Exception as exc:  # noqa: BLE001
            self.var_status.set("✗ " + str(exc))

    def _do_upgrade(self, pkg: Path, note: str) -> None:
        if not messagebox.askyesno(
                "确认升级",
                "升级只替换程序文件，数据库 / 数据 / 事件日志 / 输出 / 配置保持原位。\n"
                "确认后工作台会退出，升级完成会自动重启。\n\n继续吗？", parent=self):
            return
        try:
            upg.start_upgrade(pkg, self.app_dir, pid=os.getpid(),
                              restart=self.var_restart.get())
            self.var_status.set("已安排升级，工作台即将退出并重启…")
            self.app.log_event("INFO", "update", "update.scheduled",
                               f"已安排升级：{pkg.name}",
                               {"package": str(pkg), "app_dir": str(self.app_dir)})
            self.app.after(700, self.app.destroy)
        except Exception as exc:  # noqa: BLE001
            self.var_status.set("✗ " + str(exc))
            self.app.log_event("ERROR", "update", "update.failed", str(exc))


class SettingsDialog(tk.Toplevel):
    """右上角「⚙ 设置」：按类型分类的按钮导航（AI 接口 / 主页快捷按钮 / 命令间隔 / 程序更新）。

    v1.36 改动：窗口放大并可拖动缩放，左侧分类按钮切换页面，每页可滚动，
    不再因为内容过长把底部按钮挤出窗口；同时支持按指令自定义「下一条之前的间隔」。
    """

    PAGES = [("ai", "AI 接口"), ("cloud", "阿里云采集"),
             ("buttons", "主页快捷按钮"),
             ("intervals", "命令间隔"), ("ftest", "功能测试"),
             ("log", "事件日志"),
             ("update", "程序更新")]

    def __init__(self, master, cfg_path: Path, on_saved=None,
                 app_dir: Path | None = None, page: str | None = None) -> None:
        super().__init__(master)
        self.title("设置")
        self.configure(bg=BG)
        self.resizable(True, True)
        self.transient(master)
        self.grab_set()
        self.cfg_path = Path(cfg_path)
        self.app_dir = Path(app_dir) if app_dir is not None else self.cfg_path.parent
        self.on_saved = on_saved
        self._busy = False
        self._update_busy = False
        cfg = ai_bridge.load_config(self.cfg_path)
        self._saved_cfg = cfg
        self._cmd_intervals = dk.load_cmd_intervals(self.app_dir / "配置" / "命令间隔.json")
        self._cmd_vars: dict[int, tk.StringVar] = {}
        self._ftest_map = dk.load_ftest_map(self.app_dir / "配置" / "功能测试.json")
        self._page_frames: dict[str, tk.Frame] = {}
        self._nav_btns: dict[str, tk.Button] = {}
        self._cur_page = ""
        self._initial_page = page or "ai"
        self._cloud_tab = getattr(master, "tab_cloud", None)
        try:
            self._cloud_cfg = (self._cloud_tab.aliyun.snapshot()["config"]
                               if self._cloud_tab is not None
                               else cloud.load_config(self.app_dir))
        except Exception:
            self._cloud_cfg = cloud.load_config(self.app_dir)

        head = tk.Frame(self, bg=BG, padx=18, pady=12)
        head.pack(side="top", fill="x")
        tk.Label(head, text="设置", bg=BG, fg=INK,
                 font=("Microsoft YaHei UI", 12, "bold")).pack(side="left")
        tk.Label(head, text="左侧按类型切换；事件日志已移至此处；窗口可拖动放大，页面内容可滚动查看。",
                 bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8)
                 ).pack(side="left", padx=(12, 0))

        bottom = tk.Frame(self, bg=BG, padx=18, pady=10)
        bottom.pack(side="bottom", fill="x")
        self.btn_test = ttk.Button(bottom, text="验证连接", command=self.test)
        self.btn_test.pack(side="left")
        ttk.Button(bottom, text="取消", command=self.destroy).pack(side="right")
        ttk.Button(bottom, text="保存", command=self.save).pack(side="right", padx=(0, 8))
        tk.Label(bottom, text="点「保存」后生效；验证连接只对「AI 接口」页有意义。",
                 bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8)
                 ).pack(side="left", padx=(10, 0))

        body = tk.Frame(self, bg=BG, padx=18)
        body.pack(side="top", fill="both", expand=True)

        nav = tk.Frame(body, bg=BG)
        nav.pack(side="left", fill="y", padx=(0, 12))
        for key, text in self.PAGES:
            b = tk.Button(nav, text=text, width=14, anchor="w", relief="flat", bd=0,
                          padx=12, pady=9, bg="#EEF2FF", fg="#1F4E78",
                          activebackground="#DBEAFE",
                          font=("Microsoft YaHei UI", 10, "bold"),
                          command=lambda k=key: self.show_page(k))
            b.pack(fill="x", pady=(0, 6))
            self._nav_btns[key] = b

        self._host = tk.Frame(body, bg=BG)
        self._host.pack(side="left", fill="both", expand=True)

        self._build_ai_page()
        self._build_cloud_page()
        self._build_buttons_page()
        self._build_intervals_page()
        self._build_ftest_page()
        self._build_log_page()
        self._build_update_page()
        self.show_page(self._initial_page if self._initial_page in self._page_frames else "ai")

        self.geometry("1080x700")
        self.minsize(900, 560)
        self.update_idletasks()
        x = master.winfo_rootx() + max(0, (master.winfo_width() - self.winfo_width()) // 2)
        y = master.winfo_rooty() + max(40, (master.winfo_height() - self.winfo_height()) // 3)
        self.geometry(f"+{x}+{y}")

    # -------------------------------------------------- 页面骨架
    def _scroll_area(self, parent: tk.Frame) -> tk.Frame:
        """给一页套上可滚动画布：内容放不下时用滚轮或右侧滚动条。"""
        canvas = tk.Canvas(parent, bg=BG, highlightthickness=0)
        vsb = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=BG, padx=14, pady=12)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))
        canvas.configure(yscrollcommand=vsb.set)
        canvas.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        def on_wheel(ev):
            canvas.yview_scroll(-1 if getattr(ev, "delta", 0) > 0 else 1, "units")

        canvas.bind("<Enter>", lambda _e: canvas.bind_all("<MouseWheel>", on_wheel))
        canvas.bind("<Leave>", lambda _e: canvas.unbind_all("<MouseWheel>"))
        return inner

    def _new_page(self, key: str) -> tk.Frame:
        outer = tk.Frame(self._host, bg=BG)
        self._page_frames[key] = outer
        return self._scroll_area(outer)

    def show_page(self, key: str) -> None:
        for k, f in self._page_frames.items():
            if k == key:
                f.pack(fill="both", expand=True)
            else:
                f.pack_forget()
        for k, b in self._nav_btns.items():
            if k == key:
                b.configure(bg="#1D4ED8", fg="white", activebackground="#1E40AF")
            else:
                b.configure(bg="#EEF2FF", fg="#1F4E78", activebackground="#DBEAFE")
        self._cur_page = key
        if key == "log":
            try:
                self.log_tab.refresh()
            except Exception:
                pass

    def _build_log_page(self) -> None:
        """事件日志页（v1.45：从主 Notebook 移入设置，保留全部历史/导入/导出功能）。"""
        outer = tk.Frame(self._host, bg=BG)
        self._page_frames["log"] = outer
        self.log_tab = LogTab(outer, self.master)
        self.log_tab.pack(fill="both", expand=True)

    def destroy(self) -> None:
        try:
            if hasattr(self, "log_tab"):
                self.log_tab.cleanup()
        except Exception:
            pass
        try:
            self.unbind_all("<MouseWheel>")
        except Exception:
            pass
        try:
            self.grab_release()
        except Exception:
            pass
        super().destroy()

    # -------------------------------------------------- 页 1：AI 接口
    def _build_ai_page(self) -> None:
        cfg = self._saved_cfg
        p = self._new_page("ai")
        tk.Label(p, text="AI 接口用于分析页调用模型；不填 Key 也能导出 .md。",
                 bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8)
                 ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 10))

        tk.Label(p, text="服务预设", bg=BG, fg=SUB, font=UI).grid(row=1, column=0, sticky="w", pady=4)
        self.var_preset = tk.StringVar(value=cfg.get("preset") or "DeepSeek")
        self.cb_preset = ttk.Combobox(p, textvariable=self.var_preset, width=26, state="readonly",
                                      values=[q["name"] for q in ai_bridge.PRESETS])
        self.cb_preset.grid(row=1, column=1, sticky="w", padx=(8, 6))
        self.cb_preset.bind("<<ComboboxSelected>>", self._on_preset)

        tk.Label(p, text="接口地址", bg=BG, fg=SUB, font=UI).grid(row=2, column=0, sticky="w", pady=4)
        self.var_url = tk.StringVar(value=cfg.get("base_url") or "https://api.deepseek.com/v1")
        ttk.Entry(p, textvariable=self.var_url, width=46).grid(row=2, column=1, columnspan=2, sticky="w", padx=(8, 0))

        tk.Label(p, text="模型", bg=BG, fg=SUB, font=UI).grid(row=3, column=0, sticky="w", pady=4)
        preset_models = next((q["models"] for q in ai_bridge.PRESETS
                              if q["name"] == self.var_preset.get()), [])
        models = cfg.get("models") or preset_models
        self.var_model = tk.StringVar(value=cfg.get("model") or (models[0] if models else "deepseek-chat"))
        self.cb_model = ttk.Combobox(p, textvariable=self.var_model, width=30, values=models)
        self.cb_model.grid(row=3, column=1, sticky="w", padx=(8, 6))
        ttk.Button(p, text="拉取模型列表", command=self.fetch_models).grid(row=3, column=2, sticky="w")

        tk.Label(p, text="API Key", bg=BG, fg=SUB, font=UI).grid(row=4, column=0, sticky="w", pady=4)
        self.var_key = tk.StringVar(value=cfg.get("api_key") or "")
        ttk.Entry(p, textvariable=self.var_key, width=46, show="*").grid(row=4, column=1, columnspan=2, sticky="w", padx=(8, 0))

        self.var_state = tk.StringVar(value="未验证")
        tk.Label(p, textvariable=self.var_state, bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 9), wraplength=520, justify="left"
                 ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(10, 4))

    # -------------------------------------------------- 页 2：阿里云采集
    def _build_cloud_page(self) -> None:
        """右上角设置 → 阿里云采集：连接与全局参数（原云采集页顶部已移到这里）。"""
        p = self._new_page("cloud")
        cfg = self._cloud_cfg or {}

        def _vals(defaults: list[str], cur) -> list[str]:
            out = list(defaults)
            s = str(cur if cur is not None else "").strip()
            if s and s not in out:
                out.append(s)
            return out

        self.cv_instance = tk.StringVar(value=str(cfg.get("instance_id") or ""))
        self.cv_region = tk.StringVar(value=_region_display(str(cfg.get("region_id") or "cn-shanghai")))
        self.cv_product_key = tk.StringVar(value=str(cfg.get("product_key") or ""))
        self.cv_product_name = tk.StringVar(value=str(cfg.get("product_name") or ""))
        self.cv_chrome = tk.StringVar(value=str(cfg.get("chrome_path") or ""))
        self.cv_profile = tk.StringVar(value=str(cfg.get("profile_dir") or ""))
        self.cv_port = tk.StringVar(value=str(cfg.get("port") or 9222))
        self.cv_conc = tk.StringVar(value=str(cfg.get("concurrency") or 2))
        self.cv_rps = tk.StringVar(value=str(cfg.get("max_rps") or 8.0))
        self.cv_interval = tk.StringVar(value=str(cfg.get("interval_sec") or 300))
        self.cv_lookback = tk.StringVar(value=str(cfg.get("lookback_min") or 15))
        self.cv_auto = tk.BooleanVar(value=bool(cfg.get("auto_start", False)))
        self._cloud_vars = {
            "instance_id": self.cv_instance, "region_id": self.cv_region,
            "product_key": self.cv_product_key, "product_name": self.cv_product_name,
            "chrome_path": self.cv_chrome, "profile_dir": self.cv_profile,
            "port": self.cv_port, "concurrency": self.cv_conc, "max_rps": self.cv_rps,
            "interval_sec": self.cv_interval, "lookback_min": self.cv_lookback,
            "auto_start": self.cv_auto,
        }

        def label(row: int, col: int, text: str) -> None:
            tk.Label(p, text=text, bg=BG, fg=INK, font=UI
                     ).grid(row=row, column=col, sticky="e", padx=(4, 3), pady=4)

        tk.Label(p, text="连接与全局参数（账号密码可在「④ 阿里云采集」页登录时选择加密保存；"
                         "后台无界面登录，支持手机短信验证）",
                 bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8), anchor="w"
                 ).grid(row=0, column=0, columnspan=6, sticky="w", pady=(0, 8))
        label(1, 0, "实例 ID")
        ttk.Entry(p, textvariable=self.cv_instance, width=22).grid(
            row=1, column=1, sticky="w", padx=(0, 10), pady=4)
        label(1, 2, "产品 ProductKey")
        ttk.Entry(p, textvariable=self.cv_product_key, width=18).grid(
            row=1, column=3, sticky="w", padx=(0, 10), pady=4)
        label(1, 4, "产品名称（备注）")
        ttk.Entry(p, textvariable=self.cv_product_name, width=18).grid(
            row=1, column=5, sticky="w", pady=4)

        label(2, 0, "区域")
        self.cv_cb_region = ttk.Combobox(
            p, textvariable=self.cv_region,
            values=_vals([_region_display(c) for c, _x in ALIYUN_REGION_CHOICES],
                         self.cv_region.get()),
            width=24, state="readonly")
        self.cv_cb_region.grid(row=2, column=1, sticky="w", padx=(0, 10), pady=4)
        label(2, 2, "调试端口")
        ttk.Entry(p, textvariable=self.cv_port, width=8).grid(
            row=2, column=3, sticky="w", padx=(0, 10), pady=4)
        ttk.Checkbutton(p, text="打开阿里云页时自动启动定时采集", variable=self.cv_auto
                        ).grid(row=2, column=4, columnspan=2, sticky="w", pady=4)

        label(3, 0, "Chrome 路径")
        tk.Entry(p, textvariable=self.cv_chrome, width=52, font=UI, relief="solid",
                 bd=1, bg="white").grid(row=3, column=1, columnspan=4, sticky="ew", padx=(0, 8), pady=4)
        ttk.Button(p, text="浏览…", command=self._browse_cloud_chrome
                   ).grid(row=3, column=5, sticky="w", pady=4)
        label(4, 0, "专用配置目录")
        tk.Entry(p, textvariable=self.cv_profile, width=52, font=UI, relief="solid",
                 bd=1, bg="white").grid(row=4, column=1, columnspan=4, sticky="ew", padx=(0, 8), pady=4)
        ttk.Button(p, text="浏览…", command=self._browse_cloud_profile
                   ).grid(row=4, column=5, sticky="w", pady=4)

        label(5, 0, "并发")
        self.cv_cb_conc = ttk.Combobox(
            p, textvariable=self.cv_conc,
            values=_vals(["1", "2", "3", "4", "5", "6", "7", "8"], self.cv_conc.get()),
            width=6, state="readonly")
        self.cv_cb_conc.grid(row=5, column=1, sticky="w", padx=(0, 10), pady=4)
        label(5, 2, "限速(次/秒)")
        self.cv_cb_rps = ttk.Combobox(
            p, textvariable=self.cv_rps,
            values=_vals(["0.5", "1", "1.5", "2", "3", "4", "5", "6", "7", "8", "10"],
                         self.cv_rps.get()),
            width=6, state="readonly")
        self.cv_cb_rps.grid(row=5, column=3, sticky="w", padx=(0, 10), pady=4)
        label(5, 4, "默认周期(秒)")
        self.cv_cb_interval = ttk.Combobox(
            p, textvariable=self.cv_interval,
            values=_vals(["60", "120", "300", "600", "900", "1800", "3600"],
                         self.cv_interval.get()),
            width=8, state="readonly")
        self.cv_cb_interval.grid(row=5, column=5, sticky="w", pady=4)

        label(6, 0, "默认回溯(分钟)")
        self.cv_cb_lookback = ttk.Combobox(
            p, textvariable=self.cv_lookback,
            values=_vals(["5", "10", "15", "30", "60", "120", "180", "360", "720", "1440"],
                         self.cv_lookback.get()),
            width=8, state="readonly")
        self.cv_cb_lookback.grid(row=6, column=1, sticky="w", pady=4)
        tk.Label(p, text="提速：每台设备首次按完整回溯窗口拉取，之后自动改为增量拉取（保留 120 秒重叠）；\n"
                         "阿里云 QueryMessageInfo 官方 QPS 上限为 10 次/秒，默认 8 次/秒，如遇限流请调低。\n"
                         "账号密码登录、检测登录和设备清单仍在「④ 阿里云采集」页；保存后立即应用。",
                 bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8), anchor="w", justify="left"
                 ).grid(row=7, column=0, columnspan=6, sticky="w", pady=(8, 0))
        p.columnconfigure(1, weight=1)

    def _browse_cloud_chrome(self) -> None:
        p = filedialog.askopenfilename(
            title="选择 Chrome / Edge 可执行文件",
            filetypes=[("可执行文件", "*.exe"), ("所有文件", "*.*")], parent=self)
        if p:
            self.cv_chrome.set(p)

    def _browse_cloud_profile(self) -> None:
        p = filedialog.askdirectory(
            title="选择专用 Chrome 用户数据目录",
            initialdir=self.cv_profile.get() or str(self.app_dir), parent=self)
        if p:
            self.cv_profile.set(p)

    def _save_cloud_page(self) -> None:
        """读取设置页的阿里云参数并写回配置/运行中的采集器。"""
        try:
            port = int(str(self.cv_port.get()).strip())
            conc = int(str(self.cv_conc.get()).strip())
            rps = float(str(self.cv_rps.get()).strip())
            interval = int(float(str(self.cv_interval.get()).strip()))
            lookback = int(str(self.cv_lookback.get()).strip())
        except Exception as exc:
            raise ValueError(f"端口/并发/限速/周期必须是数字：{exc}") from exc
        if not 1024 <= port <= 65535:
            raise ValueError("调试端口要在 1024~65535 之间")
        if not 1 <= conc <= 8:
            raise ValueError("并发要在 1~8 之间")
        if rps <= 0:
            raise ValueError("限速必须大于 0")
        if rps > 10:
            raise ValueError("限速不能超过 10 次/秒（阿里云接口上限）")
        if interval <= 0:
            raise ValueError("默认周期必须大于 0")
        if not 1 <= lookback <= 1440:
            raise ValueError("默认回溯要在 1~1440 分钟之间")
        if self._cloud_tab is not None and hasattr(self._cloud_tab, "aliyun"):
            cfg = self._cloud_tab.aliyun.snapshot()["config"]
        else:
            cfg = cloud.load_config(self.app_dir)
        cfg.update({
            "instance_id": self.cv_instance.get().strip(),
            "region_id": _region_code(self.cv_region.get()),
            "product_key": self.cv_product_key.get().strip(),
            "product_name": self.cv_product_name.get().strip(),
            "chrome_path": self.cv_chrome.get().strip(),
            "profile_dir": self.cv_profile.get().strip(),
            "port": port,
            "concurrency": conc,
            "max_rps": rps,
            "interval_sec": interval,
            "lookback_min": lookback,
            "auto_start": bool(self.cv_auto.get()),
        })
        if self._cloud_tab is not None and hasattr(self._cloud_tab, "aliyun"):
            self._cloud_tab.aliyun.update_config(cfg)
            self._cloud_tab.reload_config()
        else:
            cloud.save_config(self.app_dir, cfg)

    # -------------------------------------------------- 页 3：主页快捷按钮
    def _build_buttons_page(self) -> None:
        p = self._new_page("buttons")
        tk.Label(p, text="主页顶部「发送目标」行上的快捷按钮（可增删、排序、修改，点「保存」生效）。",
                 bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8)
                 ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        self._home_btns = [dict(b) for b in
                           dk.load_home_buttons(self.app_dir / "配置" / "主页快捷按钮.json")]
        lf = tk.Frame(p, bg=BG)
        lf.grid(row=1, column=0, columnspan=3, sticky="nsew")
        p.grid_rowconfigure(1, weight=1)
        p.grid_columnconfigure(0, weight=1)
        self.lb_home_btns = tk.Listbox(lf, height=8, selectmode="single",
                                       width=44, exportselection=False)
        self.lb_home_btns.pack(side="left", fill="both", expand=True)
        self.lb_home_btns.bind("<<ListboxSelect>>", lambda _e: self._home_btn_on_select())
        self._render_home_btns()

        bf = tk.Frame(lf, bg=BG)
        bf.pack(side="left", fill="y", padx=(8, 0))
        ttk.Button(bf, text="上移", command=self._home_btn_move_up).pack(pady=2)
        ttk.Button(bf, text="下移", command=self._home_btn_move_down).pack(pady=2)
        ttk.Button(bf, text="删除", command=self._home_btn_del).pack(pady=2)
        ttk.Button(bf, text="恢复默认", command=self._home_btn_reset).pack(pady=2)

        ed = tk.Frame(p, bg=BG)
        ed.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(10, 0))
        tk.Label(ed, text="按钮名称", bg=BG, fg=SUB, font=UI).pack(side="left")
        self.var_hb_label = tk.StringVar()
        ttk.Entry(ed, textvariable=self.var_hb_label, width=12).pack(side="left", padx=(4, 10))
        tk.Label(ed, text="指令码(HEX)", bg=BG, fg=SUB, font=UI).pack(side="left")
        self.var_hb_code = tk.StringVar()
        ttk.Entry(ed, textvariable=self.var_hb_code, width=7).pack(side="left", padx=(4, 10))
        tk.Label(ed, text="参数(HEX，可留空)", bg=BG, fg=SUB, font=UI).pack(side="left")
        self.var_hb_params = tk.StringVar()
        ttk.Entry(ed, textvariable=self.var_hb_params, width=14).pack(side="left", padx=(4, 10))
        ttk.Button(ed, text="添加", command=self._home_btn_add).pack(side="left", padx=(4, 0))
        ttk.Button(ed, text="修改选中", command=self._home_btn_edit).pack(side="left", padx=(8, 0))

        self.var_hb_hint = tk.StringVar(
            value="留空参数 = 用协议默认参数；指令码如 0x0A 写 0A；点列表项会自动填进编辑框")
        tk.Label(p, textvariable=self.var_hb_hint, bg=BG, fg=SUB, justify="left",
                 font=("Microsoft YaHei UI", 8)).grid(row=3, column=0, columnspan=3, sticky="w", pady=(6, 0))

    # -------------------------------------------------- 页 3：命令间隔
    def _build_intervals_page(self) -> None:
        p = self._new_page("intervals")
        tk.Label(p, text="多条指令连续发送时：一条指令发完后，等「该指令的间隔」再发下一条。"
                         "间隔为 0 表示紧接着发；默认间隔用于未单独配置的指令。",
                 bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8), wraplength=560, justify="left"
                 ).grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 10))
        tk.Label(p, text="默认间隔(ms)", bg=BG, fg=SUB, font=UI).grid(row=1, column=0, sticky="w", pady=4)
        self.var_interval_default = tk.StringVar(
            value=str(self._cmd_intervals.get("default", dk.DEFAULT_CMD_INTERVAL_MS)))
        ttk.Entry(p, textvariable=self.var_interval_default, width=8).grid(row=1, column=1, sticky="w", padx=(8, 10))
        tk.Label(p, text="（0~60000 毫秒）", bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8)
                 ).grid(row=1, column=2, columnspan=2, sticky="w")

        rows = tk.Frame(p, bg=BG)
        rows.grid(row=2, column=0, columnspan=4, sticky="nsew", pady=(8, 0))
        p.grid_rowconfigure(2, weight=1)
        p.grid_columnconfigure(0, weight=1)
        tk.Label(rows, text="指令（发完后等待）", bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 8, "bold")).grid(row=0, column=0, sticky="w")
        tk.Label(rows, text="间隔(ms)", bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 8, "bold")).grid(row=0, column=1, sticky="w", padx=(12, 0))
        self._cmd_vars = {}
        for i, spec in enumerate(ep.COMMAND_LIST, start=1):
            v = tk.StringVar(value=str(dk.cmd_interval_ms(self._cmd_intervals, spec.code)))
            self._cmd_vars[spec.code] = v
            tk.Label(rows, text=f"0x{spec.code:02X}  {spec.name}", bg=BG, fg=INK, font=UI,
                     anchor="w").grid(row=i, column=0, sticky="w", pady=2)
            ttk.Entry(rows, textvariable=v, width=8).grid(row=i, column=1, sticky="w", padx=(12, 0), pady=2)

        btns = tk.Frame(p, bg=BG)
        btns.grid(row=3, column=0, columnspan=4, sticky="w", pady=(8, 0))
        ttk.Button(btns, text="恢复默认间隔", command=self._reset_intervals).pack(side="left")

    # -------------------------------------------------- 页 4：功能测试（v1.37）
    def _build_ftest_page(self) -> None:
        p = self._new_page("ftest")
        tk.Label(p, text="「功能测试…」的检测超时（每条指令等应答的最长时间）与发送间隔"
                         "（两条指令之间等多久）按板类型分别保存；同类型的板共用一份，"
                         "在功能测试对话框里改完点「开始测试」也会自动保存。",
                 bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8), wraplength=560, justify="left"
                 ).grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 10))
        tk.Label(p, text="板类型", bg=BG, fg=SUB, font=UI).grid(row=1, column=0, sticky="w", pady=4)
        self.cb_ftest_type = ttk.Combobox(
            p, values=ep.sensor_choices(include_auto=False), width=14,
            state="readonly")
        self.cb_ftest_type.grid(row=1, column=1, sticky="w", padx=(8, 10))
        if ep.sensor_choices(include_auto=False):
            self.cb_ftest_type.set(ep.sensor_choices(include_auto=False)[0])
        self.cb_ftest_type.bind("<<ComboboxSelected>>", lambda _e: self._ftest_show())

        tk.Label(p, text="检测超时", bg=BG, fg=SUB, font=UI).grid(row=2, column=0, sticky="w", pady=4)
        self.var_ftest_timeout = tk.StringVar(value="5.0")
        ttk.Entry(p, textvariable=self.var_ftest_timeout, width=8).grid(
            row=2, column=1, sticky="w", padx=(8, 6))
        tk.Label(p, text="秒/步（大于 0）", bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 8)).grid(row=2, column=2, sticky="w")

        tk.Label(p, text="发送间隔", bg=BG, fg=SUB, font=UI).grid(row=3, column=0, sticky="w", pady=4)
        self.var_ftest_interval = tk.StringVar(value="150")
        ttk.Entry(p, textvariable=self.var_ftest_interval, width=8).grid(
            row=3, column=1, sticky="w", padx=(8, 6))
        tk.Label(p, text="ms（0~60000，0=紧接着发）", bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 8)).grid(row=3, column=2, sticky="w")

        self.var_ftest_broadcast = tk.BooleanVar(value=False)
        tk.Checkbutton(p, text="广播模式（发给所有板）", variable=self.var_ftest_broadcast,
                       bg=BG, activebackground=BG, selectcolor=BG, font=UI
                       ).grid(row=4, column=0, columnspan=2, sticky="w", pady=4)

        self.var_ftest_hint = tk.StringVar(value="")
        tk.Label(p, textvariable=self.var_ftest_hint, bg=BG, fg="#166534",
                 font=("Microsoft YaHei UI", 8), justify="left").grid(
            row=5, column=0, columnspan=4, sticky="w", pady=(6, 0))
        for var in (self.var_ftest_timeout, self.var_ftest_interval):
            var.trace_add("write", lambda *_: self._ftest_apply())
        self.var_ftest_broadcast.trace_add("write", lambda *_: self._ftest_apply())
        self._ftest_show()

    def _ftest_cur_key(self) -> str:
        label = (self.cb_ftest_type.get() or "").strip()
        code = ep.type_code_of_label(label)
        return f"{code:02X}" if code is not None else ""

    def _ftest_show(self) -> None:
        key = self._ftest_cur_key()
        cfg = self._ftest_map.get(key, dk.DEFAULT_FTEST_CFG)
        self.var_ftest_timeout.set(str(cfg.get("timeout_s", 5.0)))
        self.var_ftest_interval.set(str(cfg.get("interval_ms", 150)))
        self.var_ftest_broadcast.set(bool(cfg.get("broadcast", False)))
        self.var_ftest_hint.set(f"当前类型 {key or '?'}：编辑后自动暂存，点「保存」写入 "
                                "配置\\功能测试.json")

    def _ftest_apply(self) -> None:
        """把编辑框的当前值暂存到对应类型的 map（点保存时落盘）。"""
        key = self._ftest_cur_key()
        if not key:
            return
        try:
            timeout_s = max(0.5, float(self.var_ftest_timeout.get()))
        except ValueError:
            timeout_s = dk.DEFAULT_FTEST_CFG["timeout_s"]
        try:
            interval_ms = max(0, min(60000, int(str(self.var_ftest_interval.get()).strip() or "0")))
        except ValueError:
            interval_ms = dk.DEFAULT_FTEST_CFG["interval_ms"]
        self._ftest_map[key] = {"timeout_s": timeout_s,
                                "interval_ms": interval_ms,
                                "broadcast": bool(self.var_ftest_broadcast.get())}

    # -------------------------------------------------- 页 5：程序更新
    def _build_update_page(self) -> None:
        p = self._new_page("update")
        tk.Label(p, text="程序更新只替换程序文件，数据库 / 数据 / 日志 / 输出 / 配置原地保留。",
                 bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8), wraplength=560, justify="left"
                 ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        self.btn_update_local = ttk.Button(p, text="本地文件更新", command=self.update_local)
        self.btn_update_local.grid(row=1, column=0, sticky="w")
        self.btn_update_check = ttk.Button(p, text="检测更新", command=self.check_update)
        self.btn_update_check.grid(row=1, column=1, sticky="w", padx=(8, 0))
        self.var_restart = tk.BooleanVar(value=True)
        ttk.Checkbutton(p, text="更新完成后自动重启", variable=self.var_restart
                        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        tk.Label(p, text="仓库地址已内置（GitHub Releases）", bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 8)).grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.var_update_status = tk.StringVar(value="")
        tk.Label(p, textvariable=self.var_update_status, bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 8), wraplength=560, justify="left"
                 ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(6, 0))

    # -------------------------------------------------- 主页快捷按钮编辑（v1.34 / v1.36 修复）
    def _render_home_btns(self) -> None:
        self.lb_home_btns.delete(0, "end")
        for b in self._home_btns:
            try:
                code = int(str(b.get("code", "")).replace("0x", ""), 16)
                code_text = f"0x{code:02X}"
            except ValueError:
                code_text = f"0x{b.get('code', '?')}"
            self.lb_home_btns.insert(
                "end",
                f"  {b.get('label') or '?'}  →  {code_text}"
                + (f"（参数 {b['params']}）" if b.get("params") else "（无参数）"))

    def _home_btn_sel(self) -> int:
        sel = self.lb_home_btns.curselection()
        return sel[0] if sel else -1

    def _home_btn_on_select(self) -> None:
        i = self._home_btn_sel()
        if i < 0:
            return
        b = self._home_btns[i]
        self.var_hb_label.set(str(b.get("label", "")))
        self.var_hb_code.set(str(b.get("code", "")))
        self.var_hb_params.set(str(b.get("params", "")))

    def _home_btn_move_up(self) -> None:
        i = self._home_btn_sel()
        if i > 0:
            self._home_btns[i - 1], self._home_btns[i] = (self._home_btns[i],
                                                           self._home_btns[i - 1])
            self._render_home_btns()
            self.lb_home_btns.selection_set(i - 1)

    def _home_btn_move_down(self) -> None:
        i = self._home_btn_sel()
        if 0 <= i < len(self._home_btns) - 1:
            self._home_btns[i + 1], self._home_btns[i] = (self._home_btns[i],
                                                           self._home_btns[i + 1])
            self._render_home_btns()
            self.lb_home_btns.selection_set(i + 1)

    def _home_btn_del(self) -> None:
        i = self._home_btn_sel()
        if i >= 0:
            self._home_btns.pop(i)
            self._render_home_btns()

    def _form_home_btn(self) -> dict | None:
        label = self.var_hb_label.get().strip() or "按钮"
        code = self.var_hb_code.get().strip().replace("0x", "").replace("0X", "").upper()
        try:
            int(code, 16)
        except ValueError:
            messagebox.showwarning("指令码有误", f"0x{code} 不是合法的十六进制指令码", parent=self)
            return None
        params = self.var_hb_params.get().strip().replace(" ", "").replace(",", "")
        if params:
            try:
                dk.parse_hex(params)
            except ValueError as exc:
                messagebox.showwarning("参数有误", str(exc), parent=self)
                return None
        return {"label": label, "code": code, "params": params}

    def _home_btn_add(self) -> None:
        item = self._form_home_btn()
        if item is None:
            return
        self._home_btns.append(item)
        self._render_home_btns()
        self.lb_home_btns.selection_set(len(self._home_btns) - 1)

    def _home_btn_edit(self) -> None:
        i = self._home_btn_sel()
        if i < 0:
            self.var_hb_hint.set("先在列表里选中要改的按钮，再点「修改选中」")
            return
        item = self._form_home_btn()
        if item is None:
            return
        self._home_btns[i] = item
        self._render_home_btns()
        self.lb_home_btns.selection_set(i)
        self.var_hb_hint.set("已修改选中项，点「保存」生效")

    def _home_btn_reset(self) -> None:
        self._home_btns = [dict(b) for b in dk.DEFAULT_HOME_BUTTONS]
        self._render_home_btns()
        self.var_hb_hint.set("已恢复默认按钮，点「保存」生效")

    # -------------------------------------------------- 命令间隔页动作
    def _collect_intervals(self) -> dict:
        out: dict = {"default": dk.DEFAULT_CMD_INTERVAL_MS}
        t = self.var_interval_default.get().strip()
        try:
            d = int(float(t or "0"))
        except ValueError:
            raise ValueError("默认间隔要填整数（毫秒）") from None
        if not 0 <= d <= 60000:
            raise ValueError("默认间隔要在 0~60000 毫秒之间")
        out["default"] = d
        for code, var in self._cmd_vars.items():
            raw = var.get().strip()
            if not raw:
                continue
            try:
                ms = int(float(raw))
            except ValueError:
                raise ValueError(f"指令 0x{code:02X} 的间隔要填整数（毫秒）") from None
            if not 0 <= ms <= 60000:
                raise ValueError(f"指令 0x{code:02X} 的间隔要在 0~60000 毫秒之间")
            out[code] = ms
        return out

    def _reset_intervals(self) -> None:
        self.var_interval_default.set(str(dk.DEFAULT_CMD_INTERVAL_MS))
        for code, var in self._cmd_vars.items():
            var.set(str(dk.cmd_interval_ms(dk.DEFAULT_CMD_INTERVALS, code)))

    # ---------------------------------------------------------------- 动作
    def _on_preset(self, _event=None) -> None:
        name = self.var_preset.get()
        preset = next((q for q in ai_bridge.PRESETS if q["name"] == name), None)
        if not preset:
            return
        if preset["base_url"]:
            self.var_url.set(preset["base_url"])
        if preset["models"]:
            self.cb_model["values"] = preset["models"]
            self.var_model.set(preset["models"][0])
        self.var_state.set(f"已选择预设「{name}」，记得填 Key 后点「验证连接」")

    def _collect(self) -> dict:
        return {"preset": self.var_preset.get(), "base_url": self.var_url.get().strip(),
                "model": self.var_model.get().strip(), "api_key": self.var_key.get().strip(),
                "models": list(self.cb_model["values"])}

    def _run(self, fn, on_done, label: str) -> None:
        """后台跑 fn，主线程轮询结果（Tk 只能在主线程动）。"""
        if self._busy:
            return
        self._busy = True
        self.btn_test.configure(state="disabled")
        self.var_state.set(label)
        holder: dict = {}

        def work():
            try:
                holder["r"] = fn()
            except Exception as exc:                      # noqa: BLE001
                holder["r"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        threading.Thread(target=work, daemon=True).start()

        def poll():
            if "r" not in holder:
                self.after(150, poll)
                return
            self._busy = False
            self.btn_test.configure(state="normal")
            on_done(holder["r"])

        self.after(150, poll)

    def fetch_models(self) -> None:
        cfg = self._collect()
        if not cfg["base_url"]:
            self.var_state.set("先填接口地址")
            return

        def done(r):
            if isinstance(r, list) and r:
                self.cb_model["values"] = r
                if self.var_model.get() not in r:
                    self.var_model.set(r[0])
                self.var_state.set(f"拉到 {len(r)} 个模型：{', '.join(r[:6])}{' …' if len(r) > 6 else ''}")
            else:
                self.var_state.set("这个服务没有 /models 接口（不影响对话），直接点「验证连接」即可")

        self._run(lambda: ai_bridge.list_models(cfg["base_url"], cfg["api_key"]), done, "正在拉取模型列表…")

    def test(self) -> None:
        cfg = self._collect()
        if not cfg["base_url"]:
            self.var_state.set("先填接口地址")
            return

        def done(r):
            models = r.get("models") or []
            if models:
                self.cb_model["values"] = models
            if r.get("ok"):
                self.var_state.set(f"✓ 连接成功（{r.get('latency_ms')} ms），模型 {r.get('model')} 可用"
                                   + (f"；服务端共 {len(models)} 个模型" if models else ""))
            else:
                self.var_state.set(f"✗ 失败：{r.get('error')}")

        self._run(lambda: ai_bridge.test_connection(cfg["base_url"], cfg["api_key"], cfg["model"]),
                  done, "正在验证连接…（最多 20 秒）")

    def save(self) -> None:
        cfg = self._collect()
        cloud_page = self._cur_page == "cloud"
        ai_incomplete = not cfg["base_url"] or not cfg["model"]
        if ai_incomplete and not cloud_page:
            messagebox.showwarning("还差一点", "接口地址和模型都要填。", parent=self)
            return
        try:
            intv = self._collect_intervals()
        except ValueError as exc:
            messagebox.showwarning("命令间隔有误", str(exc), parent=self)
            return
        try:
            self._save_cloud_page()
        except Exception as exc:                       # noqa: BLE001
            messagebox.showwarning("保存失败", f"阿里云采集设置保存失败：{exc}", parent=self)
            return
        if not ai_incomplete:
            ai_bridge.save_config(self.cfg_path, cfg)
        try:
            self._ftest_apply()
            dk.save_home_buttons(self.app_dir / "配置" / "主页快捷按钮.json", self._home_btns)
            dk.save_cmd_intervals(self.app_dir / "配置" / "命令间隔.json", intv)
            dk.save_ftest_map(self.app_dir / "配置" / "功能测试.json", self._ftest_map)
            self._cmd_intervals = intv
        except Exception as exc:                       # noqa: BLE001
            messagebox.showwarning("保存失败", f"设置已保存，但快捷按钮/命令间隔/功能测试没存上：{exc}",
                                   parent=self)
        if self.on_saved:
            self.on_saved()
        self.destroy()

    # ---------------------------------------------------------------- 程序更新
    def _log_update(self, level: str, event: str, message: str, detail="") -> None:
        try:
            self.master.log_event(level, "update", event, message, detail)
        except Exception:                         # noqa: BLE001
            pass

    def _run_update(self, fn, done, label: str) -> None:
        """后台执行检查/下载，轮询结果回界面线程。"""
        if self._update_busy:
            return
        self._update_busy = True
        self.btn_update_local.configure(state="disabled")
        self.btn_update_check.configure(state="disabled")
        self.var_update_status.set(label)
        holder: dict = {}

        def work():
            try:
                holder["r"] = fn()
            except Exception as exc:              # noqa: BLE001
                holder["r"] = {"__error__": f"{type(exc).__name__}: {exc}"}

        threading.Thread(target=work, daemon=True).start()

        def poll():
            if not self.winfo_exists():
                return
            if "r" not in holder:
                self.after(150, poll)
                return
            self._update_busy = False
            self.btn_update_local.configure(state="normal")
            self.btn_update_check.configure(state="normal")
            r = holder["r"]
            if isinstance(r, dict) and "__error__" in r:
                self.var_update_status.set("✗ " + r["__error__"])
                self._log_update("ERROR", "update.failed", r["__error__"])
            else:
                done(r)

        self.after(150, poll)

    def _start_upgrade(self, pkg: Path, note: str, confirm: bool = True) -> None:
        if confirm and not messagebox.askyesno(
                "确认更新",
                "更新只替换程序文件，数据库 / 数据 / 事件日志 / 输出 / 配置保持原位。\n"
                "确认后工作台会退出，更新完成会自动重启。\n\n继续吗？", parent=self):
            return
        try:
            upg.start_upgrade(pkg, self.app_dir, pid=os.getpid(),
                              restart=self.var_restart.get())
        except Exception as exc:                  # noqa: BLE001
            self.var_update_status.set("✗ " + str(exc))
            self._log_update("ERROR", "update.failed", str(exc))
            return
        self.var_update_status.set("已安排更新，工作台即将退出并重启…")
        self._log_update("INFO", "update.scheduled", f"已安排更新：{pkg.name}",
                         {"package": str(pkg), "app_dir": str(self.app_dir)})
        self.after(700, self.master.destroy)

    def update_local(self) -> None:
        """本地文件更新：选安装程序 .exe 或只含程序文件的 .zip。"""
        if self._update_busy:
            return
        p = filedialog.askopenfilename(
            title="选择本地更新文件",
            filetypes=[("安装程序或升级包", "*.exe *.zip"), ("全部", "*.*")],
            parent=self)
        if not p:
            return
        try:
            path = Path(p)
            if not path.exists():
                raise FileNotFoundError(p)
            if path.suffix.lower() == ".zip":
                upg.validate_zip(path)
            elif path.suffix.lower() != ".exe":
                raise ValueError("只支持 .exe 安装程序或 .zip 升级包")
            self._start_upgrade(path, f"使用本地文件 {path.name}")
        except Exception as exc:                  # noqa: BLE001
            self.var_update_status.set("✗ " + str(exc))
            self._log_update("ERROR", "update.failed", str(exc))

    def _download_and_upgrade(self, asset: dict) -> None:
        name = asset.get("name") or "upgrade.exe"
        url = asset.get("browser_download_url") or ""
        if not url:
            self.var_update_status.set("这个资产没有下载地址")
            return
        dest = self.app_dir / "升级缓存" / name
        expected = asset.get("digest") or ""

        def done(path):
            self._start_upgrade(Path(path), f"已下载 {Path(path).name}", confirm=False)

        self._run_update(
            lambda: upg.download_file(
                url, dest, expected_sha256=expected,
                progress=lambda got, total: self.after(
                    0, lambda: self.var_update_status.set(
                        f"正在下载 {name}… {got // 1024 // 1024} MB"
                        + (f" / {total // 1024 // 1024} MB" if total else "")))),
            done, f"正在下载 {name}…")

    def check_update(self) -> None:
        """检测更新：仓库已写死在 升级.py，有新版就询问后下载并进入更新。"""
        if self._update_busy:
            return

        def done(rel: dict):
            try:
                tag = rel.get("tag_name") or rel.get("name") or "?"
                notes = (rel.get("body") or "").strip()
                asset = upg.pick_asset(rel)
                if not asset:
                    msg = f"Release {tag} 没有可用的安装包（.exe/.zip）。"
                    self.var_update_status.set(msg)
                    self._log_update("WARNING", "update.no_asset", msg)
                    return
                if not upg.is_newer(tag, APP_VERSION):
                    msg = f"当前已是最新版本（远端 {tag}）。"
                    self.var_update_status.set(msg)
                    self._log_update("INFO", "update.latest", msg)
                    return
                self.var_update_status.set(f"发现新版本 {tag}：{asset.get('name', '')}")
                self._log_update("INFO", "update.available", f"发现新版本 {tag}")
                if not messagebox.askyesno(
                        "发现新版本",
                        f"发现新版本 {tag}\n\n{notes[:500]}\n\n是否立即下载并更新？",
                        parent=self):
                    return
                self._download_and_upgrade(asset)
            except Exception as exc:              # noqa: BLE001
                self.var_update_status.set("✗ " + str(exc))
                self._log_update("ERROR", "update.failed", str(exc))

        self._run_update(lambda: upg.fetch_latest_release(), done, "正在检测更新…")


class AITab(ttk.Frame):
    """AI 分析页：把库里的数据整理成分析包，交给任意大模型（也可以直接调用接口）。"""

    def __init__(self, nb, app: "App") -> None:
        super().__init__(nb, padding=(12, 10))
        self.app = app
        self.bundle: dict | None = None
        self.prompt = ""
        self._busy = False
        self._stop = False
        self._q: queue.Queue = queue.Queue()   # 子线程只往队列里放东西，界面线程自己取
        self.cfg_path = APP_DIR / "ai_config.json"
        cfg = ai_bridge.load_config(self.cfg_path)

        # ---------------- 第一行：范围
        top = tk.Frame(self, bg=CARD, highlightbackground="#E5E7EB", highlightthickness=1)
        top.pack(fill="x")
        row = tk.Frame(top, bg=CARD)
        row.pack(fill="x", padx=10, pady=8)
        tk.Label(row, text="板号", bg=CARD, fg=SUB, font=UI).pack(side="left", padx=(4, 6))
        self.var_board = tk.StringVar(value="全部")
        self.cb_board = ttk.Combobox(row, textvariable=self.var_board, width=12, state="readonly")
        self.cb_board.pack(side="left")

        tk.Label(row, text="起", bg=CARD, fg=SUB, font=UI).pack(side="left", padx=(12, 4))
        self.var_from = tk.StringVar(value=f"{dt.datetime.now() - dt.timedelta(hours=24):%Y-%m-%d %H:%M}")
        ttk.Entry(row, textvariable=self.var_from, width=17).pack(side="left")
        tk.Label(row, text="止", bg=CARD, fg=SUB, font=UI).pack(side="left", padx=(8, 4))
        self.var_to = tk.StringVar(value=f"{dt.datetime.now():%Y-%m-%d %H:%M}")
        ttk.Entry(row, textvariable=self.var_to, width=17).pack(side="left")

        tk.Label(row, text="降采样", bg=CARD, fg=SUB, font=UI).pack(side="left", padx=(12, 4))
        self.var_min = tk.StringVar(value="10")
        ttk.Spinbox(row, from_=1, to=240, increment=5, width=5,
                    textvariable=self.var_min).pack(side="left")
        tk.Label(row, text="分钟", bg=CARD, fg=SUB, font=UI).pack(side="left", padx=(3, 10))

        ttk.Button(row, text="生成分析包", command=self.make_bundle).pack(side="left", padx=(4, 4))
        ttk.Button(row, text="复制提示词", command=self.copy_prompt).pack(side="left", padx=(0, 4))
        ttk.Button(row, text="导出 .md/.csv", command=self.export_bundle).pack(side="left")

        self.var_hint = tk.StringVar(value="先选板号和时间范围，再点「生成分析包」")

        # ---------------- 中间：摘要 / 回答
        mid = tk.PanedWindow(self, orient="horizontal", sashwidth=8, bg=BG,
                             sashrelief="flat", bd=0)
        mid.pack(fill="both", expand=True, pady=(8, 6))

        left = tk.Frame(mid, bg=CARD, highlightbackground="#E5E7EB", highlightthickness=1)
        lh = tk.Frame(left, bg=CARD)
        lh.pack(fill="x", padx=10, pady=(8, 2))
        tk.Label(lh, text="数据摘要（会一起发给 AI）", bg=CARD, fg=INK,
                 font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
        tk.Label(lh, textvariable=self.var_hint, bg=CARD, fg=SUB,
                 font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(10, 0))
        self.txt_summary = tk.Text(left, wrap="none", bg="#FBFCFE", fg=INK,
                                   font=("Consolas", 9), relief="flat", padx=8, pady=6)
        sb1 = ttk.Scrollbar(left, orient="vertical", command=self.txt_summary.yview)
        sb1x = ttk.Scrollbar(left, orient="horizontal", command=self.txt_summary.xview)
        self.txt_summary.configure(yscrollcommand=sb1.set, xscrollcommand=sb1x.set,
                                   state="disabled")
        sb1.pack(side="right", fill="y")
        sb1x.pack(side="bottom", fill="x", padx=(8, 0))
        self.txt_summary.pack(fill="both", expand=True, padx=(8, 0), pady=(0, 4))
        mid.add(left, minsize=320)

        right = tk.Frame(mid, bg=CARD, highlightbackground="#E5E7EB", highlightthickness=1)
        head = tk.Frame(right, bg=CARD)
        head.pack(fill="x", padx=10, pady=(8, 2))
        tk.Label(head, text="AI 分析结果", bg=CARD, fg=INK,
                 font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
        self.var_state = tk.StringVar(value="")
        tk.Label(head, textvariable=self.var_state, bg=CARD, fg="#0B5FA5",
                 font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(10, 0))
        self.txt_answer = tk.Text(right, wrap="word", bg="#FFFFFF", fg=INK,
                                  font=("Microsoft YaHei UI", 10), relief="flat", padx=10, pady=8)
        sb2 = ttk.Scrollbar(right, orient="vertical", command=self.txt_answer.yview)
        self.txt_answer.configure(yscrollcommand=sb2.set)
        sb2.pack(side="right", fill="y")
        self.txt_answer.pack(fill="both", expand=True, padx=(8, 0), pady=(0, 8))
        self.txt_answer.insert(
            "1.0",
            "（这里显示 AI 的回答）\n\n"
            "两种用法：\n"
            "1) 有 API Key：点右上角「⚙ 设置」→ 选服务预设 → 选模型 → 填 Key → "
            "「验证连接」通过后保存；回来点「调用 AI 分析」，回答会流式出现在这里；\n"
            "2) 没有 Key：点「复制提示词」，粘到任意 AI 对话框（网页版也行），效果一样。\n\n"
            "提示词里已经包含：数据摘要（统计表 + 频率温度拟合）+ 降采样后的时序 CSV "
            "+ 我最关心的 5 个问题。")
        mid.add(right, minsize=320)

        # ---------------- 底部：模型信息 + 动作（地址/Key 在右上角「⚙ 设置」里）
        api = tk.Frame(self, bg=CARD, highlightbackground="#E5E7EB", highlightthickness=1)
        api.pack(fill="x")
        r2 = tk.Frame(api, bg=CARD)
        r2.pack(fill="x", padx=10, pady=8)
        ttk.Button(r2, text="调用 AI 分析", command=self.call_ai).pack(side="left", padx=(4, 4))
        ttk.Button(r2, text="停止", command=self.stop_ai).pack(side="left")
        self.var_api = tk.StringVar(value="")
        tk.Label(r2, textvariable=self.var_api, bg=CARD, fg=SUB,
                 font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(14, 0))
        tk.Label(r2, text="（Key 只存在本机 ai_config.json；不填 Key 也能先导出 .md 粘到任意 AI）",
                 bg=CARD, fg=SUB, font=("Microsoft YaHei UI", 8)).pack(side="right")
        self.after(120, self._pump)
        self.reload_cfg()

    # ------------------------------------------------------------ 数据
    def _db(self):
        return db.connect(str(_project_db()))

    def refresh(self) -> None:
        """切到本页时刷新板号下拉。"""
        try:
            conn = self._db()
            try:
                names = db.boards(conn)["主板号"].tolist()
            finally:
                conn.close()
            self.cb_board["values"] = ["全部"] + names
            if self.var_board.get() not in (["全部"] + names):
                self.var_board.set("全部")
        except Exception as exc:
            self.var_hint.set(f"读库失败：{exc}")

    def _args(self):
        board = self.var_board.get().strip()
        board = None if board in ("", "全部") else board
        t0 = self.var_from.get().strip()
        t1 = self.var_to.get().strip()
        t0 = f"{t0}:00" if len(t0) == 16 else t0
        t1 = f"{t1}:59.999" if len(t1) == 16 else t1
        try:
            minutes = max(1, int(self.var_min.get()))
        except ValueError:
            minutes = 10
        return board, t0, t1, minutes

    def make_bundle(self) -> None:
        if self._busy:
            return
        board, t0, t1, minutes = self._args()
        self.var_hint.set("正在整理数据…")
        self.app.say("正在生成 AI 分析包…")

        def work():
            try:
                conn = self._db()
                try:
                    bundle = ai_bridge.build_bundle(conn, board, t0, t1, minutes)
                finally:
                    conn.close()
                self._q.put(("bundle", bundle))
            except Exception as exc:
                self._q.put(("error", str(exc)))

        threading.Thread(target=work, daemon=True).start()

    def _show_bundle(self, bundle: dict) -> None:
        self.bundle = bundle
        self.prompt = ai_bridge.build_prompt(bundle)
        meta = bundle["meta"]
        self.txt_summary.configure(state="normal")
        self.txt_summary.delete("1.0", "end")
        self.txt_summary.insert("1.0", bundle["summary"])
        self.txt_summary.configure(state="disabled")
        self.var_hint.set(f"已就绪：{meta['rows']:,} 条 → 降采样 {meta['resampled']} 行"
                          f"（{meta['minutes']} 分钟），提示词 {len(self.prompt):,} 字符")
        self.app.say("分析包已生成")

    def copy_prompt(self) -> None:
        if not self.prompt:
            self.make_bundle()
            return
        self.clipboard_clear()
        self.clipboard_append(self.prompt)
        self.var_hint.set("提示词已复制，粘到任意 AI 对话框即可")

    def export_bundle(self) -> None:
        if not self.bundle:
            self.make_bundle()
            return
        try:
            md, csv_path = ai_bridge.export_bundle(self.bundle, APP_DIR / "输出", self.prompt)
        except Exception as exc:
            messagebox.showwarning("导出失败", str(exc))
            return
        self.var_hint.set(f"已导出：{md.name} / {csv_path.name}")
        messagebox.showinfo("已导出", f"提示词/摘要：{md}\n降采样数据：{csv_path}")

    # ------------------------------------------------------------ 接口
    def reload_cfg(self) -> None:
        """从 ai_config.json 重新读接口参数（右上角设置改完会调这个）。"""
        self.cfg = ai_bridge.load_config(self.cfg_path)
        base = self.cfg.get("base_url") or "https://api.deepseek.com/v1"
        model = self.cfg.get("model") or "deepseek-chat"
        has_key = "已填 Key" if self.cfg.get("api_key") else "未填 Key"
        self.var_api.set(f"当前模型：{model}    接口：{base}    {has_key}")

    def stop_ai(self) -> None:
        self._stop = True
        self.var_state.set("已请求停止（当前请求结束后生效）")

    def call_ai(self) -> None:
        if self._busy:
            return
        if not self.bundle:
            messagebox.showinfo("提示", "先点「生成分析包」。")
            return
        url = (self.cfg.get("base_url") or "").strip()
        model = (self.cfg.get("model") or "").strip()
        key = (self.cfg.get("api_key") or "").strip()
        if not url or not model:
            messagebox.showwarning("缺少设置",
                                   "还没配接口地址/模型。点右上角「⚙ 设置」填好并「验证连接」。")
            return
        self._busy = True
        self._stop = False
        self.var_state.set("请求中…")
        self.txt_answer.delete("1.0", "end")
        prompt = self.prompt
        self.app.log_event("INFO", "ai", "ai.call_started",
                           f"开始调用 AI 接口（模型 {model}）",
                           {"base_url": url, "model": model, "prompt_chars": len(prompt)})

        def work():
            try:
                ai_bridge.ask_ai(
                    url, key, model, ai_bridge.SYSTEM_PROMPT, prompt,
                    on_chunk=lambda piece: self._q.put(("chunk", piece)))
                self.app.log_event("INFO", "ai", "ai.call_done",
                                   f"AI 接口调用完成（模型 {model}）")
                self._q.put(("done", ""))
            except Exception as exc:
                self.app.log_event("ERROR", "ai", "ai.call_failed",
                                   f"AI 接口调用失败：{type(exc).__name__}: {exc}",
                                   {"base_url": url, "model": model})
                self._q.put(("fail", f"{type(exc).__name__}: {exc}"))
            finally:
                self._busy = False

        threading.Thread(target=work, daemon=True).start()

    def _append(self, piece: str) -> None:
        self.txt_answer.insert("end", piece)
        self.txt_answer.see("end")

    def _pump(self) -> None:
        """界面线程定时取子线程的结果（Tk 变量只能在主线程动）。"""
        try:
            while True:
                kind, payload = self._q.get_nowait()
                if kind == "chunk":
                    self._append(payload)
                elif kind == "bundle":
                    self._show_bundle(payload)
                elif kind == "error":
                    self.var_hint.set(f"失败：{payload}")
                    self.app.say("生成分析包失败")
                elif kind == "done":
                    self.var_state.set("完成")
                elif kind == "fail":
                    self.var_state.set("失败")
                    self._append(f"\n\n[请求失败] {payload}\n")
                    self.app.say("AI 接口调用失败")
        except queue.Empty:
            pass
        except Exception:
            pass
        if self.winfo_exists():
            self.after(120, self._pump)


class DebugConsole(tk.Toplevel):
    """串口调试台：快捷指令 / 自动应答 / 文本标记 / 变量（逻辑都在 MonitorTab 里）。"""

    def __init__(self, tab: "MonitorTab"):
        super().__init__(tab)
        self.tab = tab
        self.title(f"串口调试台 —— {APP_NAME}")
        self.configure(bg=BG)
        self.geometry("940x640")
        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=10, pady=10)
        self.nb = nb
        self.dev_path = APP_DIR / "配置" / "常用设备.json"
        self.devices: list[dict] = dk.load_devices(self.dev_path)
        self._build_snip(nb)
        self._build_rules(nb)
        self._build_marks(nb)
        self._build_vars(nb)
        self._build_cmd(nb)
        self._reload_devices()
        self.protocol("WM_DELETE_WINDOW", self._close)

    # ------------------------------------------------ 快捷指令
    def _build_snip(self, nb) -> None:
        f = ttk.Frame(nb, padding=8)
        nb.add(f, text=" 快捷指令 ")
        left = tk.Frame(f, bg=CARD)
        left.pack(side="left", fill="y")
        self.lb_snip = tk.Listbox(left, width=26, height=16, font=UI,
                                  activestyle="none", exportselection=False)
        self.lb_snip.pack(side="left", fill="y")
        sb = ttk.Scrollbar(left, orient="vertical", command=self.lb_snip.yview)
        sb.pack(side="left", fill="y")
        self.lb_snip.configure(yscrollcommand=sb.set)
        self.lb_snip.bind("<<ListboxSelect>>", lambda _e: self._pick_snip())

        right = tk.Frame(f, bg=CARD)
        right.pack(side="left", fill="both", expand=True, padx=(12, 0))

        dev_row = tk.Frame(right, bg=CARD)
        dev_row.pack(fill="x", pady=(0, 8))
        tk.Label(dev_row, text="常用设备", bg=CARD, fg=SUB, font=UI).pack(side="left")
        self.v_dev_pick = tk.StringVar()
        self.cb_dev = ttk.Combobox(dev_row, textvariable=self.v_dev_pick,
                                   state="readonly", width=30)
        self.cb_dev.pack(side="left", padx=(6, 6))
        self.cb_dev.bind("<<ComboboxSelected>>", lambda _e: self._dev_apply())
        ttk.Button(dev_row, text="套用", width=6,
                   command=self._dev_apply).pack(side="left", padx=2)
        ttk.Button(dev_row, text="保存当前", width=9,
                   command=self._dev_save).pack(side="left", padx=2)
        ttk.Button(dev_row, text="删除", width=6,
                   command=self._dev_del).pack(side="left", padx=2)
        self.v_dev_hint = tk.StringVar(value="存下常用的 通讯号 + 主板号，换设备时点一下就切过去")
        tk.Label(right, textvariable=self.v_dev_hint, bg=CARD, fg=SUB, font=("Microsoft YaHei UI", 8)
                 ).pack(anchor="w", pady=(0, 6))

        tk.Label(right, text="名称", bg=CARD, fg=SUB, font=UI).pack(anchor="w")
        self.v_snip_name = tk.StringVar()
        ttk.Entry(right, textvariable=self.v_snip_name).pack(fill="x", pady=(2, 8))
        tk.Label(right, text="发送内容（HEX，可用 ${mod} ${bid} ${f1} 等变量）",
                 bg=CARD, fg=SUB, font=UI).pack(anchor="w")
        self.t_snip_hex = tk.Text(right, height=4, font=("Consolas", 10), wrap="word")
        self.t_snip_hex.pack(fill="x", pady=(2, 8))
        self.t_snip_hex.bind("<Control-Return>", lambda _e: (self._send_snip(), "break")[1])
        row = tk.Frame(right, bg=CARD)
        row.pack(fill="x")
        for text, cmd in (("发送", self._send_snip), ("新增", self._add_snip),
                          ("保存", self._save_snip), ("删除", self._del_snip)):
            ttk.Button(row, text=text, width=8, command=cmd).pack(side="left", padx=(0, 6))
        link = tk.Frame(right, bg=CARD)
        link.pack(fill="x", pady=(10, 0))
        tk.Label(link, text="循环发送：每", bg=CARD, fg=SUB, font=UI).pack(side="left")
        self.v_loop_ms = tk.StringVar(value="1000")
        ttk.Entry(link, textvariable=self.v_loop_ms, width=7).pack(side="left", padx=4)
        tk.Label(link, text="ms 一次，共", bg=CARD, fg=SUB, font=UI).pack(side="left")
        self.v_loop_n = tk.StringVar(value="10")
        ttk.Entry(link, textvariable=self.v_loop_n, width=6).pack(side="left", padx=4)
        tk.Label(link, text="次（0=一直发）", bg=CARD, fg=SUB, font=UI).pack(side="left")
        ttk.Button(link, text="开始", width=6, command=self._start_loop).pack(side="left", padx=6)
        ttk.Button(link, text="停止", width=6, command=self._stop_loop).pack(side="left")
        tk.Label(right, text="提示：${mod} 通讯号、${bid} 主板号、${f1}~${f4} 频率、"
                             "${t1}~${t4} 温度、${dev} 设备名称",
                 bg=CARD, fg=SUB, font=("Microsoft YaHei UI", 8),
                 wraplength=520, justify="left").pack(anchor="w", pady=(10, 0))
        self._reload_snip()
        if self.tab.snippets:                 # 默认选第一条，省得用户面对空表单
            self.lb_snip.selection_set(0)
            self._pick_snip()

    def _reload_snip(self) -> None:
        self.lb_snip.delete(0, "end")
        for item in self.tab.snippets:
            self.lb_snip.insert("end", item.get("name", "(未命名)"))

    # ---------- 常用设备（通讯号 + 主板号 存下来，一键套用）
    def _reload_devices(self) -> None:
        self.cb_dev["values"] = [dk.device_label(d) for d in self.devices]
        if self.devices and not self.v_dev_pick.get():
            self.v_dev_pick.set(dk.device_label(self.devices[0]))

    def _dev_index(self) -> int | None:
        pick = self.v_dev_pick.get()
        for i, d in enumerate(self.devices):
            if dk.device_label(d) == pick:
                return i
        return None

    def _dev_save(self) -> None:
        raw = self.tab.board_bytes()
        if not raw:
            messagebox.showinfo("常用设备", "主板号还是空的，先在上面填设备编码。", parent=self)
            return
        full = (bytes(raw) + b"\x00" * 7)[:7].hex().upper()
        mod = self.tab.module_bytes().hex(" ").upper()
        dev = f"{full[-4:-2]}{full[-2:]}"
        default = self.tab.var_name.get() or dev
        name = simpledialog.askstring("保存常用设备", "给这台设备起个名字（比如：裂缝-北墙）：",
                                      initialvalue=default, parent=self)
        if not name:
            return
        item = {"name": name.strip(), "module": mod, "board": full, "dev": dev}
        for i, d in enumerate(self.devices):
            if d.get("board") == full and d.get("module") == mod:
                self.devices[i] = item
                break
        else:
            self.devices.append(item)
        dk.save_devices(self.dev_path, self.devices)
        self.v_dev_pick.set(dk.device_label(item))
        self._reload_devices()
        self.v_dev_hint.set(f"已保存：{name.strip()}（{dev} / {mod}）")

    def _dev_apply(self) -> None:
        i = self._dev_index()
        if i is None:
            return
        d = self.devices[i]
        board = bytes.fromhex(d.get("board", ""))
        self.tab.var_code.set("".join(f"{b:02X}" for b in board))
        self.tab.var_module.set(d.get("module", "") or "")
        self.tab._fill_module()
        self._cmd_type_changed()
        self.v_dev_hint.set(f"已套用：{d.get('name','')}　通讯号 {self.tab.var_module.get()}　"
                            f"主板号 {self.tab.var_board.get()}")

    def _dev_del(self) -> None:
        i = self._dev_index()
        if i is None:
            return
        d = self.devices.pop(i)
        dk.save_devices(self.dev_path, self.devices)
        self.v_dev_pick.set(dk.device_label(self.devices[0]) if self.devices else "")
        self._reload_devices()
        self.v_dev_hint.set(f"已删除：{d.get('name','')}")

    def _pick_snip(self) -> None:
        sel = self.lb_snip.curselection()
        if not sel:
            return
        item = self.tab.snippets[sel[0]]
        self.v_snip_name.set(item.get("name", ""))
        self.t_snip_hex.delete("1.0", "end")
        self.t_snip_hex.insert("1.0", item.get("hex", ""))

    def _form_snip(self) -> dict:
        return {"name": self.v_snip_name.get().strip() or "未命名",
                "hex": self.t_snip_hex.get("1.0", "end-1c").strip()}

    def _send_snip(self) -> None:
        item = self._form_snip()
        try:
            ok = self.tab.send_now(self.tab._parse_send(
                dk.apply_vars(item["hex"], self.tab.ctx_now())))
        except ValueError as exc:
            messagebox.showwarning("内容有误", str(exc), parent=self)
            return
        if ok:
            self.tab.log("info", f"快捷指令「{item['name']}」已发送")

    def _add_snip(self) -> None:
        self.tab.snippets.append(self._form_snip())
        self.tab.save_debug_cfg()
        self._reload_snip()
        self.lb_snip.selection_clear(0, "end")
        self.lb_snip.selection_set("end")

    def _save_snip(self) -> None:
        sel = self.lb_snip.curselection()
        if not sel:
            self._add_snip()
            return
        self.tab.snippets[sel[0]] = self._form_snip()
        self.tab.save_debug_cfg()
        self._reload_snip()

    def _del_snip(self) -> None:
        sel = self.lb_snip.curselection()
        if not sel:
            return
        self.tab.snippets.pop(sel[0])
        self.tab.save_debug_cfg()
        self._reload_snip()

    def _start_loop(self) -> None:
        sel = self.lb_snip.curselection()
        if not sel:
            messagebox.showinfo("循环发送", "先在左边选一条指令", parent=self)
            return
        item = self.tab.snippets[sel[0]]
        try:
            payload = self.tab._parse_send(dk.apply_vars(item["hex"], self.tab.ctx_now()))
        except ValueError as exc:
            messagebox.showwarning("内容有误", str(exc), parent=self)
            return
        try:
            ms = max(50, int(self.v_loop_ms.get()))
            total = max(0, int(self.v_loop_n.get()))
        except ValueError:
            messagebox.showwarning("参数不对", "间隔/次数要是整数", parent=self)
            return
        self._stop_loop()
        self._loop = {"payload": payload, "ms": ms, "left": total}
        self.tab.log("info", f"循环发送「{item['name']}」：{payload.hex(' ').upper()}"
                             f" 每 {ms} ms，共 {total or '∞'} 次")
        self._loop_tick()

    def _loop_tick(self) -> None:
        loop = getattr(self, "_loop", None)
        if not loop:
            return
        if self.tab.worker and self.tab.worker.is_alive():
            self.tab.send_now(loop["payload"])
        if loop["left"]:
            loop["left"] -= 1
            if loop["left"] == 0:
                self.tab.log("info", "循环发送完成")
                self._loop = None
                return
        self._loop_job = self.after(loop["ms"], self._loop_tick)

    def _stop_loop(self) -> None:
        job = getattr(self, "_loop_job", None)
        if job:
            try:
                self.after_cancel(job)
            except Exception:
                pass
        self._loop_job = None
        self._loop = None

    # ------------------------------------------------ 自动应答
    def _build_rules(self, nb) -> None:
        f = ttk.Frame(nb, padding=8)
        nb.add(f, text=" 自动应答 ")
        tk.Label(f, text="收到数据 → 匹配规则 → 自动回发（按顺序匹配，每条带 1 秒冷却）",
                 bg=BG, fg=SUB, font=UI).pack(anchor="w")
        cols = ("on", "name", "kind", "match", "reply")
        self.tv_rule = ttk.Treeview(f, columns=cols, show="headings", height=8)
        for c, t, w in zip(cols, ("启用", "名称", "匹配方式", "匹配内容", "回发内容"),
                           (50, 140, 90, 300, 220)):
            self.tv_rule.heading(c, text=t)
            self.tv_rule.column(c, width=w, anchor="w")
        self.tv_rule.pack(fill="both", expand=True, pady=(6, 8))
        self.tv_rule.bind("<<TreeviewSelect>>", lambda _e: self._pick_rule())

        form = tk.Frame(f, bg=BG)
        form.pack(fill="x")
        tk.Label(form, text="名称", bg=BG, fg=SUB, font=UI).grid(row=0, column=0, sticky="w")
        self.v_r_name = tk.StringVar()
        ttk.Entry(form, textvariable=self.v_r_name, width=18).grid(row=0, column=1, padx=(4, 12))
        tk.Label(form, text="匹配方式", bg=BG, fg=SUB, font=UI).grid(row=0, column=2, sticky="w")
        self.v_r_kind = tk.StringVar(value="包含")
        ttk.Combobox(form, textvariable=self.v_r_kind, values=["前缀", "包含", "正则"],
                     width=8, state="readonly").grid(row=0, column=3, padx=(4, 12))
        tk.Label(form, text="匹配内容（HEX）", bg=BG, fg=SUB, font=UI
                 ).grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.v_r_match = tk.StringVar()
        ttk.Entry(form, textvariable=self.v_r_match, width=52,
                  font=("Consolas", 9)).grid(row=1, column=1, columnspan=3,
                                             sticky="w", padx=(4, 0), pady=(6, 0))
        tk.Label(form, text="回发内容（HEX，可用变量）", bg=BG, fg=SUB, font=UI
                 ).grid(row=2, column=0, sticky="w", pady=(6, 0))
        self.v_r_reply = tk.StringVar()
        ttk.Entry(form, textvariable=self.v_r_reply, width=52,
                  font=("Consolas", 9)).grid(row=2, column=1, columnspan=3,
                                             sticky="w", padx=(4, 0), pady=(6, 0))
        btns = tk.Frame(f, bg=BG)
        btns.pack(fill="x", pady=(8, 0))
        for text, cmd in (("添加", self._add_rule), ("保存", self._save_rule),
                          ("删除", self._del_rule), ("启用/停用", self._toggle_rule)):
            ttk.Button(btns, text=text, width=10, command=cmd).pack(side="left", padx=(0, 6))
        self._reload_rules()

    def _reload_rules(self) -> None:
        self.tv_rule.delete(*self.tv_rule.get_children())
        for r in self.tab.rules:
            kind_cn = {"prefix": "前缀", "contains": "包含", "regex": "正则"}.get(
                r.get("match_type", "contains"), "包含")
            self.tv_rule.insert("", "end", values=(
                "✓" if r.get("enabled", True) else "",
                r.get("name", ""), kind_cn,
                r.get("match", ""), r.get("reply", "")))

    def _pick_rule(self) -> None:
        sel = self.tv_rule.selection()
        if not sel:
            return
        idx = self.tv_rule.index(sel[0])
        r = self.tab.rules[idx]
        self.v_r_name.set(r.get("name", ""))
        self.v_r_kind.set({"prefix": "前缀", "contains": "包含", "regex": "正则"}
                          .get(r.get("match_type", "contains"), "包含"))
        self.v_r_match.set(r.get("match", ""))
        self.v_r_reply.set(r.get("reply", ""))

    def _form_rule(self) -> dict:
        kind = {"前缀": "prefix", "包含": "contains", "正则": "regex"}[self.v_r_kind.get()]
        return {"enabled": True, "name": self.v_r_name.get().strip() or "未命名",
                "match_type": kind, "is_hex": True,
                "match": self.v_r_match.get().strip(),
                "reply": self.v_r_reply.get().strip()}

    def _add_rule(self) -> None:
        self.tab.rules.append(self._form_rule())
        self.tab.save_debug_cfg()
        self._reload_rules()

    def _save_rule(self) -> None:
        sel = self.tv_rule.selection()
        if not sel:
            self._add_rule()
            return
        idx = self.tv_rule.index(sel[0])
        old = self.tab.rules[idx]
        new = self._form_rule()
        new["enabled"] = old.get("enabled", True)
        self.tab.rules[idx] = new
        self.tab.save_debug_cfg()
        self._reload_rules()

    def _del_rule(self) -> None:
        sel = self.tv_rule.selection()
        if not sel:
            return
        self.tab.rules.pop(self.tv_rule.index(sel[0]))
        self.tab.save_debug_cfg()
        self._reload_rules()

    def _toggle_rule(self) -> None:
        sel = self.tv_rule.selection()
        if not sel:
            return
        idx = self.tv_rule.index(sel[0])
        self.tab.rules[idx]["enabled"] = not self.tab.rules[idx].get("enabled", True)
        self.tab.save_debug_cfg()
        self._reload_rules()

    # ------------------------------------------------ 文本标记
    def _build_marks(self, nb) -> None:
        f = ttk.Frame(nb, padding=8)
        nb.add(f, text=" 文本标记 ")
        tk.Label(f, text="日志里出现这些关键字就整行变色（从上往下先命中先用）",
                 bg=BG, fg=SUB, font=UI).pack(anchor="w")
        self.tv_mark = ttk.Treeview(f, columns=("word", "color", "desc"),
                                    show="headings", height=10)
        for c, t, w in zip(("word", "color", "desc"),
                           ("关键字", "颜色", "说明"), (260, 110, 260)):
            self.tv_mark.heading(c, text=t)
            self.tv_mark.column(c, width=w, anchor="w")
        self.tv_mark.pack(fill="both", expand=True, pady=(6, 8))
        self.tv_mark.bind("<<TreeviewSelect>>", lambda _e: self._pick_mark())
        form = tk.Frame(f, bg=BG)
        form.pack(fill="x")
        self.v_m_word = tk.StringVar()
        self.v_m_color = tk.StringVar(value="#B45309")
        self.v_m_desc = tk.StringVar()
        tk.Label(form, text="关键字", bg=BG, fg=SUB, font=UI).pack(side="left")
        ttk.Entry(form, textvariable=self.v_m_word, width=18).pack(side="left", padx=(4, 10))
        tk.Label(form, text="说明", bg=BG, fg=SUB, font=UI).pack(side="left")
        ttk.Entry(form, textvariable=self.v_m_desc, width=14).pack(side="left", padx=(4, 10))
        self.lbl_color = tk.Label(form, text="  ", bg=self.v_m_color.get(), width=3)
        self.lbl_color.pack(side="left", padx=(0, 6))
        ttk.Button(form, text="选色", width=6, command=self._pick_color).pack(side="left")
        ttk.Button(form, text="添加", width=6, command=self._add_mark).pack(side="left", padx=(8, 4))
        ttk.Button(form, text="删除", width=6, command=self._del_mark).pack(side="left")
        self._reload_marks()

    def _reload_marks(self) -> None:
        self.tv_mark.delete(*self.tv_mark.get_children())
        for m in self.tab.marks:
            self.tv_mark.insert("", "end", values=(m.get("word", ""),
                                                   m.get("color", ""), m.get("desc", "")))

    def _pick_mark(self) -> None:
        sel = self.tv_mark.selection()
        if not sel:
            return
        m = self.tab.marks[self.tv_mark.index(sel[0])]
        self.v_m_word.set(m.get("word", ""))
        self.v_m_desc.set(m.get("desc", ""))
        self.v_m_color.set(m.get("color", "#B45309"))
        self.lbl_color.configure(bg=self.v_m_color.get())

    def _pick_color(self) -> None:
        from tkinter import colorchooser
        rgb, _ = colorchooser.askcolor(color=self.v_m_color.get(), parent=self)
        if rgb:
            hexv = "#%02X%02X%02X" % tuple(int(x) for x in rgb)
            self.v_m_color.set(hexv)
            self.lbl_color.configure(bg=hexv)

    def _add_mark(self) -> None:
        word = self.v_m_word.get().strip()
        if not word:
            return
        self.tab.marks.append({"word": word, "color": self.v_m_color.get(),
                               "desc": self.v_m_desc.get().strip() or "标记"})
        self.tab.save_debug_cfg()
        self._reload_marks()

    def _del_mark(self) -> None:
        sel = self.tv_mark.selection()
        if not sel:
            return
        self.tab.marks.pop(self.tv_mark.index(sel[0]))
        self.tab.save_debug_cfg()
        self._reload_marks()

    # ------------------------------------------------ 变量
    def _build_vars(self, nb) -> None:
        f = ttk.Frame(nb, padding=8)
        nb.add(f, text=" 变量 ")
        tk.Label(f, text="这些值可以在「发送内容 / 回发内容」里用 ${名字} 引用：",
                 bg=BG, fg=SUB, font=UI).pack(anchor="w")
        self.tv_var = ttk.Treeview(f, columns=("k", "v"), show="headings", height=12)
        self.tv_var.heading("k", text="变量")
        self.tv_var.heading("v", text="当前值")
        self.tv_var.column("k", width=120)
        self.tv_var.column("v", width=420, anchor="w")
        self.tv_var.pack(fill="both", expand=True, pady=(6, 8))
        ttk.Button(f, text="刷新", width=8, command=self._reload_vars).pack(anchor="w")
        self._reload_vars()

    def _reload_vars(self) -> None:
        ctx = self.tab.ctx_now()
        self.tv_var.delete(*self.tv_var.get_children())
        for k, v in sorted(ctx.items()):
            self.tv_var.insert("", "end", values=(f"${{{k}}}", v))

    # ------------------------------------------------ 指令 / 解析
    def _build_cmd(self, nb) -> None:
        f = ttk.Frame(nb, padding=8)
        nb.add(f, text=" 指令 / 解析 ")

        top = tk.Frame(f, bg=BG)
        top.pack(fill="x")
        tk.Label(top, text="传感器类型", bg=BG, fg=SUB, font=UI).pack(side="left")
        self.v_type = tk.StringVar(value="自动识别")
        types = ep.sensor_choices()
        tcb = ttk.Combobox(top, textvariable=self.v_type, values=types,
                           state="readonly", width=14)
        tcb.pack(side="left", padx=(6, 10))
        tcb.bind("<<ComboboxSelected>>", lambda _e: self._cmd_type_changed())
        self.v_cmd_type = tk.StringVar(value="—")
        tk.Label(top, textvariable=self.v_cmd_type, bg=BG, fg=INK,
                 font=("Microsoft YaHei UI", 9, "bold")).pack(side="left", padx=(0, 16))
        tk.Label(top, text="指令", bg=BG, fg=SUB, font=UI).pack(side="left")
        self.v_broadcast = tk.BooleanVar(value=False)
        choices = self._cmd_choices()
        self.v_cmd = tk.StringVar(value=choices[4] if len(choices) > 4 else (choices[0] if choices else ""))
        self.cb_cmd = ttk.Combobox(top, textvariable=self.v_cmd, values=choices,
                                   state="readonly", width=22)
        self.cb_cmd.pack(side="left", padx=(6, 16))
        self.cb_cmd.bind("<<ComboboxSelected>>", lambda _e: self._on_cmd_pick())
        tk.Label(top, text="参数(HEX)", bg=BG, fg=SUB, font=UI).pack(side="left")
        self.v_cmd_param = tk.StringVar()
        self.ent_cmd_param = ttk.Entry(top, textvariable=self.v_cmd_param, width=18)
        self.ent_cmd_param.pack(side="left", padx=6)
        self.ent_cmd_param.bind("<Return>", lambda _e: self._cmd_send())
        self.ent_cmd_param.bind("<KeyRelease>", lambda _e: self._cmd_build(live=True))
        ttk.Button(top, text="生成帧", width=8, command=self._cmd_build).pack(side="left", padx=3)
        ttk.Button(top, text="发送", width=6, command=self._cmd_send).pack(side="left", padx=3)

        bcrow = tk.Frame(f, bg=BG)
        bcrow.pack(fill="x", pady=(6, 0))
        tk.Checkbutton(bcrow, text="广播", variable=self.v_broadcast,
                       bg=BG, fg="#B45309", activebackground=BG,
                       selectcolor=BG, font=UI,
                       command=self._cmd_broadcast_changed).pack(side="left")
        tk.Label(bcrow, text="ID=FFFFFFFFFFFFFF，RFM=FFFFCH；只列出支持广播的指令",
                 bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8)).pack(
                     side="left", padx=(8, 0))

        tk.Label(f, text="帧预览（HEX）", bg=BG, fg=SUB, font=UI).pack(anchor="w", pady=(10, 0))
        self.v_cmd_frame = tk.StringVar()
        ttk.Entry(f, textvariable=self.v_cmd_frame, state="readonly",
                  font=("Consolas", 10)).pack(fill="x", pady=(2, 6))

        self.quick_frame = tk.Frame(f, bg=BG)
        self.quick_frame.pack(fill="x", pady=(0, 8))
        self._rebuild_quick(None)

        tk.Label(f, text="解析结果（把收到的数据按上面类型解出来；也可直接粘 HEX 再解析）",
                 bg=BG, fg=SUB, font=UI).pack(anchor="w", pady=(4, 0))
        box = tk.Frame(f, bg=BG)
        box.pack(fill="both", expand=True, pady=(2, 6))
        self.t_parse = tk.Text(box, height=9, font=("Consolas", 10), wrap="word",
                               bg="#111827", fg="#E5E7EB", insertbackground="#E5E7EB")
        self.t_parse.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(box, orient="vertical", command=self.t_parse.yview)
        sb.pack(side="right", fill="y")
        self.t_parse.configure(yscrollcommand=sb.set, state="disabled")

        row = tk.Frame(f, bg=BG)
        row.pack(fill="x")
        ttk.Button(row, text="解析最近一帧 RX", width=18,
                   command=self._parse_last_rx).pack(side="left")
        ttk.Button(row, text="解析上面的帧预览", width=18,
                   command=self._cmd_parse_preview).pack(side="left", padx=6)
        self.v_cmd_hint = tk.StringVar(value="")
        tk.Label(row, textvariable=self.v_cmd_hint, bg=BG, fg=SUB, wraplength=520,
                 justify="left", font=("Microsoft YaHei UI", 8)).pack(side="left", padx=8)
        self._on_cmd_pick()

    def _type_code(self) -> int | None:
        """当前生效的传感器类型：下拉选了具体类型就用它，否则按板号首字节自动识别；
        都确定不了就返回 None（不再硬编码 04）。"""
        pick = self.v_type.get()
        if pick and pick != "自动识别":
            code = ep.type_code_of_label(pick)
            if code is not None:
                return code
        try:
            raw = self.tab.board_bytes()
        except Exception:                       # noqa: BLE001
            return None
        return raw[0] if len(raw) >= 7 else None

    def _cmd_type_changed(self) -> None:
        code = self._type_code()
        if code is None:
            self.v_cmd_type.set("未指定类型（选类型或填完整板号）")
        else:
            name = ep.TYPE_NAMES.get(code, f"未知(0x{code:02X})")
            n = ep.SENSORS.get(code, {}).get("payload", 0)
            self.v_cmd_type.set(f"{name} (0x{code:02X}, 数据 {n} 字节)")
        specs = ep.commands_for(code, broadcast=self.v_broadcast.get())
        self.cb_cmd.configure(values=[s.label() for s in specs])
        codes = [s.code for s in specs]
        if self._cmd_code() not in codes and specs:
            pick = next((s for s in specs if s.code == 0x0A), specs[0])
            self.v_cmd.set(pick.label())
            self._apply_cmd_meta(pick.code)
        self._rebuild_quick(code)
        self._cmd_build()

    def _cmd_broadcast_changed(self) -> None:
        self._cmd_type_changed()

    def _rebuild_quick(self, code: int | None) -> None:
        for w in self.quick_frame.winfo_children():
            w.destroy()
        for spec in ep.quick_commands(code, broadcast=self.v_broadcast.get()):
            ttk.Button(self.quick_frame, text=spec.quick, width=11,
                       command=lambda c=spec.code: self._cmd_quick(c)).pack(side="left", padx=(0, 4))

    def _apply_cmd_meta(self, code: int) -> None:
        spec = ep.command(code)
        if spec is not None:
            self.v_cmd_hint.set(f"{spec.name}：参数 = {spec.params}"
                                + (f"；{spec.note}" if spec.note else ""))
        params = ep.default_params_for(code)
        self.v_cmd_param.set(" ".join(f"{b:02X}" for b in params) if params else "")

    def _cmd_choices(self) -> list[str]:
        return [s.label() for s in ep.commands_for(self._type_code(),
                                                  broadcast=self.v_broadcast.get())]

    def _cmd_code(self) -> int:
        code = ep.command_code_of_label(self.v_cmd.get())
        if code is not None:
            return code
        try:
            return int(self.v_cmd.get().split()[0], 16)
        except Exception:                       # noqa: BLE001
            return 0x18

    def _on_cmd_pick(self) -> None:
        code = self._cmd_code()
        self._apply_cmd_meta(code)
        self._cmd_type_changed()

    def _cmd_params(self) -> bytes | None:
        text = self.v_cmd_param.get().strip()
        if not text:
            return None                         # None → 用注册表默认参数
        return dk.parse_hex(text)

    def _cmd_quick(self, code: int) -> None:
        self.v_cmd.set(ep.command_label(code))
        self._apply_cmd_meta(code)
        self._cmd_type_changed()

    def _cmd_build(self, live: bool = False) -> None:
        code = self._type_code()
        cmd = self._cmd_code()
        try:
            params = self._cmd_params()
            if params is None:
                params = ep.default_params_for(cmd)
            err = ep.param_error(cmd, params, sensor_type=code)
            if err:
                self.v_cmd_frame.set("")
                self.v_cmd_hint.set(err)
                return
            frame = ep.build_command(self.tab.module_bytes(), self.tab.board_bytes(code),
                                     cmd, params, sensor_type=code,
                                     broadcast=self.v_broadcast.get())
        except Exception as e:                  # noqa: BLE001
            self.v_cmd_frame.set("")
            self.v_cmd_hint.set(f"生成失败：{e}")
            return
        self.v_cmd_frame.set(frame.hex(" ").upper())
        self._cmd_last_desc = ep.describe_params(cmd, params)
        self.v_cmd_hint.set(f"{len(frame)} 字节 · {self._cmd_last_desc}")

    def _cmd_send(self) -> None:
        # v1.27：始终按「当前选中的指令 + 参数框」重新组帧再发，避免改了参数却发旧预览
        self._cmd_build()
        if not self.v_cmd_frame.get():
            messagebox.showwarning("参数有误", self.v_cmd_hint.get() or "帧生成失败", parent=self)
            return
        try:
            data = dk.parse_hex(self.v_cmd_frame.get())
        except Exception as e:                  # noqa: BLE001
            messagebox.showerror("帧无效", str(e), parent=self)
            return
        self.tab.send_now(data)

    def _parse_bytes(self, data: bytes, label: str = "") -> None:
        code = self._type_code()
        lines = [f"[{dt.datetime.now():%H:%M:%S}] {label} {len(data)} 字节",
                 f"原始：{data.hex(' ').upper()}"]
        frames = ep.parse_frames(data)
        if frames:
            for fr in frames:
                lines.append("  —— 采集帧 ——")
                for k, v in fr.items():
                    lines.append(f"  {k}：{v}")
        else:
            try:
                raw = self.tab.board_bytes(code)
            except Exception:
                raw = b""
            if code is not None:
                bid = bytes([code]) + (bytes(raw)[-6:] if len(raw) >= 6 else b"\x00" * 6)
            else:
                bid = b"\x00" * 7
            n = ep.payload_len(bid, sensor_type=code)
            if code is None:
                lines.append("  （未指定类型：请先选传感器类型，或填完整 7 字节板号）")
            elif n and (len(data) == n or len(data) >= 8 + n):
                try:
                    res = ep.parse_sample(bid, data, sensor_type=code)
                except Exception as e:          # noqa: BLE001
                    res = {"解析失败": f"{type(e).__name__}: {e}"}
                for k, v in res.items():
                    lines.append(f"  {k}：{v}")
            else:
                lines.append("  （长度不够，按原始字节显示）")
        self.t_parse.configure(state="normal")
        self.t_parse.insert("end", "\n".join(lines) + "\n\n")
        self.t_parse.see("end")
        self.t_parse.configure(state="disabled")

    def _parse_last_rx(self) -> None:
        data = getattr(self.tab, "last_rx", b"") or b""
        if not data:
            self.v_cmd_hint.set("还没有收到数据")
            return
        self._parse_bytes(data, "RX")

    def _cmd_parse_preview(self) -> None:
        try:
            data = dk.parse_hex(self.v_cmd_frame.get())
        except Exception as e:                  # noqa: BLE001
            self.v_cmd_hint.set(f"帧预览不是合法 HEX：{e}")
            return
        self._parse_bytes(data, "PREVIEW")

    # ------------------------------------------------ 关闭
    def _close(self) -> None:
        self._stop_loop()
        self.tab._console = None
        self.destroy()


def _selftest() -> int:
    """打包后自检：确认串口/Excel/数据库这些运行时依赖都进包了。

    exe 是 --noconsole 的，看不到 print，所以同时写一份 自检结果.txt 到安装目录。
    """
    lines = [f"APP_DIR  = {APP_DIR}", f"version  = {APP_VERSION}"]
    code = 0
    try:
        st = pm.ProjectStore(APP_DIR)
        lines.append(f"[OK]   项目       {st.active_project().get('name')}　{st.active_path()}")
        lines.append(f"[OK]   项目数据库 {st.active_db_path()}")
    except Exception as e:                          # noqa: BLE001
        code = 1
        lines.append(f"[FAIL] 项目列表   {type(e).__name__}: {e}")
    for mod, label in (("serial", "pyserial"), ("serial.tools.list_ports", "串口枚举"),
                       ("openpyxl", "openpyxl"), ("sqlite3", "sqlite3"),
                       ("tkinter", "tkinter")):
        try:
            m = __import__(mod, fromlist=["x"])
            lines.append(f"[OK]   {label:<10} {mod} {getattr(m, '__version__', '')}")
        except Exception as e:                      # noqa: BLE001
            code = 1
            lines.append(f"[FAIL] {label:<10} {mod}: {type(e).__name__}: {e}")
    try:
        import serial.tools.list_ports as lp
        ports = [p.device for p in lp.comports()]
        lines.append(f"[OK]   串口列表   {ports or '（当前没有串口）'}")
    except Exception as e:                          # noqa: BLE001
        code = 1
        lines.append(f"[FAIL] 串口列表   {type(e).__name__}: {e}")
    try:
        lines.append(f"[OK]   数据库     {_active_project_root() / '数据库' / '振弦库.db'}")
    except Exception as e:                          # noqa: BLE001
        lines.append(f"[FAIL] 数据库     {e}")
    text = "\n".join(lines) + "\n"
    try:
        (APP_DIR / "自检结果.txt").write_text(text, encoding="utf-8")
    except Exception:                               # noqa: BLE001
        pass
    print(text)
    return code


class LogTab(ttk.Frame):
    """⑥ 事件日志：分级查看、筛选、复制诊断摘要、导出事件包。"""

    LEVEL_OPTIONS = [
        ("全部 (DEBUG+)", "DEBUG"),
        ("INFO 及以上", "INFO"),
        ("WARNING 及以上", "WARNING"),
        ("ERROR 及以上", "ERROR"),
        ("仅 CRITICAL", "CRITICAL"),
    ]
    LEVEL_TAGS = {
        "DEBUG": ("#F3F4F6", "#6B7280"),
        "INFO": ("#EFF6FF", "#1F4E78"),
        "WARNING": ("#FFFBEB", "#B45309"),
        "ERROR": ("#FEF2F2", "#DC2626"),
        "CRITICAL": ("#FEE2E2", "#7F1D1D"),
    }

    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app
        self._records: dict[str, dict] = {}
        self._q: queue.Queue = queue.Queue()
        self._dirty = False
        self._reload_job = None
        self._all_events: list[dict] = []
        self._last_sig = ""
        self._cleaned = False
        self._tick_job = None
        self._reload_job = None
        # v1.45：事件日志嵌入设置窗口，工具栏分两行，适配较窄的设置页
        top = tk.Frame(self, bg=CARD)
        top.pack(fill="x", padx=10, pady=(8, 4))

        row1 = tk.Frame(top, bg=CARD)
        row1.pack(fill="x", pady=(0, 4))
        tk.Label(row1, text="日期", bg=CARD, fg=SUB, font=UI).pack(side="left")
        self.var_day = tk.StringVar(value="今天（实时）")
        self.cb_day = ttk.Combobox(row1, textvariable=self.var_day, state="readonly", width=17)
        self.cb_day.pack(side="left", padx=(4, 8))
        self.cb_day.bind("<<ComboboxSelected>>", lambda _e: self._on_day_changed())
        self._day_path = None
        self._day_map: dict[str, Path] = {}
        self._refresh_days()
        tk.Label(row1, text="级别", bg=CARD, fg=SUB, font=UI).pack(side="left")
        self.var_level = tk.StringVar(value="全部 (DEBUG+)")
        cb = ttk.Combobox(row1, textvariable=self.var_level, state="readonly", width=13,
                          values=[x[0] for x in self.LEVEL_OPTIONS])
        cb.pack(side="left", padx=(4, 8))
        cb.bind("<<ComboboxSelected>>", lambda _e: self.refresh())
        tk.Label(row1, text="类别", bg=CARD, fg=SUB, font=UI).pack(side="left")
        self.var_cat = tk.StringVar(value="全部")
        self.cb_cat = ttk.Combobox(row1, textvariable=self.var_cat, state="readonly", width=9,
                                   values=["全部", "app", "serial", "reply", "frame",
                                           "parse", "compare", "db", "ai", "log"])
        self.cb_cat.pack(side="left", padx=(4, 8))
        self.cb_cat.bind("<<ComboboxSelected>>", lambda _e: self.refresh())
        tk.Label(row1, text="搜索", bg=CARD, fg=SUB, font=UI).pack(side="left")
        self.var_search = tk.StringVar(value="")
        ent = tk.Entry(row1, textvariable=self.var_search, width=16, font=UI,
                       relief="flat", bg="#F2F6FB")
        ent.pack(side="left", padx=(4, 8), ipady=2)
        ent.bind("<Return>", lambda _e: self.refresh())
        self.var_search.trace_add("write", lambda *_: self._schedule_reload())
        ttk.Button(row1, text="刷新", command=self.refresh).pack(side="left")

        row2 = tk.Frame(top, bg=CARD)
        row2.pack(fill="x")
        ttk.Button(row2, text="导入旧日志…", command=self.import_logs).pack(side="left")
        ttk.Button(row2, text="复制当前列表", command=self.copy_filtered).pack(side="left", padx=(6, 0))
        ttk.Button(row2, text="复制诊断摘要（发 AI）", command=self.copy_for_ai).pack(side="left", padx=(6, 0))
        ttk.Button(row2, text="导出事件包…", command=self.export_bundle).pack(side="left", padx=(6, 0))
        ttk.Button(row2, text="打开日志目录", command=self.open_log_dir).pack(side="left", padx=(6, 0))

        info = tk.Frame(self, bg=BG)
        info.pack(fill="x", padx=12, pady=(0, 4))
        self.var_stat = tk.StringVar(value="")
        tk.Label(info, textvariable=self.var_stat, bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 8), anchor="w").pack(fill="x")
        self.var_path = tk.StringVar(value=f"日志目录：{EVENT_LOG.log_dir}")
        tk.Label(info, textvariable=self.var_path, bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 8), anchor="w").pack(fill="x")

        panes = ttk.Panedwindow(self, orient="horizontal")
        panes.pack(fill="both", expand=True, padx=10, pady=(0, 6))
        left = tk.Frame(panes, bg=CARD)
        cols = ("time", "level", "category", "event", "message")
        heads = ("时间", "级别", "类别", "事件", "说明")
        widths = (135, 58, 58, 120, 220)
        self.tree = ttk.Treeview(left, columns=cols, show="headings", height=20)
        for c, h, w in zip(cols, heads, widths):
            self.tree.heading(c, text=h)
            self.tree.column(c, width=w, anchor="w" if c in ("time", "message") else "center",
                             stretch=(c == "message"))
        for lvl, (fg_bg, fg_col) in self.LEVEL_TAGS.items():
            self.tree.tag_configure(lvl, background=fg_bg, foreground=fg_col)
        sb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(left, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=sb.set, xscrollcommand=hsb.set)
        hsb.pack(side="bottom", fill="x")
        sb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        panes.add(left, weight=3)

        right = tk.Frame(panes, bg=CARD)
        self.detail = tk.Text(right, width=40, wrap="word", bg=CARD, relief="flat",
                              font=("Consolas", 9), padx=8, pady=8, state="disabled")
        self.detail.pack(fill="both", expand=True)
        panes.add(right, weight=2)

        bottom = tk.Frame(self, bg=CARD)
        bottom.pack(fill="x", padx=10, pady=(0, 8))
        ttk.Button(bottom, text="复制选中记录", command=self.copy_selected).pack(side="left")
        tk.Label(bottom, text="日志按天写入 事件日志\\events_YYYYMMDD.jsonl；支持回看历史、导入旧日志与导出事件包。",
                 bg=CARD, fg=SUB, font=("Microsoft YaHei UI", 8)).pack(side="left", padx=10)

        EVENT_LOG.subscribe(self._on_event)
        self._tick_job = self.after(800, self._tick)
        self.refresh()

    # ---------------------------------------------------------------- 线程安全刷新
    def _on_event(self, rec: dict) -> None:
        """EventLogger 回调（任意线程）：只入队，不碰 Tk。"""
        try:
            self._q.put(rec)
        except Exception:                              # noqa: BLE001
            pass

    def _tick(self) -> None:
        if self._cleaned:
            return
        got = 0
        try:
            while True:
                self._q.get_nowait()
                got += 1
        except queue.Empty:
            pass
        if got and self._day_path is None:
            self._dirty = True
        if self._dirty and self.winfo_ismapped():
            self.refresh()
        self._tick_job = self.after(1500, self._tick)

    def cleanup(self) -> None:
        """设置窗口关闭时注销订阅与 after 定时器，避免 Tk 回调报错。"""
        if self._cleaned:
            return
        self._cleaned = True
        for attr in ("_tick_job", "_reload_job"):
            job = getattr(self, attr, None)
            if job:
                try:
                    self.after_cancel(job)
                except Exception:                      # noqa: BLE001
                    pass
                setattr(self, attr, None)
        try:
            EVENT_LOG.unsubscribe(self._on_event)
        except Exception:                              # noqa: BLE001
            pass

    def _schedule_reload(self) -> None:
        if self._reload_job:
            try:
                self.after_cancel(self._reload_job)
            except Exception:                          # noqa: BLE001
                pass
        self._reload_job = self.after(350, self.refresh)

    # ---------------------------------------------------------------- 历史日期（v1.38 / 导入 v1.39）
    def _refresh_days(self) -> None:
        days = EVENT_LOG.list_log_days()
        labels = ["今天（实时）"]
        self._day_map = {}
        for day, p in days:
            pretty = f"{day[:4]}-{day[4:6]}-{day[6:8]}"
            if p.parent == EVENT_LOG.log_dir:
                label = f"{pretty}（历史）"
            else:
                label = f"{pretty}（导入）"
            self._day_map[label] = p
            labels.append(label)
        cur = self.var_day.get()
        self.cb_day.configure(values=labels)
        if cur not in labels:
            self.var_day.set("今天（实时）")
            self._day_path = None
        elif cur != "今天（实时）":
            self._day_path = self._day_map.get(cur)

    def _on_day_changed(self) -> None:
        label = self.var_day.get()
        self._day_path = None if label == "今天（实时）" else self._day_map.get(label)
        self.refresh()

    def _source_events(self) -> list[dict]:
        if self._day_path is None:
            return EVENT_LOG.snapshot()
        return EVENT_LOG.load_day_file(self._day_path)

    def _filter_source(self) -> list[dict]:
        events = EVENT_LOG.filter_events(
            self._source_events(), min_level=self._min_level(),
            category=self._cat(), search=self.var_search.get().strip())
        return events[-1500:] if len(events) > 1500 else events

    def _cat(self) -> str:
        cat = self.var_cat.get()
        return "" if cat == "全部" else cat

    # ---------------------------------------------------------------- 查询/刷新
    def _min_level(self) -> str:
        label = self.var_level.get()
        for text, lvl in self.LEVEL_OPTIONS:
            if text == label:
                return lvl
        return "DEBUG"

    def refresh(self) -> None:
        if self._cleaned:
            return
        self._reload_job = None
        self._dirty = False
        min_level = self._min_level()
        search = self.var_search.get().strip()
        self._refresh_days()
        self._all_events = self._source_events()
        events = self._filter_source()
        sig = f"{len(self._all_events)}|{min_level}|{self._cat()}|{search}|{self.var_day.get()}"
        self._last_sig = sig
        self.tree.delete(*self.tree.get_children())
        self._records = {}
        last_iid = ""
        for idx, rec in enumerate(events):
            # v1.39：历史文件里同一天可能有多次启动、seq 重复，iid 用行号保证唯一
            iid = f"rec_{idx}"
            self._records[iid] = rec
            t = str(rec.get("time", ""))
            t_show = t[11:23] if len(t) >= 23 else t
            if len(t) >= 10:
                t_show = t[:10] + " " + t_show
            lvl = str(rec.get("level", "INFO"))
            self.tree.insert("", "end", iid=iid, tags=(lvl,),
                             values=(t_show, lvl, rec.get("category", ""),
                                     rec.get("event", ""), rec.get("message", "")))
            last_iid = iid
        if last_iid:
            self.tree.see(last_iid)
        err = EVENT_LOG.write_error
        if self._day_path is None:
            src_txt = f"显示 {len(events)} / 内存缓存 {len(self._all_events)} 条事件"
        else:
            day = self.var_day.get().split("（")[0]
            src_txt = f"{day} · 显示 {len(events)} / 当日文件共 {len(self._all_events)} 条事件"
        self.var_stat.set(src_txt + (f"　⚠ {err}" if err else "")
                          + "（按级别/类别/关键词筛选，选一行看完整详情）")
        if not events:
            self._set_detail("当前筛选条件下没有事件。\n"
                             "可以放宽级别（如「全部 (DEBUG+)」）或清空关键词后再看。")

    def _on_select(self, _event=None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        rec = self._records.get(sel[0])
        if not rec:
            return
        try:
            text = json.dumps(rec, ensure_ascii=False, indent=2)
        except Exception:                              # noqa: BLE001
            text = str(rec)
        self._set_detail(text)

    def _set_detail(self, text: str) -> None:
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.insert("1.0", text)
        self.detail.configure(state="disabled")

    def _filtered(self) -> list[dict]:
        return self._filter_source()

    # ---------------------------------------------------------------- 复制/导出
    def copy_filtered(self) -> None:
        events = self._filtered()
        if not events:
            messagebox.showinfo("事件日志", "当前筛选条件下没有事件可复制。", parent=self.winfo_toplevel())
            return
        text = EVENT_LOG.to_text(events)
        self._copy(text)
        self.app.say(f"已复制 {len(events)} 条事件到剪贴板")

    def copy_selected(self) -> None:
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("事件日志", "先在列表里选一行。", parent=self.winfo_toplevel())
            return
        rec = self._records.get(sel[0])
        if not rec:
            return
        self._copy(json.dumps(rec, ensure_ascii=False, indent=2))
        self.app.say("已复制选中事件（JSON）")

    def copy_for_ai(self) -> None:
        """生成一段可直接粘贴给 AI 的诊断摘要：环境 + 现场状态 + 最近事件 + 原始日志尾部。"""
        events = self._filtered()
        last = events[-200:]
        ctx = self.app.build_event_context()
        parts = [
            f"# {APP_NAME} 诊断摘要（{APP_VERSION}）",
            f"时间：{dt.datetime.now().astimezone().isoformat(timespec='seconds')}",
            f"项目：{PROJECT_NAME}　数据目录：{PROJECT_DIR}",
            f"日志目录：{EVENT_LOG.log_dir}（写入状态：{EVENT_LOG.write_error or '正常'}）",
            "",
            "## 当前现场状态（已去掉 API Key）",
            json.dumps(ctx, ensure_ascii=False, indent=2, default=str),
            "",
            f"## 事件日志（当前筛选 {len(events)} 条，取最后 {len(last)} 条）",
            EVENT_LOG.to_text(last),
        ]
        raw_files = self.app.recent_raw_logs(limit=2)
        raw_tail = []
        for rp in raw_files:
            try:
                lines = rp.read_text(encoding="utf-8", errors="replace").splitlines()[-120:]
                raw_tail.append(f"### {rp.name}（最后 {len(lines)} 行）\n" + "\n".join(lines))
            except Exception as exc:                    # noqa: BLE001
                raw_tail.append(f"### {rp.name} 读取失败：{exc}")
        if raw_tail:
            parts += ["", "## 最近收发原始日志", "\n\n".join(raw_tail)]
        text = "\n".join(parts)
        self._copy(text)
        self.app.say("已复制诊断摘要（可直接粘贴发给 AI）")

    def export_bundle(self) -> None:
        default = f"事件包_{dt.datetime.now():%Y%m%d_%H%M%S}.zip"
        path = filedialog.asksaveasfilename(
            title="导出事件包", defaultextension=".zip", initialfile=default,
            filetypes=[("事件包", "*.zip")], parent=self.winfo_toplevel())
        if not path:
            return
        try:
            out = EVENT_LOG.export_bundle(
                path, context=self.app.build_event_context(),
                raw_logs=self.app.recent_raw_logs(limit=3),
                min_level=self._min_level())
        except Exception as exc:                        # noqa: BLE001
            self.app.log_event("ERROR", "log", "log.bundle_failed",
                               f"导出事件包失败：{exc}", traceback.format_exc())
            messagebox.showerror("导出失败", str(exc), parent=self.winfo_toplevel())
            return
        self.app.log_event("INFO", "log", "log.bundle_exported",
                           f"已导出事件包：{out}", {"path": str(out),
                                                    "min_level": self._min_level()})
        self.app.say(f"事件包已保存：{out}")
        messagebox.showinfo("导出成功", f"事件包已保存：\n{out}\n\n"
                                       "里面包含 events.jsonl / events_readable.txt / "
                                       "context.json / system.json / raw_tail.log，可直接发给 AI。",
                            parent=self.winfo_toplevel())

    def import_logs(self) -> None:
        """v1.39：导入之前日志（旧版 收发_*.log / events_*.jsonl / 事件包 *.zip）。"""
        initdir = APP_DIR / "输出"
        if not initdir.is_dir():
            initdir = APP_DIR / "事件日志"
        if not initdir.is_dir():
            initdir = APP_DIR
        paths = filedialog.askopenfilenames(
            title="导入之前日志（可多选：旧版 收发_*.log / 事件日志 *.jsonl / 事件包 *.zip）",
            initialdir=str(initdir),
            filetypes=[("日志文件 (*.log *.jsonl *.zip)", "*.log *.jsonl *.zip"),
                       ("旧版收发日志 (*.log)", "*.log"),
                       ("事件日志 (*.jsonl)", "*.jsonl"),
                       ("事件包 (*.zip)", "*.zip"),
                       ("所有文件", "*.*")], parent=self.winfo_toplevel())
        if not paths:
            return
        self.app.say(f"正在导入 {len(paths)} 个日志文件…")
        self.configure(cursor="watch")
        self.update_idletasks()
        try:
            res = EVENT_LOG.import_log_files(paths)
        except Exception as exc:                        # noqa: BLE001
            self.app.log_event("ERROR", "log", "log.import_failed",
                               f"导入旧日志失败：{exc}", traceback.format_exc())
            messagebox.showerror("导入失败", str(exc), parent=self.winfo_toplevel())
            return
        finally:
            self.configure(cursor="")
        self._refresh_days()
        added_days = sorted(d for d, n in res.get("days", {}).items() if n)
        if added_days:
            latest = added_days[-1]
            for label, p in self._day_map.items():
                if p.parent == EVENT_LOG.import_dir and p.name == f"events_{latest}.jsonl":
                    self.var_day.set(label)
                    self._day_path = p
                    break
        self.refresh()
        self.app.log_event("INFO", "log", "log.imported",
                           f"导入之前日志：{res['files']} 个文件，新增 {res['added']} 条",
                           {"files": [Path(p).name for p in paths], "added": res["added"],
                            "duplicate": res["duplicate"], "skipped": res["skipped"],
                            "days": res["days"], "errors": res["errors"],
                            "target": res["target"]})
        lines = [
            f"处理 {res['files']} 个文件，解析 {res['records']} 条事件。",
            f"新增 {res['added']} 条，重复跳过 {res['duplicate']} 条，"
            f"无法解析/跳过行 {res['skipped']}。",
        ]
        if added_days:
            lines.append("新增日期：" + "、".join(
                f"{d[:4]}-{d[4:6]}-{d[6:8]}（{res['days'][d]} 条）" for d in added_days))
            lines.append("已保存到 事件日志\\导入\\，可在上方「日期」下拉选带「导入」的日期查看。")
        if res["errors"]:
            lines.append("以下文件读取失败：")
            for err in res["errors"][:5]:
                lines.append(f"  {Path(err['file']).name}：{err['error']}")
        messagebox.showinfo("导入日志", "\n".join(lines), parent=self.winfo_toplevel())

    def open_log_dir(self) -> None:
        try:
            EVENT_LOG.log_dir.mkdir(parents=True, exist_ok=True)
            if sys.platform.startswith("win"):
                os.startfile(str(EVENT_LOG.log_dir))     # type: ignore[attr-defined]
            else:
                os.system(f'xdg-open "{EVENT_LOG.log_dir}"')
        except Exception as exc:                         # noqa: BLE001
            messagebox.showerror("打开失败", str(exc), parent=self.winfo_toplevel())

    def _copy(self, text: str) -> None:
        try:
            self.app.clipboard_clear()
            self.app.clipboard_append(text)
            self.app.update_idletasks()
        except Exception:                                # noqa: BLE001
            pass


def _parse_device_batch(text: str, default_pk: str = "", default_name: str = "") -> tuple[list[dict], list[str]]:
    """解析批量添加设备文本：每行可写 `设备号 [ProductKey] [产品名称]`。

    多台设备可用换行或分号分隔；已去重（ProductKey+DeviceName 忽略大小写）。
    """
    items: list[dict] = []
    errors: list[str] = []
    seen: set[str] = set()
    for raw_line in re.split(r"[\r\n;；]+", str(text or "")):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p for p in re.split(r"[\s,，\t]+", line) if p]
        if not parts:
            continue
        dev = parts[0].strip()
        pk = parts[1].strip() if len(parts) >= 2 else str(default_pk or "").strip()
        pname = (" ".join(parts[2:]).strip() if len(parts) >= 3
                 else str(default_name or "").strip())
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", dev):
            errors.append(f"设备号含非法字符：{dev}")
            continue
        if not pk:
            errors.append(f"{dev} 缺少 ProductKey")
            continue
        key = f"{pk}|{dev}".lower()
        if key in seen:
            continue
        seen.add(key)
        items.append({"device": dev, "product_key": pk, "product_name": pname,
                      "enabled": True})
    return items, errors


class CloudDeviceDialog(tk.Toplevel):
    """新增/编辑一台阿里云物联网设备（每台独立周期与回溯窗口）。"""

    def __init__(self, parent: tk.Misc, device: dict | None = None,
                 defaults: dict | None = None, product_keys: list[str] | None = None):
        super().__init__(parent)
        self.title("编辑采集设备" if device else "添加采集设备")
        self.configure(bg=BG)
        self.resizable(False, False)
        self.transient(parent.winfo_toplevel())
        self.result: dict | None = None
        self._device = dict(device or {})
        defaults = defaults or {}
        initial = dict(defaults)
        initial.update(self._device)

        box = tk.Frame(self, bg=CARD, highlightbackground=GRID, highlightthickness=1)
        box.pack(fill="both", expand=True, padx=10, pady=10)

        def add_row(row: int, label: str, value: str, width: int = 34) -> ttk.Entry:
            tk.Label(box, text=label, bg=CARD, fg=INK, font=UI, anchor="e", width=15
                     ).grid(row=row, column=0, sticky="e", padx=(8, 6), pady=5)
            ent = ttk.Entry(box, width=width, font=UI)
            ent.insert(0, str(value or ""))
            ent.grid(row=row, column=1, sticky="w", padx=(0, 12), pady=5)
            return ent

        def add_combo(row: int, label: str, value, values: list[str],
                      width: int = 12) -> ttk.Combobox:
            tk.Label(box, text=label, bg=CARD, fg=INK, font=UI, anchor="e", width=15
                     ).grid(row=row, column=0, sticky="e", padx=(8, 6), pady=5)
            cb = ttk.Combobox(box, width=width, font=UI)
            _set_combo_value(cb, values, value)
            cb.grid(row=row, column=1, sticky="w", padx=(0, 12), pady=5)
            return cb

        self.ent_device = add_row(0, "设备号（DeviceName）", initial.get("device", ""), 38)
        tk.Label(box, text="产品 ProductKey", bg=CARD, fg=INK, font=UI, anchor="e", width=15
                 ).grid(row=1, column=0, sticky="e", padx=(8, 6), pady=5)
        self.ent_pk = ttk.Combobox(box, width=36, font=UI)
        pks = [str(x).strip() for x in (product_keys or []) if str(x).strip()]
        cur_pk = str(initial.get("product_key", "") or "").strip()
        if cur_pk and cur_pk not in pks:
            pks.insert(0, cur_pk)
        self.ent_pk.configure(values=pks)
        if cur_pk:
            self.ent_pk.set(cur_pk)
        self.ent_pk.grid(row=1, column=1, sticky="w", padx=(0, 12), pady=5)
        self.ent_pname = add_row(2, "产品名称（备注）", initial.get("product_name", ""), 38)
        self.ent_interval = add_combo(
            3, "拉取周期（秒）", initial.get("interval_sec", 300),
            ["5", "10", "15", "30", "60", "120", "300", "600", "900",
             "1800", "3600", "7200"], 12)
        self.ent_lookback = add_combo(
            4, "回溯窗口（分钟）", initial.get("lookback_min", 15),
            ["1", "5", "10", "15", "30", "60", "120", "240", "360",
             "720", "1440"], 12)

        self.var_enabled = tk.BooleanVar(value=bool(initial.get("enabled", True)))
        ttk.Checkbutton(box, text="启用这台设备", variable=self.var_enabled
                        ).grid(row=5, column=1, sticky="w", padx=2, pady=(4, 8))
        tk.Label(box, text="设备号区分大小写（按阿里云实际 DeviceName 填写）；周期 5–86400 秒，回溯 1–1440 分钟。\n"
                           "拉取窗口：首次或增大回溯时拉取完整窗口，之后只增量拉取上次成功后的新消息\n"
                           "（自动保留 120 秒重叠），按 MessageId 去重，重复点立即拉取不会重复入库。",
                 bg=CARD, fg=SUB, font=("Microsoft YaHei UI", 8), justify="left"
                 ).grid(row=6, column=0, columnspan=2, sticky="w", padx=10, pady=(0, 6))

        btns = tk.Frame(self, bg=BG)
        btns.pack(fill="x", padx=10, pady=(0, 10))
        ttk.Button(btns, text="取消", command=self.destroy).pack(side="right")
        ttk.Button(btns, text="确定", command=self._ok).pack(side="right", padx=(0, 8))
        self.ent_device.focus_set()
        self.bind("<Return>", lambda _e: self._ok())
        self.bind("<Escape>", lambda _e: self.destroy())
        try:
            self.update_idletasks()
            pw = parent.winfo_toplevel()
            x = pw.winfo_rootx() + max(0, (pw.winfo_width() - self.winfo_width()) // 2)
            y = pw.winfo_rooty() + max(0, (pw.winfo_height() - self.winfo_height()) // 2)
            self.geometry(f"+{x}+{y}")
        except Exception:
            pass
        self.grab_set()

    def _ok(self) -> None:
        dev = self.ent_device.get().strip()
        pk = self.ent_pk.get().strip()
        pname = self.ent_pname.get().strip()
        if not dev:
            messagebox.showwarning("添加设备", "请填写设备号 DeviceName", parent=self)
            return
        if not pk:
            messagebox.showwarning("添加设备", "请填写产品 ProductKey", parent=self)
            return
        try:
            interval = int(float(self.ent_interval.get().strip()))
            lookback = int(float(self.ent_lookback.get().strip()))
        except ValueError:
            messagebox.showwarning("添加设备", "拉取周期和回溯窗口必须是整数", parent=self)
            return
        if not (5 <= interval <= 86400):
            messagebox.showwarning("添加设备", "拉取周期必须在 5–86400 秒之间", parent=self)
            return
        if not (1 <= lookback <= 1440):
            messagebox.showwarning("添加设备", "回溯窗口必须在 1–1440 分钟之间", parent=self)
            return
        out = dict(self._device)
        out.update({
            "device": dev,
            "product_key": pk,
            "product_name": pname,
            "interval_sec": interval,
            "lookback_min": lookback,
            "enabled": bool(self.var_enabled.get()),
        })
        self.result = out
        self.destroy()


class CloudBatchAddDialog(tk.Toplevel):
    """批量添加阿里云设备：支持粘贴多行设备号，共用一个 ProductKey 或每行指定。"""

    def __init__(self, parent: tk.Misc, default_pk: str = "", default_name: str = "",
                 default_interval: int = 300, default_lookback: int = 15,
                 product_keys: list[str] | None = None):
        super().__init__(parent)
        self.title("批量添加采集设备")
        self.configure(bg=BG)
        self.resizable(False, False)
        self.transient(parent.winfo_toplevel())
        self.result: dict | None = None

        box = tk.Frame(self, bg=CARD, highlightbackground=GRID, highlightthickness=1)
        box.pack(fill="both", expand=True, padx=10, pady=10)
        tk.Label(box, text="设备号清单（每行一台；可写：设备号 [ProductKey] [产品名称]）",
                 bg=CARD, fg=INK, font=UI, anchor="w").grid(
                     row=0, column=0, columnspan=2, sticky="w", padx=8, pady=(8, 2))
        self.txt = tk.Text(box, width=62, height=9, font=("Consolas", 10), relief="solid", bd=1)
        self.txt.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=8, pady=2)

        def add_combo(row: int, label: str, value, values: list[str], width: int = 16):
            tk.Label(box, text=label, bg=CARD, fg=INK, font=UI, anchor="e"
                     ).grid(row=row, column=0, sticky="e", padx=(8, 6), pady=4)
            cb = ttk.Combobox(box, width=width, font=UI, values=values)
            _set_combo_value(cb, values, value)
            cb.grid(row=row, column=1, sticky="w", padx=(0, 8), pady=4)
            return cb

        tk.Label(box, text="默认 ProductKey", bg=CARD, fg=INK, font=UI, anchor="e"
                 ).grid(row=2, column=0, sticky="e", padx=(8, 6), pady=4)
        self.cb_pk = ttk.Combobox(box, width=34, font=UI)
        pks = [str(x).strip() for x in (product_keys or []) if str(x).strip()]
        dpk = str(default_pk or "").strip()
        if dpk and dpk not in pks:
            pks.insert(0, dpk)
        self.cb_pk.configure(values=pks)
        if dpk:
            self.cb_pk.set(dpk)
        self.cb_pk.grid(row=2, column=1, sticky="w", padx=(0, 8), pady=4)

        tk.Label(box, text="默认产品名称", bg=CARD, fg=INK, font=UI, anchor="e"
                 ).grid(row=3, column=0, sticky="e", padx=(8, 6), pady=4)
        self.ent_pname = ttk.Entry(box, width=36, font=UI)
        if default_name:
            self.ent_pname.insert(0, str(default_name))
        self.ent_pname.grid(row=3, column=1, sticky="w", padx=(0, 8), pady=4)

        self.cb_interval = add_combo(4, "拉取周期（秒）", default_interval,
                                     ["5", "10", "15", "30", "60", "120", "300", "600", "900",
                                      "1800", "3600", "7200"], 14)
        self.cb_lookback = add_combo(5, "回溯窗口（分钟）", default_lookback,
                                     ["1", "5", "10", "15", "30", "60", "120", "240", "360",
                                      "720", "1440"], 14)
        self.var_enabled = tk.BooleanVar(value=True)
        ttk.Checkbutton(box, text="启用新添加的设备", variable=self.var_enabled
                        ).grid(row=6, column=1, sticky="w", padx=2, pady=(4, 2))
        tk.Label(box, text="示例：PD01000000000002  或  PD01000000000002 g4mtFIiH3hW PD01\n"
                           "行内第二列是 ProductKey，第三列及之后是产品名称；也可直接在表格里粘贴。\n"
                           "已存在的设备（同 ProductKey+DeviceName）会自动跳过。",
                 bg=CARD, fg=SUB, font=("Microsoft YaHei UI", 8), justify="left"
                 ).grid(row=7, column=0, columnspan=2, sticky="w", padx=10, pady=(4, 6))

        btns = tk.Frame(self, bg=BG)
        btns.pack(fill="x", padx=10, pady=(0, 10))
        ttk.Button(btns, text="从剪贴板粘贴", command=self._paste
                   ).pack(side="left")
        ttk.Button(btns, text="取消", command=self.destroy).pack(side="right")
        ttk.Button(btns, text="解析并添加", command=self._ok
                   ).pack(side="right", padx=(0, 8))
        self.txt.focus_set()
        self.bind("<Escape>", lambda _e: self.destroy())
        try:
            self.update_idletasks()
            pw = parent.winfo_toplevel()
            x = pw.winfo_rootx() + max(0, (pw.winfo_width() - self.winfo_width()) // 2)
            y = pw.winfo_rooty() + max(0, (pw.winfo_height() - self.winfo_height()) // 2)
            self.geometry(f"+{x}+{y}")
        except Exception:
            pass
        self.grab_set()

    def _paste(self) -> None:
        try:
            s = self.clipboard_get()
        except Exception:
            s = ""
        if s:
            self.txt.delete("1.0", "end")
            self.txt.insert("1.0", s)

    def _ok(self) -> None:
        try:
            interval = int(float(self.cb_interval.get().strip()))
            lookback = int(float(self.cb_lookback.get().strip()))
        except ValueError:
            messagebox.showwarning("批量添加", "拉取周期和回溯窗口必须是整数", parent=self)
            return
        if not (5 <= interval <= 86400):
            messagebox.showwarning("批量添加", "拉取周期必须在 5–86400 秒之间", parent=self)
            return
        if not (1 <= lookback <= 1440):
            messagebox.showwarning("批量添加", "回溯窗口必须在 1–1440 分钟之间", parent=self)
            return
        text = self.txt.get("1.0", "end")
        items, errors = _parse_device_batch(text, self.cb_pk.get().strip(),
                                             self.ent_pname.get().strip())
        if errors:
            messagebox.showwarning("批量添加", "\n".join(errors[:8]) +
                                   ("\n…" if len(errors) > 8 else ""), parent=self)
            return
        if not items:
            messagebox.showwarning("批量添加", "请至少输入一个设备号", parent=self)
            return
        for it in items:
            it["interval_sec"] = interval
            it["lookback_min"] = lookback
            it["enabled"] = bool(self.var_enabled.get())
        self.result = {"items": items}
        self.destroy()


class CloudDeviceListDialog(tk.Toplevel):
    """从阿里云实例读取全部产品/设备列表，勾选后添加为采集设备或立即拉取。"""

    def __init__(self, parent: tk.Misc, loader, existing_keys=None):
        super().__init__(parent)
        self.title("云端设备列表")
        self.configure(bg=BG)
        self.resizable(True, True)
        try:
            self.transient(parent.winfo_toplevel())
        except Exception:
            pass
        self.result: dict | None = None
        self._loader = loader
        self._existing = set(existing_keys or [])
        self._products: list[dict] = []
        self._devices: list[dict] = []
        self._product_map: dict[str, str] = {}
        self._checked: set[str] = set()
        self._rows: dict[str, dict] = {}
        self._queue: queue.Queue = queue.Queue()
        self._after_id = None
        self._closed = False
        self._loading = False

        box = tk.Frame(self, bg=CARD, highlightbackground=GRID, highlightthickness=1)
        box.pack(fill="both", expand=True, padx=10, pady=10)

        head = tk.Frame(box, bg=CARD)
        head.pack(fill="x", padx=8, pady=(8, 2))
        tk.Label(head, text="阿里云实例设备列表（全部产品）", bg=CARD, fg=INK,
                 font=("Microsoft YaHei UI", 10, "bold")).pack(side="left")
        self.btn_refresh = ttk.Button(head, text="刷新列表", command=self._start_load)
        self.btn_refresh.pack(side="right")

        filt = tk.Frame(box, bg=CARD)
        filt.pack(fill="x", padx=8, pady=4)
        tk.Label(filt, text="搜索", bg=CARD, fg=INK, font=UI).pack(side="left")
        self.var_search = tk.StringVar()
        ttk.Entry(filt, textvariable=self.var_search, width=22, font=UI).pack(
            side="left", padx=(4, 12))
        self.var_search.trace_add("write", lambda *_a: self._render())
        tk.Label(filt, text="产品", bg=CARD, fg=INK, font=UI).pack(side="left")
        self.var_product = tk.StringVar(value="全部产品")
        self.cb_product = ttk.Combobox(
            filt, textvariable=self.var_product, state="readonly", width=34, font=UI,
            values=["全部产品"])
        self.cb_product.pack(side="left", padx=(4, 12))
        self.cb_product.bind("<<ComboboxSelected>>", lambda _e: self._render())
        tk.Label(filt, text="单击行勾选/取消；只读取设备号、ProductKey、产品名称和状态，不保存 DeviceSecret。",
                 bg=CARD, fg=SUB, font=("Microsoft YaHei UI", 8)).pack(side="left")

        self.var_status = tk.StringVar(value="正在读取阿里云产品和设备列表…")
        tk.Label(box, textvariable=self.var_status, bg=CARD, fg=INK,
                 font=("Microsoft YaHei UI", 9), anchor="w").pack(
                     fill="x", padx=10, pady=(2, 2))
        self.var_count = tk.StringVar(value="已选 0 台")
        tk.Label(box, textvariable=self.var_count, bg=CARD, fg="#0B5FA5",
                 font=("Microsoft YaHei UI", 9, "bold"), anchor="w").pack(
                     fill="x", padx=10, pady=(0, 4))

        wrap = tk.Frame(box, bg=CARD)
        wrap.pack(fill="both", expand=True, padx=8, pady=2)
        cols = ("pick", "device", "product", "pname", "status", "local")
        self.tree = ttk.Treeview(wrap, columns=cols, show="headings", height=17,
                                 selectmode="browse", style="Treeview")
        heads = [
            ("pick", "选择", 58), ("device", "设备号 DeviceName", 230),
            ("product", "ProductKey", 150), ("pname", "产品名称", 230),
            ("status", "云端状态", 90), ("local", "本地", 70),
        ]
        for cid, label, width in heads:
            self.tree.heading(cid, text=label)
            self.tree.column(cid, width=width, minwidth=50,
                             anchor="w" if cid in ("device", "product", "pname") else "center",
                             stretch=(cid == "pname"))
        self.tree.tag_configure("existing", foreground="#6B7280")
        ysb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        xsb = ttk.Scrollbar(wrap, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        self.tree.bind("<Button-1>", self._on_click)

        foot = tk.Frame(box, bg=CARD)
        foot.pack(fill="x", padx=8, pady=(4, 8))
        self.btn_all = ttk.Button(foot, text="全选当前筛选", command=lambda: self._check_visible(True))
        self.btn_none = ttk.Button(foot, text="清空选择", command=lambda: self._check_visible(False))
        self.btn_all.pack(side="left", padx=(0, 6))
        self.btn_none.pack(side="left")
        self.btn_cancel = ttk.Button(foot, text="取消", command=self._cancel)
        self.btn_cancel.pack(side="right")
        self.btn_pull = ttk.Button(foot, text="添加并立即拉取所选",
                                   command=lambda: self._confirm(True))
        self.btn_pull.pack(side="right", padx=(0, 6))
        self.btn_add = ttk.Button(foot, text="仅添加所选", command=lambda: self._confirm(False))
        self.btn_add.pack(side="right", padx=(0, 6))

        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.bind("<Escape>", lambda _e: self._cancel())
        self._set_buttons(True)
        try:
            self.update_idletasks()
            pw = parent.winfo_toplevel()
            w = max(960, min(1100, pw.winfo_width() - 80))
            h = max(560, min(720, pw.winfo_height() - 80))
            x = pw.winfo_rootx() + max(0, (pw.winfo_width() - w) // 2)
            y = pw.winfo_rooty() + max(0, (pw.winfo_height() - h) // 2)
            self.geometry(f"{w}x{h}+{x}+{y}")
        except Exception:
            self.geometry("1080x680")
        self.grab_set()
        self._start_load()
        self._poll()

    @staticmethod
    def _status_text(raw: str) -> str:
        text = str(raw or "").strip().upper()
        return {"ONLINE": "在线", "OFFLINE": "离线", "UNACTIVE": "未激活",
                "DISABLED": "已禁用", "": "—"}.get(text, text)

    def _set_buttons(self, loading: bool) -> None:
        state = "disabled" if loading else "normal"
        for btn in (self.btn_refresh, self.btn_all, self.btn_none, self.btn_add, self.btn_pull):
            try:
                btn.configure(state=state)
            except Exception:
                pass

    def _shutdown(self) -> None:
        self._closed = True
        if self._after_id is not None:
            try:
                self.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None
        try:
            self.grab_release()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass

    def _cancel(self) -> None:
        self.result = None
        self._shutdown()

    def _start_load(self) -> None:
        if self._closed or self._loading:
            return
        self._loading = True
        self._products = []
        self._devices = []
        self._product_map = {"全部产品": ""}
        self._checked = set()
        self._rows = {}
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self.cb_product.configure(values=["全部产品"])
        self.var_product.set("全部产品")
        self.var_status.set("正在读取阿里云产品和设备列表…")
        self.var_count.set("已选 0 台")
        self._set_buttons(True)

        def worker() -> None:
            try:
                data = self._loader(lambda done, total, count, label: self._queue.put(
                    ("progress", (done, total, count, label))))
            except Exception as exc:                 # noqa: BLE001
                self._queue.put(("error", str(exc)))
            else:
                self._queue.put(("done", data))

        threading.Thread(target=worker, name="aliyun-device-list", daemon=True).start()

    def _poll(self) -> None:
        if self._closed:
            return
        try:
            while True:
                kind, payload = self._queue.get_nowait()
                if kind == "progress":
                    done, total, count, label = payload
                    self.var_status.set(
                        f"正在读取设备 {done}/{max(1, int(total))} 个产品：{label}"
                        f"（已获取 {count} 台）…")
                elif kind == "error":
                    self._on_load_error(str(payload))
                elif kind == "done":
                    self._on_load_done(payload)
        except queue.Empty:
            pass
        if self._closed:
            return
        try:
            self._after_id = self.after(80, self._poll)
        except Exception:
            pass

    def _on_load_error(self, msg: str) -> None:
        self._loading = False
        self._set_buttons(False)
        self.var_status.set(f"读取设备列表失败：{msg}")
        messagebox.showerror("设备列表", f"读取阿里云设备列表失败：\n{msg}", parent=self)

    def _on_load_done(self, data) -> None:
        data = data if isinstance(data, dict) else {}
        self._products = [p for p in (data.get("products") or []) if isinstance(p, dict)]
        seen: set[str] = set()
        self._devices = []
        for raw in data.get("devices") or []:
            if not isinstance(raw, dict):
                continue
            item = {
                "device": str(raw.get("device") or "").strip(),
                "product_key": str(raw.get("product_key") or "").strip(),
                "product_name": str(raw.get("product_name") or "").strip(),
                "status": str(raw.get("status") or "").strip(),
            }
            if not item["device"]:
                continue
            key = cloud._device_key(item)
            if key in seen:
                continue
            seen.add(key)
            self._devices.append(item)
        choices = ["全部产品"]
        self._product_map = {"全部产品": ""}
        for prod in sorted(self._products, key=lambda p: (
                str(p.get("product_name") or ""), str(p.get("product_key") or ""))):
            pk = str(prod.get("product_key") or "").strip()
            if not pk:
                continue
            name = str(prod.get("product_name") or "").strip() or pk
            disp = f"{name}（{pk}）"
            while disp in self._product_map:
                disp += " "
            choices.append(disp)
            self._product_map[disp] = pk
        self.cb_product.configure(values=choices)
        self.var_product.set("全部产品")
        self._loading = False
        self._set_buttons(False)
        existing_n = sum(1 for d in self._devices if cloud._device_key(d) in self._existing)
        self.var_status.set(
            f"共读取 {len(self._products)} 个产品、{len(self._devices)} 台设备；"
            f"其中已在采集列表 {existing_n} 台。单击行勾选，再选择添加或立即拉取。")
        self._render()

    def _visible_devices(self) -> list[dict]:
        q = self.var_search.get().strip().casefold()
        pk = self._product_map.get(self.var_product.get(), "")
        out = []
        for d in self._devices:
            if pk and str(d.get("product_key") or "") != pk:
                continue
            if q:
                hay = " ".join((str(d.get("device") or ""), str(d.get("product_key") or ""),
                                str(d.get("product_name") or ""))).casefold()
                if q not in hay:
                    continue
            out.append(d)
        return out

    def _render(self) -> None:
        if self._closed:
            return
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self._rows = {}
        for d in self._visible_devices():
            key = cloud._device_key(d)
            self._rows[key] = d
            checked = key in self._checked
            existing = key in self._existing
            self.tree.insert(
                "", "end", iid=key,
                values=("☑" if checked else "☐", d["device"], d["product_key"],
                        d.get("product_name") or d["product_key"],
                        self._status_text(d.get("status") or ""),
                        "已有" if existing else "新"),
                tags=("existing",) if existing else ())
        self._update_count()

    def _update_count(self) -> None:
        sel = sum(1 for d in self._devices if cloud._device_key(d) in self._checked)
        self.var_count.set(f"已选 {sel} / {len(self._devices)} 台")

    def _on_click(self, event) -> str | None:
        iid = self.tree.identify_row(event.y)
        if not iid or iid not in self._rows:
            return None
        key = cloud._device_key(self._rows[iid])
        if key in self._checked:
            self._checked.discard(key)
        else:
            self._checked.add(key)
        self.tree.set(iid, "pick", "☑" if key in self._checked else "☐")
        self._update_count()
        return "break"

    def _check_visible(self, checked: bool) -> None:
        if self._loading:
            return
        keys = [cloud._device_key(d) for d in self._visible_devices()]
        if checked:
            self._checked.update(keys)
        else:
            self._checked.difference_update(keys)
        self._render()

    def _confirm(self, pull: bool) -> None:
        if self._loading:
            return
        selected = [dict(d) for d in self._devices if cloud._device_key(d) in self._checked]
        if not selected:
            messagebox.showinfo("设备列表", "请先单击勾选至少一台设备。", parent=self)
            return
        if pull and len(selected) > 20:
            if not messagebox.askyesno(
                    "设备列表",
                    f"将添加/提交并立即拉取 {len(selected)} 台设备的日志，可能耗时较长，确定继续？",
                    parent=self):
                return
        self.result = {"devices": selected, "pull": bool(pull)}
        self._shutdown()


class CloudTab(ttk.Frame):
    """④ 阿里云采集：在软件内输入账号密码后台登录，拉取物联网平台日志并入库。"""

    def __init__(self, parent: tk.Misc, app: "App"):
        super().__init__(parent, padding=(10, 8))
        self.app = app
        self.aliyun = cloud.AliyunCollector(APP_DIR, store=app.project_store)
        self._auto_started = False
        self._shown_once = False
        self._last_events_sig: object = None
        self._status_lock = threading.Lock()
        self._login_dialog: tk.Toplevel | None = None
        self._ui_queue: list = []
        self._build_ui()
        self._load_vars()
        self._refresh_tree(force=True)
        self._refresh_events(force=True)
        self._refresh_buttons()
        self._refresh_progress()
        self.after(900, self._tick)
        self.after(40, self._ui_poll)

    # ---------------- UI ----------------
    def _build_ui(self) -> None:
        top = tk.Frame(self, bg=BG)
        top.pack(fill="x")
        self.var_instance = tk.StringVar()
        self.var_region = tk.StringVar()
        self.var_product_key = tk.StringVar()
        self.var_product_name = tk.StringVar()
        self.var_chrome = tk.StringVar()
        self.var_profile = tk.StringVar()
        self.var_port = tk.StringVar()
        self.var_conc = tk.StringVar()
        self.var_rps = tk.StringVar()
        self.var_g_interval = tk.StringVar()
        self.var_g_lookback = tk.StringVar()
        self.var_auto = tk.BooleanVar()
        try:
            saved_session = self.aliyun.has_saved_session()
        except Exception:
            saved_session = False
        try:
            saved_login = self.aliyun.has_saved_login()
        except Exception:
            saved_login = False
        if saved_session:
            login_hint = "已保存上次登录态，打开本页会自动恢复，无需重复输入账号密码"
        elif saved_login:
            login_hint = "已在本机加密保存账号密码，点击「账号密码登录」将自动登录到验证码步骤"
        else:
            login_hint = "未检测登录；首次使用请点击「账号密码登录」"
        self.var_login_status = tk.StringVar(value=login_hint)
        self.var_running = tk.StringVar(value="定时采集：未启动")
        self.var_progress = tk.StringVar(value="等待拉取")
        row3 = tk.Frame(top, bg=BG)
        row3.pack(fill="x", pady=(0, 2))
        ttk.Button(row3, text="账号密码登录", command=self._on_open_login).pack(side="left", padx=(0, 6))
        ttk.Button(row3, text="检测登录", command=self._on_check_login).pack(side="left", padx=(0, 6))
        ttk.Button(row3, text="打开阿里云项目目录", command=self._open_project_dir
                   ).pack(side="left", padx=(0, 6))
        ttk.Button(row3, text="⚙ 全局设置…", command=self._open_settings
                   ).pack(side="left", padx=(0, 6))
        tk.Label(row3, textvariable=self.var_running, bg=BG, fg="#0B5FA5",
                 font=("Microsoft YaHei UI", 8, "bold")).pack(side="right", padx=4)
        tk.Label(top, text="实例 ID、ProductKey、区域、Chrome 路径、并发/限速和默认周期等全局参数，"
                           "请到右上角「⚙ 设置 → 阿里云采集」中修改。",
                 bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8), anchor="w").pack(fill="x", padx=2, pady=(0, 1))
        tk.Label(top, textvariable=self.var_login_status, bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 8), anchor="w").pack(fill="x", padx=2, pady=(0, 5))

        dev_frame = tk.LabelFrame(
            self, text="采集设备（可逐台启用/停用；每台有独立拉取周期和回溯窗口）",
            bg=BG, fg=INK, font=("Microsoft YaHei UI", 9, "bold"), padx=6, pady=5)
        dev_frame.pack(fill="x", pady=(6, 0))
        bar = tk.Frame(dev_frame, bg=BG)
        bar.pack(fill="x", pady=(0, 4))
        for text, cmd in (
            ("＋ 单个添加", self._add_device),
            ("批量添加…", self._add_batch_devices),
            ("云端设备列表…", self._on_pick_devices),
            ("编辑选中", self._edit_device),
            ("删除选中", self._delete_device),
            ("启用/停用", self._toggle_device),
            ("立即拉取选中", self._on_trigger_selected),
            ("立即拉取全部", self._on_trigger_all),
        ):
            ttk.Button(bar, text=text, command=cmd).pack(side="left", padx=(0, 4))
        self.btn_start = ttk.Button(bar, text="▶ 启动定时采集", command=self._on_start)
        self.btn_start.pack(side="right", padx=(4, 0))
        self.btn_stop = ttk.Button(bar, text="■ 停止", command=self._on_stop)
        self.btn_stop.pack(side="right", padx=(4, 0))

        wrap = tk.Frame(dev_frame, bg=CARD, highlightbackground=GRID, highlightthickness=1)
        wrap.pack(fill="x")
        cols = ("on", "device", "product", "interval", "lookback", "last", "added", "status")
        self.tree = ttk.Treeview(wrap, columns=cols, show="headings", height=7,
                                 selectmode="browse", style="Treeview")
        heads = [
            ("on", "启用", 44), ("device", "设备号", 170), ("product", "产品", 150),
            ("interval", "周期(秒)", 66), ("lookback", "回溯(分)", 66),
            ("last", "最近拉取", 135), ("added", "最近新增", 66), ("status", "最近结果 / 状态", 360),
        ]
        for cid, label, width in heads:
            self.tree.heading(cid, text=label)
            self.tree.column(cid, width=width, minwidth=40,
                             anchor="w" if cid in ("device", "product", "last", "status") else "center",
                             stretch=(cid == "status"))
        ysb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        xsb = ttk.Scrollbar(wrap, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        self.tree.bind("<Double-1>", lambda _e: self._edit_device())

        prog_row = tk.Frame(dev_frame, bg=BG)
        prog_row.pack(fill="x", padx=2, pady=(4, 2))
        tk.Label(prog_row, text="拉取进度", bg=BG, fg=INK,
                 font=("Microsoft YaHei UI", 8, "bold")).pack(side="left")
        self.progress_bar = ttk.Progressbar(
            prog_row, orient="horizontal", mode="determinate", maximum=100, value=0)
        self.progress_bar.pack(side="left", fill="x", expand=True, padx=(6, 8))
        tk.Label(prog_row, textvariable=self.var_progress, bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 8), anchor="e").pack(side="right")

        ev_frame = tk.LabelFrame(
            self, text="云采集事件（原始报文 JSON 存档：阿里云采集/<设备号>/数据/阿里云原始/<MessageId>.json）",
            bg=BG, fg=INK, font=("Microsoft YaHei UI", 9, "bold"), padx=6, pady=5)
        ev_frame.pack(fill="both", expand=True, pady=(6, 0))
        self.log_text = tk.Text(ev_frame, height=11, bg="#0B1622", fg="#DDE7F3",
                                insertbackground="#DDE7F3", font=("Consolas", 9),
                                wrap="word", state="disabled", padx=8, pady=6,
                                relief="flat", bd=0)
        ysb2 = ttk.Scrollbar(ev_frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=ysb2.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        ysb2.pack(side="right", fill="y")

    # ---------------- vars/config ----------------
    def _load_vars(self) -> None:
        cfg = self.aliyun.config
        self.var_instance.set(cfg.get("instance_id", ""))
        self.var_region.set(_region_display(cfg.get("region_id", "cn-shanghai")))
        self.var_product_key.set(cfg.get("product_key", ""))
        self.var_product_name.set(cfg.get("product_name", ""))
        self.var_chrome.set(cfg.get("chrome_path", ""))
        self.var_profile.set(cfg.get("profile_dir", ""))
        self.var_port.set(str(cfg.get("port", 9222)))
        self.var_conc.set(str(cfg.get("concurrency", 2)))
        self.var_rps.set(str(cfg.get("max_rps", 8.0)))
        self.var_g_interval.set(str(cfg.get("interval_sec", 300)))
        self.var_g_lookback.set(str(cfg.get("lookback_min", 15)))
        self.var_auto.set(bool(cfg.get("auto_start", False)))
        self.var_running.set("定时采集：运行中" if self.aliyun.is_running() else "定时采集：未启动")

    def reload_config(self) -> None:
        """设置页保存后刷新本页配置显示与设备列表。"""
        self._load_vars()
        self._refresh_buttons()
        self._refresh_tree()
        self._refresh_progress()
        self._reload_projects_if_needed()

    def _known_product_keys(self) -> list[str]:
        cfg = self.aliyun.snapshot().get("config", {})
        out: list[str] = []
        for d in cfg.get("devices") or []:
            pk = str(d.get("product_key") or "").strip()
            if pk and pk not in out:
                out.append(pk)
        pk = str(cfg.get("product_key") or "").strip()
        if pk and pk not in out:
            out.insert(0, pk)
        return out

    def _open_settings(self) -> None:
        try:
            self.app.open_settings(page="cloud")
        except TypeError:
            self.app.open_settings()

    @staticmethod
    def _int_var(var: tk.StringVar, default: int) -> int:
        try:
            return int(float(var.get().strip()))
        except Exception:
            return default

    @staticmethod
    def _float_var(var: tk.StringVar, default: float) -> float:
        try:
            return float(var.get().strip())
        except Exception:
            return default

    def _build_config(self) -> dict:
        cfg = self.aliyun.snapshot()["config"]
        cfg.update({
            "instance_id": self.var_instance.get().strip(),
            "region_id": _region_code(self.var_region.get()),
            "product_key": self.var_product_key.get().strip(),
            "product_name": self.var_product_name.get().strip(),
            "chrome_path": self.var_chrome.get().strip(),
            "profile_dir": self.var_profile.get().strip(),
            "port": self._int_var(self.var_port, 9222),
            "concurrency": self._int_var(self.var_conc, 2),
            "max_rps": self._float_var(self.var_rps, 8.0),
            "interval_sec": self._int_var(self.var_g_interval, 300),
            "lookback_min": self._int_var(self.var_g_lookback, 15),
            "auto_start": bool(self.var_auto.get()),
        })
        return cfg

    def _save_config(self, silent: bool = False) -> bool:
        try:
            cfg = self.aliyun.update_config(self._build_config())
            if not silent:
                self.var_login_status.set("配置已保存")
            self._refresh_tree()
            return True
        except Exception as exc:
            if not silent:
                messagebox.showerror("保存配置", str(exc), parent=self)
            return False

    def _on_save(self) -> None:
        if self._save_config():
            messagebox.showinfo("保存配置", "阿里云采集配置已保存。", parent=self)

    def _browse_chrome(self) -> None:
        p = filedialog.askopenfilename(title="选择 Chrome / Edge 可执行文件",
                                       filetypes=[("可执行文件", "*.exe"), ("所有文件", "*.*")],
                                       parent=self.winfo_toplevel())
        if p:
            self.var_chrome.set(p)

    def _browse_profile(self) -> None:
        p = filedialog.askdirectory(title="选择专用 Chrome 用户数据目录",
                                    initialdir=self.var_profile.get() or str(APP_DIR),
                                    parent=self.winfo_toplevel())
        if p:
            self.var_profile.set(p)

    # ---------------- device actions ----------------
    def _get_devices(self) -> list[dict]:
        return list(self.aliyun.snapshot()["config"].get("devices", []))

    def _selected_key(self) -> str:
        sel = self.tree.selection()
        return sel[0] if sel else ""

    def _add_device(self) -> None:
        snap_cfg = self.aliyun.snapshot()["config"]
        defaults = {
            "product_key": str(snap_cfg.get("product_key") or "").strip(),
            "product_name": str(snap_cfg.get("product_name") or "").strip(),
            "interval_sec": int(snap_cfg.get("interval_sec") or 300),
            "lookback_min": int(snap_cfg.get("lookback_min") or 15),
            "enabled": True,
        }
        dlg = CloudDeviceDialog(self, defaults=defaults,
                                product_keys=self._known_product_keys())
        self.wait_window(dlg)
        if not dlg.result:
            return
        dev = dlg.result
        key = cloud._device_key(dev)
        devices = self._get_devices()
        if any(cloud._device_key(d) == key for d in devices):
            messagebox.showwarning("添加设备", "该设备（同一 ProductKey + DeviceName）已存在", parent=self)
            return
        devices.append(dev)
        cfg = json.loads(json.dumps(self.aliyun.snapshot()["config"]))
        cfg["devices"] = devices
        try:
            self.aliyun.update_config(cfg)
            self.var_login_status.set("设备已添加并保存")
            self._reload_projects_if_needed()
            self._refresh_tree(force=True)
            self.tree.selection_set(key)
        except Exception as exc:
            messagebox.showerror("添加设备", str(exc), parent=self)

    def _add_batch_devices(self) -> None:
        snap_cfg = self.aliyun.snapshot()["config"]
        dlg = CloudBatchAddDialog(
            self,
            default_pk=str(snap_cfg.get("product_key") or ""),
            default_name=str(snap_cfg.get("product_name") or ""),
            default_interval=int(snap_cfg.get("interval_sec") or 300),
            default_lookback=int(snap_cfg.get("lookback_min") or 15),
            product_keys=self._known_product_keys())
        self.wait_window(dlg)
        if not dlg.result:
            return
        devices = self._get_devices()
        existing = {cloud._device_key(d) for d in devices}
        added: list[str] = []
        skipped = 0
        for item in dlg.result.get("items") or []:
            key = cloud._device_key(item)
            if key in existing:
                skipped += 1
                continue
            existing.add(key)
            devices.append(item)
            added.append(key.split("|")[-1])
        if not added:
            messagebox.showinfo("批量添加", "输入的设备都已存在，没有新增设备。", parent=self)
            return
        cfg = json.loads(json.dumps(self.aliyun.snapshot()["config"]))
        cfg["devices"] = devices
        try:
            self.aliyun.update_config(cfg)
            self._reload_projects_if_needed()
            self.var_login_status.set(f"已批量添加 {len(added)} 台设备" +
                                      (f"，跳过已有 {skipped} 台" if skipped else ""))
            self._refresh_tree(force=True)
            messagebox.showinfo("批量添加", f"已添加 {len(added)} 台设备" +
                                (f"，跳过已存在 {skipped} 台。" if skipped else "。") +
                                "\n对应设备子项目已创建。", parent=self)
        except Exception as exc:
            messagebox.showerror("批量添加", str(exc), parent=self)

    def _on_pick_devices(self) -> None:
        """读取云端全部设备列表，勾选后添加为采集设备并可直接提交拉取。"""
        snapshot_cfg = self.aliyun.snapshot()["config"]
        existing = {cloud._device_key(d) for d in snapshot_cfg.get("devices", [])}

        def loader(progress):
            return self.aliyun.list_all_devices(progress=progress)

        try:
            dlg = CloudDeviceListDialog(self, loader=loader, existing_keys=existing)
            self.wait_window(dlg)
            result = dlg.result
        except Exception as exc:
            messagebox.showerror("设备列表", str(exc), parent=self)
            return
        if not result:
            return
        selected = [dict(d) for d in (result.get("devices") or []) if d.get("device")]
        if not selected:
            return
        do_pull = bool(result.get("pull"))
        cfg = json.loads(json.dumps(self.aliyun.snapshot()["config"]))
        devices = list(cfg.get("devices") or [])
        known = {cloud._device_key(d) for d in devices}
        interval = int(cfg.get("interval_sec") or 300)
        lookback = int(cfg.get("lookback_min") or 15)
        added = 0
        skipped = 0
        for item in selected:
            key = cloud._device_key(item)
            if key in known:
                skipped += 1
                continue
            known.add(key)
            devices.append({
                "device": str(item.get("device") or "").strip(),
                "product_key": str(item.get("product_key") or "").strip(),
                "product_name": str(item.get("product_name") or "").strip(),
                "interval_sec": interval,
                "lookback_min": lookback,
                "enabled": True,
            })
            added += 1
        try:
            if added:
                cfg["devices"] = devices
                self.aliyun.update_config(cfg)
                self._reload_projects_if_needed()
                self._refresh_tree(force=True)
                try:
                    self.tree.selection_set(cloud._device_key(selected[0]))
                except Exception:
                    pass
            pulled = 0
            if do_pull:
                for item in selected:
                    key = cloud._device_key(item)
                    try:
                        if self.aliyun.trigger_device(key):
                            pulled += 1
                    except Exception:
                        pass
            parts: list[str] = []
            if added or skipped:
                part = f"从云端列表新增 {added} 台"
                if skipped:
                    part += f"，已有 {skipped} 台"
                parts.append(part)
            if do_pull:
                parts.append(f"已提交拉取 {pulled} 台")
            self.var_login_status.set("设备列表：" + "，".join(parts) if parts else "设备列表：没有变化")
            if not added and not do_pull:
                messagebox.showinfo("设备列表", "所选设备已全部在采集列表中，无需重复添加。", parent=self)
        except Exception as exc:
            messagebox.showerror("设备列表", str(exc), parent=self)

    def _edit_device(self) -> None:
        key = self._selected_key()
        if not key:
            messagebox.showinfo("编辑设备", "请先在列表中选择一台设备", parent=self)
            return
        devices = self._get_devices()
        idx = next((i for i, d in enumerate(devices) if cloud._device_key(d) == key), -1)
        if idx < 0:
            return
        old = devices[idx]
        dlg = CloudDeviceDialog(self, device=old,
                                product_keys=self._known_product_keys())
        self.wait_window(dlg)
        if not dlg.result:
            return
        new = dlg.result
        new_key = cloud._device_key(new)
        if new_key != key and any(cloud._device_key(d) == new_key for j, d in enumerate(devices) if j != idx):
            messagebox.showwarning("编辑设备", "修改后的设备与另一台设备重复", parent=self)
            return
        devices[idx] = new
        cfg = json.loads(json.dumps(self.aliyun.snapshot()["config"]))
        cfg["devices"] = devices
        try:
            self.aliyun.update_config(cfg)
            self.var_login_status.set("设备已保存")
            self._reload_projects_if_needed()
            self._refresh_tree(force=True)
            self.tree.selection_set(new_key)
        except Exception as exc:
            messagebox.showerror("编辑设备", str(exc), parent=self)

    def _delete_device(self) -> None:
        key = self._selected_key()
        if not key:
            messagebox.showinfo("删除设备", "请先选择一台设备", parent=self)
            return
        if not messagebox.askyesno("删除设备", f"确定删除设备 {key.split('|')[-1]}？\n"
                                  "（已拉取的数据与原始报文会保留）", parent=self):
            return
        devices = [d for d in self._get_devices() if cloud._device_key(d) != key]
        cfg = json.loads(json.dumps(self.aliyun.snapshot()["config"]))
        cfg["devices"] = devices
        self.aliyun.update_config(cfg)
        self._reload_projects_if_needed()
        self._refresh_tree(force=True)

    def _toggle_device(self) -> None:
        key = self._selected_key()
        if not key:
            return
        devices = self._get_devices()
        for d in devices:
            if cloud._device_key(d) == key:
                d["enabled"] = not bool(d.get("enabled", True))
                break
        cfg = json.loads(json.dumps(self.aliyun.snapshot()["config"]))
        cfg["devices"] = devices
        self.aliyun.update_config(cfg)
        self._refresh_tree()

    # ---------------- login / run / trigger ----------------
    def _ui(self, fn) -> None:
        # 后台线程只入队，由主线程轮询执行，避免从工作线程直接调用 Tk。
        self._ui_queue.append(fn)

    def _ui_poll(self) -> None:
        while self._ui_queue:
            fn = self._ui_queue.pop(0)
            try:
                fn()
            except Exception:
                pass
        try:
            if self.winfo_exists():
                self.after(40, self._ui_poll)
        except Exception:
            pass

    def _on_open_login(self) -> None:
        self._load_vars()
        old = getattr(self, "_login_dialog", None)
        if old is not None:
            try:
                if old.winfo_exists():
                    old.lift()
                    old.focus_force()
                    return
            except Exception:
                pass
            self._login_dialog = None

        dlg = tk.Toplevel(self)
        self._login_dialog = dlg
        dlg.title("阿里云账号登录")
        dlg.configure(bg=BG)
        dlg.resizable(False, False)
        try:
            dlg.transient(self)
        except Exception:
            pass

        saved_login: dict | None = None
        try:
            saved_login = self.aliyun.load_login_credentials()
        except Exception:                          # noqa: BLE001
            saved_login = None
        saved_login = saved_login if isinstance(saved_login, dict) else None
        saved_kind = str((saved_login or {}).get("account_type") or "ram").strip().lower()
        if saved_kind not in ("ram", "main"):
            saved_kind = "ram"
        user_var = tk.StringVar(value=str((saved_login or {}).get("username") or ""))
        pwd_var = tk.StringVar(value=str((saved_login or {}).get("password") or ""))
        sms_var = tk.StringVar()
        kind_var = tk.StringVar(value=saved_kind)
        save_var = tk.BooleanVar(value=bool(saved_login))
        auto_login_after: list[str | None] = [None]
        status_var = tk.StringVar(
            value=("已读取本机加密保存的账号密码，正在自动登录…" if saved_login
                   else "请输入账号和密码。登录在后台无界面完成，不会打开浏览器。"))
        state = {"busy": False, "closed": False, "sms": False,
                 "has_saved": bool(saved_login)}

        def close_dialog() -> None:
            if state["closed"]:
                return
            state["closed"] = True
            try:
                pwd_var.set("")
                sms_var.set("")
            except Exception:
                pass
            try:
                dlg.grab_release()
            except Exception:
                pass
            try:
                dlg.destroy()
            except Exception:
                pass
            if getattr(self, "_login_dialog", None) is dlg:
                self._login_dialog = None

        tk.Label(dlg, text="阿里云账号登录", bg=BG, fg=INK,
                 font=("Microsoft YaHei UI", 12, "bold")).pack(anchor="w", padx=18, pady=(14, 2))
        tk.Label(
            dlg,
            text="密码不保存到配置或日志（勾选下方选项后仅在本机专用配置目录中用 Windows "
                 "加密保存，下次自动登录到验证码步骤）。若账号登录后需要手机短信验证，"
                 "可在本窗口点击「发送验证码」并输入 6 位验证码；扫码、虚拟 MFA 或图形验证码"
                 "暂不支持。",
            bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8),
            wraplength=540, justify="left",
        ).pack(anchor="w", padx=18, pady=(0, 8))

        form = tk.Frame(dlg, bg=BG)
        form.pack(fill="x", padx=18)
        tk.Label(form, text="账号类型", bg=BG, fg=INK, font=UI,
                 width=10, anchor="e").grid(row=0, column=0, sticky="e", padx=(0, 6), pady=4)
        type_row = tk.Frame(form, bg=BG)
        type_row.grid(row=0, column=1, sticky="w")
        rb_ram = tk.Radiobutton(type_row, text="RAM 用户", variable=kind_var, value="ram",
                                bg=BG, activebackground=BG, selectcolor="white", font=UI)
        rb_ram.pack(side="left")
        rb_main = tk.Radiobutton(type_row, text="主账号", variable=kind_var, value="main",
                                 bg=BG, activebackground=BG, selectcolor="white", font=UI)
        rb_main.pack(side="left", padx=(14, 0))
        type_btns = (rb_ram, rb_main)

        tk.Label(form, text="阿里云账号", bg=BG, fg=INK, font=UI,
                 width=10, anchor="e").grid(row=1, column=0, sticky="e", padx=(0, 6), pady=4)
        user_ent = tk.Entry(form, textvariable=user_var, width=44, font=UI,
                            relief="solid", bd=1, bg="white")
        user_ent.grid(row=1, column=1, sticky="w", pady=4)

        tk.Label(form, text="密码", bg=BG, fg=INK, font=UI,
                 width=10, anchor="e").grid(row=2, column=0, sticky="e", padx=(0, 6), pady=4)
        pwd_ent = tk.Entry(form, textvariable=pwd_var, width=44, font=UI, show="•",
                           relief="solid", bd=1, bg="white")
        pwd_ent.grid(row=2, column=1, sticky="w", pady=4)

        sms_row = tk.Frame(form, bg=BG)
        sms_row.grid(row=3, column=0, columnspan=2, sticky="w", pady=4)
        tk.Label(sms_row, text="验证码", bg=BG, fg=INK, font=UI,
                 width=10, anchor="e").pack(side="left", padx=(0, 6))
        sms_ent = tk.Entry(sms_row, textvariable=sms_var, width=20, font=UI,
                           relief="solid", bd=1, bg="white")
        sms_ent.pack(side="left", padx=(0, 6))
        btn_sms = ttk.Button(sms_row, text="发送验证码", command=lambda: send_sms())
        btn_sms.pack(side="left")
        sms_row.grid_remove()

        save_row = tk.Frame(form, bg=BG)
        save_row.grid(row=4, column=0, columnspan=2, sticky="w", pady=(2, 4))
        save_cb = ttk.Checkbutton(
            save_row, text="在本机加密保存账号密码（下次自动登录到验证码步骤）",
            variable=save_var)
        save_cb.pack(side="left")
        btn_clear_saved = ttk.Button(save_row, text="清除已保存",
                                     command=lambda: clear_saved())
        btn_clear_saved.pack(side="left", padx=(10, 0))
        btn_clear_saved.configure(state="normal" if saved_login else "disabled")

        tk.Label(
            dlg,
            text="RAM 用户格式：用户名@默认域名 或 用户名@企业别名（例如 name@company.onaliyun.com）。",
            bg=BG, fg=SUB, font=("Microsoft YaHei UI", 8), wraplength=510, justify="left",
        ).pack(anchor="w", padx=18, pady=(7, 3))
        status_lbl = tk.Label(dlg, textvariable=status_var, bg=BG, fg=SUB,
                              font=("Microsoft YaHei UI", 8), wraplength=510,
                              justify="left", anchor="w")
        status_lbl.pack(fill="x", padx=18, pady=(1, 4))

        btns = tk.Frame(dlg, bg=BG)
        btns.pack(fill="x", padx=18, pady=(2, 14))
        btn_cancel = ttk.Button(btns, text="取消", command=close_dialog)
        btn_cancel.pack(side="right", padx=(6, 0))
        btn_ok = ttk.Button(btns, text="登录")
        btn_ok.pack(side="right")

        def set_busy(busy: bool) -> None:
            state["busy"] = busy
            if state["closed"]:
                return
            flag = "disabled" if busy else "normal"
            btn_ok.configure(state=flag)
            btn_cancel.configure(state=flag)
            if state["sms"]:
                btn_sms.configure(state=flag)
            try:
                save_cb.configure(
                    state="disabled" if (busy or state["sms"]) else "normal")
                btn_clear_saved.configure(
                    state="normal"
                    if (not busy and not state["sms"] and state["has_saved"])
                    else "disabled")
            except Exception:                      # noqa: BLE001
                pass

        def fit_dialog() -> None:
            try:
                dlg.update_idletasks()
                w = max(560, dlg.winfo_reqwidth())
                h = dlg.winfo_reqheight()
                dlg.geometry(f"{w}x{h}+{dlg.winfo_x()}+{dlg.winfo_y()}")
            except Exception:
                pass

        def finish_ok(text: str) -> None:
            try:
                pwd_var.set("")
                sms_var.set("")
            except Exception:
                pass
            self.var_login_status.set(text)
            if not state["closed"]:
                state["busy"] = False
                status_var.set(text)
                close_dialog()

        def clear_saved() -> None:
            if state["busy"] or state["closed"]:
                return
            aid = auto_login_after[0]
            if aid is not None:
                try:
                    dlg.after_cancel(aid)
                except Exception:                  # noqa: BLE001
                    pass
                auto_login_after[0] = None
            try:
                self.aliyun.clear_login_credentials()
            except Exception as exc:               # noqa: BLE001
                status_lbl.configure(fg="#B3261E")
                status_var.set(f"清除已保存账号密码失败：{exc}")
                return
            state["has_saved"] = False
            try:
                save_var.set(False)
                pwd_var.set("")
            except Exception:                      # noqa: BLE001
                pass
            status_lbl.configure(fg=SUB)
            status_var.set("已清除本机保存的账号密码。")
            self.var_login_status.set("已清除本机保存的账号密码")
            try:
                btn_clear_saved.configure(state="disabled")
            except Exception:                      # noqa: BLE001
                pass

        def enter_sms_stage() -> None:
            if state["closed"]:
                return
            state["sms"] = True
            state["busy"] = False
            try:
                pwd_var.set("")
            except Exception:
                pass
            user_ent.configure(state="disabled")
            pwd_ent.configure(state="disabled")
            for rb in type_btns:
                rb.configure(state="disabled")
            sms_row.grid()
            btn_ok.configure(text="提交验证码")
            set_busy(False)
            status_lbl.configure(fg=INK)
            status_var.set("该账号需要手机短信验证：请点击「发送验证码」，"
                           "输入手机收到的 6 位数字验证码后点击「提交验证码」。")
            self.var_login_status.set("需要手机短信验证码")
            fit_dialog()
            sms_ent.focus_set()

        def submit(_event=None) -> None:
            if state["busy"] or state["closed"]:
                return
            if state["sms"]:
                code = "".join(sms_var.get().split())
                if len(code) != 6 or not code.isdigit():
                    status_lbl.configure(fg="#B3261E")
                    status_var.set("请输入 6 位数字验证码。")
                    sms_ent.focus_set()
                    return
                set_busy(True)
                status_lbl.configure(fg=SUB)
                status_var.set("正在提交短信验证码，请稍候…")
                self.var_login_status.set("正在提交短信验证码…")

                def sms_task() -> None:
                    try:
                        res = self.aliyun.verify_login_sms(code)
                    except Exception as exc:
                        err = str(exc) or "验证失败"

                        def sms_failed() -> None:
                            self.var_login_status.set(f"未通过：{err}")
                            if state["closed"]:
                                return
                            try:
                                sms_var.set("")
                                set_busy(False)
                                status_lbl.configure(fg="#B3261E")
                                status_var.set(f"验证失败：{err}")
                                sms_ent.focus_set()
                            except Exception:
                                pass

                        self._ui(sms_failed)
                        return
                    text = "已处于登录状态，可以开始拉取" if (res or {}).get("already") \
                        else "登录成功，可以开始拉取"
                    self._ui(lambda: finish_ok(text))

                threading.Thread(target=sms_task, name="aliyun-sms-verify", daemon=True).start()
                return

            username = user_var.get().strip()
            password = pwd_var.get()
            account_type = kind_var.get().strip() or "ram"
            save_requested = bool(save_var.get())
            if not username:
                status_lbl.configure(fg="#B3261E")
                status_var.set("请输入阿里云账号。")
                user_ent.focus_set()
                return
            if not password:
                status_lbl.configure(fg="#B3261E")
                status_var.set("请输入阿里云密码。")
                pwd_ent.focus_set()
                return
            set_busy(True)
            status_lbl.configure(fg=SUB)
            status_var.set("正在后台登录阿里云，请稍候…（不会打开浏览器窗口）")
            self.var_login_status.set("正在后台登录阿里云…")

            def task() -> None:
                try:
                    res = self.aliyun.login(username, password, account_type)
                except Exception as exc:
                    err = str(exc) or "登录失败"

                    def failed() -> None:
                        self.var_login_status.set(f"未通过：{err}")
                        if state["closed"]:
                            return
                        try:
                            pwd_var.set("")
                            set_busy(False)
                            status_lbl.configure(fg="#B3261E")
                            status_var.set(f"登录失败：{err}")
                        except Exception:
                            pass

                    self._ui(failed)
                    return

                try:
                    if save_requested:
                        state["has_saved"] = bool(
                            self.aliyun.save_login_credentials(
                                username, password, account_type))
                    else:
                        self.aliyun.clear_login_credentials()
                        state["has_saved"] = False
                except Exception:                  # noqa: BLE001
                    pass
                if (res or {}).get("sms_required"):
                    self._ui(enter_sms_stage)
                    return

                text = "已处于登录状态，可以开始拉取" if (res or {}).get("already") \
                    else "登录成功，可以开始拉取"

                def done() -> None:
                    pwd_var.set("")
                    self.var_login_status.set(text)
                    if not state["closed"]:
                        state["busy"] = False
                        status_var.set(text)
                        close_dialog()

                self._ui(done)

            threading.Thread(target=task, name="aliyun-login", daemon=True).start()

        def send_sms() -> None:
            if state["busy"] or state["closed"] or not state["sms"]:
                return
            set_busy(True)
            status_lbl.configure(fg=SUB)
            status_var.set("正在向手机发送验证码，请稍候…")
            self.var_login_status.set("正在发送短信验证码…")

            def sms_send_task() -> None:
                try:
                    res = self.aliyun.send_login_sms()
                except Exception as exc:
                    err = str(exc) or "发送失败"

                    def failed() -> None:
                        self.var_login_status.set(f"验证码发送未通过：{err}")
                        if state["closed"]:
                            return
                        try:
                            set_busy(False)
                            status_lbl.configure(fg="#B3261E")
                            status_var.set(f"发送失败：{err}")
                        except Exception:
                            pass

                    self._ui(failed)
                    return
                msg = str((res or {}).get("message") or "验证码已发送到手机，请查收短信。")

                def sent() -> None:
                    if state["closed"]:
                        return
                    try:
                        set_busy(False)
                        status_lbl.configure(fg=INK)
                        status_var.set(msg)
                        self.var_login_status.set("验证码已发送，请查收手机短信")
                        sms_ent.focus_set()
                    except Exception:
                        pass

                self._ui(sent)

            threading.Thread(target=sms_send_task, name="aliyun-sms-send", daemon=True).start()

        btn_ok.configure(command=submit)
        user_ent.bind("<Return>", submit)
        pwd_ent.bind("<Return>", submit)
        sms_ent.bind("<Return>", submit)
        dlg.protocol("WM_DELETE_WINDOW", close_dialog)
        dlg.update_idletasks()
        w = max(560, dlg.winfo_reqwidth())
        h = dlg.winfo_reqheight()
        try:
            x = self.winfo_rootx() + max(0, (self.winfo_width() - w) // 2)
            y = self.winfo_rooty() + max(0, (self.winfo_height() - h) // 2)
            dlg.geometry(f"{w}x{h}+{x}+{y}")
            dlg.grab_set()
        except Exception:
            pass
        if saved_login:
            auto_login_after[0] = dlg.after(280, submit)
        else:
            dlg.after(100, user_ent.focus_set)

    def _on_check_login(self, auto: bool = False) -> None:
        self.var_login_status.set("正在自动恢复上次登录…" if auto else "正在检测阿里云登录…")

        def task() -> None:
            should_login = False
            try:
                self.aliyun.check_login()
                text = ("已自动恢复上次登录，无需重新输入账号密码" if auto
                        else "已登录，可以开始拉取")
            except Exception as exc:
                text = f"未通过：{exc}"
                if auto:
                    try:
                        should_login = self.aliyun.has_saved_login()
                    except Exception:              # noqa: BLE001
                        should_login = False

            def apply() -> None:
                self.var_login_status.set(text)
                if should_login and getattr(self, "_login_dialog", None) is None:
                    self._on_open_login()

            self._ui(apply)

        threading.Thread(target=task, name="aliyun-check-login", daemon=True).start()

    def _reload_projects_if_needed(self) -> None:
        try:
            before = len(self.app.project_store.projects)
            self.aliyun.ensure_project()
            store = self.app.project_store
            cids = cloud.cloud_parent_ids(store)
            after = len(store.projects)
            for pid in cids:
                if store.children(pid):
                    self.app._expanded_projects.add(pid)
            cur_id = str(self.app.current_project.get("id") or "")
            if cur_id in cids and store.children(cur_id):
                pick = self.app._preferred_cloud_child(cur_id)
                if pick is not None:
                    self.app.switch_project(pick["id"])
                    return
            if after != before or not cids:
                self.app._reload_projects()
            else:
                # 子项目内容/名称可能变化，刷新树结构以显示新增设备节点
                self.app._reload_projects()
        except Exception:
            pass

    def _on_start(self) -> None:
        self._load_vars()
        try:
            self.aliyun.start()
            self.var_running.set("定时采集：运行中")
            self._reload_projects_if_needed()
        except Exception as exc:
            self.var_login_status.set(f"启动失败：{exc}")
            messagebox.showwarning("启动定时采集", str(exc), parent=self)
        self._refresh_buttons()
        self._refresh_tree()

    def _on_stop(self) -> None:
        self.aliyun.stop()
        self.var_running.set("定时采集：未启动")
        self._refresh_buttons()

    def _on_trigger_all(self) -> None:
        self._load_vars()
        try:
            started = self.aliyun.trigger_now()
            if started:
                self.var_login_status.set("已提交手动拉取（正在拉取的设备自动跳过）")
            else:
                self.var_login_status.set("已有拉取任务在运行，请稍候")
            self._reload_projects_if_needed()
        except Exception as exc:
            self.var_login_status.set(f"手动拉取失败：{exc}")
            messagebox.showerror("立即拉取", str(exc), parent=self)

    def _on_trigger_selected(self) -> None:
        key = self._selected_key()
        if not key:
            messagebox.showinfo("立即拉取", "请先选择一台设备", parent=self)
            return
        self._load_vars()
        try:
            started = self.aliyun.trigger_device(key)
            if started:
                self.var_login_status.set(f"已提交手动拉取：{key.split('|')[-1]}")
            else:
                self.var_login_status.set("该设备正在拉取中，请稍候")
            self._reload_projects_if_needed()
        except Exception as exc:
            self.var_login_status.set(f"手动拉取失败：{exc}")
            messagebox.showerror("立即拉取", str(exc), parent=self)

    def _open_project_dir(self) -> None:
        try:
            store, rec = cloud.ensure_cloud_project(APP_DIR, self.app.project_store)
            self._reload_projects_if_needed()
            path = store.path_of(rec)
            path.mkdir(parents=True, exist_ok=True)
            os.startfile(str(path))
        except Exception as exc:
            messagebox.showerror("打开目录", str(exc), parent=self)

    # ---------------- refresh ----------------
    def _pick_progress(self, snap: dict) -> dict | None:
        progs = snap.get("progress") or {}
        if not isinstance(progs, dict) or not progs:
            return None
        sel = self._selected_key()
        if sel and isinstance(progs.get(sel), dict):
            return progs[sel]
        for p in progs.values():
            if isinstance(p, dict) and p.get("phase") in ("list", "fetch"):
                return p
        for d in (snap.get("config") or {}).get("devices", []):
            key = cloud._device_key(d)
            if isinstance(progs.get(key), dict):
                return progs[key]
        return next((p for p in progs.values() if isinstance(p, dict)), None)

    def _refresh_progress(self, snap: dict | None = None) -> None:
        try:
            if snap is None:
                snap = self.aliyun.snapshot()
            p = self._pick_progress(snap)
            if not p:
                self.progress_bar.configure(value=0)
                self.var_progress.set("等待拉取")
                return
            pct = max(0.0, min(100.0, float(p.get("percent") or 0.0)))
            self.progress_bar.configure(value=pct)
            dev = str(p.get("device") or "")
            phase = str(p.get("phase") or "")
            label = str(p.get("text") or "")
            if phase == "error":
                txt = f"{dev} · 失败" if dev else "失败"
            else:
                txt = f"{dev} · {pct:.1f}% · {label}".rstrip(" ·")
            self.var_progress.set(txt)
        except Exception:
            pass

    def _refresh_tree(self, force: bool = False) -> None:
        try:
            snap = self.aliyun.snapshot()
            devices = snap["config"].get("devices", [])
            selected = set(self.tree.selection())
            if force:
                for iid in self.tree.get_children(""):
                    self.tree.delete(iid)
            keys = set()
            for d in devices:
                key = cloud._device_key(d)
                keys.add(key)
                last = str(d.get("last_pull") or "")
                err = str(d.get("last_error") or "")
                note = str(d.get("last_note") or "")
                if err:
                    status = "错误：" + err
                elif note:
                    status = note
                elif last:
                    status = "正常"
                else:
                    status = "尚未拉取"
                vals = (
                    "☑" if d.get("enabled", True) else "☐",
                    str(d.get("device") or ""),
                    str(d.get("product_name") or d.get("product_key") or ""),
                    str(d.get("interval_sec") or ""),
                    str(d.get("lookback_min") or ""),
                    last[-19:] if last else "—",
                    str(d.get("last_added", 0)),
                    status,
                )
                if self.tree.exists(key):
                    self.tree.item(key, values=vals)
                else:
                    self.tree.insert("", "end", iid=key, values=vals)
            for iid in list(self.tree.get_children("")):
                if iid not in keys:
                    self.tree.delete(iid)
            if selected:
                keep = [k for k in selected if self.tree.exists(k)]
                if keep:
                    self.tree.selection_set(keep)
        except Exception:
            pass

    def _refresh_events(self, force: bool = False) -> None:
        try:
            events = self.aliyun.snapshot().get("events", [])
            sig = (len(events), events[-1]["seq"] if events else 0)
            if not force and sig == self._last_events_sig:
                return
            self._last_events_sig = sig
            lines = [f"[{e.get('time', '')}] {e.get('text', '')}" for e in events]
            text = "\n".join(lines) if lines else "暂无云采集事件。配置设备并登录后点击「立即拉取全部」开始。"
            self.log_text.configure(state="normal")
            self.log_text.delete("1.0", "end")
            self.log_text.insert("end", text)
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        except Exception:
            pass

    def _refresh_buttons(self) -> None:
        running = self.aliyun.is_running()
        try:
            self.btn_start.configure(state="disabled" if running else "normal")
            self.btn_stop.configure(state="normal" if running else "disabled")
        except Exception:
            pass
        self.var_running.set("定时采集：运行中" if running else "定时采集：未启动")

    def _tick(self) -> None:
        try:
            self._refresh_tree()
            self._refresh_progress()
            self._refresh_events()
            self._refresh_buttons()
        except Exception:
            pass
        try:
            self.after(1000, self._tick)
        except Exception:
            pass

    def on_shown(self) -> None:
        if not self._shown_once:
            self._shown_once = True
            self._reload_projects_if_needed()
            try:
                has_saved_login = self.aliyun.has_saved_login()
            except Exception:                      # noqa: BLE001
                has_saved_login = False
            if bool(self.var_auto.get()) and not self.aliyun.is_running():
                self._auto_started = True
                try:
                    self.aliyun.start()
                except Exception as exc:
                    self.var_login_status.set(f"自动启动失败：{exc}")
                try:
                    has_saved_session = self.aliyun.has_saved_session()
                except Exception:
                    has_saved_session = False
                if has_saved_login or has_saved_session:
                    self._on_check_login(auto=True)
            elif not self.aliyun.is_running():
                try:
                    has_saved = self.aliyun.has_saved_session()
                except Exception:
                    has_saved = False
                if has_saved_login or has_saved:
                    self._on_check_login(auto=True)
        self._refresh_tree()
        self._refresh_events()
        self._refresh_buttons()

    def shutdown(self) -> None:
        try:
            self.aliyun.shutdown()
        except Exception:
            pass


_SINGLE_INSTANCE_HANDLE = None


def _acquire_single_instance(mutex_name: str = r"Local\DataProcessingWorkbench.SingleInstance") -> bool:
    """同一 Windows 会话内只允许一个工作台实例；返回 False 表示已有实例。"""
    global _SINGLE_INSTANCE_HANDLE
    if os.name != "nt":
        return True
    if _SINGLE_INSTANCE_HANDLE:
        return True
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_bool
        handle = k32.CreateMutexW(None, True, mutex_name)
        err = ctypes.get_last_error()
        if not handle:
            return True
        if err == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            return False
        _SINGLE_INSTANCE_HANDLE = handle
        return True
    except Exception:
        return True


def _show_already_running() -> None:
    try:
        import ctypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.MessageBoxW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                       ctypes.c_wchar_p, ctypes.c_uint]
        user32.MessageBoxW.restype = ctypes.c_int
        user32.MessageBoxW(None,
                           "数据处理工作台已经在运行，请先关闭已打开的窗口后再启动。",
                           "数据处理工作台", 0x40)
    except Exception:
        pass


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="数据处理工作台")
    ap.add_argument("--demo", default="", help="用一份 CSV 回放实时页")
    ap.add_argument("files", nargs="*", help="启动时直接打开的 .txt 数据文件（解析页）")
    ap.add_argument("--db-import", nargs="+", default=None,
                    help="把这些文件导入数据库后退出（适合批量/定时导入）")
    ap.add_argument("--uninstall", action="store_true", help="卸载本程序（安装包注册的入口）")
    ap.add_argument("--selftest", action="store_true", help="自检依赖是否齐全（打包后排查用）")
    args = ap.parse_args()

    if args.selftest:
        return _selftest()

    if args.uninstall:
        return _uninstall()

    if args.db_import:
        return _batch_import(args.db_import)

    if not _acquire_single_instance():
        _show_already_running()
        return 1

    app = App(demo=args.demo or None)
    if args.demo:
        app.after(500, lambda: app.tab_mon.replay_file(Path(args.demo)))
    if args.files:
        first = Path(args.files[0])
        app.after(400, lambda: app.tab_parse.open_path(first))
        app.after(500, lambda: app.select_analysis_tab(0))
    app.mainloop()
    return 0


def _log_exception(exc_type, exc, tb) -> None:
    """打包成 exe 后没有控制台，异常只能落到日志里。"""
    import traceback as _tb
    with open(APP_DIR / "启动错误.log", "a", encoding="utf-8") as fh:
        fh.write(dt.datetime.now().isoformat() + "\n")
        fh.write("".join(_tb.format_exception(exc_type, exc, tb)) + "\n")


if __name__ == "__main__":
    sys.excepthook = _log_exception
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        import traceback as _tb
        _log_exception(*sys.exc_info())
        raise SystemExit(1)
