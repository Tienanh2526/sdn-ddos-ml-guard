# SDNGuard — web điều khiển lab

Trang web để xem và thao tác lab trực tiếp: **https://sdnguard.id.vn**

- Sơ đồ topo Leaf-Spine với số liệu thật cập nhật mỗi 2 giây: Packet-In lên controller, CPU OpenDaylight, độ trễ RESTCONF, HTTP của người dùng.
- Bấm vào một máy để mở **terminal SSH thật** tới máy đó, dùng các nút "Hành động nhanh" (tấn công, bật module AI, bộ thu…) hoặc xem số liệu riêng.
- Ô "Bộ não AI" và "Nhật ký module AI" hiện quyết định của `detector.py` khi module đang chạy.
- Nút **Bật lab / Tắt lab**: bật/tắt 7 VM và tự chuẩn bị lab (giống `scenarios/orchestrate/lab_up.ps1`).
- Nút cắt/khôi phục spine để thử failover.

Xem thì không cần đăng nhập. Terminal, các nút thao tác và Bật/Tắt lab cần mật khẩu của nhóm (hỏi người giữ lab).

## Cách hoạt động

```
Trình duyệt ──HTTPS──> Cloudflare Tunnel ──> vm-attacker:8800 (app.py, FastAPI)
                                              ├─ SSH (paramiko, user aiguard) ─> 7 máy lab: lệnh đo + terminal
                                              └─ Google Compute API (service account của VM) ─> bật/tắt VM
```

- Web chạy trên **vm-attacker** (project hết quota CPU nên không tạo được VM riêng). Vì vậy "Tắt lab" giữ lại vm-attacker; muốn tắt hẳn thì dùng `gcloud compute instances stop vm-attacker`.
- Terminal SSH vào bằng tài khoản `aiguard`, rồi tự chuyển sang tài khoản người dùng lab, nên mọi lệnh trong `docs/huong-dan-thuc-hanh-gcp.md` dùng y nguyên.
- Cắt spine = chặn VXLAN (UDP 4789) bằng iptables trên spine. SSH vẫn sống nên khôi phục được ngay.

## Thư mục

| File | Vai trò |
|---|---|
| `app.py` | Backend: đăng nhập, thu số liệu, terminal WebSocket ↔ SSH, cắt spine, bật/tắt lab |
| `index.html` | Giao diện (một file, xterm.js từ CDN) |
| `requirements.txt` | Thư viện Python đúng phiên bản đang chạy |
| `systemd/` | Unit `aiguard-console` (web) và `aiguard-cloudflared` (tunnel) |
| `tests/e2e_test.py` | Kiểm thử đầu-cuối qua chính web (xem dưới) |
| `Mo-SDNGuard-qua-IAP.bat` | Đường dự phòng: mở web qua IAP khi tên miền không vào được |

## Cập nhật bản đang chạy

Trên máy có `gcloud`, từ thư mục gốc repo:

```bash
gcloud compute scp lab-console/app.py lab-console/index.html vm-attacker:/tmp/ --zone asia-southeast1-a --tunnel-through-iap
gcloud compute ssh vm-attacker --zone asia-southeast1-a --tunnel-through-iap --command \
  "cd /opt/aiguard-console && sudo install -o aiguardweb -g aiguardweb -m 644 /tmp/app.py /tmp/index.html . && sudo systemctl restart aiguard-console"
```

Chỉ sửa `index.html` thì không cần `restart`: tải lại trang là thấy. Restart sẽ ngắt các terminal đang mở.

## Những thứ KHÔNG có trong repo

Bí mật chỉ nằm trên vm-attacker trong `/opt/aiguard-console/` (đã chặn trong `.gitignore`):
`password` (mật khẩu web), `session_secret` (ký cookie), `id_ed25519` (khóa SSH tới các máy lab), `.cloudflared/` (chứng chỉ tunnel), `ngrok.yml` (cũ, đã tắt).

Quyền GCP để nút Bật/Tắt lab chạy được:
- vm-attacker có scope `https://www.googleapis.com/auth/compute`.
- Service account mặc định của project có vai trò `roles/compute.instanceAdmin.v1` **chỉ trên 7 VM của lab** (gán theo từng VM, không phải cả project). Gỡ: `gcloud compute instances remove-iam-policy-binding <vm> --zone asia-southeast1-a --member serviceAccount:<sa> --role roles/compute.instanceAdmin.v1`.

## Lưu ý khi dùng

- **Mỗi lúc chỉ một người thao tác.** Chỉ chạy được **một module AI** tại một thời điểm (nó giữ cổng UDP 47000 để nhận đặc trưng từ leaf1). Bật module thứ hai sẽ lỗi `Address already in use`. Người khác cứ mở web để xem.
- Bật VM xong phải có chế độ reactive trên 2 leaf, không thì Packet-In luôn bằng 0. Nút **Bật lab** đã tự làm việc này; nếu bật VM bằng `gcloud` thì chạy thêm `lab_up.ps1`.
- **Khi thu dữ liệu bằng `run_scenario.ps1`, tắt web trước** (`sudo systemctl stop aiguard-console` trên vm-attacker, thu xong `start` lại). Cứ 2 giây web gửi 1 request HTTP từ vm-client và đọc flow trên switch, làm nền Packet-In tăng ~1–2 gói/s so với các lần thu trước.

## Kiểm thử đầu-cuối

`tests/e2e_test.py` chạy trên vm-attacker, thao tác qua chính các đường của web (terminal, nút, số liệu) theo kịch bản demo: quyền truy cập → nền → tấn công chưa có AI → bật bộ thu + module AI → tấn công 200 gói/s có AI → tự gỡ rule → tấn công yếu 50 gói/s → cắt spine → dừng tất cả. Mất ~15 phút, lab phải đang trống (không ai chạy module AI hay tấn công).

```bash
gcloud compute scp lab-console/tests/e2e_test.py vm-attacker:/tmp/ --zone asia-southeast1-a --tunnel-through-iap
gcloud compute ssh vm-attacker --zone asia-southeast1-a --tunnel-through-iap --command "sudo /opt/aiguard-console/.venv/bin/python -u /tmp/e2e_test.py"
# thêm đối số ai-only để chỉ chạy phần AI
```

Kết quả lần chạy 29/11/2026:
- Không có AI: Packet-In 101 → 441 gói/s, độ trễ RESTCONF 139 → 620 ms.
- Có AI: phát hiện sau 4 s, chặn cấp 1 sau 8 s, cấp 2 (drop) sau 30 s; Packet-In còn 3 gói/s, RESTCONF 30 ms; người dùng .11 truy cập web thành công suốt; tự gỡ rule 50 s sau khi tấn công dừng.
- Tấn công yếu 50 gói/s: các mốc như trên.
- Cắt spine1: 19/19 request thành công, chậm nhất 1,06 s.
