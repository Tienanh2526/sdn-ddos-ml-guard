#!/usr/bin/env python3
"""
SDNGuard — backend chạy trên vm-console (cùng mạng nội bộ lab 10.10.0.0/24).

- Terminal thật: WebSocket /ws/term/<máy>  <->  SSH (paramiko) tới máy lab, tài khoản `aiguard`, rồi chuyển sang
  tài khoản người dùng lab (`sudo -iu <LAB_USER>`) để mọi lệnh trong docs/huong-dan-thuc-hanh-gcp.md dùng y nguyên.
- Số liệu trực tiếp: mỗi 2 s đọc từ máy thật (bộ đếm rule trên switch, CPU/RESTCONF của ODL, log module AI,
  rule AI đang cài, trạng thái spine, tấn công đang chạy, HTTP người dùng) -> đẩy qua WebSocket /ws/state.
- Giả lập sự cố spine: chặn/bỏ chặn VXLAN (UDP 4789) bằng iptables trên spine (SSH vẫn sống, gỡ được ngay).

Lắng nghe 0.0.0.0:8800 trên vm-console; tường lửa chỉ cho dải IAP (35.235.240.0/20) vào cổng này — truy cập qua:
  gcloud compute start-iap-tunnel vm-console 8800 --local-host-port=localhost:8800 --zone asia-southeast1-a
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import shlex
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import paramiko
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

HERE = Path(__file__).resolve().parent
KEY = os.environ.get("AIGUARD_KEY", str(HERE / "id_ed25519"))
SSH_USER = os.environ.get("AIGUARD_SSH_USER", "aiguard")
LAB_USER = os.environ.get("AIGUARD_LAB_USER", "anh2004zai_gmail_com")
ODL_PW = os.environ.get("ODL_PASSWORD", "admin")

HOSTS = {
    "ctrl": "10.10.0.10", "spine1": "10.10.0.11", "spine2": "10.10.0.12",
    "leaf1": "10.10.0.21", "leaf2": "10.10.0.22", "web": "10.10.0.31", "client": "10.10.0.32", "att": "10.10.0.33",
}
WEB_IP = "192.168.200.12"

app = FastAPI()

# ------------------------------------------------------------------------------------------ đăng nhập
# Xem tự do (topo, số liệu, nhật ký AI là chỉ đọc); THAO TÁC (terminal root, lệnh, cắt spine) bắt buộc đăng nhập —
# kiểm tra ở máy chủ, không chỉ ở giao diện.
def _secret_file(name: str, nbytes: int) -> str:
    p = HERE / name
    if not p.exists():
        p.write_text(secrets.token_urlsafe(nbytes))
        p.chmod(0o600)
    return p.read_text().strip()


PASSWORD = os.environ.get("AIGUARD_PASSWORD") or _secret_file("password", 15)
SESSION_KEY = _secret_file("session_secret", 32).encode()
SESSION_DAYS = 30
_fails: dict[str, list] = {}          # ip -> [số lần sai, khóa tới thời điểm]
_global_fails: list[float] = []        # thời điểm các lần sai (mọi IP) — chống dò mật khẩu từ nhiều IP
_global_lock = [0.0]


def make_token() -> str:
    exp = str(int(time.time()) + SESSION_DAYS * 86400)
    return exp + "." + hmac.new(SESSION_KEY, exp.encode(), hashlib.sha256).hexdigest()


def authed(token: str | None) -> bool:
    try:
        exp, sig = (token or "").split(".", 1)
        good = hmac.new(SESSION_KEY, exp.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good) and int(exp) > time.time()
    except ValueError:
        return False


def client_ip(req) -> str:
    return (req.headers.get("x-forwarded-for") or (req.client.host if req.client else "?")).split(",")[0].strip()


LOGIN_HTML = """<!doctype html><html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>SDNGuard</title><style>
:root{color-scheme:dark;--bg:#121211;--card:#1a1a19;--line:#34342f;--text:#f0efec;--muted:#a3a29a;--accent:#3987e5;--bad:#ef6b6b}
@media (prefers-color-scheme:light){:root{color-scheme:light;--bg:#f3f2ee;--card:#fcfcfb;--line:#d9d8d0;--text:#0b0b0b;--muted:#52514e;--accent:#2a78d6}}
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--text);font:15px/1.5 "Segoe UI",system-ui,sans-serif;padding:16px}
.c{width:100%;max-width:360px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:26px}
.m{width:38px;height:38px;border-radius:9px;background:var(--accent);color:#fff;display:grid;place-items:center;font-weight:700;margin-bottom:12px}
h1{font-size:19px;margin:0 0 4px}p{margin:0 0 18px;color:var(--muted);font-size:13px}
input{width:100%;padding:10px 12px;border-radius:8px;border:1px solid var(--line);background:transparent;color:inherit;font:inherit}
button{width:100%;margin-top:12px;padding:10px;border:0;border-radius:8px;background:var(--accent);color:#fff;font:600 15px inherit;cursor:pointer}
input:focus-visible,button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}.e{color:var(--bad);font-size:13px;min-height:20px;margin-top:10px}
</style></head><body><form class="c" id="f"><div class="m">SG</div><h1>SDNGuard</h1>
<p>Hệ thống AI phát hiện &amp; giảm thiểu DDoS cho SDN Controller. Nhập mật khẩu để tiếp tục.</p>
<label for="pw" style="font-size:13px">Mật khẩu</label><input id="pw" type="password" autocomplete="current-password" autofocus required>
<button>Đăng nhập</button><div class="e" id="e" role="alert"></div></form>
<script>document.getElementById("f").addEventListener("submit",async(ev)=>{ev.preventDefault();const e=document.getElementById("e");e.textContent="";
const r=await fetch("/api/login",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify({password:document.getElementById("pw").value})});
if(r.ok)location.href="/";else{const j=await r.json().catch(()=>({}));e.textContent=j.error||"Sai mật khẩu.";}});</script></body></html>"""


PUBLIC_PATHS = {"/", "/login", "/logout", "/api/login", "/api/me", "/favicon.ico"}


@app.middleware("http")
async def require_login(request: Request, call_next):
    if request.url.path in PUBLIC_PATHS or authed(request.cookies.get("aig")):
        return await call_next(request)
    return JSONResponse({"ok": False, "error": "cần đăng nhập để thao tác"}, status_code=401)


@app.get("/api/me")
def me(request: Request):
    return {"authed": authed(request.cookies.get("aig")), "days": SESSION_DAYS}


@app.get("/login")
def login_page():
    return HTMLResponse(LOGIN_HTML)


@app.post("/api/login")
async def login(request: Request):
    ip, now = client_ip(request), time.time()
    if _global_lock[0] > now:
        return JSONResponse({"ok": False, "error": f"Tạm khóa đăng nhập do có quá nhiều lần sai — thử lại sau {int(_global_lock[0] - now) // 60 + 1} phút."}, status_code=429)
    n, until = _fails.get(ip, [0, 0])
    if until > now:
        return JSONResponse({"ok": False, "error": f"Sai quá nhiều lần — thử lại sau {int(until - now) // 60 + 1} phút."}, status_code=429)
    try:
        pw = (await request.json()).get("password", "")
    except Exception:  # noqa: BLE001
        pw = ""
    if not hmac.compare_digest(str(pw), PASSWORD):
        n += 1
        _fails[ip] = [0, now + 900] if n >= 8 else [n, 0]
        _global_fails[:] = [t for t in _global_fails if t > now - 900] + [now]
        if len(_global_fails) > 30:
            _global_lock[0], _global_fails[:] = now + 900, []
        return JSONResponse({"ok": False, "error": "Sai mật khẩu."}, status_code=401)
    _fails.pop(ip, None)
    r = JSONResponse({"ok": True})
    r.set_cookie("aig", make_token(), max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax",
                 secure=request.headers.get("x-forwarded-proto") == "https")
    return r


@app.get("/logout")
def logout():
    r = RedirectResponse("/")
    r.delete_cookie("aig")
    return r

# ------------------------------------------------------------------------------------------ SSH
_clients: dict[str, paramiko.SSHClient] = {}
# Mỗi máy một khóa: kết nối tới máy đang tắt (chờ timeout) không được chặn terminal/số liệu của máy khác.
_node_locks = {n: threading.Lock() for n in HOSTS}
_alive: dict[str, tuple[bool, float]] = {}   # máy -> (cổng 22 mở?, thời điểm kiểm tra)


def alive(node: str, max_age: float = 8.0) -> bool:
    """Máy có đang bật (cổng SSH trả lời) không — thử TCP 1,5 s, nhớ kết quả vài giây."""
    ok, t = _alive.get(node, (False, 0.0))
    if time.time() - t < max_age:
        return ok
    try:
        with socket.create_connection((HOSTS[node], 22), timeout=1.5):
            ok = True
    except OSError:
        ok = False
    _alive[node] = (ok, time.time())
    return ok


def ssh(node: str) -> paramiko.SSHClient:
    with _node_locks[node]:
        c = _clients.get(node)
        if c is not None and c.get_transport() is not None and c.get_transport().is_active():
            return c
        c = paramiko.SSHClient()
        c.set_missing_host_key_policy(paramiko.AutoAddPolicy())   # mạng nội bộ lab, máy cố định
        c.connect(HOSTS[node], username=SSH_USER, key_filename=KEY, timeout=5, banner_timeout=5, auth_timeout=5)
        c.get_transport().set_keepalive(20)
        _clients[node] = c
        return c


def run(node: str, cmd: str, timeout: float = 6.0) -> str:
    if not alive(node):
        return "__DOWN__ máy đang tắt"
    try:
        _, out, _ = ssh(node).exec_command(cmd, timeout=timeout)
        return out.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001 — một máy lỗi không làm hỏng cả vòng thu
        _clients.pop(node, None)
        _alive.pop(node, None)
        return f"__ERR__ {type(e).__name__}: {e}"


# ------------------------------------------------------------------------------------------ thu số liệu
CTRL_PROBE = r"""
pid=$(pgrep -o -x java)
cpu=$(top -b -n 2 -d 0.5 -p "$pid" 2>/dev/null | awk -v p="$pid" -v n="$(nproc)" '$1==p{c=$9} END{printf "%.1f", (c+0)/n}')
api=$(curl -s -o /dev/null -w '%{time_total}' -u admin:PW --max-time 3 'http://127.0.0.1:8181/rests/data/opendaylight-inventory:nodes?content=nonconfig')
d=$(ls -td /tmp/aiguard-live/*/ /root/aiguard-detector/*/ /home/*/aiguard-detector/*/ 2>/dev/null | head -1)
echo "CPU $cpu"; echo "API $api"; echo "DIR $d"
if [ -n "$d" ] && [ -f "$d/decisions.csv" ]; then
  echo "AGE $(( $(date +%s) - $(stat -c %Y "$d/decisions.csv") ))"
  echo "HDR $(head -1 "$d/decisions.csv")"; echo "ROW $(tail -1 "$d/decisions.csv")"
  tail -n 60 "$d/events.jsonl" 2>/dev/null | sed 's/^/EV /'
fi
pgrep -f '[d]etector\.py --model' >/dev/null && echo "DETECTOR on" || echo "DETECTOR off"
"""


def parse_flows(txt: str):
    pin, rules = 0, []
    for line in txt.splitlines():
        if "cookie=0xa1a1" in line and "CONTROLLER" in line:
            try:
                pin += int(line.split("n_packets=")[1].split(",")[0])
            except (IndexError, ValueError):
                pass
        elif "cookie=0xa1b" in line:
            f = {kv.split("=")[0].strip(): kv.split("=", 1)[1] for kv in line.replace(" actions=", ",actions=").split(",") if "=" in kv}
            prio = int(f.get("priority", "0"))
            rules.append(dict(level=2 if prio >= 800 else 1, src=f.get("nw_src", "?"), pkts=int(f.get("n_packets", "0") or 0),
                              age=float(f.get("duration", "0s").rstrip("s") or 0), action=f.get("actions", "")))
    return pin, rules


STATE: dict = {"ts": 0}
_prev = {"pin_total": None, "t": None}


def collect() -> dict:
    jobs = {
        "leaf1": ("leaf1", "sudo ovs-ofctl -O OpenFlow13 dump-flows br-sdn"),
        "leaf2": ("leaf2", "sudo ovs-ofctl -O OpenFlow13 dump-flows br-sdn"),
        "ctrl": ("ctrl", "sudo bash -c " + shlex.quote(CTRL_PROBE.replace("PW", ODL_PW))),
        "spine1": ("spine1", "sudo iptables -C INPUT -p udp --dport 4789 -j DROP >/dev/null 2>&1 && echo down || echo up"),
        "spine2": ("spine2", "sudo iptables -C INPUT -p udp --dport 4789 -j DROP >/dev/null 2>&1 && echo down || echo up"),
        "att": ("att", "pgrep -a hping3 | head -1"),
        "client": ("client", f"curl -s -o /dev/null -w '%{{http_code}} %{{time_total}}' --interface 192.168.200.11 --max-time 2 http://{WEB_IP}:8080/"),
    }
    res: dict[str, str] = {}
    hosts: dict[str, str] = {}
    th = [threading.Thread(target=lambda k=k, n=n, c=c: res.__setitem__(k, run(n, c, 8))) for k, (n, c) in jobs.items()]
    th += [threading.Thread(target=lambda n=n: hosts.__setitem__(n, "up" if alive(n) else "off")) for n in HOSTS]
    for t in th:
        t.start()
    for t in th:
        t.join(10)
    now = time.time()
    p1, rules = parse_flows(res.get("leaf1", ""))
    p2, _ = parse_flows(res.get("leaf2", ""))
    total = p1 + p2
    pin = None
    if bad(res.get("leaf1", "__DOWN__")) or bad(res.get("leaf2", "__DOWN__")):
        _prev.update(pin_total=None, t=None)      # leaf tắt/lỗi: không lấy hiệu bộ đếm (tránh vọt số khi bật lại)
    else:
        if _prev["pin_total"] is not None and now > _prev["t"]:
            pin = max(0.0, (total - _prev["pin_total"]) / (now - _prev["t"]))
        _prev.update(pin_total=total, t=now)

    ctrl = {"cpu": None, "api": None, "detector": False, "decision": None, "events": [], "age": None}
    hdr = None
    for line in res.get("ctrl", "").splitlines():
        k, _, v = line.partition(" ")
        if k == "CPU":
            ctrl["cpu"] = float(v or 0)
        elif k == "API":
            try:
                ctrl["api"] = float(v) * 1000
            except ValueError:
                pass
        elif k == "AGE":
            ctrl["age"] = int(v)
        elif k == "HDR":
            hdr = v.split(",")
        elif k == "ROW" and hdr and v.split(",") != hdr:   # file mới chỉ có dòng tiêu đề -> chưa có quyết định
            ctrl["decision"] = dict(zip(hdr, v.split(",")))
        elif k == "EV":
            try:
                ctrl["events"].append(json.loads(v))
            except json.JSONDecodeError:
                pass
        elif k == "DETECTOR":
            ctrl["detector"] = v.strip() == "on"
    raw_cl = res.get("client", "")
    cl = [] if bad(raw_cl) else raw_cl.split()
    att = res.get("att", "").strip()
    att_ok = bool(att) and not bad(att)
    rate = None
    if att_ok:
        for tok in att.split():
            if tok.startswith("u") and tok[1:].isdigit():
                rate = round(1e6 / int(tok[1:]))
    leaves_up = not bad(res.get("leaf1", "__DOWN__")) and not bad(res.get("leaf2", "__DOWN__"))
    return {
        "ts": now, "pin": pin if leaves_up else None, "rules": rules, "ctrl": ctrl, "hosts": hosts,
        "spines": {s: ("off" if bad(res.get(s, "__DOWN__")) else res[s].strip()) for s in ("spine1", "spine2")},
        "attack": {"on": att_ok, "rate": rate, "cmd": att[:160] if att_ok else ""},
        "client": {"code": cl[0] if cl else None, "ms": float(cl[1]) * 1000 if len(cl) > 1 else None},
        "errors": {k: v for k, v in res.items() if v.startswith("__ERR__")},
    }


# ------------------------------------------------------------------------------------------ bật / tắt lab (GCE API)
# Dùng service account gắn với vm-attacker (token lấy từ metadata server, không lưu khóa nào). vm-attacker chạy chính web
# này nên KHÔNG bao giờ tự tắt nó; "Bật lab" = bật 7 VM còn lại rồi làm đúng các bước của scenarios/orchestrate/lab_up.ps1.
VM_NAME = {"ctrl": "vm-controller", "spine1": "vm-spine1", "spine2": "vm-spine2", "leaf1": "vm-leaf1", "leaf2": "vm-leaf2",
           "web": "vm-web", "client": "vm-client", "att": "vm-attacker"}
LAB_VMS = [v for k, v in VM_NAME.items() if k != "att"]
LAB_HOME = f"/home/{LAB_USER}"
_MD = "http://metadata.google.internal/computeMetadata/v1/"
_tok = {"v": None, "exp": 0.0}
LAB: dict = {"busy": False, "action": None, "steps": [], "ok": None, "started": None}


def _md(path: str) -> str:
    req = urllib.request.Request(_MD + path, headers={"Metadata-Flavor": "Google"})
    return urllib.request.urlopen(req, timeout=3).read().decode()


_tok_lock = threading.Lock()


def _gce(method: str, path: str) -> dict:
    with _tok_lock:   # nhiều luồng gọi cùng lúc: chỉ một luồng lấy token / project / zone
        if "zone" not in _tok:
            proj, zone = _md("project/project-id"), _md("instance/zone").rsplit("/", 1)[-1]
            _tok.update(proj=proj, zone=zone)
        if time.time() > _tok["exp"] - 60:
            t = json.loads(_md("instance/service-accounts/default/token"))
            _tok.update(v=t["access_token"], exp=time.time() + t["expires_in"])
    url = f"https://compute.googleapis.com/compute/v1/projects/{_tok['proj']}/zones/{_tok['zone']}/{path}"
    req = urllib.request.Request(url, method=method, headers={"Authorization": "Bearer " + _tok["v"]},
                                 data=b"" if method == "POST" else None)
    try:
        return json.loads(urllib.request.urlopen(req, timeout=15).read() or b"{}")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            msg = json.loads(body)["error"]["message"]
        except Exception:  # noqa: BLE001
            msg = body[:200]
        raise RuntimeError(f"GCE {e.code}: {msg}") from None


def gce_status() -> dict:
    # Quyền chỉ được cấp TRÊN TỪNG VM của lab (không phải cả project) -> đọc từng máy, không dùng instances.list.
    # vm-attacker không cần hỏi: web đang chạy trên nó.
    res: dict[str, str] = {"vm-attacker": "RUNNING"}
    errs: list[str] = []

    def one(v):
        try:
            res[v] = _gce("GET", f"instances/{v}?fields=status")["status"]
        except Exception as e:  # noqa: BLE001
            errs.append(str(e))
            if v in STATE.get("gce", {}):
                res[v] = STATE["gce"][v]          # lỗi thoáng qua: giữ trạng thái lần trước
    th = [threading.Thread(target=one, args=(v,)) for v in LAB_VMS]
    for t in th:
        t.start()
    for t in th:
        t.join(20)
    if errs and len(res) == 1:
        raise RuntimeError(errs[0])
    return res


def _step(msg: str, ok: bool | None = None):
    LAB["steps"].append({"t": time.strftime("%H:%M:%S", time.gmtime()), "msg": msg, "ok": ok})
    print("lab:", msg, flush=True)


def _wait(node: str, cmd: str, good, what: str, max_s: int) -> bool:
    t0 = time.time()
    _step(f"Chờ {what}…")
    while time.time() - t0 < max_s:
        out = run(node, cmd, 15).strip()
        if not bad(out) and good(out):
            LAB["steps"][-1] = {**LAB["steps"][-1], "msg": f"{what} ({out.splitlines()[-1] if out else ''})", "ok": True}
            return True
        time.sleep(5)
    LAB["steps"][-1] = {**LAB["steps"][-1], "msg": f"{what}: quá {max_s // 60} phút chưa xong", "ok": False}
    return False


def bad(v: str) -> bool:
    return v.startswith("__ERR__") or v.startswith("__DOWN__")


def _num(s: str) -> int:
    try:
        return int(s.split()[-1])
    except (ValueError, IndexError):
        return 0


def lab_prepare() -> bool:
    """Giống lab_up.ps1 -NoStart: đợi ODL + flow proactive, bật reactive 2 leaf, udp-echo, kiểm tra HTTP."""
    ok = _wait("ctrl", "sudo ss -tn state established '( sport = :6653 )' | grep -c 6653", lambda o: _num(o) >= 4,
               "ODL đủ 4 kết nối OpenFlow", 720)
    for leaf in ("leaf2", "leaf1"):
        ok = _wait(leaf, "sudo ovs-ofctl -O OpenFlow13 dump-flows br-sdn | grep -c 'priority=450,in_port'", lambda o: _num(o) >= 1,
                   f"{VM_NAME[leaf]} có flow proactive", 480) and ok
        have = _num(run(leaf, "sudo ovs-ofctl -O OpenFlow13 dump-flows br-sdn | grep -c 'cookie=0xa1a1'"))
        if have:
            _step(f"{VM_NAME[leaf]}: chế độ reactive đã có sẵn ({have} rule)", True)
            continue
        out = run(leaf, f"sudo bash {LAB_HOME}/scenarios/vm-leaf/reactive_mode.sh apply --idle 10 2>&1 | grep -E 'APPLY_DONE|rror'", 60)
        good = "APPLY_DONE" in out
        _step(f"{VM_NAME[leaf]}: bật chế độ reactive (Packet-In) — {'OK' if good else out.strip()[:160]}", good)
        ok = ok and good
    out = run("web", "systemctl is-active --quiet aiguard-udp-echo || sudo systemd-run --unit=aiguard-udp-echo --collect "
                     f"python3 {LAB_HOME}/scenarios/vm-web/udp_echo.py >/dev/null; sleep 2; "
                     "echo echo=$(systemctl is-active aiguard-udp-echo) web=$(systemctl is-active sdn-web)", 20).strip()
    good = "echo=active web=active" in out
    _step(f"vm-web: dịch vụ web + UDP echo — {out}", good)
    ok = ok and good
    out = run("client", "c=0; for i in 1 2 3 4 5; do [ $(curl -s -o /dev/null -m 3 -w '%{http_code}' "
                        f"http://{WEB_IP}:8080/) = 200 ] && c=$((c+1)); done; echo $c/5", 30).strip()
    good = out == "5/5"
    _step(f"vm-client → web: HTTP 200 {out}", good)
    return ok and good


def lab_job(action: str):
    try:
        if action == "start":
            st = gce_status()
            todo = [v for v in LAB_VMS if st.get(v) != "RUNNING"]
            if todo:
                _step(f"Bật {len(todo)} VM: {', '.join(todo)}")
                for v in todo:
                    _gce("POST", f"instances/{v}/start")
                _step("Đã gửi lệnh bật — chờ máy khởi động (thường 1–3 phút)", True)
            else:
                _step("Cả 7 VM đã chạy sẵn — chỉ chuẩn bị lab", True)
            for k in VM_NAME:
                _alive.pop(k, None)
            LAB["ok"] = lab_prepare()
            _step("LAB SẴN SÀNG — có thể demo" if LAB["ok"] else "Lab CHƯA sẵn sàng — xem các bước lỗi ở trên", LAB["ok"])
        else:
            _step("Dừng chương trình đang chạy trên các máy (hping3, module AI, bộ thu)…")
            for n in ("att", "client", "leaf1"):
                run(n, "sudo pkill -INT -f '[h]ping3|[d]ataplane_collector.py'; true", 8)
            # module AI nhận Ctrl+C sẽ tự DELETE các rule đã cài trong ODL — đợi nó thoát (rule nằm trong datastore ODL,
            # không gỡ thì lần bật sau ODL đẩy lại xuống switch)
            out = run("ctrl", "sudo pkill -INT -f '[d]etector.py --model' && echo had; "
                              "for i in $(seq 20); do pgrep -f '[d]etector.py --model' >/dev/null || break; sleep 1; done; "
                              "pgrep -f '[d]etector.py --model' >/dev/null && echo still || echo gone", 30)
            if "had" in out:
                _step("Module AI đã tắt và tự gỡ rule" if "gone" in out else "Module AI chưa thoát sau 20 s — rule có thể còn trong ODL",
                      "gone" in out)
            st = gce_status()
            todo = [v for v in LAB_VMS if st.get(v) not in ("TERMINATED", "STOPPING", "SUSPENDED")]
            for v in todo:
                _gce("POST", f"instances/{v}/stop")
            _step(f"Đã gửi lệnh tắt {len(todo)} VM (vm-attacker giữ lại vì chạy web này)", True)
            LAB["ok"] = True
    except Exception as e:  # noqa: BLE001
        _step(f"Lỗi: {e}", False)
        LAB["ok"] = False
    finally:
        LAB["busy"] = False


async def gce_loop():
    loop = asyncio.get_running_loop()
    while True:
        try:
            STATE["gce"] = await loop.run_in_executor(None, gce_status)
            STATE["gce_error"] = None
        except Exception as e:  # noqa: BLE001
            STATE["gce"], STATE["gce_error"] = {}, str(e)[:300]
        STATE["lab"] = LAB
        await asyncio.sleep(3 if LAB["busy"] else 15)


@app.post("/api/lab/{action}")
async def lab(action: str):
    if action not in ("start", "stop"):
        return {"ok": False, "error": "start/stop"}
    if LAB["busy"]:
        return {"ok": False, "error": f"đang {('bật' if LAB['action'] == 'start' else 'tắt')} lab, đợi xong đã"}
    LAB.update(busy=True, action=action, steps=[], ok=None, started=time.time())
    STATE["lab"] = LAB
    threading.Thread(target=lab_job, args=(action,), daemon=True).start()
    return {"ok": True}


_state_subs: set[WebSocket] = set()


async def collector_loop():
    loop = asyncio.get_running_loop()
    while True:
        t0 = time.time()
        try:
            STATE.update(await loop.run_in_executor(None, collect))
            msg = json.dumps(STATE)
            for ws in list(_state_subs):
                try:
                    await ws.send_text(msg)
                except Exception:  # noqa: BLE001
                    _state_subs.discard(ws)
        except Exception as e:  # noqa: BLE001
            print("collector error:", e, flush=True)
        await asyncio.sleep(max(0.2, 2.0 - (time.time() - t0)))


@app.on_event("startup")
async def _start():
    asyncio.create_task(collector_loop())
    asyncio.create_task(gce_loop())


@app.get("/")
def index():
    return FileResponse(HERE / "index.html")


@app.websocket("/ws/state")
async def ws_state(ws: WebSocket):
    await ws.accept()          # chỉ đọc: topo, số liệu, nhật ký AI — xem tự do
    _state_subs.add(ws)
    if STATE.get("ts"):
        await ws.send_text(json.dumps(STATE))
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        _state_subs.discard(ws)


@app.post("/api/spine/{node}/{action}")
async def spine(node: str, action: str):
    if node not in ("spine1", "spine2") or action not in ("down", "up"):
        return {"ok": False, "error": "chỉ spine1/spine2, down/up"}
    # down: chặn VXLAN (UDP 4789) cả vào lẫn ra trên spine -> mọi đường hầm leaf<->spine này đứt, SSH vẫn sống
    # up: gỡ hết các luật chặn đã thêm (lặp tới khi không còn)
    rule = "-p udp --dport 4789 -j DROP"
    if action == "down":
        cmd = f"sudo iptables -C INPUT {rule} >/dev/null 2>&1 || {{ sudo iptables -I INPUT {rule}; sudo iptables -I OUTPUT {rule}; }}; "
    else:
        cmd = f"while sudo iptables -D INPUT {rule} 2>/dev/null; do :; done; while sudo iptables -D OUTPUT {rule} 2>/dev/null; do :; done; "
    cmd += f"sudo iptables -C INPUT {rule} >/dev/null 2>&1 && echo down || echo up"
    out = await asyncio.get_running_loop().run_in_executor(None, run, node, cmd, 8)
    return {"ok": "__ERR__" not in out, "state": out.strip()}


# ------------------------------------------------------------------------------------------ terminal
@app.websocket("/ws/term/{node}")
async def ws_term(ws: WebSocket, node: str):
    if not authed(ws.cookies.get("aig")):
        await ws.close(code=4401)
        return
    await ws.accept()
    if node not in HOSTS:
        await ws.close()
        return
    loop = asyncio.get_running_loop()
    await ws.send_text(f"\x1b[90mĐang mở SSH tới {node} ({HOSTS[node]})…\x1b[0m\r\n")
    _alive.pop(node, None)                     # terminal luôn kiểm tra lại, không dùng kết quả cũ
    if not await loop.run_in_executor(None, alive, node):
        await ws.send_text(
            f"\r\n\x1b[31m{HOSTS[node]} không trả lời cổng 22 — máy đang TẮT (hoặc đang khởi động).\x1b[0m\r\n"
            "\x1b[90mBấm nút “Bật lab” ở đầu trang (bật VM + chuẩn bị lab, ~3–5 phút).\r\n"
            "Máy bật xong thì bấm lại vào máy trên sơ đồ.\x1b[0m\r\n")
        await ws.close(code=4404)
        return
    try:
        chan = await loop.run_in_executor(None, lambda: ssh(node).invoke_shell(term="xterm-256color", width=100, height=30))
    except Exception as e:  # noqa: BLE001
        await ws.send_text(f"\r\n\x1b[31mKhông kết nối được {node} ({HOSTS[node]}): {e}\x1b[0m\r\n")
        await ws.close()
        return
    # chuyển sang tài khoản người dùng lab: ~/scenarios, ~/aiguard-app... giống hệt khi SSH bằng gcloud
    chan.send(f"exec sudo -iu {LAB_USER}\n".encode())
    threading.Timer(1.2, lambda: chan.send(b"clear\n") if not chan.closed else None).start()
    stop = threading.Event()

    def pump():
        while not stop.is_set():
            try:
                if chan.recv_ready():
                    data = chan.recv(65536)
                    if not data:
                        break
                    asyncio.run_coroutine_threadsafe(ws.send_bytes(data), loop)
                elif chan.exit_status_ready():
                    break
                else:
                    time.sleep(0.02)
            except Exception:  # noqa: BLE001
                break
        asyncio.run_coroutine_threadsafe(ws.close(), loop)

    threading.Thread(target=pump, daemon=True).start()
    try:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if msg.get("text") is not None:
                m = json.loads(msg["text"])
                if m.get("type") == "resize":
                    chan.resize_pty(width=int(m["cols"]), height=int(m["rows"]))
                elif m.get("type") == "input":
                    chan.send(m["data"].encode())
            elif msg.get("bytes") is not None:
                chan.send(msg["bytes"])
    except WebSocketDisconnect:
        pass
    finally:
        stop.set()
        chan.close()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8800")))
