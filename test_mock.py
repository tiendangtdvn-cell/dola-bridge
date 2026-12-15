#!/usr/bin/env python3
"""Test cục bộ cầu Dola với 2 pool giả."""
import json, os, subprocess, sys, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))

def make_pool(port, mode):
    state = {"jobs": {}, "n": 0}
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def _j(self, code, obj):
            b = json.dumps(obj).encode()
            self.send_response(code); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        def do_GET(self):
            if self.path == "/health":
                if mode == "down404":
                    return self._j(404, {})
                return self._j(200, {"ok": True, "accounts": [
                    {"account": "acc1", "used_today": 0, "daily_limit": 4,
                     "rate_limited": False, "quota_blocked": False, "signed_in": True}]})
            if self.path.startswith("/v1/videos/"):
                gid = self.path.split("/")[-1]
                return self._j(200, {"id": gid, "status": "completed",
                                     "video_url": "https://example.com/%s.mp4" % gid})
            return self._j(404, {})
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0); self.rfile.read(n)
            if mode == "down404":
                return self._j(404, {})
            if mode == "reject400":
                return self._j(400, {"error": "prompt bị từ chối (mock)"})
            state["n"] += 1
            gid = "vid-%d-%d" % (port, state["n"])
            return self._j(201, {"id": gid, "status": "queued"})
    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv

def req(port, method, path, body=None, cookie=None):
    r = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", **({"Cookie": cookie} if cookie else {})})
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"{}"), resp.headers.get("Set-Cookie", "")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}"), ""

def run_case(name, pool1_mode, pool2_mode, expect_status, expect_pool=None):
    p1 = make_pool(18001, pool1_mode); p2 = make_pool(18002, pool2_mode)
    jobs = os.path.join(HERE, "test-jobs-%s.json" % name)
    if os.path.exists(jobs): os.remove(jobs)
    env = dict(os.environ, PORT="18010", BRIDGE_PASSWORD="matkhau-test",
               DOLA_POOL1_BASE="http://127.0.0.1:18001", DOLA_POOL1_KEY="k1",
               DOLA_POOL2_BASE="http://127.0.0.1:18002", DOLA_POOL2_KEY="k2",
               JOBS_FILE=jobs)
    # rút poll sleep cho test nhanh qua monkeypatch không được; server poll 10s -> chờ tối đa 40s
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "server.py")],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        for _ in range(50):
            try:
                req(18010, "GET", "/"); break
            except Exception: time.sleep(0.2)
        s, _, _ = req(18010, "POST", "/api/login", {"password": "sai"})
        assert s == 401, "login sai phải 401, được %d" % s
        s, _, cookie = req(18010, "POST", "/api/login", {"password": "matkhau-test"})
        assert s == 200 and "bridge_session=" in cookie, "login đúng thất bại"
        cookie = cookie.split(";")[0]
        s, info, _ = req(18010, "GET", "/api/info", cookie=cookie)
        assert s == 200 and len(info["pools"]) == 2, info
        s, job, _ = req(18010, "POST", "/api/jobs",
                        {"prompt": "mèo cam trong mưa", "images": [], "duration": 10,
                         "ratio": "9:16", "model": "seedance-2.0-fast"}, cookie=cookie)
        assert s == 201, job
        jid = job["id"]; final = None
        for _ in range(60):
            s, j, _ = req(18010, "GET", "/api/jobs/" + jid, cookie=cookie)
            if j["status"] in ("completed", "failed"):
                final = j; break
            time.sleep(1)
        assert final, "việc không kết thúc"
        assert final["status"] == expect_status, (name, final)
        if expect_pool:
            assert final["pool"] == expect_pool, (name, final)
        s, lst, _ = req(18010, "GET", "/api/jobs", cookie=cookie)
        assert len(lst["jobs"]) == 1
        print("PASS %-28s status=%s pool=%s url=%s err=%s" %
              (name, final["status"], final["pool"], final["video_url"], final["error"]))
    finally:
        proc.terminate(); p1.shutdown(); p2.shutdown()
        if os.path.exists(jobs): os.remove(jobs)

if __name__ == "__main__":
    # pool2 capacity hòa pool1 -> pool1 trước theo logic cũ; để pool2 nhận thì pool1 hết điểm:
    run_case("pool1-nhan", "ok", "ok", "completed", "pool1")
    run_case("failover-pool1-404", "down404", "ok", "completed", "pool2")
    run_case("loi-4xx-dung", "reject400", "ok", "failed", "pool1")
    print("TẤT CẢ TEST PASS")
