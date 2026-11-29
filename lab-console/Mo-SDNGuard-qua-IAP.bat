@echo off
chcp 65001 >nul
rem Đường dự phòng khi https://sdnguard.id.vn không vào được: mở web qua đường hầm IAP của Google.
rem Cần gcloud đã cài + đăng nhập. Nếu gcloud chưa có trong PATH, sửa dòng "call gcloud" thành đường dẫn đầy đủ tới gcloud.cmd.
title SDNGuard - duong ham IAP (dong cua so nay = dong web)
echo Dang mo duong ham IAP toi vm-attacker:8800 ...
echo Trinh duyet se tu mo http://localhost:8800 sau vai giay.
start "" cmd /c "timeout /t 6 >nul & start http://localhost:8800"
call gcloud compute start-iap-tunnel vm-attacker 8800 --local-host-port=localhost:8800 --zone asia-southeast1-a
pause
