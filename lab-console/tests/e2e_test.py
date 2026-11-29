#!/usr/bin/env python3
"""Kiểm thử đầu-cuối SDNGuard trên bản deploy: thao tác qua chính các endpoint của web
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

    # ---------------------------------------------------------------- 0. web + quyền
    log("== 0. Web, đăng nhập, quyền")
    s, _ = http("GET", "/", cookie=False)
    check("Trang chủ xem tự do (200)", s == 200, str(s))
    s, b = http("GET", "/api/me")
    check("Cookie đăng nhập hợp lệ", s == 200 and '"authed":true' in b.replace(" ", ""), b)
    s, _ = http("POST", "/api/spine/spine1/down", b"", cookie=False)
    check("Cắt spine khi CHƯA đăng nhập bị chặn (401)", s == 401, str(s))
    try:
        async with ws_connect("/ws/term/leaf1", auth=False) as w:
            await asyncio.wait_for(w.recv(), 5)
        check("Terminal khi CHƯA đăng nhập bị chặn", False, "vẫn nhận dữ liệu")
    except Exception as e:
        check("Terminal khi CHƯA đăng nhập bị chặn", True, type(e).__name__)
    hosts = ST.get("hosts", {})
    check("8/8 máy bật", all(v == "up" for v in hosts.values()) and len(hosts) == 8, str(hosts))
    check("Trạng thái VM từ GCE đọc được", len(ST.get("gce", {})) == 8 and not ST.get("gce_error"), str(ST.get("gce_error")))

    if AI_ONLY and (ST["ctrl"].get("detector") or ST["attack"]["on"]):
        log("DỪNG: đang có module AI hoặc hping3 khác chạy trên lab — không chen vào.", snap()); return
    # ---------------------------------------------------------------- 1. nền
    log("== 1. Trạng thái nền")
    await watch(10)
    check("Nền: HTTP .11 = 200", ST["client"]["code"] == "200", snap())
    check("Nền: Packet-In có số (reactive bật)", ST.get("pin") is not None, snap())

    T = {k: Term(k) for k in ("client", "att", "leaf1", "ctrl")}
    for t in T.values():
        await t.open()
    check("Mở 4 terminal (client, attacker, leaf1, controller)", all("$" in t.buf for t in T.values()),
          " | ".join(f"{k}:{t.tail(1)}" for k, t in T.items()))

    await T["client"].run('while true; do curl -s -o /dev/null -w "%{http_code}  %{time_total}s\\n" --interface 192.168.200.11 --max-time 3 http://192.168.200.12:8080/; sleep 1; done')
    await asyncio.sleep(6)
    check("vm-client: vòng curl in 200", T["client"].buf.count("200 ") >= 3, str(T["client"].tail(3)))

    # ---------------------------------------------------------------- 2. tấn công khi chưa có AI
    if not AI_ONLY:
        log("== 2. SYN flood 200 gói/s, CHƯA bật AI")
        base_pin, base_api = ST.get("pin") or 0, ST["ctrl"].get("api") or 0
        await T["att"].run("sudo hping3 -S -p 8080 -i u5000 -q 192.168.200.12")
        pins, apis, cpus = [], [], []
        t = time.time()
        while time.time() - t < 40:
            await asyncio.sleep(2)
            log(snap())
            if time.time() - t > 10:
                pins.append(ST.get("pin") or 0); apis.append(ST["ctrl"].get("api") or 0); cpus.append(ST["ctrl"].get("cpu") or 0)
        check("Web nhận ra hping3 đang chạy", ST["attack"]["on"] and ST["attack"]["rate"] == 200, str(ST["attack"]))
        pk = sorted(pins)[len(pins) // 2]
        check("Không AI: Packet-In tăng mạnh", pk > 150, f"nền {base_pin:.0f} → trung vị {pk:.0f} gói/s (max {max(pins):.0f})")
        log(f"   API ODL nền {base_api:.0f} → trung vị {sorted(apis)[len(apis) // 2]:.0f} ms (max {max(apis):.0f}); CPU trung vị {sorted(cpus)[len(cpus) // 2]:.1f}%")
        await T["att"].ctrl_c()
        await asyncio.sleep(3)
        check("Dừng tấn công: hping3 in thống kê", "packets transmitted" in T["att"].buf, str(T["att"].tail(2)))
        await watch(24, 4)

    # ---------------------------------------------------------------- 3. bật bộ thu + module AI
    log("== 3. Bật bộ thu leaf1 + module AI (mitigate + drop), học nền ~2 phút")
    await T["leaf1"].run("sudo python3 ~/scenarios/vm-leaf/dataplane_collector.py --out /tmp/dp-$(date +%s).csv --samples 100000 --push 10.10.0.10:47000")
    await asyncio.sleep(3)
    await T["ctrl"].run("cd ~/aiguard-app/realtime && sudo ~/aiguard-venv/bin/python detector.py --model ~/aiguard-app/models/detector_rf.joblib "
                        "--telemetry-module ~/aiguard-tools/telemetry_collector_a03.py --password admin --out-dir /tmp/aiguard-live/$(date +%s) "
                        "--mode mitigate --allow-drop")
    await watch(130, 10)
    d = ST["ctrl"].get("decision") or {}
    check("Module AI chạy, web thấy quyết định mới", ST["ctrl"].get("detector") and bool(d), snap())
    check("Mô hình chính (30 đặc trưng, có kênh leaf1)", d.get("model") == "primary", d.get("model", "-"))
    check("Không báo động nhầm khi chỉ có người dùng", ai_state() == "NORMAL" and not ST.get("rules"), snap())

    # ---------------------------------------------------------------- 4. tấn công khi có AI
    log("== 4. SYN flood 200 gói/s, CÓ AI")
    T["att"].buf = ""
    t0 = time.time()
    await T["att"].run("sudo hping3 -S -p 8080 -i u5000 -q 192.168.200.12")
    marks = {}
    http_bad = 0
    while time.time() - t0 < 100:
        await asyncio.sleep(2)
        el = time.time() - t0
        log(f"+{el:5.1f}s", snap())
        st = ai_state()
        if st in ("SUSPECT", "MITIGATING") and "suspect" not in marks: marks["suspect"] = el
        if st == "MITIGATING" and "mitig" not in marks: marks["mitig"] = el
        if levels("192.168.200.13") >= 1 and "l1" not in marks: marks["l1"] = el
        if levels("192.168.200.13") >= 2 and "l2" not in marks: marks["l2"] = el
        if ST["client"]["code"] != "200": http_bad += 1
        if "l2" in marks and el - marks["l2"] > 20: break
    log("   mốc:", {k: round(v, 1) for k, v in marks.items()})
    check("AI phát hiện (Nghi ngờ/Giảm thiểu)", "suspect" in marks, f"{marks.get('suspect', '—')} s")
    check("AI cài cấp 1 cho .13", "l1" in marks, f"rule thấy trên switch sau {marks.get('l1', '—')} s")
    check("AI nâng cấp 2 (drop) cho .13", "l2" in marks, f"sau {marks.get('l2', '—')} s")
    check("Không nhắm nhầm người dùng .11", levels("192.168.200.11") == 0, str(ST.get("rules")))
    pin_after, api_after, cpu_after = ST.get("pin") or 0, ST["ctrl"].get("api") or 0, ST["ctrl"].get("cpu") or 0
    check("Cấp 2: Packet-In về gần nền", pin_after < 30, f"{pin_after:.1f} gói/s, API {api_after:.0f} ms, CPU {cpu_after:.1f}%")
    check("Người dùng .11 vẫn vào web suốt lúc tấn công", http_bad == 0, f"{http_bad} lần đo không phải 200")
    log("   terminal controller:", T["ctrl"].tail(4))

    # ---------------------------------------------------------------- 5. dừng tấn công -> tự gỡ
    log("== 5. Dừng tấn công, chờ AI tự gỡ rule")
    await T["att"].ctrl_c()
    await asyncio.sleep(3)
    m = re.search(r"(\d+) packets transmitted, (\d+) packets received, (\d+)% packet loss", T["att"].buf)
    check("hping3: phần lớn gói bị drop", bool(m) and int(m.group(3)) > 50, m.group(0) if m else str(T["att"].tail(3)))
    t1 = time.time()
    done = await watch(180, 5, stop=lambda: not ST.get("rules") and ai_state() == "NORMAL")
    check("AI tự gỡ rule + về Bình thường", done, f"sau {time.time() - t1:.0f} s")
    evs = [e.get("event") for e in ST["ctrl"].get("events", [])]
    log("   sự kiện gần nhất:", evs[-12:])
    check("Nhật ký có rule_install + rule_remove", "rule_install" in evs and "rule_remove" in evs, "")

    # ---------------------------------------------------------------- 6. tấn công yếu 50 gói/s
    log("== 6. SYN flood yếu 50 gói/s, CÓ AI")
    T["att"].buf = ""
    t0 = time.time()
    await T["att"].run("sudo hping3 -S -p 8080 -i u20000 -q 192.168.200.12")
    mk = {}
    while time.time() - t0 < 90:
        await asyncio.sleep(2)
        el = time.time() - t0
        log(f"+{el:5.1f}s", snap())
        if ai_state() in ("SUSPECT", "MITIGATING") and "det" not in mk: mk["det"] = el
        if levels("192.168.200.13") >= 1 and "l1" not in mk: mk["l1"] = el
        if levels("192.168.200.13") >= 2: mk["l2"] = el; break
    check("Tấn công yếu: AI vẫn phát hiện", "det" in mk, f"{mk.get('det', '—')} s")
    check("Tấn công yếu: có cài rule cho .13", "l1" in mk, f"cấp 1 {mk.get('l1', '—')} s, cấp 2 {mk.get('l2', '—')} s")
    await T["att"].ctrl_c()
    t1 = time.time()
    done = await watch(180, 5, stop=lambda: not ST.get("rules") and ai_state() == "NORMAL")
    check("Tấn công yếu: tự gỡ rule sau khi dừng", done, f"sau {time.time() - t1:.0f} s")

    # ---------------------------------------------------------------- 7. hỏng spine (failover)
    if not AI_ONLY:
        log("== 7. Cắt spine1 qua nút web")
        T["client"].buf = ""
        s, b = http("POST", "/api/spine/spine1/down", b"")
        check("API cắt spine1", s == 200 and '"down"' in b, b)
        await watch(20, 2)
        lines = [l for l in T["client"].buf.splitlines() if re.match(r"^\d{3}\s", l.strip())]
        bad = [l for l in lines if not l.strip().startswith("200")]
        check("Web thấy spine1 bị cắt", ST["spines"]["spine1"] == "down", str(ST["spines"]))
        check("Client vẫn vào web khi mất spine1 (failover)", len(lines) >= 10 and len(bad) <= 2,
              f"{len(lines) - len(bad)}/{len(lines)} lần 200; lỗi: {bad[:3]}; chậm nhất {max((float(l.split()[1].rstrip('s')) for l in lines), default=0):.2f}s")
        s, b = http("POST", "/api/spine/spine1/up", b"")
        await asyncio.sleep(5)
        check("Khôi phục spine1", s == 200 and '"up"' in b and ST["spines"]["spine1"] == "up", b)

    # ---------------------------------------------------------------- 8. dừng tất cả
    log("== 8. Dừng tất cả (Ctrl+C mọi terminal)")
    for t in T.values():
        await t.ctrl_c()
    await asyncio.sleep(12)
    log(snap())
    check("Module AI đã tắt", not ST["ctrl"].get("detector"), snap())
    check("Không còn rule AI trên switch", not ST.get("rules"), str(ST.get("rules")))
    check("Không còn tấn công", not ST["attack"]["on"], "")
    check("Về nền: HTTP 200", ST["client"]["code"] == "200", snap())
    for t in T.values():
        await t.ws.close()

    print("\n================ TỔNG KẾT ================")
    for n, ok, dt in RESULTS:
        print(("PASS " if ok else "FAIL ") + n + (f" — {dt}" if dt else ""))
    print(f"{sum(ok for _, ok, _ in RESULTS)}/{len(RESULTS)} PASS")


asyncio.run(main())
