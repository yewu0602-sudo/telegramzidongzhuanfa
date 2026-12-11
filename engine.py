from __future__ import annotations
import html as html_lib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import random
import re
import sys
import threading
import time
from bs4 import BeautifulSoup, NavigableString, Tag
import httpx

HAS_TRAY = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "tg_forwarder_config.json")
BACKUP_DIR = os.path.join(BASE_DIR, "backups")
os.makedirs(BACKUP_DIR, exist_ok=True)
LOG_DIR = os.path.join(BASE_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOG_DIR, "console.log")
import hashlib

HEARTBEAT_FILE = os.path.join(LOG_DIR, "heartbeat.json")
DEDUP_FILE = os.path.join(LOG_DIR, "published_dedup.json")

DEFAULT_CONFIG = {
    "bot_token": "",
    "proxy_url": "",
    "poll_interval": 45,
    "jitter_seconds": 8,
    "heartbeat_interval": 15,
    "retry_base_delay": 5,
    "retry_max_delay": 120,
    "preserve_html": True,
    "minimize_to_tray_on_close": True,
    "blacklist_keywords": [],
    "whitelist_keywords": [],
    "strip_patterns": [],
    "custom_header": "",
    "custom_footer": "",
    "source_channels": {},  # {"source_chan": {"last_msg_id": None, "targets": [], "paused": False, "stats": {"published": 0, "filtered": 0, "failed": 0, "last_error": ""}}}
    "dest_channels": [],    # ["@my_channel"]
}


def setup_rotating_logger() -> logging.Logger:
    logger = logging.getLogger("tg_console_v5")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        handler = RotatingFileHandler(
            LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    return logger


DISK_LOGGER = setup_rotating_logger()


def smart_split_text(text: str, limit: int) -> list[str]:
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks = []
    rest = text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        if cut < int(limit * 0.4):
            cut = rest.rfind("。", 0, limit)
        if cut < int(limit * 0.4):
            cut = rest.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    if rest:
        chunks.append(rest)
    return [c for c in chunks if c]


def extract_telegram_html(element: Tag | None) -> tuple[str, str]:
    """返回 (plain_text, telegram_safe_html)，并将连续 hashtag 合并为一行"""
    if not element:
        return "", ""

    block_tags = {
        "div", "p", "section", "article", "header", "footer",
        "ul", "ol", "li"
    }

    def _render(node) -> str:
        if isinstance(node, NavigableString):
            return html_lib.escape(str(node))

        if not isinstance(node, Tag):
            return ""

        name = node.name.lower()

        if name == "br":
            return "\n"

        inner_parts = []
        for child in node.children:
            inner_parts.append(_render(child))
        inner = "".join(inner_parts)

        if not inner:
            return ""

        if name in ("b", "strong"):
            inner = f"<b>{inner}</b>"
        elif name in ("i", "em"):
            inner = f"<i>{inner}</i>"
        elif name in ("u", "ins"):
            inner = f"<u>{inner}</u>"
        elif name in ("s", "strike", "del"):
            inner = f"<s>{inner}</s>"
        elif name == "code":
            inner = f"<code>{inner}</code>"
        elif name == "pre":
            inner = f"<pre>{inner}</pre>"
        elif name == "blockquote":
            inner = f"<blockquote>{inner}</blockquote>"
        elif name == "span" and "tg-spoiler" in (node.get("class") or []):
            inner = f"<tg-spoiler>{inner}</tg-spoiler>"
        elif name == "a":
            href = (node.get("href") or "").strip()
            if href.startswith(("http://", "https://", "tg://")):
                inner = (
                    f'<a href="{html_lib.escape(href, quote=True)}">'
                    f'{inner}</a>'
                )

        if name in block_tags:
            return "\n" + inner + "\n"

        return inner

    rendered = _render(element).strip()

    # 规范化换行，但保留正文段落间距
    rendered = re.sub(r"[ \t]*\n[ \t]*", "\n", rendered)
    rendered = re.sub(r"\n{3,}", "\n\n", rendered)

    # 按行处理：连续 hashtag 行合并，普通正文不受影响
    lines = rendered.split("\n")
    result_lines = []
    hashtag_group = []

    def _visible_text(html_line: str) -> str:
        soup = BeautifulSoup(html_line, "html.parser")
        return soup.get_text("", strip=True)

    def _is_hashtag_line(html_line: str) -> bool:
        text = _visible_text(html_line).strip()

        if not text:
            return False

        # 支持单个或多个 hashtag，也支持末尾跟国旗 emoji
        return bool(
            re.fullmatch(
                r"(?:#[^\s#]+(?:\s+#[^\s#]+)*)(?:\s+[\U0001F1E6-\U0001F1FF]{2})?",
                text
            )
        )

    def _flush_hashtags():
        if hashtag_group:
            result_lines.append(" ".join(hashtag_group))
            hashtag_group.clear()

    for line in lines:
        stripped = line.strip()

        if not stripped:
            _flush_hashtags()
            if not result_lines or result_lines[-1] != "":
                result_lines.append("")
            continue

        if _is_hashtag_line(stripped):
            hashtag_group.append(stripped)
        else:
            _flush_hashtags()
            result_lines.append(stripped)

    _flush_hashtags()

    rendered = "\n".join(result_lines).strip()
    rendered = re.sub(r"\n{3,}", "\n\n", rendered)

    # 从最终 HTML 提取纯文本，确保两种发送模式内容一致
    plain_soup = BeautifulSoup(rendered, "html.parser")
    plain_text = plain_soup.get_text("\n", strip=True)

    return plain_text, rendered



class TgWebConsoleApp:
    def __init__(self, root: tk.Tk, auto_start: bool = False):
        self.root = root
        self.root.title("Telegram 公开频道全能采集 & 手动/自动发布控制台（v7 锁文件+自动端口版）")
        self.root.geometry("1160x820")

        self.config = self.load_config()
        self.stop_event = threading.Event()
        self.worker_thread: threading.Thread | None = None
        self.heartbeat_thread: threading.Thread | None = None
        self._config_lock = threading.Lock()
        self._consecutive_errors = 0
        self._hb_failures = 0
        self._last_work_ts = time.time()
        self._is_running = False
        self._stats = {"published": 0, "filtered": 0, "failed": 0}
        self._fetched_cache: dict[str, list[dict]] = {}
        self._tray_icon = None
        self._load_dedup_store()

        self._build_ui()
        self._refresh_lists()
        self._start_heartbeat_loop()
        self._init_system_tray()
        self.append_log(
            "控制台 v6 已就绪：仅转发视频/动图与图片等媒体素材，不再转发文件/文档附件；同时保留图视混排、外链预览、配置导入/导出与备份、单频道统计与日志清空、关闭最小化到托盘。"
        )

        if auto_start and self.config.get("bot_token") and self.config.get("source_channels") and self.config.get("dest_channels"):
            self.root.after(500, self.start_worker)

        self.root.protocol("WM_DELETE_WINDOW", self.on_close_button)

    def _default_channel_meta(self) -> dict:
        return {
            "last_msg_id": None,
            "targets": [],
            "paused": False,
            "stats": {"published": 0, "filtered": 0, "failed": 0, "last_error": ""},
        }

    def _write_heartbeat_file(self, status: str) -> None:
        try:
            payload = {
                "pid": os.getpid(),
                "ts": time.time(),
                "time_str": time.strftime("%Y-%m-%d %H:%M:%S"),
                "running": self._is_running,
                "last_work_ts": self._last_work_ts,
                "status": status,
                "stats": dict(self._stats),
            }
            tmp = HEARTBEAT_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, HEARTBEAT_FILE)
        except Exception:
            pass

    def _normalize_config_dict(self, data: dict) -> dict:
        merged = {**DEFAULT_CONFIG, **(data if isinstance(data, dict) else {})}
        if not isinstance(merged.get("source_channels"), dict):
            merged["source_channels"] = {}
        for k, v in list(merged["source_channels"].items()):
            base = self._default_channel_meta()
            if isinstance(v, dict):
                base["last_msg_id"] = v.get("last_msg_id")
                base["targets"] = list(v.get("targets") or [])
                base["paused"] = bool(v.get("paused", False))
                st = v.get("stats") or {}
                if isinstance(st, dict):
                    base["stats"] = {
                        "published": int(st.get("published", 0) or 0),
                        "filtered": int(st.get("filtered", 0) or 0),
                        "failed": int(st.get("failed", 0) or 0),
                        "last_error": str(st.get("last_error") or ""),
                    }
            merged["source_channels"][k] = base

        if not isinstance(merged.get("dest_channels"), list):
            merged["dest_channels"] = []
        for list_key in ("blacklist_keywords", "whitelist_keywords", "strip_patterns"):
            if not isinstance(merged.get(list_key), list):
                merged[list_key] = []
        return merged

    def load_config(self) -> dict:
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return self._normalize_config_dict(data)
            except Exception as e:
                DISK_LOGGER.info(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] 读取配置失败: {e}")
        return json.loads(json.dumps(DEFAULT_CONFIG))

    def _create_backup_snapshot(self, tag: str = "auto") -> str | None:
        try:
            if not os.path.exists(CONFIG_FILE):
                return None
            ts = time.strftime("%Y%m%d_%H%M%S")
            bpath = os.path.join(BACKUP_DIR, f"config_{tag}_{ts}.json")
            with open(CONFIG_FILE, "r", encoding="utf-8") as src, open(bpath, "w", encoding="utf-8") as dst:
                dst.write(src.read())
            # 仅保留最近 20 份备份
            backups = sorted(
                [os.path.join(BACKUP_DIR, fn) for fn in os.listdir(BACKUP_DIR) if fn.endswith(".json")],
                key=os.path.getmtime,
            )
            for old_f in backups[:-20]:
                try:
                    os.remove(old_f)
                except Exception:
                    pass
            return bpath
        except Exception as e:
            self.append_log(f"创建配置备份失败: {e}")
            return None

    def _parse_lines_to_list(self, text_widget: tk.Text) -> list[str]:
        raw = text_widget.get("1.0", tk.END)
        return [line.strip() for line in raw.splitlines() if line.strip()]

    def save_config(self, sync_from_ui: bool = True, create_backup: bool = False) -> None:
        with self._config_lock:
            if sync_from_ui:
                self.config["bot_token"] = self.token_var.get().strip()
                self.config["proxy_url"] = self.proxy_var.get().strip()
                self.config["preserve_html"] = bool(self.preserve_html_var.get())
                if hasattr(self, "tray_close_var"):
                    self.config["minimize_to_tray_on_close"] = bool(self.tray_close_var.get())
                try:
                    interval = int(self.interval_var.get().strip())
                    self.config["poll_interval"] = max(10, interval)
                except ValueError:
                    self.config["poll_interval"] = 45
                    self.interval_var.set("45")

                if hasattr(self, "blacklist_text"):
                    self.config["blacklist_keywords"] = self._parse_lines_to_list(self.blacklist_text)
                    self.config["whitelist_keywords"] = self._parse_lines_to_list(self.whitelist_text)
                    self.config["strip_patterns"] = self._parse_lines_to_list(self.strip_text)
                    self.config["custom_header"] = self.header_var.get()
                    self.config["custom_footer"] = self.footer_var.get()

            if create_backup:
                self._create_backup_snapshot(tag="save")

            tmp_path = CONFIG_FILE + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self.config, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, CONFIG_FILE)

    def export_config_dialog(self) -> None:
        self.save_config(sync_from_ui=True)
        include_secret = messagebox.askyesno(
            "导出选项",
            "是否在导出文件中包含敏感信息（Bot Token 与代理地址）？\n\n选“是”：完整备份（可原样恢复）\n选“否”：脱敏导出（适合分享规则或模板）",
        )
        with self._config_lock:
            snap = json.loads(json.dumps(self.config))
        if not include_secret:
            snap["bot_token"] = ""
            snap["proxy_url"] = ""

        default_name = f"tg_forwarder_export_{time.strftime('%Y%m%d_%H%M%S')}.json"
        path = filedialog.asksaveasfilename(
            title="导出配置文件",
            initialfile=default_name,
            defaultextension=".json",
            filetypes=[("JSON 配置文件", "*.json"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(snap, f, ensure_ascii=False, indent=2)
            self.append_log(f"已导出配置快照至: {path}（{'含敏感信息' if include_secret else '已脱敏'}）")
            messagebox.showinfo("导出成功", f"配置已导出至：\n{path}")
        except Exception as e:
            messagebox.showerror("导出失败", f"无法写入文件：{e}")

    def import_config_dialog(self) -> None:
        path = filedialog.askopenfilename(
            title="导入配置文件",
            initialdir=BACKUP_DIR if os.path.isdir(BACKUP_DIR) else BASE_DIR,
            filetypes=[("JSON 配置文件", "*.json"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                raise ValueError("配置文件根节点必须是 JSON 对象")
            normalized = self._normalize_config_dict(raw)
        except Exception as e:
            messagebox.showerror("导入失败", f"配置文件格式无效：{e}")
            return

        bpath = self._create_backup_snapshot(tag="before_import")
        with self._config_lock:
            # 若导入文件留空了 token/proxy 且当前已有，保留当前值
            if not normalized.get("bot_token") and self.config.get("bot_token"):
                normalized["bot_token"] = self.config["bot_token"]
            if not normalized.get("proxy_url") and self.config.get("proxy_url"):
                normalized["proxy_url"] = self.config["proxy_url"]
            self.config = normalized

        self._sync_ui_from_config()
        self.save_config(sync_from_ui=False)
        self._refresh_lists()
        self.append_log(f"已从 {path} 导入配置（导入前已自动备份至 {bpath or 'backups/'}）")
        messagebox.showinfo("导入成功", "配置已导入并生效，导入前配置已自动存入 backups 目录。")

    def _sync_ui_from_config(self) -> None:
        self.token_var.set(self.config.get("bot_token", ""))
        self.proxy_var.set(self.config.get("proxy_url", ""))
        self.interval_var.set(str(self.config.get("poll_interval", 45)))
        self.preserve_html_var.set(bool(self.config.get("preserve_html", True)))
        if hasattr(self, "tray_close_var"):
            self.tray_close_var.set(bool(self.config.get("minimize_to_tray_on_close", True)))
        if hasattr(self, "header_var"):
            self.header_var.set(self.config.get("custom_header", ""))
            self.footer_var.set(self.config.get("custom_footer", ""))
        for widget, key in (
            (getattr(self, "blacklist_text", None), "blacklist_keywords"),
            (getattr(self, "whitelist_text", None), "whitelist_keywords"),
            (getattr(self, "strip_text", None), "strip_patterns"),
        ):
            if widget is not None:
                widget.delete("1.0", tk.END)
                widget.insert("1.0", "\n".join(self.config.get(key, [])))

    def _build_http_client(self, timeout: float = 25.0, headers: dict | None = None) -> httpx.Client:
        proxy = (self.config.get("proxy_url") or "").strip() or None
        kwargs: dict = {"timeout": timeout, "follow_redirects": True}
        if headers:
            kwargs["headers"] = headers
        if proxy:
            try:
                return httpx.Client(proxy=proxy, **kwargs)
            except TypeError:
                return httpx.Client(proxies=proxy, **kwargs)
        return httpx.Client(**kwargs)

    def _build_ui(self) -> None:
        # 顶部控制区
        top_frame = ttk.LabelFrame(self.root, text="基础连接、备份恢复与自动/手动控制", padding=10)
        top_frame.pack(fill=tk.X, padx=10, pady=(10, 5))

        ttk.Label(top_frame, text="Bot Token:").grid(row=0, column=0, sticky=tk.W, padx=(0, 4))
        self.token_var = tk.StringVar(value=self.config.get("bot_token", ""))
        ttk.Entry(top_frame, textvariable=self.token_var, width=32, show="*").grid(
            row=0, column=1, sticky=tk.W, padx=(0, 6)
        )

        ttk.Label(top_frame, text="代理(可选):").grid(row=0, column=2, sticky=tk.W, padx=(0, 4))
        self.proxy_var = tk.StringVar(value=self.config.get("proxy_url", ""))
        ttk.Entry(top_frame, textvariable=self.proxy_var, width=20).grid(
            row=0, column=3, sticky=tk.W, padx=(0, 6)
        )

        ttk.Label(top_frame, text="轮询(秒):").grid(row=0, column=4, sticky=tk.W, padx=(0, 4))
        self.interval_var = tk.StringVar(value=str(self.config.get("poll_interval", 45)))
        ttk.Entry(top_frame, textvariable=self.interval_var, width=5).grid(
            row=0, column=5, sticky=tk.W, padx=(0, 6)
        )

        self.save_btn = ttk.Button(top_frame, text="保存并备份", command=self.on_save_config)
        self.save_btn.grid(row=0, column=6, padx=(0, 3))

        ttk.Button(top_frame, text="导出配置", command=self.export_config_dialog).grid(row=0, column=7, padx=(0, 3))
        ttk.Button(top_frame, text="导入配置", command=self.import_config_dialog).grid(row=0, column=8, padx=(0, 6))

        self.start_btn = ttk.Button(top_frame, text="启动自动", command=self.start_worker)
        self.start_btn.grid(row=0, column=9, padx=(0, 3))

        self.stop_btn = ttk.Button(top_frame, text="停止自动", command=self.stop_worker, state=tk.DISABLED)
        self.stop_btn.grid(row=0, column=10)

        self.status_var = tk.StringVar(value="状态：手动模式就绪 | 已发布: 0 | 已过滤: 0 | 失败: 0")
        ttk.Label(top_frame, textvariable=self.status_var, foreground="#0b6623").grid(
            row=1, column=0, columnspan=6, sticky=tk.W, pady=(8, 0)
        )

        self.tray_close_var = tk.BooleanVar(value=bool(self.config.get("minimize_to_tray_on_close", True)))
        ttk.Checkbutton(
            top_frame, text="点关闭最小化到托盘", variable=self.tray_close_var
        ).grid(row=1, column=6, columnspan=2, sticky=tk.W, pady=(8, 0))

        self.hb_var = tk.StringVar(value="心跳：等待检测...")
        ttk.Label(top_frame, textvariable=self.hb_var, foreground="#1a5276").grid(
            row=1, column=8, columnspan=3, sticky=tk.E, pady=(8, 0)
        )

        # 中部标签页
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)

        tab_manual = ttk.Frame(self.notebook, padding=8)
        tab_channels = ttk.Frame(self.notebook, padding=8)
        tab_rules = ttk.Frame(self.notebook, padding=8)

        self.notebook.add(tab_manual, text="  1. 频道浏览与手动转发  ")
        self.notebook.add(tab_channels, text="  2. 频道路由与独立统计  ")
        self.notebook.add(tab_rules, text="  3. 广告过滤、排版与自定义文案  ")

        # --- Tab 1: 点开频道浏览 & 手动转发 ---
        tab_manual.columnconfigure(0, weight=2)
        tab_manual.columnconfigure(1, weight=4)
        tab_manual.rowconfigure(0, weight=1)

        left_m = ttk.LabelFrame(tab_manual, text="选择要打开的源频道", padding=8)
        left_m.grid(row=0, column=0, sticky=tk.NSEW, padx=(0, 6))

        self.quick_ch_var = tk.StringVar()
        q_row = ttk.Frame(left_m)
        q_row.pack(fill=tk.X, pady=(0, 6))
        q_entry = ttk.Entry(q_row, textvariable=self.quick_ch_var)
        q_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4))
        q_entry.bind("<Return>", lambda _e: self.open_channel_from_input())
        ttk.Button(q_row, text="直接打开", command=self.open_channel_from_input).pack(side=tk.LEFT)

        self.manual_ch_listbox = tk.Listbox(left_m, height=12, selectmode=tk.SINGLE)
        self.manual_ch_listbox.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        self.manual_ch_listbox.bind("<<ListboxSelect>>", self._on_manual_ch_select)
        self.manual_ch_listbox.bind("<Double-Button-1>", lambda _e: self.refresh_selected_channel_posts())

        ttk.Button(left_m, text="刷新选中频道最新帖子", command=self.refresh_selected_channel_posts).pack(fill=tk.X)

        right_m = ttk.LabelFrame(tab_manual, text="频道最新帖子列表（支持图文/图视混排与外链预览，可多选手动转发）", padding=8)
        right_m.grid(row=0, column=1, sticky=tk.NSEW, padx=(6, 0))

        top_m_bar = ttk.Frame(right_m)
        top_m_bar.pack(fill=tk.X, pady=(0, 6))
        self.current_opened_ch_var = tk.StringVar(value="当前频道：未打开")
        ttk.Label(top_m_bar, textvariable=self.current_opened_ch_var, font=("", 10, "bold")).pack(side=tk.LEFT)

        ttk.Label(top_m_bar, text="发往目标:").pack(side=tk.LEFT, padx=(12, 4))
        self.manual_target_var = tk.StringVar(value="默认(按路由/全部)")
        self.manual_target_combo = ttk.Combobox(top_m_bar, textvariable=self.manual_target_var, width=20, state="readonly")
        self.manual_target_combo.pack(side=tk.LEFT)

        cols = ("msg_id", "media_type", "preview")
        self.posts_tree = ttk.Treeview(right_m, columns=cols, show="headings", height=10, selectmode=tk.EXTENDED)
        self.posts_tree.heading("msg_id", text="消息 ID")
        self.posts_tree.heading("media_type", text="媒体/卡片形态")
        self.posts_tree.heading("preview", text="正文摘要（点击行可查看详情与链接预览）")
        self.posts_tree.column("msg_id", width=85, anchor=tk.CENTER)
        self.posts_tree.column("media_type", width=135, anchor=tk.CENTER)
        self.posts_tree.column("preview", width=460, anchor=tk.W)
        self.posts_tree.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        self.posts_tree.bind("<<TreeviewSelect>>", self._on_post_row_selected)
        self.posts_tree.bind("<Double-Button-1>", lambda _e: self.forward_selected_posts())

        self.post_detail_text = tk.Text(right_m, height=4, wrap=tk.WORD)
        self.post_detail_text.pack(fill=tk.X, pady=(0, 6))

        act_m_bar = ttk.Frame(right_m)
        act_m_bar.pack(fill=tk.X)
        ttk.Button(act_m_bar, text="转发选中帖子", command=self.forward_selected_posts).pack(side=tk.LEFT)
        ttk.Button(act_m_bar, text="转发最新 1 条", command=self.forward_latest_one).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(act_m_bar, text="在浏览器打开网页预览", command=self.open_in_browser).pack(side=tk.LEFT, padx=(6, 0))

        # --- Tab 2: 频道路由与独立统计 ---
        tab_channels.columnconfigure(0, weight=4)
        tab_channels.columnconfigure(1, weight=2)
        tab_channels.rowconfigure(0, weight=1)

        src_frame = ttk.LabelFrame(tab_channels, text="源频道列表（含单频道独立统计：成功 / 过滤 / 失败 / 最近错误）", padding=8)
        src_frame.grid(row=0, column=0, sticky=tk.NSEW, padx=(0, 5))

        src_input_row = ttk.Frame(src_frame)
        src_input_row.pack(fill=tk.X, pady=(0, 6))

        self.src_input_var = tk.StringVar()
        src_entry = ttk.Entry(src_input_row, textvariable=self.src_input_var)
        src_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        src_entry.bind("<Return>", lambda _e: self.add_source_channel())

        ttk.Button(src_input_row, text="添加频道", command=self.add_source_channel).pack(side=tk.LEFT)

        self.src_listbox = tk.Listbox(src_frame, height=8, selectmode=tk.SINGLE)
        self.src_listbox.pack(fill=tk.BOTH, expand=True, pady=(0, 6))

        src_btn_row = ttk.Frame(src_frame)
        src_btn_row.pack(fill=tk.X)
        ttk.Button(src_btn_row, text="删除选中", command=self.remove_source_channel).pack(side=tk.LEFT)
        ttk.Button(src_btn_row, text="重置游标", command=self.reset_source_cursor).pack(side=tk.LEFT, padx=(4, 0))
        ttk.Button(src_btn_row, text="暂停/恢复自动", command=self.toggle_source_pause).pack(side=tk.LEFT, padx=(4, 0))
        ttk.Button(src_btn_row, text="绑定专属目标", command=self.bind_source_targets).pack(side=tk.LEFT, padx=(4, 0))
        ttk.Button(src_btn_row, text="重置单频道统计", command=self.reset_single_channel_stats).pack(side=tk.LEFT, padx=(4, 0))

        dst_frame = ttk.LabelFrame(tab_channels, text="目标频道（你的频道，Bot 需为管理员）", padding=8)
        dst_frame.grid(row=0, column=1, sticky=tk.NSEW, padx=(5, 0))

        dst_input_row = ttk.Frame(dst_frame)
        dst_input_row.pack(fill=tk.X, pady=(0, 6))

        self.dst_input_var = tk.StringVar()
        dst_entry = ttk.Entry(dst_input_row, textvariable=self.dst_input_var)
        dst_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        dst_entry.bind("<Return>", lambda _e: self.add_dest_channel())

        ttk.Button(dst_input_row, text="添加目标", command=self.add_dest_channel).pack(side=tk.LEFT)

        self.dst_listbox = tk.Listbox(dst_frame, height=8, selectmode=tk.SINGLE)
        self.dst_listbox.pack(fill=tk.BOTH, expand=True, pady=(0, 6))

        dst_btn_row = ttk.Frame(dst_frame)
        dst_btn_row.pack(fill=tk.X)
        ttk.Button(dst_btn_row, text="删除选中目标频道", command=self.remove_dest_channel).pack(side=tk.LEFT)

        # --- Tab 3: 内容加工与过滤 ---
        tab_rules.columnconfigure(0, weight=1)
        tab_rules.columnconfigure(1, weight=1)
        tab_rules.columnconfigure(2, weight=1)

        opt_bar = ttk.Frame(tab_rules)
        opt_bar.grid(row=0, column=0, columnspan=3, sticky=tk.EW, pady=(0, 8))

        self.preserve_html_var = tk.BooleanVar(value=bool(self.config.get("preserve_html", True)))
        ttk.Checkbutton(
            opt_bar, text="保留原帖加粗/链接/代码块等 HTML 富文本格式", variable=self.preserve_html_var
        ).pack(side=tk.LEFT, padx=(0, 15))

        ttk.Label(opt_bar, text="固定开头:").pack(side=tk.LEFT, padx=(0, 4))
        self.header_var = tk.StringVar(value=self.config.get("custom_header", ""))
        ttk.Entry(opt_bar, textvariable=self.header_var, width=22).pack(side=tk.LEFT, padx=(0, 12))

        ttk.Label(opt_bar, text="固定尾巴:").pack(side=tk.LEFT, padx=(0, 4))
        self.footer_var = tk.StringVar(value=self.config.get("custom_footer", ""))
        ttk.Entry(opt_bar, textvariable=self.footer_var, width=26).pack(side=tk.LEFT)

        blk_frame = ttk.LabelFrame(tab_rules, text="黑名单关键词（命中任一行则跳过不发）", padding=6)
        blk_frame.grid(row=1, column=0, sticky=tk.NSEW, padx=(0, 5))
        self.blacklist_text = tk.Text(blk_frame, height=6, width=28)
        self.blacklist_text.pack(fill=tk.BOTH, expand=True)
        self.blacklist_text.insert("1.0", "\n".join(self.config.get("blacklist_keywords", [])))

        wht_frame = ttk.LabelFrame(tab_rules, text="白名单关键词（留空=不过滤；填写则仅发命中项）", padding=6)
        wht_frame.grid(row=1, column=1, sticky=tk.NSEW, padx=5)
        self.whitelist_text = tk.Text(wht_frame, height=6, width=28)
        self.whitelist_text.pack(fill=tk.BOTH, expand=True)
        self.whitelist_text.insert("1.0", "\n".join(self.config.get("whitelist_keywords", [])))

        str_frame = ttk.LabelFrame(tab_rules, text="自动剔除文案/正则（每行一条，发布前自动删掉）", padding=6)
        str_frame.grid(row=1, column=2, sticky=tk.NSEW, padx=(5, 0))
        self.strip_text = tk.Text(str_frame, height=6, width=28)
        self.strip_text.pack(fill=tk.BOTH, expand=True)
        self.strip_text.insert("1.0", "\n".join(self.config.get("strip_patterns", [])))
        tab_rules.rowconfigure(1, weight=1)

        # 底部日志区
        log_frame = ttk.LabelFrame(self.root, text="实时运行日志（自动按 5MB 轮转归档至 logs/console.log）", padding=8)
        log_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=(4, 10))

        log_top = ttk.Frame(log_frame)
        log_top.pack(fill=tk.X, pady=(0, 4))
        ttk.Button(log_top, text="一键清空日志显示", command=self.clear_log_view).pack(side=tk.RIGHT)

        self.log_text = scrolledtext.ScrolledText(log_frame, height=8, state=tk.DISABLED, wrap=tk.WORD)
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def clear_log_view(self) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _inc_channel_stat(self, ch: str, field: str, err_msg: str = "") -> None:
        with self._config_lock:
            meta = self.config.get("source_channels", {}).get(ch)
            if isinstance(meta, dict):
                st = meta.setdefault("stats", {"published": 0, "filtered": 0, "failed": 0, "last_error": ""})
                st[field] = int(st.get(field, 0) or 0) + 1
                if err_msg:
                    st["last_error"] = err_msg[:120]

    def reset_single_channel_stats(self) -> None:
        sel = self.src_listbox.curselection()
        if not sel:
            messagebox.showwarning("提示", "请先选中一个源频道。")
            return
        with self._config_lock:
            keys = list(self.config["source_channels"].keys())
            ch = keys[sel[0]]
            self.config["source_channels"][ch]["stats"] = {
                "published": 0,
                "filtered": 0,
                "failed": 0,
                "last_error": "",
            }
        self.save_config(sync_from_ui=False)
        self._refresh_lists()
        self.append_log(f"已重置 @{ch} 的独立统计计数。")


    def _load_dedup_store(self) -> None:
        self._sent_targets = {}
        self._global_seen_images = []
        self._global_seen_texts = []
        if not os.path.exists(DEDUP_FILE):
            return
        try:
            with open(DEDUP_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                sent = data.get("sent_targets")
                if isinstance(sent, dict):
                    self._sent_targets = {
                        str(k): [str(x) for x in v]
                        for k, v in sent.items() if isinstance(v, list)
                    }
                imgs = data.get("global_seen_images")
                texts = data.get("global_seen_texts")
                if isinstance(imgs, list):
                    self._global_seen_images = list(dict.fromkeys(str(x) for x in imgs))[-20000:]
                if isinstance(texts, list):
                    self._global_seen_texts = list(dict.fromkeys(str(x) for x in texts))[-20000:]
        except Exception as e:
            self.append_log(f"读取去重账本失败（将从空账本启动）: {e}")

    def _save_dedup_store(self) -> None:
        try:
            with self._config_lock:
                self._sent_targets = dict(list(self._sent_targets.items())[-5000:])
                payload = {
                    "version": 2,
                    "dedup_scope": "all_destinations",
                    "dedup_mode": "image_or_text",
                    "sent_targets": dict(self._sent_targets),
                    "global_seen_images": self._global_seen_images[-20000:],
                    "global_seen_texts": self._global_seen_texts[-20000:],
                }
            tmp = DEDUP_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, DEDUP_FILE)
        except Exception as e:
            self.append_log(f"保存去重账本失败: {e}")

    def _normalize_dedup_text(self, text: str) -> str:
        s = (text or "").lower()
        s = re.sub(r"^(转发|转载|投稿|搬运|来源)[:：\s]*", "", s)
        s = re.sub(r"[\s\W_]+", "", s, flags=re.UNICODE)
        return s

    def _build_dedup_signatures(self, client: httpx.Client, item: dict, cleaned_plain: str) -> dict:
        # 图片按下载后的真实字节计算哈希；视频不作为图片指纹。
        urls = list(item.get("photos") or [])
        preview_image = (item.get("link_preview") or {}).get("image")
        if preview_image:
            urls.append(preview_image)
        image_hashes = []
        for url in dict.fromkeys(u for u in urls if u):
            raw = self._download_bytes(client, url, max_mb=10)
            if raw:
                image_hashes.append(hashlib.sha256(raw).hexdigest())

        normalized = self._normalize_dedup_text(cleaned_plain)
        text_hashes = [hashlib.sha256(normalized.encode("utf-8")).hexdigest()] if normalized else []
        return {"images": list(dict.fromkeys(image_hashes)), "texts": text_hashes}

    def _is_duplicate_for_dest(self, src_ch: str, msg_id: int, dest_ch: str, signatures: dict) -> str:
        msg_key = f"{src_ch}:{msg_id}"
        with self._config_lock:
            if dest_ch in (self._sent_targets.get(msg_key) or []):
                return "same_msg"
            if any(x in self._global_seen_images for x in signatures.get("images", [])):
                return "duplicate_image"
            if any(x in self._global_seen_texts for x in signatures.get("texts", [])):
                return "duplicate_text"
        return ""

    def _record_sent_dedup(self, src_ch: str, msg_id: int, dest_ch: str, signatures: dict) -> None:
        msg_key = f"{src_ch}:{msg_id}"
        with self._config_lock:
            targets = self._sent_targets.setdefault(msg_key, [])
            if dest_ch not in targets:
                targets.append(dest_ch)
            for sig in signatures.get("images", []):
                if sig not in self._global_seen_images:
                    self._global_seen_images.append(sig)
            for sig in signatures.get("texts", []):
                if sig not in self._global_seen_texts:
                    self._global_seen_texts.append(sig)
            self._global_seen_images = self._global_seen_images[-20000:]
            self._global_seen_texts = self._global_seen_texts[-20000:]

    def _create_tray_image(self):
        img = Image.new("RGB", (64, 64), color=(24, 119, 242))
        dc = ImageDraw.Draw(img)
        dc.ellipse((10, 10, 54, 54), fill=(255, 255, 255))
        dc.polygon([(20, 33), (45, 21), (37, 45)], fill=(24, 119, 242))
        return img

    def _init_system_tray(self) -> None:
        if not HAS_TRAY:
            return
        try:
            menu = pystray.Menu(
                pystray.MenuItem("显示主控制台", lambda _icon, _item: self.root.after(0, self.show_window_from_tray), default=True),
                pystray.MenuItem("启动自动轮询", lambda _icon, _item: self.root.after(0, self.start_worker)),
                pystray.MenuItem("停止自动轮询", lambda _icon, _item: self.root.after(0, self.stop_worker)),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("彻底退出程序", lambda _icon, _item: self.root.after(0, self.exit_application_completely)),
            )
            self._tray_icon = pystray.Icon("tg_web_publisher_v5", self._create_tray_image(), "TG 采集与发布控制台 v5", menu)
            threading.Thread(target=self._tray_icon.run, daemon=True).start()
        except Exception as e:
            self.append_log(f"系统托盘初始化提示（不影响主界面）: {e}")

    def show_window_from_tray(self) -> None:
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
        except Exception:
            pass

    def on_close_button(self) -> None:
        self.save_config(sync_from_ui=True)
        minimize_tray = bool(self.tray_close_var.get()) if hasattr(self, "tray_close_var") else bool(
            self.config.get("minimize_to_tray_on_close", True)
        )
        if minimize_tray and HAS_TRAY and self._tray_icon is not None:
            self.root.withdraw()
            self.append_log("窗口已最小化到系统托盘后台运行；双击托盘图标可恢复显示，右键可彻底退出。")
            try:
                self._tray_icon.notify("控制台已在系统托盘后台运行", "Telegram 采集与发布 v5")
            except Exception:
                pass
            return
        self.exit_application_completely()

    def exit_application_completely(self) -> None:
        self.stop_event.set()
        self._is_running = False
        try:
            self.save_config(sync_from_ui=True)
            self._write_heartbeat_file("closed")
        except Exception:
            pass
        try:
            if self._tray_icon is not None:
                self._tray_icon.stop()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass
        os._exit(0)

    def append_log(self, msg: str) -> None:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {msg}"
        DISK_LOGGER.info(line)

        def _write():
            if not self.root.winfo_exists():
                return
            self.log_text.configure(state=tk.NORMAL)
            self.log_text.insert(tk.END, line + "\n")
            self.log_text.see(tk.END)
            self.log_text.configure(state=tk.DISABLED)

        try:
            self.root.after(0, _write)
        except Exception:
            pass

    def _update_status_bar(self, prefix: str | None = None) -> None:
        if prefix is not None:
            self._base_status = prefix
        base = getattr(self, "_base_status", "状态：手动模式就绪")
        text = f"{base} | 已发布: {self._stats['published']} | 已过滤: {self._stats['filtered']} | 失败: {self._stats['failed']}"

        def _upd():
            if self.root.winfo_exists():
                self.status_var.set(text)

        try:
            self.root.after(0, _upd)
        except Exception:
            pass

    def _set_hb_text(self, text: str) -> None:
        def _upd():
            if self.root.winfo_exists():
                self.hb_var.set(text)

        try:
            self.root.after(0, _upd)
        except Exception:
            pass

    def _normalize_source_channel(self, raw: str) -> str:
        s = raw.strip()
        s = re.sub(r"^https?://(t\.me|telegram\.me)/s/", "", s, flags=re.IGNORECASE)
        s = re.sub(r"^https?://(t\.me|telegram\.me)/", "", s, flags=re.IGNORECASE)
        return s.lstrip("@").strip("/").strip()

    def _normalize_dest_channel(self, raw: str) -> str:
        s = raw.strip()
        if s.startswith(("http://", "https://")):
            s = re.sub(r"^https?://(t\.me|telegram\.me)/", "", s, flags=re.IGNORECASE).strip("/")
            if s and not s.startswith("-"):
                s = "@" + s.lstrip("@")
        elif not s.startswith("@") and not s.lstrip("-").isdigit():
            s = "@" + s
        return s

    def _refresh_lists(self) -> None:
        self.src_listbox.delete(0, tk.END)
        self.manual_ch_listbox.delete(0, tk.END)
        with self._config_lock:
            for ch, meta in self.config["source_channels"].items():
                cursor = meta.get("last_msg_id")
                cursor_str = str(cursor) if cursor is not None else "未初始化"
                targets = meta.get("targets") or []
                route_str = f"-> {','.join(targets)}" if targets else "-> 全部目标"
                paused_str = " [暂停自动]" if meta.get("paused") else ""
                st = meta.get("stats") or {}
                stat_str = f" [发:{st.get('published', 0)} 滤:{st.get('filtered', 0)} 败:{st.get('failed', 0)}]"
                err_str = f" (错:{st.get('last_error')})" if st.get("last_error") else ""
                self.src_listbox.insert(tk.END, f"@{ch} [ID:{cursor_str}] {route_str}{paused_str}{stat_str}{err_str}")
                self.manual_ch_listbox.insert(tk.END, f"@{ch}{paused_str}")

            self.dst_listbox.delete(0, tk.END)
            combo_vals = ["默认(按路由/全部)"]
            for dch in self.config["dest_channels"]:
                self.dst_listbox.insert(tk.END, dch)
                combo_vals.append(dch)

        if hasattr(self, "manual_target_combo"):
            self.manual_target_combo["values"] = combo_vals
            if self.manual_target_var.get() not in combo_vals:
                self.manual_target_var.set("默认(按路由/全部)")

    def _get_selected_manual_channel(self) -> str | None:
        sel = self.manual_ch_listbox.curselection()
        if not sel:
            return None
        with self._config_lock:
            keys = list(self.config["source_channels"].keys())
        if 0 <= sel[0] < len(keys):
            return keys[sel[0]]
        return None

    def _on_manual_ch_select(self, _event=None) -> None:
        ch = self._get_selected_manual_channel()
        if ch:
            self.current_opened_ch_var.set(f"当前频道：@{ch}（点击“刷新选中频道最新帖子”或双击频道加载）")

    def open_channel_from_input(self) -> None:
        ch = self._normalize_source_channel(self.quick_ch_var.get())
        if not ch:
            messagebox.showwarning("提示", "请输入公开频道用户名或链接，如 qqsc11 或 https://t.me/qqsc11。")
            return
        if ch.startswith("+") or ch.lower().startswith("joinchat/"):
            messagebox.showerror("不支持邀请链接", "网页预览仅支持公开频道用户名，不支持 + 私有邀请链接。")
            return
        with self._config_lock:
            if ch not in self.config["source_channels"]:
                meta = self._default_channel_meta()
                meta["paused"] = True
                self.config["source_channels"][ch] = meta
                self.save_config(sync_from_ui=False)
                self._refresh_lists()
        self._load_channel_posts_async(ch)

    def refresh_selected_channel_posts(self) -> None:
        ch = self._get_selected_manual_channel()
        if not ch:
            messagebox.showwarning("提示", "请先在左侧选中一个频道。")
            return
        self._load_channel_posts_async(ch)

    def _media_label(self, item: dict) -> str:
        parts = []
        if item.get("videos"):
            parts.append("动图GIF" if item.get("is_gif") else "视频")
        if item.get("photos"):
            n = len(item["photos"])
            parts.append(f"{n}张图" if n > 1 else "单图")
        if item.get("link_preview"):
            parts.append("链接卡片")
        if not parts:
            parts.append("纯文本")
        return "+".join(parts)

    def _load_channel_posts_async(self, ch: str) -> None:
        self.current_opened_ch_var.set(f"当前频道：@{ch}（正在抓取最新帖子...）")
        self.append_log(f"正在打开并抓取 @{ch} 的最新帖子...")

        def _fetch():
            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
                )
            }
            try:
                with self._build_http_client(timeout=20.0, headers=headers) as client:
                    resp = client.get(f"https://t.me/s/{ch}")
                    resp.raise_for_status()
                items = self._parse_web_messages(resp.text)
                ordered = list(reversed(items))
                self._fetched_cache[ch] = ordered

                def _update_ui():
                    if not self.root.winfo_exists():
                        return
                    self.posts_tree.delete(*self.posts_tree.get_children())
                    for it in ordered:
                        summary = (it.get("plain_text") or "").replace("\n", " ").strip()
                        if not summary and it.get("link_preview"):
                            lp = it["link_preview"]
                            summary = f"[链接] {lp.get('title') or lp.get('url') or ''}".strip()
                        if not summary:
                            summary = "[无正文内容]"
                        self.posts_tree.insert("", tk.END, iid=str(it["id"]), values=(f"#{it['id']}", self._media_label(it), summary[:120]))
                    self.current_opened_ch_var.set(f"当前频道：@{ch}（共加载 {len(ordered)} 条帖子）")
                    self.append_log(f"已加载 @{ch} 的 {len(ordered)} 条帖子，选中后即可点击“转发选中帖子”。")

                self.root.after(0, _update_ui)
            except Exception as e:
                self.append_log(f"加载 @{ch} 帖子失败: {e}")

                def _err_ui():
                    if self.root.winfo_exists():
                        self.current_opened_ch_var.set(f"当前频道：@{ch}（加载失败）")

                self.root.after(0, _err_ui)

        threading.Thread(target=_fetch, daemon=True).start()

    def _on_post_row_selected(self, _event=None) -> None:
        sel = self.posts_tree.selection()
        ch = self.current_opened_ch_var.get().replace("当前频道：", "").split("（")[0].lstrip("@").strip()
        items = self._fetched_cache.get(ch) or []
        by_id = {str(x["id"]): x for x in items}
        self.post_detail_text.delete("1.0", tk.END)
        if sel and sel[0] in by_id:
            it = by_id[sel[0]]
            lp_info = ""
            if it.get("link_preview"):
                lp = it["link_preview"]
                lp_info = f" | 外链预览: {lp.get('title') or ''} ({lp.get('url') or ''})"
            detail = f"[#{it['id']} | {self._media_label(it)}{lp_info}] {it.get('plain_text') or '(无正文)'}"
            self.post_detail_text.insert("1.0", detail)

    def open_in_browser(self) -> None:
        import webbrowser
        ch = self.current_opened_ch_var.get().replace("当前频道：", "").split("（")[0].lstrip("@").strip()
        if not ch or ch == "未打开":
            messagebox.showinfo("提示", "请先在左侧选择或打开一个频道。")
            return
        webbrowser.open(f"https://t.me/s/{ch}")

    def forward_latest_one(self) -> None:
        ch = self.current_opened_ch_var.get().replace("当前频道：", "").split("（")[0].lstrip("@").strip()
        items = self._fetched_cache.get(ch) or []
        if not items:
            messagebox.showinfo("提示", "当前频道暂无已加载帖子，请先刷新。")
            return
        self._forward_items_manual(ch, [items[0]])

    def forward_selected_posts(self) -> None:
        ch = self.current_opened_ch_var.get().replace("当前频道：", "").split("（")[0].lstrip("@").strip()
        sel_ids = list(self.posts_tree.selection())
        if not sel_ids:
            messagebox.showwarning("提示", "请先在列表中选中至少一条帖子（按住 Ctrl/Shift 可多选）。")
            return
        items = self._fetched_cache.get(ch) or []
        by_id = {str(x["id"]): x for x in items}
        chosen = [by_id[mid] for mid in sel_ids if mid in by_id]
        chosen.sort(key=lambda x: x["id"])
        self._forward_items_manual(ch, chosen)

    def _resolve_manual_targets(self, src_ch: str) -> list[str]:
        with self._config_lock:
            global_dests = list(self.config.get("dest_channels") or [])
            meta = self.config.get("source_channels", {}).get(src_ch) or {}
            route_targets = [t for t in (meta.get("targets") or []) if t in global_dests]

        picked = self.manual_target_var.get()
        if picked and picked != "默认(按路由/全部)" and picked in global_dests:
            return [picked]
        return route_targets if route_targets else global_dests

    def _forward_items_manual(self, src_ch: str, items: list[dict]) -> None:
        self.save_config(sync_from_ui=True)
        token = (self.config.get("bot_token") or "").strip()
        if not token:
            messagebox.showerror("缺少 Token", "请先在顶部填写 Bot Token。")
            return
        target_dests = self._resolve_manual_targets(src_ch)
        if not target_dests:
            messagebox.showerror("缺少目标频道", "请先在“频道路由与独立统计”中添加至少一个目标频道。")
            return

        self.append_log(f"开始手动转发 @{src_ch} 的 {len(items)} 条帖子 -> {', '.join(target_dests)}")

        def _send_batch():
            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
                )
            }
            api_base = f"https://api.telegram.org/bot{token}"
            with self._build_http_client(timeout=30.0, headers=headers) as client:
                for it in items:
                    has_any_media = bool(it["photos"] or it["videos"] or (it.get("link_preview") or {}).get("image"))
                    has_raw_text = bool((it.get("plain_text") or "").strip())
                    if it.get("skipped_docs") and not has_any_media and not has_raw_text:
                        self._stats["filtered"] += 1
                        self._inc_channel_stat(src_ch, "filtered")
                        self._update_status_bar()
                        self.append_log(f"手动跳过纯文件消息 [@{src_ch} #{it['id']}]（仅转发视频/图片素材）")
                        continue
                    ok_to_send, final_plain, final_rich, cleaned_plain = self._apply_filters_and_transform(it)
                    if not ok_to_send:
                        self._stats["filtered"] += 1
                        self._inc_channel_stat(src_ch, "filtered")
                        self._update_status_bar()
                        self.append_log(f"手动跳过 [@{src_ch} #{it['id']}]（命中黑白名单规则）")
                        continue
                    signatures = self._build_dedup_signatures(client, it, cleaned_plain)
                    for dch in target_dests:
                        dup_reason = self._is_duplicate_for_dest(src_ch, it["id"], dch, signatures)
                        if dup_reason:
                            self._stats["filtered"] += 1
                            self._inc_channel_stat(src_ch, "filtered")
                            self._update_status_bar()
                            reason_txt = {"same_msg": "同消息已发过", "duplicate_image": "图片已在任意目标频道发送", "duplicate_text": "文案已在任意目标频道发送"}.get(dup_reason, "重复内容")
                            self.append_log(f"手动去重跳过 [@{src_ch} #{it['id']}] -> {dch}（{reason_txt}）")
                            continue
                        try:
                            self._publish_one_item(client, api_base, dch, it, final_plain, final_rich)
                            self._record_sent_dedup(src_ch, it["id"], dch, signatures)
                            self._stats["published"] += 1
                            self._inc_channel_stat(src_ch, "published")
                            self._update_status_bar()
                            self.append_log(f"手动已转发 [@{src_ch} #{it['id']}] -> {dch}")
                            time.sleep(0.6)
                        except Exception as e:
                            self._stats["failed"] += 1
                            self._inc_channel_stat(src_ch, "failed", str(e))
                            self._update_status_bar()
                            self.append_log(f"手动转发失败 [@{src_ch} #{it['id']}] -> {dch}: {e}")
            self._save_dedup_store()
            self.save_config(sync_from_ui=False)
            self.root.after(0, self._refresh_lists)

        threading.Thread(target=_send_batch, daemon=True).start()

    def add_source_channel(self) -> None:
        ch = self._normalize_source_channel(self.src_input_var.get())
        if not ch:
            messagebox.showwarning("提示", "请输入有效的公开频道用户名（如 durov 或 https://t.me/durov）。")
            return
        if ch.startswith("+") or ch.lower().startswith("joinchat/"):
            messagebox.showerror(
                "不支持邀请链接",
                "检测到私有邀请链接（+开头或 joinchat）。\n网页爬取仅支持有公开用户名的频道（如 https://t.me/qqsc11）。",
            )
            return
        with self._config_lock:
            if ch in self.config["source_channels"]:
                messagebox.showinfo("提示", f"频道 @{ch} 已存在。")
                return
            self.config["source_channels"][ch] = self._default_channel_meta()
        self.src_input_var.set("")
        self.save_config(sync_from_ui=True)
        self._refresh_lists()
        self.append_log(f"已添加频道: @{ch}")

    def remove_source_channel(self) -> None:
        sel = self.src_listbox.curselection()
        if not sel:
            messagebox.showwarning("提示", "请先选中要删除的频道。")
            return
        with self._config_lock:
            keys = list(self.config["source_channels"].keys())
            ch = keys[sel[0]]
            del self.config["source_channels"][ch]
        self.save_config(sync_from_ui=True)
        self._refresh_lists()
        self.append_log(f"已移除频道: @{ch}")

    def reset_source_cursor(self) -> None:
        sel = self.src_listbox.curselection()
        if not sel:
            messagebox.showwarning("提示", "请先选中一个频道。")
            return
        with self._config_lock:
            keys = list(self.config["source_channels"].keys())
            ch = keys[sel[0]]
            self.config["source_channels"][ch]["last_msg_id"] = None
        self.save_config(sync_from_ui=True)
        self._refresh_lists()
        self.append_log(f"已重置 @{ch} 的消息游标。")

    def toggle_source_pause(self) -> None:
        sel = self.src_listbox.curselection()
        if not sel:
            messagebox.showwarning("提示", "请先选中一个频道。")
            return
        with self._config_lock:
            keys = list(self.config["source_channels"].keys())
            ch = keys[sel[0]]
            cur = bool(self.config["source_channels"][ch].get("paused", False))
            self.config["source_channels"][ch]["paused"] = not cur
        self.save_config(sync_from_ui=False)
        self._refresh_lists()
        self.append_log(f"已{'恢复' if cur else '暂停'} @{ch} 的自动轮询。")

    def bind_source_targets(self) -> None:
        sel = self.src_listbox.curselection()
        if not sel:
            messagebox.showwarning("提示", "请先选中一个频道，再设置其专属目标频道。")
            return
        if not self.config["dest_channels"]:
            messagebox.showwarning("提示", "请先在右侧添加至少一个目标频道。")
            return

        with self._config_lock:
            keys = list(self.config["source_channels"].keys())
            ch = keys[sel[0]]
            current_targets = set(self.config["source_channels"][ch].get("targets") or [])
            all_dests = list(self.config["dest_channels"])

        win = tk.Toplevel(self.root)
        win.title(f"为 @{ch} 设置目标频道路由")
        win.geometry("360x300")
        win.transient(self.root)
        win.grab_set()

        ttk.Label(win, text="勾选该频道要发布到的目标频道\n（全不选则默认发往所有目标频道）：").pack(
            anchor=tk.W, padx=12, pady=(10, 6)
        )

        vars_map: dict[str, tk.BooleanVar] = {}
        for d in all_dests:
            v = tk.BooleanVar(value=(d in current_targets))
            vars_map[d] = v
            ttk.Checkbutton(win, text=d, variable=v).pack(anchor=tk.W, padx=18, pady=2)

        def _save_route():
            chosen = [d for d, v in vars_map.items() if v.get()]
            with self._config_lock:
                if ch in self.config["source_channels"]:
                    self.config["source_channels"][ch]["targets"] = chosen
            self.save_config(sync_from_ui=False)
            self._refresh_lists()
            self.append_log(f"已更新 @{ch} 发布路由 -> {chosen if chosen else '全部目标频道'}")
            win.destroy()

        ttk.Button(win, text="确定保存路由", command=_save_route).pack(pady=14)

    def add_dest_channel(self) -> None:
        dch = self._normalize_dest_channel(self.dst_input_var.get())
        if not dch:
            messagebox.showwarning("提示", "请输入目标频道（如 @my_channel 或 -1001234567890）。")
            return
        with self._config_lock:
            if dch in self.config["dest_channels"]:
                messagebox.showinfo("提示", f"目标频道 {dch} 已存在。")
                return
            self.config["dest_channels"].append(dch)
        self.dst_input_var.set("")
        self.save_config(sync_from_ui=True)
        self._refresh_lists()
        self.append_log(f"已添加目标频道: {dch}")

    def remove_dest_channel(self) -> None:
        sel = self.dst_listbox.curselection()
        if not sel:
            messagebox.showwarning("提示", "请先选中要删除的目标频道。")
            return
        with self._config_lock:
            dch = self.config["dest_channels"].pop(sel[0])
            for meta in self.config["source_channels"].values():
                if dch in (meta.get("targets") or []):
                    meta["targets"].remove(dch)
        self.save_config(sync_from_ui=True)
        self._refresh_lists()
        self.append_log(f"已移除目标频道: {dch}")

    def on_save_config(self) -> None:
        self.save_config(sync_from_ui=True, create_backup=True)
        self.append_log("所有配置已保存并自动创建备份快照（backups/）。")

    def start_worker(self) -> None:
        self.save_config(sync_from_ui=True)
        if not self.config["bot_token"]:
            messagebox.showerror("缺少 Token", "请先填写 Telegram Bot Token。")
            return
        if not self.config["source_channels"]:
            messagebox.showerror("缺少频道", "请至少添加一个公开频道。")
            return
        if not self.config["dest_channels"]:
            messagebox.showerror("缺少目标频道", "请至少添加一个目标频道。")
            return
        if self.worker_thread and self.worker_thread.is_alive():
            return

        self.stop_event.clear()
        self._is_running = True
        self._consecutive_errors = 0
        self._last_work_ts = time.time()
        self.start_btn.configure(state=tk.DISABLED)
        self.stop_btn.configure(state=tk.NORMAL)
        self._update_status_bar("状态：自动轮询运行中")
        self.append_log("自动轮询任务已启动。")

        self.worker_thread = threading.Thread(target=self._run_supervisor, daemon=True)
        self.worker_thread.start()

    def stop_worker(self) -> None:
        self.stop_event.set()
        self._is_running = False
        self.start_btn.configure(state=tk.NORMAL)
        self.stop_btn.configure(state=tk.DISABLED)
        self._update_status_bar("状态：手动模式就绪")
        self._write_heartbeat_file("stopped")
        self.append_log("自动轮询已停止（仍可随时点开频道手动转发）。")

    def _start_heartbeat_loop(self) -> None:
        def _hb_worker():
            while True:
                try:
                    token = self.config.get("bot_token", "").strip()
                    if token:
                        with self._build_http_client(timeout=10.0) as hb_client:
                            r = hb_client.get(f"https://api.telegram.org/bot{token}/getMe")
                        if r.status_code == 200 and r.json().get("ok"):
                            if self._hb_failures > 0:
                                self.append_log(f"心跳恢复：Telegram API 连接已重新建立（此前连续失败 {self._hb_failures} 次）。")
                            self._hb_failures = 0
                            self._set_hb_text(f"心跳：正常 ({time.strftime('%H:%M:%S')})")
                            self._write_heartbeat_file("healthy")
                        else:
                            self._hb_failures += 1
                            self._set_hb_text(f"心跳：异常 HTTP {r.status_code} (失败 {self._hb_failures} 次)")
                            self._write_heartbeat_file(f"api_error_{r.status_code}")
                    else:
                        self._set_hb_text("心跳：未配置 Token")
                        self._write_heartbeat_file("no_token")

                    if self._is_running and not self.stop_event.is_set():
                        poll_iv = max(10, int(self.config.get("poll_interval", 45)))
                        stall_limit = poll_iv * 3 + 60
                        thread_dead = self.worker_thread is None or not self.worker_thread.is_alive()
                        stalled = (time.time() - self._last_work_ts) > stall_limit

                        if thread_dead:
                            self.append_log("心跳检测发现轮询线程意外退出，正在自动拉起...")
                            self._last_work_ts = time.time()
                            self.worker_thread = threading.Thread(target=self._run_supervisor, daemon=True)
                            self.worker_thread.start()
                        elif stalled:
                            self.append_log(f"心跳检测发现轮询超过 {stall_limit} 秒无响应，触发进程自愈重启...")
                            self._write_heartbeat_file("stalled_restarting")
                            os._exit(2)
                except Exception as e:
                    self._hb_failures += 1
                    self._set_hb_text(f"心跳：断线 ({self._hb_failures} 次)")
                    self._write_heartbeat_file("offline")
                    if self._hb_failures in (1, 3, 10) or self._hb_failures % 20 == 0:
                        self.append_log(f"心跳探活失败（连续第 {self._hb_failures} 次，网络/代理可能断开）: {e}")

                time.sleep(max(10, int(self.config.get("heartbeat_interval", 15))))

        self.heartbeat_thread = threading.Thread(target=_hb_worker, daemon=True)
        self.heartbeat_thread.start()

    def _extract_url_from_style(self, style: str) -> str:
        m = re.search(r"url\([\'\"]?(.*?)[\'\"]?\)", style or "")
        return m.group(1).strip() if m else ""

    
    def _parse_web_messages(self, html: str) -> list[dict]:
        soup = BeautifulSoup(html, "html.parser")
        items = []

        for wrap in soup.select(".tgme_widget_message_wrap"):
            msg_el = wrap.select_one(".tgme_widget_message")
            if not msg_el or not msg_el.get("data-post"):
                continue

            try:
                msg_id = int(msg_el["data-post"].split("/")[-1])
            except ValueError:
                continue

            # 正文提取
            text_el = msg_el.select_one(".tgme_widget_message_text")
            plain_text, html_text = extract_telegram_html(text_el)

            # V2：移除超链接标签和代码块格式，保留可见文字
            if html_text:
                _soup_text = BeautifulSoup(html_text, "html.parser")
                for _tag in _soup_text.find_all(["a", "code", "pre"]):
                    _tag.unwrap()
                html_text = str(_soup_text)

            # 1. 图片提取
            photos = []
            for p_el in msg_el.select(".tgme_widget_message_photo_wrap"):
                u = self._extract_url_from_style(p_el.get("style", ""))
                if u:
                    photos.append(u)

            # 2. 视频 / GIF 提取
            videos = []
            is_gif = False
            for v_el in msg_el.select("video"):
                src = (v_el.get("src") or "").strip()
                if src:
                    videos.append(src)
                if "gif" in " ".join(v_el.get("class") or []).lower() or v_el.has_attr("loop"):
                    is_gif = True

            # 3. 文件/文档跳过
            documents = []
            skipped_docs = []
            for doc_el in msg_el.select("a.tgme_widget_message_document_wrap"):
                title_el = doc_el.select_one(".tgme_widget_message_document_title")
                fname = title_el.get_text(strip=True) if title_el else "文件"
                skipped_docs.append(fname)

            # 4. V2：关闭外链预览
            link_preview = None

            items.append({
                "id": msg_id,
                "plain_text": plain_text,
                "html_text": html_text,
                "photos": photos,
                "videos": videos,
                "is_gif": is_gif,
                "documents": documents,
                "skipped_docs": skipped_docs,
                "link_preview": link_preview,
            })

        items.sort(key=lambda x: x["id"])
        return items 
        
    def _apply_filters_and_transform(self, item: dict) -> tuple[bool, str, str, str]:
        plain = item.get("plain_text") or ""
        rich = item.get("html_text") or ""

        # 若带有外链预览且正文为空，补充链接信息便于阅读
        lp = item.get("link_preview")
        if lp and not plain:
            parts = [p for p in (lp.get("title"), lp.get("desc"), lp.get("url")) if p]
            if parts:
                plain = "\n".join(parts)
                rich = "\n".join(html_lib.escape(p) for p in parts)

        with self._config_lock:
            blacklist = list(self.config.get("blacklist_keywords") or [])
            whitelist = list(self.config.get("whitelist_keywords") or [])
            strips = list(self.config.get("strip_patterns") or [])
            header = (self.config.get("custom_header") or "").strip()
            footer = (self.config.get("custom_footer") or "").strip()

        check_target = plain.lower()
        for kw in blacklist:
            if kw.lower() in check_target:
                return False, "", "", ""

        if whitelist:
            if not any(kw.lower() in check_target for kw in whitelist):
                return False, "", "", ""

        for pat in strips:
            try:
                plain = re.sub(pat, "", plain, flags=re.IGNORECASE).strip()
                rich = re.sub(pat, "", rich, flags=re.IGNORECASE).strip()
            except re.error:
                plain = plain.replace(pat, "").strip()
                rich = rich.replace(pat, "").strip()

        cleaned_plain = plain

        if header:
            plain = f"{header}\n{plain}".strip() if plain else header
            esc_h = html_lib.escape(header)
            rich = f"{esc_h}\n{rich}".strip() if rich else esc_h

        if footer:
            plain = f"{plain}\n\n{footer}".strip() if plain else footer
            esc_f = html_lib.escape(footer)
            rich = f"{rich}\n\n{esc_f}".strip() if rich else esc_f

        return True, plain, rich, cleaned_plain

    def _post_with_retry(
        self,
        client: httpx.Client,
        url: str,
        *,
        json_payload: dict | None = None,
        data_payload: dict | None = None,
        files_payload: dict | None = None,
        max_attempts: int = 3,
    ) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                if files_payload is not None:
                    resp = client.post(url, data=data_payload or {}, files=files_payload)
                else:
                    resp = client.post(url, json=json_payload)

                if resp.status_code == 429:
                    retry_after = 5
                    try:
                        data = resp.json()
                        retry_after = int(data.get("parameters", {}).get("retry_after", 5))
                    except Exception:
                        pass
                    self.append_log(f"触发 Telegram 频率限制 (429)，等待 {retry_after} 秒后重试...")
                    time.sleep(max(1, retry_after) + 1)
                    continue

                if resp.status_code == 400:
                    detail = resp.text[:350]
                    raise RuntimeError(f"400 Bad Request: {detail}")

                if resp.status_code >= 500:
                    raise httpx.HTTPStatusError(
                        f"服务端错误 {resp.status_code}", request=resp.request, response=resp
                    )
                resp.raise_for_status()
                return resp
            except Exception as exc:
                last_exc = exc
                if "400 Bad Request" in str(exc):
                    raise
                if attempt < max_attempts and not self.stop_event.is_set():
                    backoff = min(20, 2 ** attempt)
                    self.append_log(f"发送请求异常（第 {attempt}/{max_attempts} 次）: {exc}，{backoff} 秒后重连...")
                    time.sleep(backoff)
        assert last_exc is not None
        raise last_exc

    def _download_bytes(self, client: httpx.Client, media_url: str, max_mb: int = 45) -> bytes | None:
        try:
            limit_bytes = max_mb * 1024 * 1024
            buf = bytearray()
            with client.stream("GET", media_url, timeout=35.0) as r:
                r.raise_for_status()
                for chunk in r.iter_bytes(chunk_size=65536):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > limit_bytes:
                        self.append_log(f"媒体体积超过 {max_mb}MB Bot 限制，跳过二进制上传: {media_url}")
                        return None
            return bytes(buf) if buf else None
        except Exception as e:
            self.append_log(f"下载媒体失败 ({media_url}): {e}")
            return None

    def _send_text_smart(self, client: httpx.Client, api_base: str, dest_chat: str, plain: str, rich: str) -> None:
        use_html = bool(self.config.get("preserve_html", True)) and bool(rich)
        if use_html:
            try:
                for chunk in smart_split_text(rich, 4000):
                    self._post_with_retry(
                        client,
                        f"{api_base}/sendMessage",
                        json_payload={"chat_id": dest_chat, "text": chunk, "parse_mode": "HTML"},
                    )
                return
            except Exception as html_err:
                self.append_log(f"HTML 富文本发送被拒，自动回退纯文本发送: {html_err}")

        for chunk in smart_split_text(plain, 4000):
            self._post_with_retry(
                client,
                f"{api_base}/sendMessage",
                json_payload={"chat_id": dest_chat, "text": chunk},
            )

    def _publish_one_item(
        self, client: httpx.Client, api_base: str, dest_chat: str, item: dict, plain: str, rich: str
    ) -> None:
        use_html = bool(self.config.get("preserve_html", True)) and bool(rich)
        caption_source = rich if use_html else plain
        parse_mode = "HTML" if use_html else None

        photos = item.get("photos") or []
        videos = item.get("videos") or []
        docs = item.get("documents") or []
        lp = item.get("link_preview") or {}

        # 1. 相册图视混排（同时有多张图和视频，或视频与图片组合）
        if photos and videos and not item.get("is_gif"):
            downloaded_media = []
            vid_b = self._download_bytes(client, videos[0], max_mb=48)
            if vid_b:
                downloaded_media.append(("video", "video.mp4", "video/mp4", vid_b))
            for u in photos[:9]:
                pb = self._download_bytes(client, u, max_mb=10)
                if pb:
                    downloaded_media.append(("photo", "photo.jpg", "image/jpeg", pb))

            if len(downloaded_media) >= 2:
                media_arr = []
                files_map = {}
                for pos, (mtype, fname, _mime, bdata) in enumerate(downloaded_media[:10]):
                    key = f"mix_{pos}"
                    files_map[key] = (fname, bdata, _mime)
                    entry = {"type": mtype, "media": f"attach://{key}"}
                    if pos == 0 and caption_source:
                        entry["caption"] = caption_source[:1024]
                        if parse_mode:
                            entry["parse_mode"] = parse_mode
                    media_arr.append(entry)
                try:
                    self._post_with_retry(
                        client,
                        f"{api_base}/sendMediaGroup",
                        data_payload={"chat_id": dest_chat, "media": json.dumps(media_arr, ensure_ascii=False)},
                        files_payload=files_map,
                    )
                    if len(caption_source) > 1024:
                        self._send_text_smart(client, api_base, dest_chat, plain[1024:], rich[1024:])
                    return
                except Exception as mix_err:
                    self.append_log(f"图视混排组发送失败，降级逐项处理: {mix_err}")

        # 2. 独立视频 / GIF
        if videos:
            vid_bytes = self._download_bytes(client, videos[0], max_mb=48)
            if vid_bytes:
                endpoint = "sendAnimation" if item.get("is_gif") else "sendVideo"
                field = "animation" if item.get("is_gif") else "video"
                fname = "anim.mp4" if item.get("is_gif") else "video.mp4"
                data_p = {"chat_id": dest_chat}
                if caption_source:
                    data_p["caption"] = caption_source[:1024]
                    if parse_mode:
                        data_p["parse_mode"] = parse_mode
                try:
                    self._post_with_retry(
                        client,
                        f"{api_base}/{endpoint}",
                        data_payload=data_p,
                        files_payload={field: (fname, vid_bytes, "video/mp4")},
                    )
                    if len(caption_source) > 1024:
                        self._send_text_smart(client, api_base, dest_chat, plain[1024:], rich[1024:])
                    return
                except Exception as ve:
                    self.append_log(f"{endpoint} 发送失败，降级文本: {ve}")

        # 4. 单图
        if len(photos) == 1:
            img_bytes = self._download_bytes(client, photos[0], max_mb=10)
            if img_bytes:
                data_p = {"chat_id": dest_chat}
                if caption_source:
                    data_p["caption"] = caption_source[:1024]
                    if parse_mode:
                        data_p["parse_mode"] = parse_mode
                try:
                    self._post_with_retry(
                        client,
                        f"{api_base}/sendPhoto",
                        data_payload=data_p,
                        files_payload={"photo": ("photo.jpg", img_bytes, "image/jpeg")},
                    )
                    if len(caption_source) > 1024:
                        self._send_text_smart(client, api_base, dest_chat, plain[1024:], rich[1024:])
                    return
                except Exception as pe:
                    self.append_log(f"sendPhoto 上传失败，降级发文本: {pe}")

            if plain or rich:
                self._send_text_smart(client, api_base, dest_chat, plain, rich)
                return
            raise RuntimeError("单图下载与上传均失败且无文本可降级")

        # 5. 多图相册
        if len(photos) > 1:
            downloaded = []
            for idx, url in enumerate(photos[:10]):
                b = self._download_bytes(client, url, max_mb=10)
                if b:
                    downloaded.append((idx, b))

            if len(downloaded) >= 2:
                media = []
                files_map = {}
                for pos, (_orig_idx, b) in enumerate(downloaded):
                    field_name = f"photo_{pos}"
                    files_map[field_name] = (f"{field_name}.jpg", b, "image/jpeg")
                    entry = {"type": "photo", "media": f"attach://{field_name}"}
                    if pos == 0 and caption_source:
                        entry["caption"] = caption_source[:1024]
                        if parse_mode:
                            entry["parse_mode"] = parse_mode
                    media.append(entry)
                try:
                    self._post_with_retry(
                        client,
                        f"{api_base}/sendMediaGroup",
                        data_payload={"chat_id": dest_chat, "media": json.dumps(media, ensure_ascii=False)},
                        files_payload=files_map,
                    )
                    if len(caption_source) > 1024:
                        self._send_text_smart(client, api_base, dest_chat, plain[1024:], rich[1024:])
                    return
                except Exception as mge:
                    self.append_log(f"sendMediaGroup 上传失败，降级: {mge}")

            if len(downloaded) == 1:
                data_p = {"chat_id": dest_chat}
                if caption_source:
                    data_p["caption"] = caption_source[:1024]
                    if parse_mode:
                        data_p["parse_mode"] = parse_mode
                self._post_with_retry(
                    client,
                    f"{api_base}/sendPhoto",
                    data_payload=data_p,
                    files_payload={"photo": ("photo.jpg", downloaded[0][1], "image/jpeg")},
                )
                return

        # 6. 纯外链预览图片兜底（无正文/无原生媒体时）
        if lp.get("image") and not (plain or rich):
            lp_bytes = self._download_bytes(client, lp["image"], max_mb=10)
            if lp_bytes:
                self._post_with_retry(
                    client,
                    f"{api_base}/sendPhoto",
                    data_payload={"chat_id": dest_chat, "caption": (lp.get("url") or "")[:1024]},
                    files_payload={"photo": ("preview.jpg", lp_bytes, "image/jpeg")},
                )
                return

        # 7. 纯文本 / 链接卡片文本
        if plain or rich:
            self._send_text_smart(client, api_base, dest_chat, plain, rich)

    def _run_supervisor(self) -> None:
        while not self.stop_event.is_set():
            try:
                self._last_work_ts = time.time()
                self._poll_cycle()
                self._last_work_ts = time.time()
                self._consecutive_errors = 0

                base_iv = max(10, int(self.config.get("poll_interval", 45)))
                jitter = max(0, int(self.config.get("jitter_seconds", 8)))
                sleep_sec = max(10, base_iv + random.randint(-jitter, jitter))
                for _ in range(sleep_sec):
                    if self.stop_event.is_set():
                        break
                    self._last_work_ts = time.time()
                    time.sleep(1)
            except Exception as exc:
                self._consecutive_errors += 1
                base = int(self.config.get("retry_base_delay", 5))
                cap = int(self.config.get("retry_max_delay", 120))
                delay = min(cap, base * (2 ** min(self._consecutive_errors - 1, 5)))
                self.append_log(f"轮询异常（连续第 {self._consecutive_errors} 次）: {exc}；{delay} 秒后自动重连并恢复...")
                self._update_status_bar(f"状态：重连中（{delay}秒后恢复）")
                for _ in range(delay):
                    if self.stop_event.is_set():
                        break
                    self._last_work_ts = time.time()
                    time.sleep(1)
                if not self.stop_event.is_set():
                    self._update_status_bar("状态：自动轮询运行中")

    def _poll_cycle(self) -> None:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
            )
        }
        with self._config_lock:
            token = self.config.get("bot_token", "").strip()
            global_dests = list(self.config.get("dest_channels", []))
            source_snapshot = {k: json.loads(json.dumps(v)) for k, v in self.config.get("source_channels", {}).items()}

        if not token or not global_dests or not source_snapshot:
            return

        api_base = f"https://api.telegram.org/bot{token}"

        with self._build_http_client(timeout=25.0, headers=headers) as client:
            for src_ch, meta in source_snapshot.items():
                if self.stop_event.is_set():
                    break
                if meta.get("paused"):
                    continue
                self._last_work_ts = time.time()

                with self._config_lock:
                    if src_ch not in self.config["source_channels"]:
                        continue

                try:
                    url = f"https://t.me/s/{src_ch}"
                    resp = client.get(url)
                    resp.raise_for_status()

                    items = self._parse_web_messages(resp.text)
                    if not items:
                        continue

                    latest_id = items[-1]["id"]
                    last_id = meta.get("last_msg_id")

                    if last_id is None:
                        with self._config_lock:
                            if src_ch in self.config["source_channels"]:
                                self.config["source_channels"][src_ch]["last_msg_id"] = latest_id
                        self.save_config(sync_from_ui=False)
                        self.root.after(0, self._refresh_lists)
                        self.append_log(f"初始化 @{src_ch} 游标为最新消息 ID: {latest_id}")
                        continue

                    route_targets = [t for t in (meta.get("targets") or []) if t in global_dests]
                    target_dests = route_targets if route_targets else global_dests

                    new_items = [m for m in items if m["id"] > last_id]
                    for item in new_items:
                        if self.stop_event.is_set():
                            break
                        self._last_work_ts = time.time()

                        has_any_media = bool(item["photos"] or item["videos"] or (item.get("link_preview") or {}).get("image"))
                        has_raw_text = bool((item.get("plain_text") or "").strip())
                        if item.get("skipped_docs") and not has_any_media and not has_raw_text:
                            self._stats["filtered"] += 1
                            self._inc_channel_stat(src_ch, "filtered")
                            self._update_status_bar()
                            self.append_log(f"已跳过纯文件消息 [@{src_ch} #{item['id']}]（仅转发视频/图片素材）")
                            with self._config_lock:
                                if src_ch in self.config["source_channels"]:
                                    self.config["source_channels"][src_ch]["last_msg_id"] = item["id"]
                            self.save_config(sync_from_ui=False)
                            self.root.after(0, self._refresh_lists)
                            continue

                        ok_to_send, final_plain, final_rich, cleaned_plain = self._apply_filters_and_transform(item)
                        if not ok_to_send:
                            self._stats["filtered"] += 1
                            self._inc_channel_stat(src_ch, "filtered")
                            self._update_status_bar()
                            self.append_log(f"已过滤 [@{src_ch} #{item['id']}]（命中黑白名单规则）")
                            with self._config_lock:
                                if src_ch in self.config["source_channels"]:
                                    self.config["source_channels"][src_ch]["last_msg_id"] = item["id"]
                            self.save_config(sync_from_ui=False)
                            self.root.after(0, self._refresh_lists)
                            continue

                        signatures = self._build_dedup_signatures(client, item, cleaned_plain)
                        has_media = bool(item["photos"] or item["videos"] or item["documents"] or (item.get("link_preview") or {}).get("image"))
                        has_text = bool(final_plain or final_rich)
                        all_targets_done = True

                        for dch in target_dests:
                            dup_reason = self._is_duplicate_for_dest(src_ch, item["id"], dch, signatures)
                            if dup_reason:
                                self._stats["filtered"] += 1
                                self._inc_channel_stat(src_ch, "filtered")
                                self._update_status_bar()
                                reason_txt = {"same_msg": "同消息已发过", "duplicate_image": "图片已在任意目标频道发送", "duplicate_text": "文案已在任意目标频道发送"}.get(dup_reason, "重复内容")
                                self.append_log(f"自动去重跳过 [@{src_ch} #{item['id']}] -> {dch}（{reason_txt}）")
                                continue
                            try:
                                self._publish_one_item(client, api_base, dch, item, final_plain, final_rich)
                                self._record_sent_dedup(src_ch, item["id"], dch, signatures)
                                self._stats["published"] += 1
                                self._inc_channel_stat(src_ch, "published")
                                self._update_status_bar()
                                self.append_log(f"已发布 [@{src_ch} #{item['id']}] -> {dch}")
                                time.sleep(0.8)
                            except Exception as pub_err:
                                all_targets_done = False
                                self._stats["failed"] += 1
                                self._inc_channel_stat(src_ch, "failed", str(pub_err))
                                self._update_status_bar()
                                self.append_log(f"发布失败 [@{src_ch} #{item['id']}] -> {dch}: {pub_err}")

                        self._save_dedup_store()
                        if all_targets_done or (not has_media and not has_text):
                            with self._config_lock:
                                if src_ch in self.config["source_channels"]:
                                    cur_last = self.config["source_channels"][src_ch].get("last_msg_id") or 0
                                    if item["id"] > cur_last:
                                        self.config["source_channels"][src_ch]["last_msg_id"] = item["id"]
                            self.save_config(sync_from_ui=False)
                            self.root.after(0, self._refresh_lists)
                except Exception as ch_err:
                    self._inc_channel_stat(src_ch, "failed", str(ch_err))
                    self.root.after(0, self._refresh_lists)
                    self.append_log(f"抓取 @{src_ch} 失败（已跳过该频道，不影响其他频道）: {ch_err}")


