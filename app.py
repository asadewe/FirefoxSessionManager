# -*- coding: utf-8 -*-
"""
Firefox 会话管家 - 后端服务
双击 exe 后启动本地 HTTP 服务并打开浏览器界面
也支持 --silent-backup 参数供定时任务静默调用
"""
import os, sys, json, webbrowser, socket, threading, subprocess, shutil, glob, zipfile, datetime, urllib.parse, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

# ---------- 路径 ----------
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(sys.executable)
    BASE_DIR = getattr(sys, "_MEIPASS", APP_DIR)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    BASE_DIR = APP_DIR

WEB_FILE = os.path.join(BASE_DIR, "web", "index.html")
CONFIG_FILE = os.path.join(APP_DIR, "config.json")
VERSION = "1.2.0"
RELEASE_DATE = "2026-12-13"
TASK_NAME = "Firefox会话管家自动备份"
CATCHUP_TASK = "Firefox会话管家开机补备份"
GUARD_TASK = "Firefox会话管家守护进程"
GUARD_STATE = os.path.join(APP_DIR, "guard_state.json")
DEFAULT_BACKUP = os.path.join(os.path.expanduser("~"), "FirefoxBackups")

DEFAULT_CONFIG = {
    "backup_dir": DEFAULT_BACKUP,
    "interval_days": 1,
    "backup_time": "12:00",
    "keep_days": 7,
    "max_files": 0,
    "guard_interval_min": 30,   # 守护兜底快照间隔（分钟）
    "exit_snapshot": True,       # Firefox 退出瞬间存精准快照
}

def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        if os.path.exists(CONFIG_FILE):
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
    except Exception:
        pass
    # 展开 %USERPROFILE%
    bd = cfg.get("backup_dir", "")
    if "%USERPROFILE%" in bd:
        cfg["backup_dir"] = bd.replace("%USERPROFILE%", os.path.expanduser("~"))
    return cfg

def save_config(cfg):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)

# ---------- LZ4 解码 ----------
def lz4_decompress(data):
    out = bytearray(); i = 0; n = len(data)
    while i < n:
        token = data[i]; i += 1
        lit = token >> 4
        if lit == 15:
            while True:
                b = data[i]; i += 1; lit += b
                if b != 255: break
        out.extend(data[i:i + lit]); i += lit
        if i >= n: break
        offset = data[i] | (data[i + 1] << 8); i += 2
        mlen = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while True:
                b = data[i]; i += 1; mlen += b
                if b != 255: break
        start = len(out) - offset
        for _ in range(mlen):
            out.append(out[start]); start += 1
    return bytes(out)

def load_jsonlz4(path):
    raw = open(path, "rb").read()
    if raw[:8] != b"mozLz40\0":
        return None
    return json.loads(lz4_decompress(raw[12:]).decode("utf-8", "replace"))

# ---------- Firefox 配置 ----------
def profiles_root():
    return os.path.join(os.environ.get("APPDATA", ""), "Mozilla", "Firefox", "Profiles")

def find_profiles():
    root = profiles_root()
    res = []
    if not os.path.isdir(root):
        return res
    for d in os.listdir(root):
        full = os.path.join(root, d)
        if os.path.isdir(full) and os.path.isdir(os.path.join(full, "sessionstore-backups")):
            sess = os.path.join(full, "sessionstore.jsonlz4")
            bdir = os.path.join(full, "sessionstore-backups")
            ntab = 0; nwin = 0
            for cand in [sess] + sorted(glob.glob(os.path.join(bdir, "*jsonlz4*"))):
                try:
                    data = load_jsonlz4(cand)
                    if data:
                        wins = data.get("windows", [])
                        if wins:
                            nwin = len(wins)
                            ntab = sum(len(w.get("tabs", [])) for w in wins)
                            break
                except Exception:
                    pass
            res.append({
                "name": d, "path": full, "session_exists": os.path.exists(sess),
                "windows": nwin, "tabs": ntab,
            })
    return res

# ---------- 提取网址 ----------
def extract_urls_from_data(data):
    result = []
    for w in data.get("windows", []):
        for t in w.get("tabs", []):
            es = t.get("entries", [])
            if not es: continue
            cur = es[-1]
            url = cur.get("url", "")
            title = cur.get("title", "") or url
            if url and not url.startswith("about:") and not url.startswith("chrome:"):
                result.append({"title": title, "url": url})
    # 去重保序
    seen = set(); uniq = []
    for item in result:
        if item["url"] not in seen:
            seen.add(item["url"]); uniq.append(item)
    return uniq

def extract_urls_current(profile_path=None):
    root = profiles_root()
    targets = []
    if profile_path:
        p = profile_path
        targets = [os.path.join(p, "sessionstore.jsonlz4")] + sorted(glob.glob(os.path.join(p, "sessionstore-backups", "*jsonlz4*")))
    else:
        for d in os.listdir(root):
            p = os.path.join(root, d)
            if os.path.isdir(p):
                targets += [os.path.join(p, "sessionstore.jsonlz4")] + sorted(glob.glob(os.path.join(p, "sessionstore-backups", "*jsonlz4*")))
    seen = set(); uniq = []
    for f in targets:
        try:
            data = load_jsonlz4(f)
            if not data: continue
            for item in extract_urls_from_data(data):
                if item["url"] not in seen:
                    seen.add(item["url"]); uniq.append(item)
        except Exception:
            pass
    return uniq

def extract_urls_zip(zip_path):
    seen = set(); uniq = []
    try:
        with zipfile.ZipFile(zip_path) as z:
            for name in z.namelist():
                if name.endswith("jsonlz4"):
                    raw = z.read(name)
                    if raw[:8] != b"mozLz40\0": continue
                    try:
                        data = json.loads(lz4_decompress(raw[12:]).decode("utf-8", "replace"))
                    except Exception:
                        continue
                    for item in extract_urls_from_data(data):
                        if item["url"] not in seen:
                            seen.add(item["url"]); uniq.append(item)
    except Exception:
        pass
    return uniq

# ---------- 备份 / 恢复 ----------
def stamp():
    """统一时间戳：2026-12-13_12-00-00，日期可读、下划线最少"""
    return datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")

def do_backup(cfg=None, tag=""):
    cfg = cfg or load_config()
    bd = cfg["backup_dir"]
    os.makedirs(bd, exist_ok=True)
    ts = stamp()
    # tag 用连字符连接，避免堆叠下划线；如 firefox_backup_2026-12-13_12-00-00-exit.zip
    name = "firefox_backup_%s%s.zip" % (ts, ("-" + tag) if tag else "")
    zip_path = os.path.join(bd, name)
    root = profiles_root()
    tmp = os.path.join(os.environ.get("TEMP", ""), "ffmgr_%s" % ts)
    if os.path.exists(tmp): shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    found = 0
    if os.path.isdir(root):
        for d in os.listdir(root):
            p = os.path.join(root, d)
            sb = os.path.join(p, "sessionstore-backups")
            if os.path.isdir(sb):
                found += 1
                dest = os.path.join(tmp, d)
                os.makedirs(dest)
                try: shutil.copytree(sb, os.path.join(dest, "sessionstore-backups"))
                except Exception: pass
                for f in ["sessionstore.jsonlz4", "places.sqlite"]:
                    src = os.path.join(p, f)
                    if os.path.exists(src):
                        try: shutil.copy2(src, os.path.join(dest, f))
                        except Exception: pass
    if not found:
        shutil.rmtree(tmp, ignore_errors=True)
        return {"ok": False, "error": "未找到 Firefox 会话文件夹"}
    try:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            for folder, _, files in os.walk(tmp):
                for fn in files:
                    full = os.path.join(folder, fn)
                    z.write(full, os.path.relpath(full, tmp))
    except Exception as e:
        shutil.rmtree(tmp, ignore_errors=True)
        return {"ok": False, "error": "打包失败: %s" % e}
    shutil.rmtree(tmp, ignore_errors=True)
    # 日志
    try:
        with open(os.path.join(bd, "backup_log.txt"), "a", encoding="utf-8") as f:
            f.write("%s 成功 %s（%d 个配置）\n" % (datetime.datetime.now(), os.path.basename(zip_path), found))
    except Exception:
        pass
    cleanup_backups(cfg)
    return {"ok": True, "path": zip_path, "name": os.path.basename(zip_path),
            "size": os.path.getsize(zip_path), "profiles": found}

def cleanup_backups(cfg):
    bd = cfg["backup_dir"]
    keep = int(cfg.get("keep_days", 7) or 0)
    maxf = int(cfg.get("max_files", 0) or 0)
    files = sorted(glob.glob(os.path.join(bd, "firefox_backup_*.zip")), key=os.path.getmtime)
    removed = 0
    if keep > 0:
        cutoff = datetime.datetime.now().timestamp() - keep * 86400
        for f in files:
            try:
                if os.path.getmtime(f) < cutoff:
                    os.remove(f); removed += 1
            except Exception: pass
    if maxf > 0:
        files = sorted(glob.glob(os.path.join(bd, "firefox_backup_*.zip")), key=os.path.getmtime, reverse=True)
        for f in files[maxf:]:
            try: os.remove(f); removed += 1
            except Exception: pass
    return removed

def list_backups(cfg=None):
    cfg = cfg or load_config()
    bd = cfg["backup_dir"]
    res = []
    for f in glob.glob(os.path.join(bd, "firefox_backup_*.zip")):
        st = os.stat(f)
        res.append({
            "name": os.path.basename(f), "path": f, "size": st.st_size,
            "mtime": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            "mtime_ts": st.st_mtime,
        })
    return sorted(res, key=lambda x: -x["mtime_ts"])

def do_restore(zip_path, profile_path):
    if not os.path.exists(zip_path):
        return {"ok": False, "error": "备份文件不存在"}
    if not os.path.isdir(profile_path):
        return {"ok": False, "error": "目标 Firefox 配置不存在"}
    # 先备份当前会话
    cur = os.path.join(profile_path, "sessionstore.jsonlz4")
    if os.path.exists(cur):
        try: shutil.copy2(cur, cur + ".before_restore")
        except Exception: pass
    prev = os.path.join(profile_path, "sessionstore-backups", "previous.jsonlz4")
    if os.path.exists(prev):
        try: shutil.copy2(prev, prev + ".before_restore")
        except Exception: pass
    # 从 zip 里挑最新的会话文件
    best = None
    try:
        with zipfile.ZipFile(zip_path) as z:
            cands = [n for n in z.namelist() if n.endswith("jsonlz4")]
            cands.sort(key=lambda n: (z.getinfo(n).file_size), reverse=True)
            for cand in cands:
                raw = z.read(cand)
                if raw[:8] == b"mozLz40\0":
                    best = raw; break
    except Exception as e:
        return {"ok": False, "error": "读取备份失败: %s" % e}
    if not best:
        return {"ok": False, "error": "备份里没有可用的会话文件"}
    try:
        with open(cur, "wb") as f: f.write(best)
        os.makedirs(os.path.join(profile_path, "sessionstore-backups"), exist_ok=True)
        with open(prev, "wb") as f: f.write(best)
    except Exception as e:
        return {"ok": False, "error": "写入会话失败: %s（请先关闭 Firefox）" % e}
    return {"ok": True, "message": "恢复成功，请启动 Firefox 并在菜单→历史→恢复以前的会话查看"}

def bookmark_html(items, title="Firefox 页面清单"):
    import html
    lines = ["<!DOCTYPE NETSCAPE-Bookmark-file-1>",
             '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">',
             "<TITLE>%s</TITLE>" % html.escape(title),
             "<H1>%s</H1>" % html.escape(title), "<DL><p>"]
    for it in items:
        lines.append('    <DT><A HREF="%s">%s</A>' % (html.escape(it["url"], quote=True), html.escape(it["title"])))
    lines.append("</DL><p>")
    return "\n".join(lines)

# ---------- 守护快照 ----------
def firefox_running():
    """检测 firefox.exe 是否在运行（兼容 windowed 打包，不弹黑窗）"""
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq firefox.exe", "/NH"],
                           capture_output=True, text=True, timeout=10,
                           creationflags=0x08000000)  # CREATE_NO_WINDOW
        out = (r.stdout or "").lower()
        return "firefox.exe" in out
    except Exception:
        return False

def guard_state_read():
    try:
        if os.path.exists(GUARD_STATE):
            with open(GUARD_STATE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}

def guard_state_write(**kw):
    st = guard_state_read()
    st.update(kw)
    st["heartbeat"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(GUARD_STATE, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
    except Exception:
        pass

def guard_alive():
    """守护进程是否活着：心跳在 90 秒内视为存活"""
    st = guard_state_read()
    hb = st.get("heartbeat")
    if not hb:
        return False
    try:
        t = datetime.datetime.strptime(hb, "%Y-%m-%d %H:%M:%S")
        return (datetime.datetime.now() - t).total_seconds() < 90
    except Exception:
        return False

def guard_loop():
    """常驻循环：Firefox 退出瞬间存 exit 快照；每 N 分钟存 timer 兜底快照。--guard 参数启动。"""
    cfg = load_config()
    interval_min = int(cfg.get("guard_interval_min", 30) or 30)
    exit_on = bool(cfg.get("exit_snapshot", True))
    guard_state_write(running=True, pid=os.getpid(),
                      started=datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                      interval_min=interval_min, exit_snapshot=exit_on,
                      last_exit="", last_timer="", snapshots=0)
    was_running = firefox_running()
    last_timer = time.time()
    seq = 0
    while True:
        time.sleep(5)
        is_running = firefox_running()
        # Firefox 从"运行"变"已关闭" → 黄金时刻退出快照
        if exit_on and was_running and not is_running:
            time.sleep(2)  # 等会话文件写完
            r = do_backup(cfg, tag="exit")
            if r.get("ok"):
                seq += 1
                guard_state_write(last_exit=r.get("name", ""), snapshots=seq)
        was_running = is_running
        # 定时兜底快照
        if time.time() - last_timer >= interval_min * 60:
            r = do_backup(cfg, tag="timer")
            if r.get("ok"):
                seq += 1
                guard_state_write(last_timer=r.get("name", ""), snapshots=seq)
            last_timer = time.time()

def guard_installed():
    try:
        r = subprocess.run(["schtasks", "/Query", "/TN", GUARD_TASK],
                           capture_output=True, text=True, timeout=15)
        return r.returncode == 0
    except Exception:
        return False

def install_guard():
    """安装开机自启的守护任务，并立即拉起一次"""
    exe = sys.executable if getattr(sys, "frozen", False) else None
    if not exe:
        return {"ok": False, "error": "请先打包成 exe 再安装守护"}
    tr = '"%s" --guard' % exe
    cmd = ["schtasks", "/Create", "/TN", GUARD_TASK, "/TR", tr, "/SC", "ONLOGON", "/F"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return {"ok": False, "error": (r.stderr or r.stdout or "安装失败").strip()}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    # 立即启动一个守护进程（杀掉旧的）
    stop_guard()
    try:
        subprocess.Popen([exe, "--guard"],
                         creationflags=0x00000008 | 0x00000200)  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    except Exception as e:
        return {"ok": True, "warning": "任务已装，但立即启动失败：%s；下次登录会自动运行" % e}
    return {"ok": True, "message": "守护快照已启用：Firefox 退出瞬间存快照，并定时兜底"}

def stop_guard():
    """结束正在运行的守护进程（按状态文件里记录的 PID 精确结束）"""
    st = guard_state_read()
    pid = st.get("pid")
    if pid:
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           capture_output=True, text=True, timeout=10)
        except Exception:
            pass

def uninstall_guard():
    errs = []
    try:
        subprocess.run(["schtasks", "/Delete", "/TN", GUARD_TASK, "/F"],
                       capture_output=True, text=True, timeout=30)
    except Exception:
        errs.append("task")
    stop_guard()
    try:
        os.remove(GUARD_STATE)
    except Exception:
        pass
    return {"ok": True}

# ---------- 定时任务 ----------
def task_installed():
    try:
        r = subprocess.run(["schtasks", "/Query", "/TN", TASK_NAME],
                           capture_output=True, text=True, timeout=15)
        return r.returncode == 0
    except Exception:
        return False

def install_task(cfg):
    exe = sys.executable if getattr(sys, "frozen", False) else None
    if not exe:
        return {"ok": False, "error": "请先打包成 exe 再安装定时任务"}
    days = int(cfg.get("interval_days", 1) or 1)
    tm = cfg.get("backup_time", "12:00")
    tr = '"%s" --silent-backup' % exe
    cmd = ["schtasks", "/Create", "/TN", TASK_NAME, "/TR", tr,
           "/SC", "DAILY", "/MO", str(days), "/ST", tm, "/F"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return {"ok": False, "error": (r.stderr or r.stdout or "安装失败").strip()}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    # 清理 v1.1 旧的开机补备份任务，由 v1.2 守护快照取代
    try:
        subprocess.run(["schtasks", "/Delete", "/TN", CATCHUP_TASK, "/F"],
                       capture_output=True, text=True, timeout=15)
    except Exception:
        pass
    return {"ok": True, "message": "已设置每 %d 天 %s 定时备份" % (days, tm)}

def uninstall_task():
    errors = []
    for name in (TASK_NAME, CATCHUP_TASK):
        try:
            r = subprocess.run(["schtasks", "/Delete", "/TN", name, "/F"],
                               capture_output=True, text=True, timeout=30)
            if r.returncode != 0:
                errors.append(name)
        except Exception:
            errors.append(name)
    if len(errors) >= 2:
        return {"ok": False, "error": "未找到定时任务"}
    return {"ok": True}

# ---------- HTTP ----------
def json_bytes(obj):
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, obj, code=200):
        body = json_bytes(obj)
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_html(self):
        try:
            with open(WEB_FILE, "rb") as f:
                body = f.read()
        except Exception:
            body = "<h3>界面文件缺失</h3>".encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body_json(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self.send_html()
        cfg = load_config()
        if path == "/api/overview":
            return self.send_json({
                "version": VERSION,
                "release_date": RELEASE_DATE,
                "profiles": find_profiles(),
                "backup_dir": cfg["backup_dir"],
                "backup_count": len(list_backups(cfg)),
                "task_installed": task_installed(),
                "guard_installed": guard_installed(),
                "guard_running": guard_alive(),
                "guard_state": guard_state_read(),
                "config": cfg,
                "app_dir": APP_DIR,
            })
        if path == "/api/backups":
            return self.send_json({"items": list_backups(cfg)})
        if path == "/api/config":
            return self.send_json(cfg)
        if path == "/api/pages":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            source = qs.get("source", ["current"])[0]
            if source == "backup":
                bp = qs.get("file", [""])[0]
                items = extract_urls_zip(bp)
            else:
                pp = qs.get("profile", [""])[0] or None
                items = extract_urls_current(pp)
            return self.send_json({"items": items, "count": len(items)})
        if path == "/api/shutdown":
            self.send_json({"ok": True})
            threading.Thread(target=lambda: (os._exit(0)), daemon=True).start()
            return
        return self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        cfg = load_config()
        if path == "/api/config":
            data = self.body_json()
            cfg.update(data)
            save_config(cfg)
            return self.send_json({"ok": True, "config": cfg})
        if path == "/api/backup":
            return self.send_json(do_backup(cfg))
        if path == "/api/restore":
            data = self.body_json()
            return self.send_json(do_restore(data.get("zip", ""), data.get("profile", "")))
        if path == "/api/delete-backup":
            data = self.body_json()
            p = data.get("path", "")
            try:
                if os.path.exists(p): os.remove(p)
                return self.send_json({"ok": True})
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})
        if path == "/api/open-folder":
            data = self.body_json()
            p = data.get("path", "")
            try:
                if os.path.isdir(p): os.startfile(p)
                elif os.path.isfile(p): os.startfile(os.path.dirname(p))
                return self.send_json({"ok": True})
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})
        if path == "/api/open-url":
            data = self.body_json()
            url = data.get("url", "")
            if url.startswith("http://") or url.startswith("https://") or url.startswith("file://"):
                webbrowser.open(url)
                return self.send_json({"ok": True})
            return self.send_json({"ok": False, "error": "无效链接"})
        if path == "/api/export-bookmarks":
            data = self.body_json()
            items = data.get("items", [])
            out = os.path.join(cfg["backup_dir"], "firefox_bookmarks_%s.html" % datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
            try:
                with open(out, "w", encoding="utf-8") as f:
                    f.write(bookmark_html(items))
                return self.send_json({"ok": True, "path": out})
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})
        if path == "/api/install-task":
            return self.send_json(install_task(cfg))
        if path == "/api/uninstall-task":
            return self.send_json(uninstall_task())
        if path == "/api/install-guard":
            return self.send_json(install_guard())
        if path == "/api/uninstall-guard":
            return self.send_json(uninstall_guard())
        return self.send_json({"error": "not found"}, 404)

# ---------- 启动 ----------
def silent_backup():
    cfg = load_config()
    result = do_backup(cfg)
    try:
        with open(os.path.join(APP_DIR, "last_backup_result.txt"), "w", encoding="utf-8") as f:
            f.write(json.dumps(result, ensure_ascii=False))
    except Exception:
        pass

def catchup_backup():
    """开机登录时补跑：距上次备份已超过间隔天数才执行，避免一天内重复备份"""
    cfg = load_config()
    interval = int(cfg.get("interval_days", 1) or 1)
    items = list_backups(cfg)
    if items:
        age_days = (datetime.datetime.now().timestamp() - items[0]["mtime_ts"]) / 86400
        if age_days < interval:
            return
    silent_backup()

def pick_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port

def main():
    if "--guard" in sys.argv:
        guard_loop()
        return
    if "--silent-backup" in sys.argv:
        silent_backup()
        return
    if "--catchup-backup" in sys.argv:
        catchup_backup()
        return
    port = pick_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = "http://127.0.0.1:%d" % port
    threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass

if __name__ == "__main__":
    main()
