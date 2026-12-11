
from __future__ import annotations

import os
import json
import time
import threading
import secrets
import io
from pathlib import Path
from collections import deque
from functools import wraps
from datetime import datetime, timezone, timedelta

from flask import (
    Flask, request, redirect, url_for, session,
    jsonify, render_template_string, send_file
)
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env", override=True)

from engine import TgWebConsoleApp, DEFAULT_CONFIG, CONFIG_FILE, BASE_DIR


# ==================== 中国北京时间 ====================

CHINA_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")


def china_now():
    return datetime.now(CHINA_TZ)


def china_time_str(timestamp=None):
    if timestamp is None:
        dt = china_now()
    else:
        dt = datetime.fromtimestamp(timestamp, CHINA_TZ)

    return dt.strftime("%Y-%m-%d %H:%M:%S")


# ==================== 安全配置 ====================

ADMIN_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "").strip()
FLASK_SECRET_KEY = os.environ.get("FLASK_SECRET_KEY", "").strip()

if len(ADMIN_PASSWORD) < 12:
    raise RuntimeError("请在 .env 中设置至少12位的 DASHBOARD_PASSWORD")

if len(FLASK_SECRET_KEY) < 32:
    raise RuntimeError("请在 .env 中设置至少32位的 FLASK_SECRET_KEY")

app = Flask(__name__)
app.secret_key = FLASK_SECRET_KEY

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    MAX_CONTENT_LENGTH=2 * 1024 * 1024
)


# ==================== 无桌面环境兼容 ====================

class DummyRoot:
    def after(self, *_args, **_kwargs):
        return None


class HeadlessForwarder(TgWebConsoleApp):

    def __init__(self):
        self.root = DummyRoot()
        self.config = self.load_config()

        self.stop_event = threading.Event()
        self.worker_thread = None
        self.heartbeat_thread = None

        self._config_lock = threading.RLock()
        self._consecutive_errors = 0
        self._hb_failures = 0
        self._last_work_ts = time.time()
        self._is_running = False

        self._stats = {
            "published": 0,
            "filtered": 0,
            "failed": 0
        }

        self._fetched_cache = {}
        self._tray_icon = None
        self._sent_targets = {}
        self._global_seen_images = []
        self._global_seen_texts = []

        self.logs = deque(maxlen=500)

        self._load_dedup_store()

    def append_log(self, msg):
        line = f"[{china_time_str()}] {msg}"
        self.logs.append(line)

        try:
            from engine import DISK_LOGGER
            DISK_LOGGER.info(line)
        except Exception:
            pass

    def _update_status_bar(self, prefix=None):
        return None

    def _set_hb_text(self, text):
        self.hb_text = text

    def _refresh_lists(self):
        return None

    def save(self):
        self.save_config(sync_from_ui=False)

    def start(self):
        with self._config_lock:

            if not self.config.get("bot_token"):
                raise ValueError("请先填写 Telegram Bot Token")

            if not self.config.get("source_channels"):
                raise ValueError("请至少添加一个源频道")

            if not self.config.get("dest_channels"):
                raise ValueError("请至少添加一个目标频道")

            if self.worker_thread and self.worker_thread.is_alive():
                return

            self.stop_event.clear()
            self._is_running = True
            self._consecutive_errors = 0
            self._last_work_ts = time.time()

            self.worker_thread = threading.Thread(
                target=self._run_supervisor,
                daemon=True,
                name="telegram-forwarder"
            )

            self.worker_thread.start()
            self._write_heartbeat_file("running")
            self.append_log("网页控制台启动自动轮询。")

    def stop(self):
        self.stop_event.set()
        self._is_running = False
        self._write_heartbeat_file("stopped")
        self.append_log("已从网页控制台停止自动轮询。")


engine_lock = threading.RLock()
engine = HeadlessForwarder()


# ==================== 自动恢复 ====================

def _auto_start_saved_config():
    try:
        if (
            engine.config.get("bot_token")
            and engine.config.get("source_channels")
            and engine.config.get("dest_channels")
        ):
            engine.start()

    except Exception as exc:
        engine.append_log(f"自动恢复启动失败：{exc}")


if os.environ.get("AUTO_START", "1").strip().lower() not in (
    "0", "false", "no"
):
    threading.Timer(2.0, _auto_start_saved_config).start()


# ==================== 登录页面 ====================

LOGIN_HTML = '''<!doctype html>
<html lang="zh">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录</title>
<style>
body{
font:16px system-ui;
background:#101827;
color:#e5e7eb;
display:grid;
place-items:center;
min-height:90vh
}
.box{
background:#1f2937;
padding:28px;
border-radius:14px;
width:min(360px,90vw)
}
input,button{
box-sizing:border-box;
width:100%;
padding:12px;
margin-top:12px;
border-radius:8px;
border:1px solid #4b5563
}
button{
background:#2563eb;
color:white;
border:0;
cursor:pointer
}
.err{color:#fca5a5}
</style>

<div class="box">
<h2>Telegram 转发控制台</h2>

{% if error %}
<p class="err">{{error}}</p>
{% endif %}

<form method="post">
<input type="password"
name="password"
placeholder="管理密码"
required autofocus>
<button>登录</button>
</form>

</div>
</html>'''


# ==================== 管理页面 ====================

PANEL_HTML = r'''<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Telegram 转发管理</title>

<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{
margin:0;
background:#0b1220;
color:#e5e7eb;
font:14px system-ui,-apple-system,Segoe UI,sans-serif
}
.wrap{max-width:1100px;margin:auto;padding:20px}
.top{
display:flex;
justify-content:space-between;
align-items:center;
gap:12px;
flex-wrap:wrap
}
.muted{color:#9ca3af}
.grid{
display:grid;
grid-template-columns:repeat(auto-fit,minmax(260px,1fr));
gap:14px
}
.card{
background:#111c2e;
border:1px solid #263449;
border-radius:12px;
padding:16px;
margin:14px 0
}
h1{font-size:22px}
h2{font-size:16px;margin:0 0 12px}
label{display:block;color:#cbd5e1;margin:9px 0 5px}
input,textarea,button{
font:inherit;
border-radius:8px;
border:1px solid #37465e;
background:#0b1424;
color:#e5e7eb;
padding:10px;
width:100%
}
textarea{min-height:90px;resize:vertical}
button{
background:#2563eb;
border:0;
cursor:pointer;
font-weight:600
}
button.secondary{background:#334155}
button.danger{background:#b91c1c}
button.small{
width:auto;
padding:7px 10px;
margin:3px
}
.actions{display:flex;gap:8px;flex-wrap:wrap}
.actions button{width:auto}
.row{display:flex;gap:8px}
.row>*{flex:1}
.item{
padding:9px;
border:1px solid #29384d;
border-radius:8px;
margin:6px 0;
display:flex;
justify-content:space-between;
gap:8px;
align-items:center;
overflow-wrap:anywhere
}
.pill{
padding:4px 8px;
border-radius:99px;
background:#164e3a;
color:#bbf7d0
}
.bad{background:#7f1d1d;color:#fecaca}
pre{
white-space:pre-wrap;
overflow-wrap:anywhere;
background:#07101e;
padding:12px;
border-radius:8px;
max-height:360px;
overflow:auto
}
.tabs{
display:flex;
gap:8px;
flex-wrap:wrap;
margin-top:18px
}
.tabs button{width:auto;background:#334155}
.tabs button.active{background:#2563eb}
.tab{display:none}
.tab.active{display:block}
.hint{font-size:12px;color:#9ca3af}
a{color:#93c5fd}
@media(max-width:600px){
.wrap{padding:12px}
.row{display:block}
}
</style>
</head>

<body>
<div class="wrap">

<div class="top">
<div>
<h1>Telegram 自动转发管理</h1>
<div class="muted">网页控制台 · 后台服务 · 配置自动保存</div>
<div class="muted">时间标准：中国北京时间 UTC+8</div>
</div>

<div class="actions">
<span id="state" class="pill">读取状态中</span>
<button class="secondary"
onclick="location.href='/logout'">退出</button>
</div>
</div>

<div class="tabs">
<button class="active" onclick="tab('overview',this)">运行状态</button>
<button onclick="tab('config',this)">基础配置</button>
<button onclick="tab('channels',this)">频道路由</button>
<button onclick="tab('rules',this)">过滤与排版</button>
<button onclick="tab('logs',this)">运行日志</button>
</div>

<section id="overview" class="tab active">

<div class="grid">
<div class="card">
<h2>运行控制</h2>
<p id="statusText" class="muted">状态加载中</p>

<div class="actions">
<button onclick="control('start')">启动自动转发</button>
<button class="danger" onclick="control('stop')">停止</button>
</div>
</div>

<div class="card">
<h2>累计统计</h2>
<div id="stats">—</div>
<p class="hint">统计数据来自当前运行进程。</p>
</div>
</div>

<div class="card">
<h2>各源频道统计</h2>
<div id="channelStats">—</div>
</div>

</section>


<section id="config" class="tab">

<div class="card">
<h2>Telegram 连接</h2>

<label>Bot Token（留空表示不修改现有 Token）</label>
<input id="token" type="password" placeholder="输入 Bot Token">

<label>代理地址（可选）</label>
<input id="proxy" placeholder="留空表示不使用代理">

<div class="row">
<div>
<label>轮询间隔（秒，至少 10）</label>
<input id="poll" type="number" min="10" value="45">
</div>

<div>
<label>随机抖动（秒）</label>
<input id="jitter" type="number" min="0" value="8">
</div>
</div>

<label>
<input id="html" type="checkbox" style="width:auto">
保留原帖 HTML 富文本
</label>

<div class="actions">
<button onclick="saveConfig()">保存配置</button>
</div>

<p class="hint">
Token 仅保存在服务器配置文件，不会在页面回显。
</p>
</div>

<div class="card">
<h2>配置备份与恢复</h2>

<div class="actions">
<button onclick="exportConfig()">导出配置</button>
<button class="secondary" onclick="document.getElementById('importFile').click()">导入配置</button>
<input id="importFile" type="file" accept=".json,application/json" style="display:none" onchange="importConfig(this)">
</div>

<p class="hint">
导出的配置文件可能包含 Bot Token，请妥善保管，不要分享给他人。
</p>
</div>

</section>


<section id="channels" class="tab">

<div class="grid">

<div class="card">
<h2>源频道</h2>

<div class="row">
<input id="srcInput" placeholder="频道用户名或 t.me 链接">
<button onclick="addSource()">添加</button>
</div>

<div id="sources"></div>
</div>

<div class="card">
<h2>目标频道</h2>

<div class="row">
<input id="dstInput" placeholder="@目标频道 或频道 ID">
<button onclick="addDest()">添加</button>
</div>

<div id="dests"></div>

<p class="hint">
Bot 必须已加入目标频道并具有发布权限。
</p>
</div>

</div>
</section>


<section id="rules" class="tab">

<div class="card">
<h2>内容过滤与排版</h2>

<label>黑名单关键词（每行一条）</label>
<textarea id="blacklist"></textarea>

<label>白名单关键词（每行一条；留空不过滤）</label>
<textarea id="whitelist"></textarea>

<label>自动剔除正则/文本（每行一条）</label>
<textarea id="strips"></textarea>

<div class="row">
<div>
<label>固定开头</label>
<input id="header">
</div>

<div>
<label>固定尾巴</label>
<input id="footer">
</div>
</div>

<button onclick="saveRules()">保存过滤规则</button>
</div>

</section>


<section id="logs" class="tab">

<div class="card">

<div class="top">
<h2>最近运行日志</h2>
<button class="secondary small" onclick="loadLogs()">刷新</button>
</div>

<pre id="logbox">等待日志…</pre>

</div>

</section>

<div class="hint">
安全提示：请设置强管理密码。只转发你有权管理或获准转发的内容。
</div>

</div>


<script>

function tab(id,b){
document.querySelectorAll('.tab').forEach(x=>x.classList.remove('active'));
document.getElementById(id).classList.add('active');
document.querySelectorAll('.tabs button').forEach(x=>x.classList.remove('active'));
b.classList.add('active');
}

async function api(path,method='GET',body){
let r=await fetch(path,{
method,
headers:{'Content-Type':'application/json'},
body:body?JSON.stringify(body):undefined
});
let d=await r.json().catch(()=>({error:'服务器返回无效响应'}));
if(!r.ok)throw Error(d.error||'请求失败');
return d;
}

function lines(id){
return document.getElementById(id).value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean);
}

function esc(s){
return String(s).replace(/[&<>"']/g,c=>({
'&':'&amp;',
'<':'&lt;',
'>':'&gt;',
'"':'&quot;',
"'":'&#39;'
}[c]));
}

async function refresh(){

try{

let d=await api('/api/state');

document.getElementById('state').textContent=d.running?'运行中':'已停止';
document.getElementById('state').className=d.running?'pill':'pill bad';

document.getElementById('statusText').textContent=
(d.running?'自动转发运行中':'自动转发已停止')+
' · 心跳 '+d.heartbeat+
' · 最近活动 '+d.last_work;

document.getElementById('stats').textContent=
`成功：${d.stats.published}　过滤：${d.stats.filtered}　失败：${d.stats.failed}`;

document.getElementById('channelStats').innerHTML=
d.sources.map(s=>`
<div class="item">
<span>
@${esc(s.name)}<br>
<small class="muted">
目标：${esc((s.targets||[]).join(', ')||'全部目标')}
· ${s.paused?'已暂停':'运行中'}
· 成功 ${s.stats.published||0}
· 过滤 ${s.stats.filtered||0}
· 失败 ${s.stats.failed||0}
</small>
</span>
</div>
`).join('')||'尚未添加源频道';

document.getElementById('sources').innerHTML=
d.sources.map(s=>`
<div class="item">
<span>@${esc(s.name)} ${s.paused?'(暂停)':''}</span>
<span>
<button class="small secondary"
onclick="pauseSource('${encodeURIComponent(s.name)}')">
${s.paused?'恢复':'暂停'}
</button>
<button class="small danger"
onclick="removeSource('${encodeURIComponent(s.name)}')">
删除
</button>
</span>
</div>
`).join('')||'<p class="muted">尚无源频道</p>';

document.getElementById('dests').innerHTML=
d.dests.map(s=>`
<div class="item">
<span>${esc(s)}</span>
<button class="small danger"
onclick="removeDest('${encodeURIComponent(s)}')">
删除
</button>
</div>
`).join('')||'<p class="muted">尚无目标频道</p>';

if(!window.loaded){

document.getElementById('poll').value=d.config.poll_interval;
document.getElementById('jitter').value=d.config.jitter_seconds;
document.getElementById('proxy').value=d.config.proxy_url||'';
document.getElementById('html').checked=!!d.config.preserve_html;

document.getElementById('blacklist').value=(d.config.blacklist_keywords||[]).join('\n');
document.getElementById('whitelist').value=(d.config.whitelist_keywords||[]).join('\n');
document.getElementById('strips').value=(d.config.strip_patterns||[]).join('\n');

document.getElementById('header').value=d.config.custom_header||'';
document.getElementById('footer').value=d.config.custom_footer||'';

window.loaded=true;
}

}catch(e){
console.error(e);
}

}


async function saveConfig(){

try{

await api('/api/config','POST',{
bot_token:document.getElementById('token').value,
proxy_url:document.getElementById('proxy').value,
poll_interval:+document.getElementById('poll').value,
jitter_seconds:+document.getElementById('jitter').value,
preserve_html:document.getElementById('html').checked
});

document.getElementById('token').value='';
alert('配置已保存');

}catch(e){
alert(e.message);
}

}


async function saveRules(){

try{

await api('/api/config','POST',{
blacklist_keywords:lines('blacklist'),
whitelist_keywords:lines('whitelist'),
strip_patterns:lines('strips'),
custom_header:document.getElementById('header').value,
custom_footer:document.getElementById('footer').value
});

alert('规则已保存');

}catch(e){
alert(e.message);
}

}


async function addSource(){

try{
await api('/api/source','POST',{
channel:document.getElementById('srcInput').value
});
document.getElementById('srcInput').value='';
refresh();
}catch(e){
alert(e.message);
}

}


async function addDest(){

try{
await api('/api/dest','POST',{
channel:document.getElementById('dstInput').value
});
document.getElementById('dstInput').value='';
refresh();
}catch(e){
alert(e.message);
}

}


async function removeSource(n){
try{
await api('/api/source/'+n,'DELETE');
refresh();
}catch(e){alert(e.message)}
}

async function removeDest(n){
try{
await api('/api/dest/'+n,'DELETE');
refresh();
}catch(e){alert(e.message)}
}

async function pauseSource(n){
try{
await api('/api/source/'+n+'/pause','POST');
refresh();
}catch(e){alert(e.message)}
}


async function control(a){

try{
let d=await api('/api/'+a,'POST',{});
alert(d.message||'完成');
refresh();
}catch(e){
alert(e.message);
}

}


async function loadLogs(){

try{
let d=await api('/api/logs');
document.getElementById('logbox').textContent=d.logs.join('\n')||'暂无日志';
}catch(e){
console.error(e);
}

}


async function exportConfig(){

try{

let r=await fetch('/api/export');
if(!r.ok)throw Error('导出失败');

let blob=await r.blob();
let a=document.createElement('a');

a.href=URL.createObjectURL(blob);
a.download='telegram_config_backup.json';
a.click();

URL.revokeObjectURL(a.href);

}catch(e){
alert(e.message);
}

}


async function importConfig(input){

if(!input.files.length)return;

if(!confirm('导入会覆盖当前配置，确定继续吗？')){
input.value='';
return;
}

try{

let file=input.files[0];
let data=JSON.parse(await file.text());

await api('/api/import','POST',data);

alert('配置导入成功，请检查配置后重新启动转发。');

window.loaded=false;
refresh();

}catch(e){
alert('导入失败：'+e.message);

}

input.value='';

}


refresh();
loadLogs();

setInterval(refresh,8000);
setInterval(loadLogs,12000);

</script>
</body>
</html>'''


# ==================== 登录验证 ====================

def login_required(fn):

    @wraps(fn)
    def wrapped(*args, **kwargs):

        if not session.get("ok"):

            if request.path.startswith("/api/"):
                return jsonify(error="请先登录"), 401

            return redirect(url_for("login"))

        return fn(*args, **kwargs)

    return wrapped


# ==================== 网页路由 ====================

@app.route("/login", methods=["GET", "POST"])
def login():

    error = ""

    if request.method == "POST":

        password = request.form.get("password", "")

        if secrets.compare_digest(password, ADMIN_PASSWORD):
            session.clear()
            session["ok"] = True
            return redirect("/")

        error = "密码不正确"

    return render_template_string(LOGIN_HTML, error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect("/login")


@app.route("/")
@login_required
def home():
    return render_template_string(PANEL_HTML)


# ==================== 状态接口 ====================

@app.get("/api/state")
@login_required
def state():

    with engine._config_lock:
        cfg = json.loads(json.dumps(engine.config))

    cfg.pop("bot_token", None)

    return jsonify(
        running=bool(
            engine._is_running
            and engine.worker_thread
            and engine.worker_thread.is_alive()
        ),
        stats=engine._stats,
        heartbeat=getattr(engine, "hb_text", "未检测"),
        last_work=china_time_str(engine._last_work_ts),
        sources=[
            {"name": k, **v}
            for k, v in cfg["source_channels"].items()
        ],
        dests=cfg["dest_channels"],
        config=cfg
    )


# ==================== 配置保存 ====================

@app.post("/api/config")
@login_required
def update_config():

    data = request.get_json(force=True) or {}

    allowed = {
        "bot_token",
        "proxy_url",
        "poll_interval",
        "jitter_seconds",
        "heartbeat_interval",
        "retry_base_delay",
        "retry_max_delay",
        "preserve_html",
        "blacklist_keywords",
        "whitelist_keywords",
        "strip_patterns",
        "custom_header",
        "custom_footer"
    }

    with engine._config_lock:

        for k, v in data.items():

            if k not in allowed:
                continue

            if k == "bot_token" and not str(v or "").strip():
                continue

            if k in (
                "poll_interval",
                "jitter_seconds",
                "heartbeat_interval",
                "retry_base_delay",
                "retry_max_delay"
            ):

                try:
                    v = max(0, int(v))
                except (ValueError, TypeError):
                    return jsonify(error=f"{k} 必须是数字"), 400

                if k == "poll_interval":
                    v = max(10, v)

            if k in (
                "blacklist_keywords",
                "whitelist_keywords",
                "strip_patterns"
            ) and not isinstance(v, list):

                return jsonify(error=f"{k} 必须是数组"), 400

            engine.config[k] = v

        engine.save_config(sync_from_ui=False)

    engine.append_log("网页控制台更新了配置。")

    return jsonify(ok=True)


# ==================== 配置导出 ====================

@app.get("/api/export")
@login_required
def export_config():

    with engine._config_lock:
        data = json.loads(json.dumps(engine.config))

    raw = json.dumps(
        data,
        ensure_ascii=False,
        indent=2
    ).encode("utf-8")

    return send_file(
        io.BytesIO(raw),
        mimetype="application/json",
        as_attachment=True,
        download_name="telegram_config_backup.json"
    )


# ==================== 配置导入 ====================

@app.post("/api/import")
@login_required
def import_config():

    data = request.get_json(force=True)

    if not isinstance(data, dict):
        return jsonify(error="配置文件格式错误"), 400

    allowed = set(DEFAULT_CONFIG.keys())

    with engine._config_lock:

        old_token = engine.config.get("bot_token", "")

        for key in allowed:
            if key in data:
                engine.config[key] = data[key]

        if not engine.config.get("bot_token"):
            engine.config["bot_token"] = old_token

        try:
            engine.save_config(sync_from_ui=False)
        except Exception as exc:
            return jsonify(error=str(exc)), 400

    engine.append_log("网页控制台导入了配置。")

    return jsonify(ok=True)


# ==================== 源频道管理 ====================

@app.post("/api/source")
@login_required
def add_source():

    raw = (request.get_json(force=True) or {}).get("channel", "")
    ch = engine._normalize_source_channel(raw)

    if not ch:
        return jsonify(error="请输入有效源频道"), 400

    with engine._config_lock:

        if ch not in engine.config["source_channels"]:

            engine.config["source_channels"][ch] = (
                engine._default_channel_meta()
            )

            engine.save_config(sync_from_ui=False)

    engine.append_log(f"添加源频道 @{ch}")

    return jsonify(ok=True)


@app.delete("/api/source/<path:channel>")
@login_required
def delete_source(channel):

    with engine._config_lock:

        engine.config["source_channels"].pop(channel, None)
        engine.save_config(sync_from_ui=False)

    engine.append_log(f"删除源频道 @{channel}")

    return jsonify(ok=True)


@app.post("/api/source/<path:channel>/pause")
@login_required
def pause_source(channel):

    with engine._config_lock:

        meta = engine.config["source_channels"].get(channel)

        if not meta:
            return jsonify(error="源频道不存在"), 404

        meta["paused"] = not bool(meta.get("paused"))
        paused = meta["paused"]

        engine.save_config(sync_from_ui=False)

    engine.append_log(
        f"源频道 @{channel} 已" + ("暂停" if paused else "恢复")
    )

    return jsonify(ok=True, paused=paused)


# ==================== 目标频道管理 ====================

@app.post("/api/dest")
@login_required
def add_dest():

    raw = (request.get_json(force=True) or {}).get("channel", "")
    ch = engine._normalize_dest_channel(raw)

    if not ch:
        return jsonify(error="请输入有效目标频道"), 400

    with engine._config_lock:

        if ch not in engine.config["dest_channels"]:

            engine.config["dest_channels"].append(ch)
            engine.save_config(sync_from_ui=False)

    engine.append_log(f"添加目标频道 {ch}")

    return jsonify(ok=True)


@app.delete("/api/dest/<path:channel>")
@login_required
def delete_dest(channel):

    with engine._config_lock:

        engine.config["dest_channels"] = [
            x for x in engine.config["dest_channels"]
            if x != channel
        ]

        engine.save_config(sync_from_ui=False)

    engine.append_log(f"删除目标频道 {channel}")

    return jsonify(ok=True)


# ==================== 启动和停止 ====================

@app.post("/api/start")
@login_required
def start():

    try:
        engine.start()

    except Exception as exc:
        return jsonify(error=str(exc)), 400

    return jsonify(ok=True, message="自动转发已启动")


@app.post("/api/stop")
@login_required
def stop():

    engine.stop()

    return jsonify(ok=True, message="自动转发已停止")


# ==================== 日志 ====================

@app.get("/api/logs")
@login_required
def logs():

    return jsonify(
        logs=list(engine.logs)[-250:]
    )


# ==================== 程序入口 ====================

if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=11267,
        threaded=True,
        debug=False
    )
