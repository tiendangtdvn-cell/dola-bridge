#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Cầu Dola riêng (standalone) — không dính TD Studio.
Chạy cạnh dola-pool trên máy pool2: pool2 qua 127.0.0.1:8002, pool1 qua URL public.
Chỉ dùng thư viện chuẩn Python 3.11+.

Env:
  DOLA_POOL1_BASE   URL public bể 1 (vd https://automatic-xylophone-...-8002.app.github.dev)
  DOLA_POOL1_KEY    API key bể 1
  DOLA_POOL2_BASE   mặc định http://127.0.0.1:8002
  DOLA_POOL2_KEY    API key bể 2
  BRIDGE_PASSWORD   mật khẩu vào trang web (bắt buộc đặt khi deploy)
  PORT              mặc định 8010
  BRIDGE_PUBLIC_BASE (tùy chọn) URL public của chính cầu này; đặt thì ảnh tham chiếu
                    được phục vụ qua /media/... để bể ở máy khác tải được,
                    không đặt thì gửi thẳng data URI cho bể.
  JOBS_FILE         mặc định jobs.json cạnh server.py
"""
import base64
import hashlib
import hmac
import http.client
import json
import os
import secrets
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", "8010"))
PASSWORD = os.environ.get("BRIDGE_PASSWORD", "")
PUBLIC_BASE = os.environ.get("BRIDGE_PUBLIC_BASE", "").rstrip("/")
JOBS_FILE = os.environ.get("JOBS_FILE", os.path.join(BASE_DIR, "jobs.json"))
MEDIA_DIR = os.path.join(BASE_DIR, "media")
SESSION_SECRET = secrets.token_hex(32)
MAX_PARALLEL = 4
POLL_DEADLINE = 30 * 60

POOLS = [
    {"name": "pool1", "label": "Bể 1",
     "base": os.environ.get("DOLA_POOL1_BASE", "").rstrip("/"),
     "public_base": os.environ.get("DOLA_POOL1_PUBLIC_BASE",
                                   os.environ.get("DOLA_POOL1_BASE", "")).rstrip("/"),
     "key": os.environ.get("DOLA_POOL1_KEY", "")},
    {"name": "pool2", "label": "Bể 2",
     "base": os.environ.get("DOLA_POOL2_BASE", "http://127.0.0.1:8002").rstrip("/"),
     "public_base": os.environ.get("DOLA_POOL2_PUBLIC_BASE", "").rstrip("/"),
     "key": os.environ.get("DOLA_POOL2_KEY", "")},
]


def public_video_url(url, pool_name):
    """Bể trả URL clip dạng localhost; đổi sang địa chỉ public của bể để xem/tải được."""
    if not url or not isinstance(url, str):
        return url
    u = urllib.parse.urlsplit(url)
    if u.hostname not in ("127.0.0.1", "localhost", "::1"):
        return url
    for p in POOLS:
        if p["name"] == pool_name and p["public_base"]:
            return p["public_base"] + u.path + (("?" + u.query) if u.query else "")
    return url

# ---------------- trạng thái việc ----------------
_lock = threading.Lock()
_jobs = []          # list dict, mới nhất ở cuối
_queue = []         # id việc chờ
_running = 0


def save_jobs():
    tmp = JOBS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_jobs, f, ensure_ascii=False)
    os.replace(tmp, JOBS_FILE)


def load_jobs():
    global _jobs
    if os.path.exists(JOBS_FILE):
        try:
            with open(JOBS_FILE, encoding="utf-8") as f:
                _jobs = json.load(f)
        except Exception:
            _jobs = []
    for j in _jobs:
        if j.get("status") in ("queued", "running"):
            j["status"] = "interrupted"
            j["error"] = "Cầu restart khi việc đang chạy dở."


def find_job(jid):
    for j in _jobs:
        if j["id"] == jid:
            return j
    return None


def public_job(j):
    out = {k: j.get(k) for k in
           ("id", "prompt", "duration", "ratio", "model", "status", "pool",
            "video_url", "error", "created_at", "updated_at", "image_count")}
    out["video_url"] = public_video_url(out.get("video_url"), j.get("pool"))
    return out


# ---------------- gọi bể ----------------
class PoolError(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


def pool_req(pool, method, path, body=None, timeout=15):
    """Gọi API bể, không follow redirect. Trả (status, json). Lỗi kết nối -> PoolError status None."""
    if not pool["base"]:
        raise PoolError("chưa cấu hình địa chỉ bể")
    u = urllib.parse.urlsplit(pool["base"] + path)
    if u.scheme == "https":
        conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=timeout)
    else:
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    headers = {"Authorization": "Bearer " + pool["key"]}
    payload = None
    if body is not None:
        payload = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, u.path + (("?" + u.query) if u.query else ""),
                     body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        try:
            data = json.loads(raw.decode("utf-8", "replace")) if raw else {}
        except Exception:
            data = {"raw": raw.decode("utf-8", "replace")[:500]}
        return resp.status, data
    except Exception as e:
        raise PoolError("lỗi kết nối: %s" % e)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def pool_health(pool):
    """Trả dict sức khỏe bể: reachable, healthy, capacity, accounts, error."""
    out = {"name": pool["name"], "label": pool["label"], "reachable": False,
           "healthy": 0, "capacity": 0, "accounts": [], "error": None}
    if not pool["base"] or not pool["key"]:
        out["error"] = "chưa cấu hình"
        return out
    try:
        status, data = pool_req(pool, "GET", "/health", timeout=8)
    except PoolError as e:
        out["error"] = str(e)
        return out
    if status != 200:
        out["error"] = "HTTP %d" % status
        return out
    out["reachable"] = True
    for a in data.get("accounts", []) or []:
        limit = a.get("daily_limit", a.get("limit", 0)) or 0
        used = a.get("used_today", 0) or 0
        usable = (not a.get("rate_limited")) and (not a.get("quota_blocked")) \
            and used < limit and a.get("signed_in", True)
        out["accounts"].append({
            "account": a.get("account") or a.get("name") or "?",
            "used_today": used, "daily_limit": limit, "usable": bool(usable)})
        if usable:
            out["healthy"] += 1
            out["capacity"] += max(0, limit - used)
    return out


def ranked_pools():
    hs = [(pool_health(p), p) for p in POOLS]
    usable = [(h, p) for h, p in hs if h["reachable"] and h["healthy"] > 0]
    # trừ việc đang chạy trên từng bể (mỗi clip 4 điểm) để chia đều hai bể,
    # tránh dồn hết vào bể capacity cao hơn gây chặn tần suất thượng nguồn
    inflight = {}
    for j in _jobs:
        if j.get("status") == "running" and j.get("pool"):
            inflight[j["pool"]] = inflight.get(j["pool"], 0) + 1
    usable.sort(key=lambda hp: -(hp[0]["capacity"] - 4 * inflight.get(hp[1]["name"], 0)))
    return usable, hs


def extract_video_url(data):
    if not isinstance(data, dict):
        return None
    for k in ("video_url", "url", "result_url", "download_url"):
        if isinstance(data.get(k), str) and data[k].startswith("http"):
            return data[k]
    for k in ("result", "data", "video"):
        v = data.get(k)
        if isinstance(v, str) and v.startswith("http"):
            return v
        if isinstance(v, dict):
            u = extract_video_url(v)
            if u:
                return u
    urls = data.get("result_urls")
    if isinstance(urls, list) and urls and isinstance(urls[0], str):
        return urls[0]
    return None


def extract_status(data):
    if not isinstance(data, dict):
        return ""
    s = str(data.get("status") or data.get("state") or "").lower()
    if not s and isinstance(data.get("data"), dict):
        s = str(data["data"].get("status") or "").lower()
    return s


def run_job(job):
    """Chọn bể theo capacity, failover khi lỗi kết nối/302/404/5xx/không có mã việc,
    lỗi 4xx khác dừng ngay, có mã việc thì poll đúng bể đó."""
    images = job.get("_images") or []
    if PUBLIC_BASE and images:
        refs = []
        for i, uri in enumerate(images):
            refs.append("%s/media/%s/%d" % (PUBLIC_BASE, job["id"], i))
    else:
        refs = images
    body = {"prompt": job["prompt"], "images": refs,
            "duration": job["duration"], "ratio": job["ratio"],
            "model": job["model"]}
    usable, hs = ranked_pools()
    if not usable:
        detail = "; ".join("%s: %s" % (h["label"], h["error"] or "hết điểm")
                            for h, _ in hs)
        job["status"] = "failed"
        job["error"] = "Cả hai bể đều không dùng được (%s)." % detail
        job["updated_at"] = int(time.time())
        with _lock:
            save_jobs()
        return
    errors = []
    for health, pool in usable:
        try:
            status, data = pool_req(pool, "POST", "/v1/videos/generations",
                                    body=body, timeout=60)
        except PoolError as e:
            errors.append("%s: %s" % (pool["label"], e))
            continue
        gid = None
        if isinstance(data, dict):
            gid = data.get("id") or data.get("task_id")
            if not gid and isinstance(data.get("data"), dict):
                gid = data["data"].get("id")
        if status >= 400 or not gid:
            msg = ""
            if isinstance(data, dict):
                msg = str(data.get("error") or data.get("detail") or data)[:300]
            if status in (302, 404) or status >= 500 or not gid and status < 400:
                errors.append("%s: HTTP %d %s" % (pool["label"], status, msg))
                continue
            job["status"] = "failed"
            job["pool"] = pool["name"]
            job["error"] = "%s từ chối: HTTP %d %s" % (pool["label"], status, msg)
            job["updated_at"] = int(time.time())
            with _lock:
                save_jobs()
            return
        # bể đã nhận việc: poll đúng bể này, tuyệt đối không gửi trùng
        job["pool"] = pool["name"]
        job["gateway_id"] = gid
        job["updated_at"] = int(time.time())
        with _lock:
            save_jobs()
        deadline = time.time() + POLL_DEADLINE
        while time.time() < deadline:
            time.sleep(10)
            try:
                st, data = pool_req(pool, "GET", "/v1/videos/" + str(gid), timeout=15)
            except PoolError:
                continue
            if st != 200:
                continue
            s = extract_status(data)
            if s in ("completed", "complete", "succeeded", "success", "done"):
                job["status"] = "completed"
                job["video_url"] = public_video_url(extract_video_url(data),
                                                    pool["name"])
                job["error"] = None
                break
            if s in ("failed", "error", "cancelled", "canceled"):
                err = str(data.get("error") or data.get("detail")
                          or "Bể báo việc thất bại.")[:500]
                # chặn tần suất thượng nguồn: điểm chưa trừ, chuyển bể còn lại
                if "710022002" in err or "限流" in err:
                    errors.append("%s: %s" % (pool["label"], err))
                    job["pool"] = None
                    job["gateway_id"] = None
                    break
                job["status"] = "failed"
                job["error"] = err
                break
        else:
            job["status"] = "failed"
            job["error"] = "Quá 30 phút bể chưa trả kết quả."
        if job["status"] == "running" and job.get("pool") is None:
            continue  # failover sang bể kế tiếp trong vòng for
        job["updated_at"] = int(time.time())
        with _lock:
            save_jobs()
        return
    job["status"] = "failed"
    job["error"] = "Không bể nào nhận việc: " + "; ".join(errors)
    job["updated_at"] = int(time.time())
    with _lock:
        save_jobs()


def worker_loop():
    global _running
    while True:
        job = None
        with _lock:
            if _queue and _running < MAX_PARALLEL:
                jid = _queue.pop(0)
                job = find_job(jid)
                if job:
                    _running += 1
                    job["status"] = "running"
                    job["updated_at"] = int(time.time())
                    save_jobs()
        if job is None:
            time.sleep(1)
            continue
        try:
            run_job(job)
        except Exception as e:
            job["status"] = "failed"
            job["error"] = "Lỗi cầu: %s" % e
            job["updated_at"] = int(time.time())
            with _lock:
                save_jobs()
        finally:
            with _lock:
                _running -= 1


# ---------------- HTTP ----------------
def session_token():
    return hmac.new(SESSION_SECRET.encode(),
                    ("bridge:" + PASSWORD).encode(), hashlib.sha256).hexdigest()


PAGE = r"""<!DOCTYPE html>
<html lang="vi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Cầu Dola</title>
<style>
body{font-family:system-ui,sans-serif;background:#111;color:#eee;margin:0;padding:16px;max-width:640px;margin:auto}
h1{font-size:20px} .card{background:#1c1c1e;border-radius:12px;padding:14px;margin:12px 0}
textarea{width:100%;min-height:110px;background:#2a2a2c;color:#eee;border:1px solid #444;border-radius:8px;padding:10px;box-sizing:border-box}
select,input[type=password]{background:#2a2a2c;color:#eee;border:1px solid #444;border-radius:8px;padding:9px}
button{background:#e8590c;color:#fff;border:0;border-radius:9px;padding:12px 18px;font-size:16px;width:100%}
button:disabled{opacity:.5}.row{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0}.row select{flex:1}
.thumb{width:64px;height:64px;object-fit:cover;border-radius:8px;margin:4px}
video{width:100%;border-radius:10px;background:#000}.muted{opacity:.75;font-size:13px}
.badge{display:inline-block;padding:2px 8px;border-radius:20px;background:#333;font-size:12px}
a{color:#ffa94d}
</style></head><body>
<h1>🌉 Cầu Dola</h1>
<div id="login" class="card" style="display:none">
<p>Nhập mật khẩu để vào:</p>
<input type="password" id="pw" style="width:100%;box-sizing:border-box" placeholder="Mật khẩu">
<div style="height:10px"></div><button onclick="login()">Vào</button>
<p class="muted" id="loginErr"></p></div>
<div id="main" style="display:none">
<div class="card" id="info">Đang tải điểm hai bể…</div>
<div class="card">
<label>Prompt</label>
<textarea id="prompt" placeholder="Mô tả clip, thoại để trong dấu ngoặc kép…"></textarea>
<div class="row">
<label class="muted">Ảnh tham chiếu <input type="file" id="files" accept="image/*" multiple></label>
</div><div id="thumbs"></div>
<div class="row">
<select id="duration"><option value="10">10 giây</option><option value="15">15 giây</option><option value="30">30 giây</option></select>
<select id="ratio"><option>9:16</option><option>16:9</option><option>1:1</option></select>
<select id="model"><option>seedance-2.0-fast</option><option>seedance-2.0</option></select>
</div>
<button id="genBtn" onclick="gen()">🎬 Gen clip</button>
<p class="muted" id="genMsg"></p></div>
<div id="jobs"></div>
</div>
<script>
let images=[];
const $=id=>document.getElementById(id);
async function api(path,opt){const r=await fetch(path,opt);if(r.status===401){showLogin();throw new Error('chưa đăng nhập')}return r.json()}
function showLogin(){$('login').style.display='block';$('main').style.display='none'}
async function login(){const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:$('pw').value})});
 if(r.ok){$('login').style.display='none';$('main').style.display='block';refresh()}else{$('loginErr').textContent='Sai mật khẩu'}}
$('files').onchange=e=>{images=[];$('thumbs').innerHTML='';
 [...e.target.files].forEach(f=>{const rd=new FileReader();rd.onload=()=>{images.push(rd.result);
  const im=document.createElement('img');im.className='thumb';im.src=rd.result;$('thumbs').appendChild(im)};rd.readAsDataURL(f)})};
async function gen(){const p=$('prompt').value.trim();if(!p){$('genMsg').textContent='Nhập prompt trước đã';return}
 $('genBtn').disabled=true;$('genMsg').textContent='Đang gửi việc…';
 try{await api('/api/jobs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(
  {prompt:p,images:images,duration:+$('duration').value,ratio:$('ratio').value,model:$('model').value})});
  $('genMsg').textContent='Đã vào hàng đợi ✓';refresh()}catch(e){$('genMsg').textContent='Lỗi: '+e.message}
 $('genBtn').disabled=false}
const ST={queued:'⏳ Chờ hàng',running:'🎬 Đang gen',completed:'✅ Xong',failed:'⛔ Lỗi',interrupted:'⚠️ Gián đoạn'};
async function refresh(){try{
 const info=await api('/api/info');
 $('info').innerHTML=info.pools.map(p=>'<div><b>'+p.label+'</b>: '+(p.reachable?
   p.healthy+' nick còn điểm, sức chứa '+p.capacity+' điểm':'không tới được ('+(p.error||'')+')')+
   '<div class="muted">'+p.accounts.map(a=>a.account+': '+a.used_today+'/'+a.daily_limit).join(' · ')+'</div></div>').join('<hr style="border-color:#333">');
 const d=await api('/api/jobs');
 $('jobs').innerHTML=d.jobs.slice().reverse().map(j=>'<div class="card"><span class="badge">'+(ST[j.status]||j.status)+'</span> '+
  '<span class="muted">'+j.duration+'s · '+j.ratio+' · '+j.model+(j.pool?' · '+j.pool:'')+'</span>'+
  '<p>'+j.prompt.replace(/</g,'&lt;').slice(0,300)+'</p>'+
  (j.status==='completed'&&j.video_url?'<video controls playsinline src="'+j.video_url+'"></video><p><a href="'+j.video_url+'" download>Tải clip</a></p>':'')+
  (j.error?'<p style="color:#ff8787">'+String(j.error).replace(/</g,'&lt;')+'</p>':'')+'</div>').join('');
}catch(e){}}
(async()=>{try{await api('/api/info');$('main').style.display='block';refresh()}catch(e){showLogin()}
 setInterval(()=>{if($('main').style.display!=='none')refresh()},8000)})();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, code, obj, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def authed(self):
        if not PASSWORD:
            return True
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            part = part.strip()
            if part.startswith("bridge_session="):
                return hmac.compare_digest(part.split("=", 1)[1], session_token())
        return False

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            return {}

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/":
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/media/"):
            parts = path.strip("/").split("/")
            if len(parts) == 3:
                fp = os.path.join(MEDIA_DIR, parts[1], parts[2])
                if os.path.isfile(fp):
                    data = open(fp, "rb").read()
                    ext = os.path.splitext(fp)[1].lower()
                    ctype = {".webp": "image/webp", ".png": "image/png",
                             ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}.get(ext, "image/jpeg")
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
            self.send_json(404, {"error": "not found"})
            return
        if not self.authed():
            self.send_json(401, {"error": "chưa đăng nhập"})
            return
        if path == "/api/info":
            pools = [pool_health(p) for p in POOLS]
            self.send_json(200, {"pools": pools,
                                 "accounts": str(sum(p["healthy"] for p in pools))})
            return
        if path == "/api/jobs":
            with _lock:
                jobs = [public_job(j) for j in _jobs]
            self.send_json(200, {"jobs": jobs})
            return
        if path.startswith("/api/jobs/"):
            jid = path.split("/")[-1]
            with _lock:
                j = find_job(jid)
                out = public_job(j) if j else None
            if out:
                self.send_json(200, out)
            else:
                self.send_json(404, {"error": "không thấy việc"})
            return
        self.send_json(404, {"error": "not found"})

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/login":
            data = self.read_json()
            if PASSWORD and not hmac.compare_digest(str(data.get("password", "")), PASSWORD):
                self.send_json(401, {"error": "sai mật khẩu"})
                return
            self.send_json(200, {"ok": True}, {
                "Set-Cookie": "bridge_session=%s; Path=/; HttpOnly; Max-Age=2592000" % session_token()})
            return
        if not self.authed():
            self.send_json(401, {"error": "chưa đăng nhập"})
            return
        if path == "/api/jobs":
            data = self.read_json()
            prompt = str(data.get("prompt") or "").strip()
            if not prompt:
                self.send_json(400, {"error": "thiếu prompt"})
                return
            duration = data.get("duration", 10)
            if duration not in (10, 15, 30):
                duration = 10
            images = [i for i in (data.get("images") or [])
                      if isinstance(i, str) and i.startswith("data:image/")][:6]
            job = {"id": uuid.uuid4().hex[:16], "prompt": prompt,
                   "duration": duration,
                   "ratio": data.get("ratio") if data.get("ratio") in ("9:16", "16:9", "1:1") else "9:16",
                   "model": data.get("model") if data.get("model") in
                            ("seedance-2.0-fast", "seedance-2.0") else "seedance-2.0-fast",
                   "status": "queued", "pool": None, "gateway_id": None,
                   "video_url": None, "error": None,
                   "image_count": len(images),
                   "created_at": int(time.time()), "updated_at": int(time.time()),
                   "_images": images}
            if PUBLIC_BASE and images:
                d = os.path.join(MEDIA_DIR, job["id"])
                os.makedirs(d, exist_ok=True)
                for i, uri in enumerate(images):
                    try:
                        head, b64 = uri.split(",", 1)
                        ext = ".webp" if "webp" in head else ".png" if "png" in head else ".jpg"
                        with open(os.path.join(d, str(i) + ext), "wb") as f:
                            f.write(base64.b64decode(b64))
                        # đổi tên không đuôi để khớp URL /media/{id}/{i}
                        os.replace(os.path.join(d, str(i) + ext), os.path.join(d, str(i)))
                    except Exception:
                        pass
            with _lock:
                _jobs.append(job)
                _queue.append(job["id"])
                save_jobs()
            self.send_json(201, public_job(job))
            return
        self.send_json(404, {"error": "not found"})


def main():
    load_jobs()
    with _lock:
        save_jobs()
    threading.Thread(target=worker_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("Cầu Dola chạy cổng %d" % PORT, flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
