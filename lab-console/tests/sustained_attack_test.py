#!/usr/bin/env python3
"""Kiểm thử tấn công KÉO DÀI (~4 phút) qua web: DROP phải giữ suốt, không vòng lặp DROP <-> cấp 1; tắt hping3 -> gỡ.
Dựa trên e2e_test.py. Kiểm thử đầu-cuối SDNGuard trên bản deploy: thao tác qua chính các endpoint của web
(/ws/term/*, /api/*, /ws/state) theo kịch bản test đã gửi người dùng. Chạy trên vm-attacker bằng sudo."""
import asyncio, hashlib, hmac, json, re, sys, time, urllib.request, urllib.error
AI_ONLY = "ai-only" in sys.argv

BASE = "127.0.0.1:8800"
key = open("/opt/aiguard-console/session_secret").read().strip().encode()
exp = str(int(time.time()) + 3600)
COOKIE = "aig=" + exp + "." + hmac.new(key, exp.encode(), hashlib.sha256).hexdigest()
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\r")
T0 = time.time()
ST = {}
RESULTS = []


def log(*a):
    print(f"[{time.time() - T0:6.1f}s]", *a, flush=True)


def check(name, ok, detail=""):
    RESULTS.append((name, ok, detail))
    log(("PASS " if ok else "FAIL ") + name + (f" — {detail}" if detail else ""))


def http(method, path, body=None, cookie=True):
    req = urllib.request.Request(f"http://{BASE}{path}", method=method, data=body,
                                 headers={"Cookie": COOKIE} if cookie else {})
    try:
        r = urllib.request.urlopen(req, timeout=30)
        return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def ws_connect(path, auth=True):
    import websockets
    h = {"Cookie": COOKIE} if auth else {}
    try:
        return websockets.connect(f"ws://{BASE}{path}", additional_headers=h, max_size=None)
    except TypeError:
        return websockets.connect(f"ws://{BASE}{path}", extra_headers=h, max_size=None)


class Term:
    def __init__(self, node):
        self.node, self.buf, self.ws = node, "", None

    async def open(self):
        self.ws = await ws_connect(f"/ws/term/{self.node}")
        self.task = asyncio.create_task(self._rx())
        await asyncio.sleep(3)

    async def _rx(self):
        try:
            async for m in self.ws:
                self.buf += ANSI.sub("", m.decode("utf-8", "replace") if isinstance(m, bytes) else m)
        except Exception:
            pass

    async def send(self, data):
        await self.ws.send(json.dumps({"type": "input", "data": data}))

    async def run(self, cmd):
        await self.send(cmd + "\r")

    async def ctrl_c(self):
        await self.send("\x03")

    def tail(self, n=6):
        return [l for l in self.buf.splitlines() if l.strip()][-n:]


async def state_loop():
    async with ws_connect("/ws/state", auth=False) as w:
        async for m in w:
            ST.update(json.loads(m))


def snap():
    c, d = ST.get("ctrl", {}), (ST.get("ctrl", {}).get("decision") or {})
    rules = ",".join(f"{r['src']}:L{r['level']}({r['pkts']})" for r in ST.get("rules", [])) or "-"
    pin = ST.get("pin")
    return (f"pin={pin if pin is None else round(pin)} cpu={c.get('cpu')} api={None if c.get('api') is None else round(c['api'])} "
            f"http={ST.get('client', {}).get('code')}/{None if ST.get('client', {}).get('ms') is None else round(ST['client']['ms'], 1)}ms "
            f"ai={'on' if c.get('detector') else 'off'}:{d.get('state', '-')} p={d.get('prob', '-')} model={d.get('model', '-')} rules={rules}")


def ai_state():
    return (ST.get("ctrl", {}).get("decision") or {}).get("state")


def levels(ip):
    return max([r["level"] for r in ST.get("rules", []) if r["src"] == ip] or [0])


async def watch(sec, every=2.0, stop=None):
    t = time.time()
    while time.time() - t < sec:
        log(snap())
        if stop and stop():
            return True
        await asyncio.sleep(every)
    return False


async def main():
    asyncio.create_task(state_loop())
    await asyncio.sleep(5)
    if ST["ctrl"].get("detector") or ST["attack"]["on"]:
        log("DỪNG: lab đang bận", snap()); return
    T = {k: Term(k) for k in ("client", "att", "leaf1", "ctrl")}
    for t in T.values():
        await t.open()
    await T["client"].run('while true; do curl -s -o /dev/null -w "%{http_code}  %{time_total}s\\n" --interface 192.168.200.11 --max-time 3 http://192.168.200.12:8080/; sleep 1; done')
    await T["leaf1"].run("sudo python3 ~/scenarios/vm-leaf/dataplane_collector.py --out /tmp/dp-$(date +%s).csv --samples 100000 --push 10.10.0.10:47000")
    await asyncio.sleep(3)
    await T["ctrl"].run("cd ~/aiguard-app/realtime && sudo ~/aiguard-venv/bin/python detector.py --model ~/aiguard-app/models/detector_rf.joblib "
                        "--telemetry-module ~/aiguard-tools/telemetry_collector_a03.py --password admin --out-dir /tmp/aiguard-live/$(date +%s) "
                        "--mode mitigate --allow-drop --escalate-after 20")
    log("== học nền 130 s"); await watch(130, 10)
    check("Module AI chạy, mô hình chính, không báo nhầm", (ST["ctrl"].get("decision") or {}).get("model") == "primary" and not ST.get("rules"), snap())
    log("== SYN flood 200 gói/s LIÊN TỤC ~4 phút")
    t0 = time.time(); http_bad = 0; levels_seen = []
    await T["att"].run("sudo hping3 -S -p 8080 -i u5000 -q 192.168.200.12")
    while time.time() - t0 < 240:
        await asyncio.sleep(4)
        log(f"+{time.time()-t0:5.0f}s", snap())
        levels_seen.append(levels("192.168.200.13"))
        if ST["client"]["code"] != "200": http_bad += 1
    evs = ST["ctrl"].get("events", [])
    kinds = [e.get("event") for e in evs]
    l2_installs = sum(1 for e in evs if e.get("event") == "rule_install" and e.get("level") == 2)
    log("   sự kiện:", kinds)
    first_l2 = next((i for i, l in enumerate(levels_seen) if l == 2), None)
    after = levels_seen[first_l2:] if first_l2 is not None else []
    check("Lên DROP", first_l2 is not None, f"sau ~{(first_l2 or 0)*4+4} s")
    check("DROP chỉ cài 1 lần (không vòng lặp)", l2_installs == 1, f"{l2_installs} lần cài cấp 2")
    check("Không hạ bậc khi vẫn tấn công", "step_down" not in kinds, "")
    went_recover = any(e.get("event") == "state" and e.get("to") == "RECOVERING" for e in evs)
    if went_recover:   # mô hình thấy "bình thường" vì DROP chặn hết -> phải chủ động giữ DROP
        check("Vào Phục hồi mà vẫn tấn công -> có keep_drop", "keep_drop" in kinds, "")
    else:
        log("   (mô hình vẫn thấy tấn công suốt -> ở yên Giảm thiểu, không cần keep_drop)")
    check("DROP giữ suốt từ lúc lên tới hết 4 phút", bool(after) and all(l == 2 for l in after), f"{len(after)} lần đo, mức: {sorted(set(after))}")
    check("Packet-In thấp suốt lúc DROP", (ST.get("pin") or 0) < 30, snap())
    check("Người dùng .11 vào web suốt", http_bad == 0, f"{http_bad} lần lỗi")
    log("== Tắt hping3 trên máy attacker")
    await T["att"].ctrl_c()
    t1 = time.time()
    done = await watch(150, 5, stop=lambda: not ST.get("rules") and ai_state() == "NORMAL")
    check("Tắt tấn công -> tự gỡ chặn, về Bình thường", done, f"sau {time.time()-t1:.0f} s")
    for t in T.values():
        await t.ctrl_c()
    await asyncio.sleep(12)
    check("Dọn dẹp: module tắt, không còn rule", not ST["ctrl"].get("detector") and not ST.get("rules"), snap())
    for t in T.values():
        await t.ws.close()
    print("\n================ TỔNG KẾT ================")
    for n, ok, dt in RESULTS:
        print(("PASS " if ok else "FAIL ") + n + (f" — {dt}" if dt else ""))
    print(f"{sum(ok for _, ok, _ in RESULTS)}/{len(RESULTS)} PASS")


asyncio.run(main())
