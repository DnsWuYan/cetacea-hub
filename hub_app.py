# -*- coding: utf-8 -*-
"""Cetacea 赛博空间 · 文件中转站
- 局域网：直传本机
- 公网：浏览器拿预签名 URL 直传 R2（绕开 Cloudflare Tunnel 100MB 单请求限制）
- R2 快满/出错：自动降级成本机分片上传
"""
import datetime as dt
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from functools import wraps
from urllib.parse import quote
import urllib.request

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from flask import (Flask, Response, jsonify, redirect, render_template, request,
                   send_from_directory, session, stream_with_context, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")      # 本机存的文件
NOTE_DIR = os.path.join(BASE_DIR, "notes")           # 本机存的笔记
NOTE_PREFIX = "notes/"                               # R2 里的笔记前缀
NOTE_INDEX = NOTE_PREFIX + "_index.json"
PART_DIR = os.path.join(BASE_DIR, ".parts")          # 分片临时目录
SECRET_FILE = os.path.join(BASE_DIR, ".flask_secret")
FEED_FILE = os.path.join(BASE_DIR, ".feed_count")

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("hub")
_pub_cache = {}          # R2 公网直链可用性缓存：key -> (ok, 检查时刻)


# ---------------- 配置 ----------------
def load_env(path):
    """把 .env 里的 KEY=VALUE 灌进环境变量（不覆盖已有的）"""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


load_env(os.path.join(BASE_DIR, ".env"))
env = os.environ.get

# 全部从环境变量 / .env 读取，仓库里不放任何密钥
R2_ACCESS_KEY = env("R2_ACCESS_KEY", "")
R2_SECRET_KEY = env("R2_SECRET_KEY", "")
R2_ENDPOINT = env("R2_ENDPOINT", "")
R2_BUCKET = env("R2_BUCKET", "")
R2_READY = bool(R2_ACCESS_KEY and R2_SECRET_KEY and R2_ENDPOINT and R2_BUCKET)
R2_MAX_SIZE = int(env("R2_MAX_SIZE", str(9 * 1024 ** 3)))   # 超过这个用量就提示
ADMIN_PASSWORD = env("ADMIN_PASSWORD", "")
COOKIE_SECURE = env("COOKIE_SECURE", "0") == "1"
MAX_UPLOAD_MB = int(env("MAX_UPLOAD_MB", "64"))              # 单请求上限（CF 隧道 100MB，留几 MB 余量）
PUBLIC_URL = (env("PUBLIC_URL", "") or "").rstrip("/")
# R2 桶绑的自定义域名（公共读）。配上就直接 302 过去，边缘直发，比服务端中转快得多
R2_PUBLIC_BASE = (env("R2_PUBLIC_BASE", "") or "").rstrip("/")
DL_CHUNK = int(env("DL_CHUNK_MB", "32")) * 1024 * 1024   # 分片下载每段大小
APP_VERSION = env("APP_VERSION", "0.1.0")

if not ADMIN_PASSWORD:
    ADMIN_PASSWORD = secrets.token_urlsafe(9)
    log.warning("没有设置 ADMIN_PASSWORD，本次运行临时口令：%s（重启会变）", ADMIN_PASSWORD)


class _NoR2:
    """没配 R2 时的替身：任何调用都抛 ClientError，走各接口已有的降级分支"""

    def __getattr__(self, name):
        def _boom(*_a, **_k):
            raise ClientError({"Error": {"Code": "NoR2",
                                         "Message": "没有配置 R2（见 .env.example）"}}, name)
        return _boom


if R2_READY:
    s3 = boto3.client(
        "s3",
        endpoint_url=R2_ENDPOINT,
        aws_access_key_id=R2_ACCESS_KEY,
        aws_secret_access_key=R2_SECRET_KEY,
        region_name="auto",
        config=Config(
            signature_version="s3v4",
            connect_timeout=5,
            read_timeout=30,
            retries={"max_attempts": 3},
            # R2 不吃 aws-chunked + CRC32 校验，显式关掉
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )
else:
    s3 = _NoR2()
    log.warning("未配置 R2，仅启用本机存储模式")


def _secret_key():
    """固定 SECRET_KEY：重启不掉登录，多进程也一致"""
    try:
        if os.path.exists(SECRET_FILE):
            value = open(SECRET_FILE, encoding="utf-8").read().strip()
            if value:
                return value
        value = secrets.token_hex(32)
        with open(SECRET_FILE, "w", encoding="utf-8") as f:
            f.write(value)
        return value
    except OSError as e:      # 目录只读之类：退回随机 key，至少能跑
        log.warning("写不了 %s（%s），这回用临时 key", SECRET_FILE, e)
        return secrets.token_hex(32)


app = Flask(__name__)
DEBUG = env("DEBUG", "0") == "1"        # 开发时设 DEBUG=1：模板改完刷新就生效
app.config.update(
    SECRET_KEY=_secret_key(),
    UPLOAD_FOLDER=UPLOAD_DIR,
    MAX_CONTENT_LENGTH=MAX_UPLOAD_MB * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=COOKIE_SECURE,
    PREFERRED_URL_SCHEME="https" if COOKIE_SECURE else "http",
    TEMPLATES_AUTO_RELOAD=DEBUG,
)
app.jinja_env.auto_reload = DEBUG
# 在 Cloudflare Tunnel 后面：让 url_for(_external=True) 生成 https 链接
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


@app.after_request
def no_store_api(resp):
    """接口响应一律不缓存：预签名地址带时效，被浏览器缓存住会拿到过期的桶/签名"""
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        resp.headers["Pragma"] = "no-cache"
    return resp

PASSWORD_HASH = generate_password_hash(ADMIN_PASSWORD)

_state_lock = threading.Lock()
login_attempts = {}
TEMP_SHARES = {}
r2_size = {"value": None}     # None = 还没算过


# ---------------- 小工具 ----------------
_BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe_name(name):
    """保留中文，只去掉路径分隔符和非法字符"""
    name = (name or "").replace("\\", "/").split("/")[-1].strip()
    name = _BAD_CHARS.sub("_", name)
    return (name[:150] or "unnamed")


def clean_key(raw):
    """R2 里的 key 可能带 uploads/ 前缀：保留目录，只挡穿越"""
    key = (raw or "").replace("\\", "/").lstrip("/").strip()
    if not key or ".." in key.split("/"):
        return None
    return key


_R2_TOKEN = re.compile(r"^[0-9a-f]{8}-")


def new_r2_key(name):
    """R2 对象名加 8 位随机前缀：桶绑了公开自定义域时，别人猜不到 URL"""
    return f"uploads/{secrets.token_hex(4)}-{name}"


def display_name(key):
    """列表里显示的名字：去掉目录与随机前缀"""
    base = (key or "").split("/")[-1]
    return _R2_TOKEN.sub("", base) or base


def list_r2(prefix=""):
    """分页遍历 R2 对象（单次最多 1000，必须翻页）"""
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=R2_BUCKET, Prefix=prefix):
        for obj in page.get("Contents", []):
            yield obj


def r2_used(refresh=False):
    """当前 R2 用量；refresh=False 时用缓存"""
    with _state_lock:
        if r2_size["value"] is not None and not refresh:
            return r2_size["value"]
    total = 0
    try:
        for obj in list_r2():
            total += int(obj.get("Size", 0))
    except Exception as e:
        log.warning("统计 R2 用量失败：%s", e)
        return r2_size["value"] or 0
    with _state_lock:
        r2_size["value"] = total
    return total


def human_size(num):
    num = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.2f} {unit}"
        num /= 1024


def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not session.get("logged_in"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "登录已过期"}), 401
            return redirect(url_for("login"))
        return f(*a, **kw)
    return wrapper


def client_ip():
    """隧道下所有请求都来自 127.0.0.1，此时用 CF 带来的真实 IP"""
    ip = request.remote_addr or "?"
    if ip.startswith(("127.", "::1")):
        cf = request.headers.get("CF-Connecting-IP")
        if cf:
            return cf
    return ip


_LAN_HOST = re.compile(
    r"^(localhost|127\.|0\.0\.0\.0|192\.168\.|10\.|172\.(1[6-9]|2[0-9]|3[0-1])\.|169\.254\.)")


def external_url(endpoint, **values):
    """局域网访问就给局域网链接，公网访问才用配置的 https 地址"""
    host = (request.host or "").split(":")[0].strip().lower()
    if _LAN_HOST.match(host):
        # 浏览器地址栏怎么访问的，链接就怎么给（手机连同一个 Wi-Fi 也能点开）
        return request.host_url.rstrip("/") + url_for(endpoint, **values)
    if PUBLIC_URL:
        return PUBLIC_URL + url_for(endpoint, **values)
    proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "http")
    proto = proto.split(",")[0].strip().lower()
    if proto not in ("http", "https"):
        proto = request.scheme or "http"
    return url_for(endpoint, _external=True, _scheme=proto, **values)


# ---------------- 登录 ----------------
# ---------------- 健康检查（给 docker / 反代探活用，不需要登录） ----------------
@app.route("/healthz")
def healthz():
    return jsonify({"ok": True, "r2": R2_READY, "version": APP_VERSION})


@app.route("/login", methods=["GET", "POST"])
def login():
    ip = client_ip()
    now = time.time()
    rec = login_attempts.get(ip)
    if rec and rec["count"] >= 5 and now - rec["lock"] < 300:
        left = int(300 - (now - rec["lock"]))
        return render_template("login.html", error=f"试错次数太多，请 {left} 秒后再试～")
    if request.method == "POST":
        if check_password_hash(PASSWORD_HASH, request.form.get("password", "")):
            login_attempts.pop(ip, None)
            session["logged_in"] = True
            session.permanent = True
            return redirect(url_for("index"))
        rec = login_attempts.setdefault(ip, {"count": 0, "lock": 0})
        rec["count"] += 1
        rec["lock"] = now
        if len(login_attempts) > 500:      # 顺手清一批，别让字典无限长大
            for k in [k for k, v in login_attempts.items() if now - v["lock"] > 86400]:
                login_attempts.pop(k, None)
        return render_template("login.html", error="密码不对哦，再想想～"), 401
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.pop("logged_in", None)
    return redirect(url_for("login"))


# ---------------- 页面 ----------------
@app.route("/")
@login_required
def index():
    return render_template("hub.html")


# ---------------- 喂食器 ----------------
def _load_feed():
    try:
        return int(open(FEED_FILE, encoding="utf-8").read().strip())
    except Exception:
        return 0


feed_count = _load_feed()


@app.route("/api/feed", methods=["GET", "POST"])
@login_required
def feed_whale():
    global feed_count
    if request.method == "POST":
        with _state_lock:
            feed_count += 1
            value = feed_count
        try:
            with open(FEED_FILE, "w", encoding="utf-8") as f:
                f.write(str(value))
        except OSError:
            pass
        return jsonify({"status": "ok", "count": value})
    return jsonify({"count": feed_count})


# ---------------- 上传：策略 ----------------
@app.route("/api/get_upload_mode")
@login_required
def get_upload_mode():
    used = r2_used()
    full = used >= R2_MAX_SIZE
    return jsonify({"mode": "chunk" if (full or not R2_READY) else "r2",
                    "used": used, "limit": R2_MAX_SIZE})


# ---------------- 上传：本机直传（局域网） ----------------
@app.route("/upload", methods=["POST"])
@login_required
def upload_local():
    f = request.files.get("file")
    if f is None or not f.filename:
        return jsonify({"error": "没有收到文件"}), 400
    name = safe_name(f.filename)
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    path = os.path.join(UPLOAD_DIR, name)
    f.save(path + ".tmp")
    os.replace(path + ".tmp", path)
    return jsonify({"success": True, "filename": name})


# ---------------- 上传：R2 预签名直传 ----------------
@app.route("/api/presign_upload/<path:filename>")
@login_required
def presign_upload(filename):
    if not R2_READY:
        return jsonify({"error": "没有配置 R2，只能存本机"}), 503
    if r2_used() >= R2_MAX_SIZE:
        return jsonify({"error": "R2 空间已满"}), 403
    name = safe_name(filename)
    key = new_r2_key(name)
    try:
        url = s3.generate_presigned_url(
            "put_object",
            Params={"Bucket": R2_BUCKET, "Key": key},
            ExpiresIn=3600,
        )
    except Exception as e:
        log.error("生成预签名失败：%s", e)
        return jsonify({"error": f"生成直传地址失败：{e}"}), 500
    return jsonify({"url": url, "key": key})


@app.route("/api/confirm_upload", methods=["POST"])
@login_required
def confirm_upload():
    """不信前端报的大小，直接问 R2"""
    data = request.get_json(silent=True) or {}
    key = data.get("key") or ""
    if not key:
        return jsonify({"error": "缺少 key"}), 400
    try:
        info = s3.head_object(Bucket=R2_BUCKET, Key=key)
    except ClientError as e:
        log.warning("确认上传失败 %s：%s", key, e)
        return jsonify({"error": "R2 上找不到这个文件"}), 404
    size = int(info.get("ContentLength", 0))
    with _state_lock:
        base = r2_size["value"] or 0
        r2_size["value"] = base + size
    return jsonify({"status": "ok", "size": size})


# ---------------- 上传：本机分片（隧道降级） ----------------
@app.route("/api/upload_status")
@login_required
def upload_status():
    """这个 upload_id 已经收到哪几片（断点续传用）"""
    uid = re.sub(r"[^A-Za-z0-9_-]", "", request.args.get("upload_id") or "")
    if not uid:
        return jsonify({"error": "缺少 upload_id"}), 400
    part_dir = os.path.join(PART_DIR, uid)
    try:
        have = sorted(int(f[:6]) for f in os.listdir(part_dir) if f.endswith(".part"))
    except OSError:
        have = []
    return jsonify({"have": have})


@app.route("/api/upload_chunk", methods=["POST"])
@login_required
def upload_chunk():
    f = request.files.get("file")
    name = safe_name(request.form.get("filename"))
    try:
        index = int(request.form.get("chunk_index", ""))
        total = int(request.form.get("total_chunks", ""))
    except ValueError:
        return jsonify({"error": "分片参数不合法"}), 400
    if f is None or total < 1 or not 0 <= index < total:
        return jsonify({"error": "分片参数缺失"}), 400

    uid = re.sub(r"[^A-Za-z0-9_-]", "", request.form.get("upload_id") or "") or "single"
    if _is_aborted(uid):                 # 用户已经点了终止，在途的分片直接丢掉
        _purge_dir(os.path.join(PART_DIR, uid))
        return jsonify({"error": "这次上传已终止"}), 410
    part_dir = os.path.join(PART_DIR, uid)
    os.makedirs(part_dir, exist_ok=True)
    f.save(os.path.join(part_dir, f"{index:06d}.part"))
    if _is_aborted(uid):                 # 写到一半用户点了终止：把这片也清掉
        _purge_dir(part_dir)
        return jsonify({"error": "这次上传已终止"}), 410

    have = sorted(os.listdir(part_dir))
    if len(have) < total:
        return jsonify({"success": True, "received": len(have), "total": total})

    # 分片齐了：拼成完整文件，原子替换
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    final = os.path.join(UPLOAD_DIR, name)
    tmp = final + ".tmp"
    with open(tmp, "wb") as out:
        for part in have:
            with open(os.path.join(part_dir, part), "rb") as src:
                shutil.copyfileobj(src, out)
    os.replace(tmp, final)
    shutil.rmtree(part_dir, ignore_errors=True)
    return jsonify({"success": True, "done": True, "filename": name})


# ---------------- 上传：中途终止并清理 ----------------
_aborted = {}                       # upload_id -> 终止时间，防止在途分片又把目录建回来
_aborted_lock = threading.Lock()


def _mark_aborted(uid):
    now = time.time()
    with _aborted_lock:
        _aborted[uid] = now
        for key in [k for k, v in _aborted.items() if now - v > 600]:
            _aborted.pop(key, None)


def _is_aborted(uid):
    with _aborted_lock:
        stamp = _aborted.get(uid)
    return bool(stamp) and time.time() - stamp < 600


def _purge_dir(path):
    """删分片目录：Windows 上文件可能还被写句柄占着，隔一会儿再补一刀"""
    shutil.rmtree(path, ignore_errors=True)
    if os.path.isdir(path):
        threading.Timer(0.8, lambda: shutil.rmtree(path, ignore_errors=True)).start()


@app.route("/api/upload_abort", methods=["POST"])
@login_required
def upload_abort():
    """用户点了「终止并清理」：删掉分片目录、半截文件、R2 上的残片。
    只删「明显没传完」的东西，已经完整的不动。"""
    data = request.get_json(silent=True) or {}
    uid = re.sub(r"[^A-Za-z0-9_-]", "", data.get("upload_id") or "")
    name = safe_name(data.get("filename")) if data.get("filename") else ""
    loc = "r2" if data.get("loc") == "r2" else "local"
    try:
        expect = int(data.get("expect") or 0)
    except (TypeError, ValueError):
        expect = 0
    removed = []

    if uid:
        _mark_aborted(uid)
        part_dir = os.path.join(PART_DIR, uid)
        if os.path.isdir(part_dir):
            _purge_dir(part_dir)
            removed.append("分片目录")

    if name:
        path = os.path.join(UPLOAD_DIR, name)
        for victim in (path + ".tmp", path):
            if not os.path.isfile(victim):
                continue
            size = os.path.getsize(victim)
            if victim.endswith(".tmp") or expect <= 0 or size < expect:
                os.remove(victim)
                removed.append("本机残片")
        if loc == "r2":
            key = f"uploads/{name}"
            try:
                info = s3.head_object(Bucket=R2_BUCKET, Key=key)
                size = int(info.get("ContentLength", 0))
                if expect <= 0 or size < expect:
                    s3.delete_object(Bucket=R2_BUCKET, Key=key)
                    removed.append("R2 残片")
                    with _state_lock:
                        r2_size["value"] = None      # 让用量下次重新算
            except ClientError:
                pass                                     # 本来就没传上去

    log.info("终止上传：%s %s，清掉 %s", name or "-", loc, removed or "无")
    return jsonify({"ok": True, "removed": removed})


# ---------------- 文件列表 ----------------
@app.route("/api/files")
@login_required
def api_files():
    files = []
    if os.path.isdir(UPLOAD_DIR):
        with os.scandir(UPLOAD_DIR) as it:
            for entry in it:
                if entry.is_file() and not entry.name.endswith(".tmp"):
                    st = entry.stat()
                    files.append({"name": entry.name, "loc": "local",
                                  "size": st.st_size, "time": st.st_mtime})
    r2_ok, total = True, 0
    try:
        for obj in list_r2():
            size = int(obj.get("Size", 0))
            total += size
            key = obj["Key"]
            if key.startswith(NOTE_PREFIX):      # 笔记由笔记本自己展示，不混进文件列表
                continue
            files.append({"name": display_name(key), "key": key, "loc": "r2",
                          "size": size,
                          "time": obj["LastModified"].timestamp()})
        with _state_lock:
            r2_size["value"] = total
    except Exception as e:
        r2_ok = False
        log.warning("列出 R2 失败：%s", e)

    files.sort(key=lambda x: x["time"], reverse=True)
    out = [{
        "name": f["name"],
        "key": f.get("key") or f["name"],
        "loc": f["loc"],
        "bytes": f["size"],
        "size": human_size(f["size"]),
        "time": dt.datetime.fromtimestamp(f["time"]).strftime("%m-%d %H:%M"),
        "tag": "☁️ R2" if f["loc"] == "r2" else "🏠 本机",
    } for f in files]
    return jsonify({"files": out, "r2_ok": r2_ok,
                    "used": r2_size["value"] or 0, "limit": R2_MAX_SIZE})


# ---------------- 笔记 ----------------
def _note_id(raw):
    nid = re.sub(r"[^0-9A-Za-z_-]", "", raw or "")
    return nid if 0 < len(nid) <= 40 else ""


def _note_path(nid):
    return os.path.join(NOTE_DIR, nid + ".json")


def _r2_index():
    """R2 里的笔记目录（只存标题/时间/摘要，列表页不用逐篇去拉）"""
    try:
        obj = s3.get_object(Bucket=R2_BUCKET, Key=NOTE_INDEX)
        data = json.loads(obj["Body"].read().decode("utf-8"))
        return data if isinstance(data, list) else []
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") not in ("NoSuchKey", "404"):
            log.warning("读笔记索引失败：%s", e)
        return []


def _r2_write_index(items):
    s3.put_object(Bucket=R2_BUCKET, Key=NOTE_INDEX,
                  Body=json.dumps(items, ensure_ascii=False).encode("utf-8"),
                  ContentType="application/json")


@app.route("/api/notes")
@login_required
def api_notes():
    items = []
    if os.path.isdir(NOTE_DIR):
        for fn in sorted(os.listdir(NOTE_DIR)):
            if not fn.endswith(".json"):
                continue
            nid = _note_id(fn[:-5])
            if not nid:
                continue
            try:
                with open(os.path.join(NOTE_DIR, fn), encoding="utf-8") as fh:
                    rec = json.load(fh)
            except Exception:
                continue
            items.append({"id": nid, "title": rec.get("title") or "无题",
                          "loc": "local", "updated": int(rec.get("updated") or 0),
                          "preview": (rec.get("body") or "").strip()[:60]})
    r2_ok = R2_READY
    try:
        for rec in _r2_index():
            nid = _note_id(rec.get("id"))
            if not nid:
                continue
            items.append({"id": nid, "title": rec.get("title") or "无题",
                          "loc": "r2", "updated": int(rec.get("updated") or 0),
                          "preview": rec.get("preview") or ""})
    except Exception as e:
        log.warning("列 R2 笔记失败：%s", e)
        r2_ok = False
    items.sort(key=lambda x: x["updated"], reverse=True)
    return jsonify({"notes": items, "r2_ok": r2_ok})


@app.route("/api/note/<nid>")
@login_required
def api_note(nid):
    nid = _note_id(nid)
    if not nid:
        return jsonify({"error": "id 不合法"}), 400
    if request.args.get("loc") == "r2":
        try:
            obj = s3.get_object(Bucket=R2_BUCKET, Key=NOTE_PREFIX + nid + ".json")
            return jsonify(json.loads(obj["Body"].read().decode("utf-8")))
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            return jsonify({"error": "R2 里没有这篇（%s）" % code}), 404
    path = _note_path(nid)
    if not os.path.isfile(path):
        return jsonify({"error": "笔记不存在"}), 404
    with open(path, encoding="utf-8") as fh:
        return jsonify(json.load(fh))


@app.route("/api/note/save", methods=["POST"])
@login_required
def api_note_save():
    data = request.get_json(silent=True) or {}
    nid = _note_id(data.get("id")) or secrets.token_hex(8)
    title = (data.get("title") or "").strip()[:80] or "无题"
    body = (data.get("body") or "")[:200000]
    loc = "r2" if data.get("loc") == "r2" else "local"
    now = int(time.time())
    rec = {"id": nid, "title": title, "body": body, "updated": now, "loc": loc}
    raw = json.dumps(rec, ensure_ascii=False).encode("utf-8")
    try:
        if loc == "r2":
            s3.put_object(Bucket=R2_BUCKET, Key=NOTE_PREFIX + nid + ".json",
                          Body=raw, ContentType="application/json")
            idx = [x for x in _r2_index() if x.get("id") != nid]
            idx.append({"id": nid, "title": title, "updated": now,
                        "preview": body.strip()[:60]})
            _r2_write_index(idx[-300:])
            lp = _note_path(nid)
            if os.path.isfile(lp):
                os.remove(lp)      # 搬到 R2 了，本机副本删掉，免得两份不一样
        else:
            os.makedirs(NOTE_DIR, exist_ok=True)
            path = _note_path(nid)
            tmp = path + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(raw)
            os.replace(tmp, path)
            try:
                s3.delete_object(Bucket=R2_BUCKET, Key=NOTE_PREFIX + nid + ".json")
                _r2_write_index([x for x in _r2_index() if x.get("id") != nid])
            except Exception as e:
                log.warning("清理 R2 旧副本失败（不影响保存）：%s", e)
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        log.warning("存笔记失败：%s", e)
        return jsonify({"error": "R2 写入失败（%s）" % code}), 502
    return jsonify({"ok": True, "id": nid, "loc": loc, "updated": now})


@app.route("/api/note/delete", methods=["POST"])
@login_required
def api_note_delete():
    data = request.get_json(silent=True) or {}
    nid = _note_id(data.get("id"))
    if not nid:
        return jsonify({"error": "id 不合法"}), 400
    try:
        if data.get("loc") == "r2":
            s3.delete_object(Bucket=R2_BUCKET, Key=NOTE_PREFIX + nid + ".json")
            _r2_write_index([x for x in _r2_index() if x.get("id") != nid])
        else:
            path = _note_path(nid)
            if os.path.isfile(path):
                os.remove(path)
    except ClientError as e:
        log.warning("删笔记失败：%s", e)
        return jsonify({"error": "删除失败"}), 502
    return jsonify({"ok": True})


# ---------------- 下载 / 分享 / 删除 ----------------
def r2_public_link(key):
    """桶绑了自定义域名、并且这个对象真能公开读到，才给公网直链；否则 None（回落到中转）"""
    if not R2_PUBLIC_BASE:
        return None
    now = time.time()
    hit = _pub_cache.get(key)
    if hit and now - hit[1] < 300:
        return f"{R2_PUBLIC_BASE}/{quote(key)}" if hit[0] else None
    ok = False
    try:
        # 带浏览器 UA：Cloudflare 会拦默认的 Python-urllib UA（直接 403）
        req = urllib.request.Request(f"{R2_PUBLIC_BASE}/{quote(key)}", method="HEAD",
                                     headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        with urllib.request.urlopen(req, timeout=4) as resp:
            ok = 200 <= resp.status < 300
    except Exception as e:
        log.info("自定义域探测失败 %s：%s", key, e)
    _pub_cache[key] = (ok, now)
    return f"{R2_PUBLIC_BASE}/{quote(key)}" if ok else None


def r2_stream(key, name):
    """把 R2 的对象从服务端转出来，浏览器看到的永远是自己域名，不会碰到 S3 地址"""
    params = {"Bucket": R2_BUCKET, "Key": key}
    rng = request.headers.get("Range")
    if rng:
        params["Range"] = rng
    try:
        obj = s3.get_object(**params)
    except ClientError as e:
        code = (e.response.get("Error", {}) or {}).get("Code", "")
        log.warning("R2 读文件失败 %s：%s", key, e)
        if code == "InvalidRange":
            return jsonify({"error": "范围不合法"}), 416
        return jsonify({"error": "文件不存在或 R2 暂不可用"}), 404

    def gen():
        for chunk in obj["Body"].iter_chunks(256 * 1024):
            yield chunk

    resp = Response(stream_with_context(gen()),
                    status=206 if rng else 200,
                    mimetype="application/octet-stream")
    resp.headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(name)
    resp.headers["Accept-Ranges"] = "bytes"
    if obj.get("ContentLength") is not None:
        resp.headers["Content-Length"] = str(obj["ContentLength"])
    if obj.get("ContentRange"):
        resp.headers["Content-Range"] = obj["ContentRange"]
    return resp


@app.route("/download/<path:filename>")
@login_required
def download_file(filename):
    """永久下载链接：本机直接读盘；R2 有自定义域名就 302 过去，否则服务端中转"""
    key = clean_key(filename)
    if not key:
        return jsonify({"error": "文件名不合法"}), 400
    name = key.split("/")[-1]
    local = os.path.join(UPLOAD_DIR, name)
    if os.path.isfile(local):
        return send_from_directory(UPLOAD_DIR, name, as_attachment=True, conditional=True)
    pub = r2_public_link(key)
    if pub:                      # 桶绑了自定义域，边缘直发，速度最快且地址栏是自己的域名
        return redirect(pub)
    return r2_stream(key, name)


@app.route("/api/dl/<path:filename>")
@login_required
def download_range(filename):
    """分片下载：按 Range 取一段，前端自己拼（本机和 R2 都走这里）"""
    key = clean_key(filename)
    if not key:
        return jsonify({"error": "文件名不合法"}), 400
    try:
        start = int(request.args.get("start", 0))
        end = int(request.args.get("end", start + DL_CHUNK - 1))
    except ValueError:
        return jsonify({"error": "范围不合法"}), 400
    if start < 0 or end < start:
        return jsonify({"error": "范围不合法"}), 400
    end = min(end, start + DL_CHUNK - 1)

    local = os.path.join(UPLOAD_DIR, key.split("/")[-1])
    if os.path.isfile(local):
        size = os.path.getsize(local)
        end = min(end, size - 1)
        if start >= size:
            return jsonify({"error": "超出文件大小"}), 416
        with open(local, "rb") as fh:
            fh.seek(start)
            data = fh.read(end - start + 1)
        resp = Response(data, 206, mimetype="application/octet-stream")
        resp.headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        resp.headers["Accept-Ranges"] = "bytes"
        resp.headers["Content-Length"] = str(len(data))
        return resp

    try:
        obj = s3.get_object(Bucket=R2_BUCKET, Key=key,
                            Range=f"bytes={start}-{end}")
    except ClientError as e:
        log.warning("R2 取分片失败 %s：%s", key, e)
        return jsonify({"error": "R2 上取不到这段"}), 404
    body = obj["Body"].read()
    resp = Response(body, 206, mimetype="application/octet-stream")
    resp.headers["Content-Range"] = obj.get("ContentRange", "")
    resp.headers["Accept-Ranges"] = "bytes"
    resp.headers["Content-Length"] = str(len(body))
    return resp



@app.route("/api/share/<path:filename>")
@login_required
def create_share_link(filename):
    key = clean_key(filename)
    if not key:
        return jsonify({"error": "文件名不合法"}), 400
    token = secrets.token_urlsafe(24)
    now = time.time()
    TEMP_SHARES[token] = {"key": key, "expire": now + 86400}
    for k in [k for k, v in TEMP_SHARES.items() if v["expire"] < now]:
        TEMP_SHARES.pop(k, None)
    public = (PUBLIC_URL + url_for("share_download", token=token)) if PUBLIC_URL \
        else external_url("share_download", token=token)
    direct = r2_public_link(key)          # 桶绑了自定义域：给永久公网直链（自己的域名、不过期）
    return jsonify({"token": token,
                    "url": external_url("share_download", token=token),
                    "public_url": direct or public,
                    "direct": direct or ""})


@app.route("/share/<token>")
def share_download(token):
    rec = TEMP_SHARES.get(token)
    if not rec or time.time() > rec["expire"]:
        return "链接无效或已过期", 410
    key = rec["key"]
    name = key.split("/")[-1]
    local = os.path.join(UPLOAD_DIR, name)
    if os.path.isfile(local):
        return send_from_directory(UPLOAD_DIR, name, as_attachment=True, conditional=True)
    pub = r2_public_link(key)
    if pub:                     # 公网直链，分享出去的人直接从边缘下，不占你的隧道
        return redirect(pub)
    return r2_stream(key, name)


@app.route("/api/delete", methods=["POST"])
@login_required
def delete_file():
    data = request.get_json(silent=True) or {}
    key = clean_key(data.get("name"))
    if not key:
        return jsonify({"error": "文件名不合法"}), 400
    try:
        if data.get("loc") == "r2":
            s3.delete_object(Bucket=R2_BUCKET, Key=key)
            with _state_lock:
                r2_size["value"] = None        # 下次重新统计
        else:
            path = os.path.join(UPLOAD_DIR, key.split("/")[-1])
            if os.path.isfile(path):
                os.remove(path)
    except Exception as e:
        log.warning("删除 %s 失败：%s", key, e)
        return jsonify({"error": f"删除失败：{e}"}), 500
    return jsonify({"status": "ok"})


@app.errorhandler(413)
def too_large(_e):
    return jsonify({"error": f"单次上传不能超过 {MAX_UPLOAD_MB}MB"}), 413


# ---------------- 启动 ----------------
def init_r2_size():
    r2_used(refresh=True)


if __name__ == "__main__":
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    init_r2_size()
    port = int(env("PORT", "5001"))
    try:
        from waitress import serve
        log.info("waitress 启动：http://0.0.0.0:%s", port)
        serve(app, host="0.0.0.0", port=port, threads=16,
              max_request_body_size=MAX_UPLOAD_MB * 1024 * 1024,
              # 默认 512K 以上就写临时文件；Windows 上这一步慢到离谱
              inbuf_overflow=MAX_UPLOAD_MB * 1024 * 1024)
    except ImportError:
        log.info("没装 waitress，用 Flask 自带服务器（仅测试）")
        app.run(host="0.0.0.0", port=port, threaded=True)
