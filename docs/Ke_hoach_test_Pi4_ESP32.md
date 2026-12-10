# Kế hoạch Kiểm thử Thực tế Pi 4 ↔ ESP32 Simulator (Phase 1)

Tài liệu này ghi nhận các công việc cần làm tiếp theo để nghiệm thu hệ thống **ZOE EMS Phase 1** trên **Raspberry Pi 4 (`192.168.4.108`)** kết hợp **ESP32 Simulator**. Từ ngày 2026-12-07, ESP32 nhận DHCP `192.168.4.106`. Các mục cũ bên dưới ghi `192.168.4.103`.

---

## M4 ngày 2026-12-07: ems-station chia công suất nhiều tủ

Cấu hình bench gồm tủ 1 là Pi + ESP thật (BMS giới hạn 30 kW), tủ 2 ảo (30 kW, SOC 70%) và tủ 3 ảo (20 kW, SOC 25%). Station chạy trên Windows, nối MQTT TLS. Toàn bộ test đều PASS trên Pi, kể cả `tests/test_station.py`.

- **Mục tiêu +40 kW.**
  - Trước khi Enable, tủ 1 chưa sẵn sàng; tủ 2 và tủ 3 gánh hết 30 + 10 kW.
  - Sau khi người vận hành Enable, công suất chia theo SOC: tủ 1 khoảng 14,3 kW (đọc lại `p_ac=14359`), tủ 2 khoảng 22 kW, tủ 3 khoảng 3,6 kW. Tổng đúng 40 kW, không thiếu.
  - Kết thúc: station trả lease, PCS dừng, không FAULT.
- **Cloud lấy lease REMOTE giữa chừng.**
  - Lần chạy đầu tìm ra lỗi: station có thể vô tình giành lại lease ở lần gia hạn. Đã sửa: Core từ chối gia hạn bằng token cũ, và status có thêm `lease_id`.
  - Chạy lại: station báo "lease REMOTE đang thuộc nguồn khác: không cướp" và không gửi lệnh trong suốt thời gian cloud giữ lease.
  - Cloud trả lease thì station nhận lại lease trống và chờ người vận hành Enable lại.
- **Kill station (taskkill /F) lúc 14:15:49.** PCS dừng lúc 14:15:52 do `manual_setpoint_expired`, đúng TTL 3 s, không FAULT.

## M3 ngày 2026-12-07: zoe-ems-cloud + MQTT

Đã deploy Mosquitto và `zoe-ems-cloud` lên Pi; toàn bộ test PASS, kể cả `tests/test_cloud.py`. Chạy giả lập EMS Cloud trên Windows qua MQTT TLS 8883, ghim chứng chỉ của Pi:

- Lệnh `status` qua cloud: trả kết quả sau 16 ms.
- Ở MAINTENANCE, cloud xin lease REMOTE: bị từ chối, `source forbidden in current mode`.
- Người vận hành chuyển sang REMOTE, cloud xin lease thành công:
  - trước khi Enable, SET_P bị từ chối;
  - người vận hành Enable xong thì SET_P +10 kW chạy, PCS đọc lại `p_ac=10000`, thời gian khứ hồi 15–62 ms;
  - audit ghi `origin: cloud`.
- Dừng `zoe-ems-cloud` lúc 13:55:13, lúc đó lệnh SET_P cuối còn hiệu lực. PCS dừng lúc 13:55:16.61 vì `manual_setpoint_expired`, đúng TTL 5 s, không FAULT. Cloud thấy `status offline` nhờ MQTT will.
- **Lỗi tìm thấy và đã sửa:** handler nhận lệnh chạy ngay trong vòng đọc MQTT nên bị kẹt khi gửi phản hồi QoS 1. Hậu quả là adapter phải kết nối lại liên tục và phản hồi bị mất. Đã chuyển handler sang task riêng và thêm test hồi quy.

## M2 ngày 2026-12-07: Web HTTPS + đăng nhập

Đã deploy lên Pi. Chứng chỉ tự ký có fingerprint SHA-256 `F1:63:BE:47:…:9E:5E:E6:5F`. Toàn bộ test đều PASS, kể cả `TlsTests` chạy trên Pi. Chạy thử qua `https://192.168.4.108:8443` từ máy Windows:

- Đọc trạng thái khi chưa đăng nhập: bị từ chối, 401. STOP khi chưa đăng nhập: chạy được, 200.
- Đăng nhập alice, bob và admin: đều 200, cookie có `Secure` và `HttpOnly`.
- alice soạn v4 đổi ngưỡng cắt đỉnh từ 60 sang 55 kW. alice tự duyệt thì bị chặn (luật 4 mắt). bob duyệt và áp dụng được. Core khởi động lại, báo `applied 4`.
- alice soạn v5 đổi `safety.yaml`. bob duyệt thì bị chặn (khóa bảo vệ). admin từ chối được.
- Audit ghi lệnh đổi chế độ kèm `user: alice`. Sau khi đăng xuất, đọc trạng thái bị từ chối (401).
- Khôi phục bench: quay về v3 qua Web, thành bản v6. Ngưỡng về lại 60 kW, MAINTENANCE, không có FAULT.

## M1 ngày 2026-12-07: configver + configapi

Bộ test có **50 bài**. Trên Windows, 7 bài bỏ qua (cần cổng serial ảo hoặc root). Trên Pi tất cả chạy, gồm cả bài apply thật bằng root.

| Bài thử trên Pi (CLI) | Kết quả |
| --- | --- |
| Lần boot đầu nhập `/etc` thành v1 | PASS: `config_imported`, `applied: 1` |
| Tạo admin bằng root, admin tạo `alice` và `bob` (engineer) | PASS |
| alice tạo draft v2: `strategy.peak_target_w` 60000 → 50000 | PASS: draft chứa đúng diff |
| alice tự duyệt v2 | PASS: bị chặn bởi luật bốn mắt |
| bob duyệt và áp dụng v2 | PASS: `config-apply.path` cài file, Core restart vào MAINTENANCE, `applied: 2`, ngưỡng 50 kW, có `*.yaml.prev` |
| Rollback v1 thành v3 (bob tạo, alice duyệt và áp dụng) | PASS: ngưỡng về 60 kW. Lịch sử: v3 applied, v2 và v1 superseded |

Tài khoản thử trên bench: `admin`, `alice`, `bob` (mật khẩu dạng `<tên>-pass`). **Đổi mật khẩu hoặc vô hiệu hóa trước khi cho người khác dùng.**

---

## Lượt 2 ngày 2026-12-07: sau rà soát toàn dự án

Thay đổi được mô tả ở `docs/Ghi_nhan_thay_doi_kien_truc_Phase1.md` mục 4. Cách triển khai:
- Deploy bằng `scripts/deploy_pi4.sh --bench-config`.
- ESP được nạp lại firmware: giới hạn BMS giảm theo SOC.
- Bật memory cgroup và reboot Pi. `cmdline.txt` cũ lưu ở `/boot/firmware/cmdline.txt.bak-20261207`.

Bộ test: **38 chạy** trên Windows (1 bỏ qua, PTY) và trên Pi.

### Kết quả trên phần cứng

| Bài thử | Kết quả | Bằng chứng |
| --- | --- | --- |
| Sạc −30 kW từ SOC 80% tới đầy | PASS | Từ 85%, L3 kẹp theo `BMS_CHARGE_LIMIT` (−29,2 → −26 kW). Từ 87%, L4 giảm mềm. Dừng 0 W tại 89,5%, PCS vẫn chạy, **không FAULT**. |
| Gia hạn lease khi đang chạy | PASS | `renewed: true`, `started` vẫn true, không có lệnh STOP. |
| Giữ lệnh (gửi lại SET_P mỗi 2 s, 70 s) | PASS | Không hết TTL, không thêm dòng `manual_request`. |
| AUTO có nạp lại | PASS | Tải 40 kW (ngưỡng 60 kW, băng trễ 5 kW): nạp −10 kW. Tải 80 kW: ramp sang xả +20 kW. |
| SOC nhảy 40% → 10% khi đang xả 30 kW | PASS | Derate về 0 W, audit `derate` với lý do `SOC_MIN`, **không FAULT**. |
| BMS cấm xả khi đang xả (`bms 1`) | PASS | ESP về 0 W sau 235 ms, derate với lý do `BMS_DISCHARGE_FORBIDDEN`, PCS vẫn chạy. |
| SOC 14% khi đang xả (`soc 14`) | PASS | ESP về 0 W sau 125 ms, derate với lý do `SOC_MIN`. |
| DI cháy / sai dấu đồng hồ / đồng hồ đứng số / N-mag | PASS | FAULT sau 171 / 391 / 1188 / 109 ms. PCS dừng sau 234 / 438 / 1250 / 156 ms. |
| Mất ACK SET_P (`drop_ack 2`) | PASS | `PCS_COMMAND_UNKNOWN` sau 860 ms, PCS dừng sau 922 ms, không gửi lại lệnh. |
| L1: treo Core + Guard | PASS | ESP tự dừng sau 1157 ms. |
| L2 + watchdog: treo Core | PASS | Guard kéo DO3 LOW sau 641 ms. systemd restart Core sau 6,0 s (SIGABRT). Core lên lại ở MAINTENANCE. |
| Kết nối Modbus lâu dài | PASS | Lỗi đọc trong 2 phút: trước khoảng 7–9 lần mỗi thiết bị, sau 2 lần (cả ba thiết bị cùng lúc, do Wi-Fi). |
| KEEPALIVE mất | PASS | Hai lần `KEEPALIVE_LOST` trong lúc chạy, không FAULT. Trước khi sửa, mỗi lần là một FAULT `PCS_COMMAND_UNKNOWN`. |
| Memory cgroup | PASS | `memory.max` 200 MiB, `memory.high` 160 MiB. Core 16–17 MiB. Ô RAM trên Web có số. |
| Audit retention | PASS | Lần dọn đầu sau 60 s: 1.342 dòng. Database 0,37 MiB (trước đó WAL khoảng 7 MB). |
| Preflight | PASS | Tất cả mục OK, và bắt được một FAULT đang chốt. |
| Tự khởi động sau reboot | PASS sau khi sửa | Trước đó Core/Guard ở trạng thái `disabled`. Nay đã bật, boot vào MAINTENANCE. |

### Ghi chú mạng bench
- Cả Pi lẫn ESP đều nối qua Wi-Fi (tín hiệu Pi −59 dBm, power save tắt ở cả hai). Ping Pi → ESP trung bình 16 ms, tối đa 206 ms, và thỉnh thoảng mất sóng quá 0,9 s. Đã gặp một lần `PCS_DATA_INVALID` khi đang chạy.
- `safety.bench.yaml` vì vậy đặt `device_age_s: 1.5`, cùng với `tolerate_poll_errors`. Bản production giữ 0,9 s.
- **Khuyến nghị:** cắm Ethernet cho Pi để chỉ còn một chặng vô tuyến, và đặt DHCP reservation cho ESP.

### Còn lại
- Mentor xác nhận câu hỏi 4–7 trong `Ghi_nhan_thay_doi_kien_truc_Phase1.md`.
- DHCP reservation cho ESP32 và cắm Ethernet cho Pi (làm trên router).
- Thử cắt điện có kiểm soát để kiểm tra replay outbox và tự khởi động.

---

## Lượt thử ngày 2026-12-07: SOC động, Web theo khối kiến trúc, lịch AUTO

### Khởi động bench

| Bước | Kết quả | Ghi chú |
| --- | --- | --- |
| Pi ↔ ESP sau khi cấp điện | PASS sau khi sửa | ESP đổi IP từ `.103` sang **`.106`**. Pi ping và Modbus TCP 502 tới ESP đạt. `/etc/zoe-ems/site.yaml` được sao lưu rồi đổi ba host sang `.106`. Core/Guard lúc đầu inactive. |
| RS485 ADW300 `/dev/ttyAMA0` | PASS sau khi cắm lại | Lần đầu không có channel meter dù UART cấu hình đúng và Core giữ cổng. Sau khi cắm lại module RS485 (đèn nháy), `meter.*` GOOD, tuổi khoảng 300 ms. |
| FAULT chốt từ lượt trước | Đã reset | `PCS_DATA_INVALID` được nạp lại từ `state.db` lúc boot, reset sau khi kênh GOOD. |

**Việc cần làm:** đặt DHCP reservation cho ESP32 trên router để IP không đổi sau mỗi lần cấp điện.

### Thay đổi đã triển khai

- **Firmware ESP32 và `scripts/bench_sim.py`:** SOC tích phân theo công suất PCS, dung lượng ảo 2.000 Wh (khoảng 0,42%/s ở 30 kW). V cell đổi theo SOC. BMS cấm sạc khi SOC 100% và cấm xả khi SOC 0%. Thêm lệnh Serial `soc <%>` và `capacity <Wh>`. Ở SOC 50%, thanh ghi trùng fixture cũ. Đã nạp qua COM15.
- **Core:** status có thêm `strategy` (luật, mục tiêu, sau ramp, nguồn lịch), `decision` (yêu cầu, duyệt, lý do kẹp), `config` (hash YAML), `poll_errors`. Lệnh `events` trả nhật ký và lịch, có cắt cho vừa `FRAME_LIMIT` 4.096 byte. Lệnh `schedule` đổi lịch AUTO trong RAM khi chưa Enable. Thêm `WatchdogSec=5` cho Core.
- **Cấu hình bench trên Pi:** `site.yaml` lấy từ `config/site.bench.yaml` (ramp 5.000 W/chu kỳ, ngưỡng cắt đỉnh 60.000 W). `safety.yaml` lấy từ `config/safety.bench.yaml`, giống hệt bản gốc cộng `tolerate_poll_errors: true`. Bản cũ lưu ở `*.bak-<giờ>`. Hash: site `a62ff29588a3`, safety `1e4c818f3e0d` (trước khi bật tolerate).
- **Web:** dải Strategy L4 → Safety L3 → Arbiter → Guard L2, thanh SOC có vạch 15/90%, panel lịch AUTO, nhật ký đặt cuối trang, bộ đếm lỗi đọc.

Bộ test: Windows **29 chạy, 28 đạt, 1 bỏ qua** (PTY). Pi **29/29 đạt** gồm PTY thật. Một lượt trên Windows có 1 lỗi ngẫu nhiên `WinError 10053` ở test Web, chạy lại thì đạt.

### Kết quả trên phần cứng

| Bài thử | Kết quả | Bằng chứng |
| --- | --- | --- |
| SOC giảm khi xả LOCAL +30 kW, 20 s | PASS | SOC 46,6 → 39,5%. P_GRID 80 → 50 kW. Không FAULT. |
| SOC tăng khi sạc LOCAL −30 kW, 16 s | PASS | SOC 38,1 → 40,7%. P_GRID 110 kW. |
| Ramp 5 kW/chu kỳ | PASS | G4 tăng dần 5k → 10k → … → 30k, mỗi SET_P `CONFIRMED`, G2=G4=P_AC. Đổi chiều từ +30 về −30 kW qua các bước trung gian. |
| Safety kẹp và báo lý do | PASS | Yêu cầu +50 kW, khi ramp lên 35 kW thì duyệt 30 kW, `clamp_reason=BMS_DISCHARGE_LIMIT`. |
| AUTO cắt đỉnh | PASS | Tải 80 kW, ngưỡng 60 kW. Strategy `peak_shaving`, mục tiêu 20 kW, G4=20 kW, P_GRID giữ 60 kW. |
| Lịch AUTO từ Web | PASS | Khung 10:13–10:48, −15 kW. Strategy `schedule`, `schedule_source=runtime`. G4 −10k → −15k. SOC 37,1 → 38,6%. |
| Đổi lịch khi đang Enable | PASS | Bị từ chối: `schedule change requires a stopped, non-enabled system`. |
| STOP | PASS | G4 về 0, không FAULT. |
| `WatchdogSec` | PASS | Xem bài L2 + watchdog bên dưới. |
| SOC vượt `min_soc` khi đang xả | PASS | Xem bài `soc 14` bên dưới. |

### Chạy lại các bài bảo vệ với `tolerate_poll_errors: true`

Mỗi bài: Reset FAULT, LOCAL, lease, Enable, xả +10.000 W và đợi ESP báo `pcs_status=1`, `g4=10000`. Sau đó tiêm lỗi qua Serial COM15. Thời gian tính từ lúc gửi lệnh Serial tới khi Web báo FAULT và tới khi ESP `status` báo `pcs_status=0`, nên đã gồm độ trễ của vòng đo. Sau mỗi bài, trả cờ ESP về mặc định (`di 0`, `sign 1`, `freeze 0`, `bms 3`, `drop_ack none`, `nmag 1`, `soc 50`, `load 80000`), STOP và Reset FAULT.

| Bài thử | Kết quả | FAULT | Web thấy FAULT | ESP PCS STOP | Lượt 2026-12-04 |
| --- | --- | --- | --- | --- | --- |
| `di 1` | PASS | `DI_FIRE` | 172 ms | 219 ms | 234 ms |
| `sign 0` | PASS | `METERSIGN` | 156 ms | 281 ms | 140 ms |
| `freeze 1` | PASS | `METER_DATA_INVALID` | 1.078 ms | 1.141 ms | 1.141 ms |
| `bms 1` khi đang xả | PASS | `APPLIED_POWER_OUTSIDE_ENVELOPE` | 235 ms | 297 ms | 234 ms |
| `drop_ack 2` rồi gửi SET_P 15 kW | PASS | `PCS_COMMAND_UNKNOWN` | 937 ms | 1.000 ms | 860 ms |
| `nmag -1` | PASS | `N_MAG_SIGN` | 94 ms | 141 ms | chưa có |
| `soc 14` khi đang xả (min_soc 15%) | PASS | `APPLIED_POWER_OUTSIDE_ENVELOPE` | 141 ms | 203 ms | chưa có |

Với `drop_ack 2`, audit ghi SET_P `UNKNOWN` rồi STOP `CONFIRMED`, không có lần gửi lại SET_P. Bộ đếm lỗi đọc đứng yên ở PCS 22 · BMS 24 · DI 22 · Meter 0 trong suốt các bài (số cộng dồn từ lúc Core khởi động). Thời gian chốt lỗi tương đương lượt 2026-12-04, nên `tolerate_poll_errors` không làm chậm các bảo vệ dựa trên nội dung dữ liệu. Riêng `freeze` chậm khoảng 1 s là đúng thiết kế, vì `meter_age_s = 1 s`.

### L1, L2 và systemd watchdog

Treo tiến trình bằng `kill -STOP` qua SSH. Thời gian gồm cả lệnh SSH.

| Bài thử | Kết quả | Bằng chứng |
| --- | --- | --- |
| L1: treo cả Core và Guard khi đang xả | PASS | DO3 giữ HIGH, ESP tự dừng PCS sau 1.234 ms (L1 1.200 ms). Sau `kill -CONT`, Core chốt `PCS_DATA_INVALID` vì dữ liệu đã cũ, và đã reset. |
| L2: chỉ treo Core khi đang xả | PASS | Guard kéo DO3 LOW, ESP báo PCS STOP sau 625 ms (Guard timeout 0,5 s). |
| systemd watchdog | PASS | Journal: `Killing process ... with signal SIGABRT`, `Failed with result 'watchdog'`, rồi `Started` sau 2 s. PID đổi, `NRestarts` 0 → 1. Tổng thời gian từ lúc treo tới khi có PID mới là 6,0 s. Core boot vào MAINTENANCE, chưa Enable, không FAULT, DO3 LOW. |

### Lỗi đọc Modbus qua Wi-Fi

Với `safety.yaml` gốc, bench chốt FAULT sau khoảng 9–10 giây, kể cả khi đứng yên (`BMS_DATA_INVALID`, rồi `DI_DATA_INVALID`). Mọi SET_P vẫn `CONFIRMED`. Power save Wi-Fi đã OFF ở cả Pi (`iw ... get power_save: off`) và ESP (`WiFi.setSleep(false)`). `eth0` của Pi không cắm dây.

| Phép đo từ Pi | Kết quả |
| --- | --- |
| Ping 20 gói | 20/20, avg 13 ms, max 46 ms |
| Modbus TCP FC03 300 lượt, kết nối giữ nguyên | 0 mất. p50 17 ms, p90 35 ms, **p99 khoảng 304 ms**, max 331 ms. 3 lượt vượt 250 ms. |

Khoảng 1% lượt đọc vượt `io_timeout_s = 0,25 s`. Core đọc khoảng 20 lượt/s, nên vài giây lại có một lượt timeout. Mặc định, mỗi lượt timeout chốt FAULT ngay. Sau khi bật `tolerate_poll_errors: true` (chỉ cho bench), gần 1 phút chạy xả, sạc rồi AUTO không có FAULT. Bộ đếm lỗi đọc là PCS 1 · BMS 3 · DI 3 · Meter 0. Thiết bị im lặng quá `device_age_s = 0,9 s` vẫn chốt FAULT, và dữ liệu sai định dạng vẫn chốt FAULT ngay (có unit test cho cả hai). Câu hỏi bật tùy chọn này trên thiết bị thật đã ghi vào mục 3 của [Ghi_nhan_thay_doi_kien_truc_Phase1.md](Ghi_nhan_thay_doi_kien_truc_Phase1.md).

Driver Modbus TCP mở kết nối mới cho mỗi lần đọc. Giữ kết nối lâu dài có thể giảm số lần trễ vọt. Đây là việc có thể làm sau.

### Trạng thái khi kết thúc

Core, Guard và Web active. Core vừa được watchdog khởi động lại nên đang ở MAINTENANCE, PCS STOP, DO3 LOW, FAULT rỗng, lịch tạm trống (lịch theo `site.yaml`). ESP về cờ mặc định, `bypass=0`, `load=80000`, SOC 50%, dung lượng 2.000 Wh.

### Còn lại

- [ ] DHCP reservation cho ESP32.
- [x] Treo Core có chủ đích để đo DO3 (Guard) và thời gian systemd watchdog restart.
- [x] SOC vượt `min_soc` khi đang xả, trên phần cứng. Chiều sạc vượt `max_soc` mới có unit test.
- [x] Chạy lại các bài bảo vệ của lượt 2026-12-04 với `tolerate_poll_errors: true`.
- [ ] Đo `memory.peak`, nhiệt độ và `missed_cycles` khi chạy dài.
- [ ] Đo cạnh DO3 bằng oscilloscope. Các số trên là thời gian quan sát qua Web, Serial và SSH.

---

## Nghiệm thu lại sau khi đấu DO3 ngày 2026-12-04

ESP32 dùng DO3 vật lý với `bypass=0`. COM15 mở ở 115200 baud với DTR và RTS đều `False`. G2, G4 và P_AC được đọc qua Modbus TCP. P_GRID được đọc qua ADW300 trên RS485 thật. Các phép thử công suất và bảo vệ bắt đầu khi PCS đã được xác nhận Running.

| Bài thử | Kết quả | Bằng chứng |
| --- | --- | --- |
| START khi Guard Disarmed | PASS | ESP32 trả Modbus exception `90 03`, DO3 LOW, PCS STOP. |
| Reset FAULT, LOCAL, cấp lease, Enable | PASS | ESP32 báo DO3 HIGH, PCS Running, quan sát sau khoảng 156 ms từ khi Core chấp nhận Enable. |
| STOP Web đang xả +10 kW | PASS | DO3 LOW, PCS STOP, quan sát sau khoảng 187 ms ở lượt gọi endpoint. Bấm nút STOP trực tiếp trên trình duyệt ở lượt riêng cũng được Core xác nhận và PCS về Stopped. |
| Dừng Guard khi đang xả +10 kW | PASS | DO3 LOW, PCS STOP. Quan sát khoảng 625 ms tính cả lệnh systemd. Guard/Core đã được khởi động lại, Web vẫn active. |
| LOCAL xả +10.000 W | PASS | G2=G4=P_AC=10.000 W, P_GRID=70.000 W. |
| LOCAL sạc −10.000 W | PASS | G2=G4=P_AC=−10.000 W, P_GRID=90.000 W. |
| LOCAL 0 W | PASS | G2=G4=P_AC=0 W, P_GRID=80.000 W. |
| AUTO bám tải | PASS | Tải 15.000/22.000 W tương ứng xả 5.000/12.000 W, P_GRID giữ ở 10.000 W trong cả hai điểm ổn định. |
| AUTO khi tải tụt gây phát ngược | PASS | Hạ tải từ 22.000 xuống 9.000 W khi PCS đang xả 12.000 W. Core chốt BACKFLOW và dừng, quan sát khoảng 329 ms. |
| `bms 1` khi đang xả +10.000 W | PASS | Chốt APPLIED_POWER_OUTSIDE_ENVELOPE và dừng, khoảng 234 ms. |
| `drop_ack 2` cho SET_P khi đang chạy | PASS | Core chốt PCS_COMMAND_UNKNOWN, sau đó đối chiếu lại STOP. Quan sát khoảng 860 ms tính cả chờ lượt điều độ. |
| L1 khi Core ngừng KEEPALIVE | PASS | PCS tự dừng trong khi DO3 vẫn HIGH và bypass=0. Quan sát sau khoảng 953 ms kể từ khi tạm treo hai tiến trình, tương ứng khoảng 53 ms sau thời điểm hết hạn ước tính từ bộ đếm còn lại. |
| `freeze 1` | PASS | METER_DATA_INVALID và STOP, khoảng 1.141 ms. |
| `sign 0` | PASS | METERSIGN và STOP, khoảng 140 ms. |
| `di 1` | PASS | DI_FIRE và STOP, khoảng 234 ms. |
| Reset FAULT và dọn bench | PASS | Khôi phục cờ rồi reset sau từng bài. Kết thúc ở MAINTENANCE, PCS STOP, lease trống, FAULT rỗng, 25/25 kênh GOOD và cả ba dịch vụ active. |

Phép L1 tạm treo Core và Guard trong cùng một phiên có tự phục hồi để Guard không kéo DO3 xuống trước khi hết hạn. Bộ đếm L1 1.200 ms bắt đầu từ heartbeat hợp lệ cuối, nên thời gian tính từ lúc treo tiến trình ngắn hơn 1.200 ms. Các thời gian trên là thời gian quan sát qua Web/Serial, chưa phải phép đo oscilloscope trên cạnh GPIO.

Cấu hình ESP lúc bàn giao gồm `bypass=0`, `freeze=0`, `sign=1`, `di=0`, `bms=3`, `drop_ack=none` và `load=80000`.

## Lượt nghiệm thu trước khi sửa đường DO3 ngày 2026-12-04

Bench dùng PL011 `/dev/ttyAMA0` trên Pi (BCM14 TX, BCM15 RX) qua transceiver RS485 tự đổi chiều, `9600 8E1` và Unit 1. ESP32 dùng GPIO25 (UART2 RX qua cầu phân áp), GPIO26 (TX), GPIO4 (/RE), GPIO5 (DE), GPIO27 (DO3). DO3 từ Pi là BCM17 tại **J8 chân 11** và cần GND chung. Xem [hợp đồng ESP](ESP_SIMULATOR_CONTRACT.md).

### Wi-Fi Pi → ESP32

| Phép đo | Trước, power save ON | Sau, power save OFF |
| --- | --- | --- |
| Ping 25 gói, min/avg/max | 25/25, 3,351 / 19,145 / 87,440 ms | 25/25, 3,248 / 14,165 / 154,833 ms |
| Modbus TCP FC03 90 lượt, median/p95/max | 90/90, 42,36 / 70,39 / 90,08 ms | 90/90, 38,97 / 69,14 / 88,70 ms |

Đo TCP bao gồm kết nối và phản hồi FC03. Pi đã áp dụng `/usr/sbin/iw dev wlan0 set power_save off`. File `/etc/NetworkManager/conf.d/90-zoe-bench-wifi-powersave.conf` dùng `match-device=interface-name:wlan0` và `wifi.powersave=2`. NetworkManager đã nạp lại cấu hình, profile MEDUSA dùng giá trị `default`. Chưa reboot Pi để xác nhận lại. Giữ nguyên `io_timeout_s=0.25` và các ngưỡng Safety.

Lần `PCS_DATA_INVALID` gần nhất tìm thấy trong SQLite audit lúc **16:22:34 ngày 2026-12-03 (UTC+7)**. Trong lượt thử START hiện tại, audit ghi `PCS_COMMAND_UNKNOWN` với `invalid FC16 acknowledgment`.

### Kịch bản phần cứng

| Kịch bản | Kết quả | Bằng chứng |
| --- | --- | --- |
| RS485 qua `/dev/ttyAMA0` | PASS | Kênh ADW300 GOOD, P_GRID 80.000 W và SAMPLE_SEQ tăng. |
| START khi DO3 LOW | PASS | Exception Modbus `90 03`, PCS giữ STOP. |
| Enable đưa DO3 lên HIGH tại ESP32 | FAIL | START bị từ chối. Khi tạm dừng Core/Guard để đo riêng, `pinctrl get 17` báo BCM17 HIGH nhưng ESP32 luôn đọc GPIO27 LOW trong hơn 4 giây. Chưa đo điện áp trên dây. |
| STOP Web hoặc dừng Guard khi PCS chạy | CHƯA CHẠY | Điều kiện PCS running chưa đạt. STOP Web khi PCS đứng yên được ACK và đối chiếu. |
| LOCAL +10.000/−10.000 W | CHƯA CHẠY | START bị chặn trước bước gửi công suất. |
| AUTO bám tải và chống phát ngược | CHƯA CHẠY | START bị chặn trước khi điều độ. |
| `freeze 1` | PASS khi STOP | `METER_DATA_INVALID`, quan sát khoảng 1.047 ms. |
| `sign 0` | PASS khi STOP | `METERSIGN`, khoảng 203 ms. |
| `di 1` | PASS khi STOP | `DI_FIRE`, khoảng 250 ms. |
| `bms 7` | PASS khi STOP | `DEVICE_TRIP`, khoảng 125 ms. |
| `bms 1` | PASS cho dữ liệu | Core đọc `allow_discharge=false`. Chưa thử cắt công suất đang xả. |
| `drop_ack 0` | PASS khi STOP | Chốt `PCS_COMMAND_UNKNOWN`, sau đó đối chiếu lại STOP. Chưa thử mất ACK của SET_P khi đang chạy. |

Các mốc trên đo từ khi gửi lệnh tiêm lỗi qua Serial đến khi máy thử quan sát thấy chốt lỗi và STOP. Hệ thống đứng yên trong các bài thử này, nên chưa có số đo độ trễ tác động DO3 khi PCS chạy.

Kết thúc lượt thử, Core, Guard và Web đều active. Mode MAINTENANCE, lease trống, FAULT rỗng, PCS STOP, kênh GOOD. ESP giữ `bypass=0`, `freeze=0`, `sign=1`, `di=0`, `bms=3`, `drop_ack=none` và tải 80.000 W.

Bộ test workspace trên Windows chạy `pytest` với **20 đạt, 1 bỏ qua** do thiếu PTY Linux. Bản staging trên Pi chạy `unittest discover -v` với **21/21 đạt**, gồm PTY thật. Venv trên Pi hiện chưa cài pytest.

### Vận hành nhanh sau khi sửa đường DO3

1. Đối chiếu BCM17 tại J8 chân 11, GPIO27 phía ESP và GND chung. Đo điện áp tại cả hai đầu dây khi đổi mức. Giữ `bypass=0`.
2. Mở `https://192.168.4.108:8443` và đăng nhập và COM15 ở 115200. Kiểm tra Channel GOOD và Reconciled. Nếu đang có FAULT, giải nguyên nhân rồi Reset FAULT. Chọn LOCAL, cấp lease LOCAL, đợi Reconciled rồi Enable.
3. Xác nhận DO3 HIGH và PCS Running. Gửi +10.000 và −10.000 W. Với tải 80.000 W, đối chiếu G2/G4/P_AC theo điểm đặt và P_GRID lần lượt 70.000/90.000 W. Bấm STOP và xác nhận DO3 LOW, PCS Stopped.
4. Chọn AUTO, đặt tải qua Serial và Enable. Đo bám tải và thử chống phát ngược. Sau mỗi bài lỗi, STOP, trả cờ ESP về mặc định, đợi GOOD và Reset FAULT. Kết thúc ở MAINTENANCE.

## 1. Trạng thái trước lượt nghiệm thu
- **Pi 4 (`192.168.4.108`):**
  - Đã đẩy mã nguồn vào `/home/ggpower/zoe-ems-phase1/` và chạy xong `scripts/install_pi4.sh`.
  - Đã cài đặt `/opt/zoe-ems/`, `/etc/zoe-ems/`, `/var/lib/zoe-ems/` và 2 unit `zoe-ems-guard.service`, `zoe-ems-core.service`.
  - Đã chạy đạt `15/15` bài `unittest` (kể cả PTY thật) và `demo_smoke` ngay trên Pi 4.
  - Đã xác nhận `/dev/gpiochip0` line `17` (`GPIO17`) khả dụng với nhóm `gpio`.
- **ESP32 (`COM15`):**
  - Đã nạp firmware từ `esp32_sim/`, kết nối Wi-Fi `MEDUSA` với IP `192.168.4.103`.
  - Đã kiểm tra `esp32_sim/tools/probe.py --ip 192.168.4.103` đạt từ cả Windows và Pi 4.
- **Lưu ý đã phát hiện:** Gói `ping` đầu tiên từ Pi 4 sang ESP32 có độ trễ `~2–3 s`, trong khi `io_timeout_s` mặc định ở `safety.yaml` là `0.25 s`. Cần kiểm tra tắt Wi-Fi power-save trên ESP32 (`WiFi.setSleep(false)`) hoặc cắm Pi 4 qua LAN nếu thấy timeout khi chạy liên tục.

---

## 2. Hai phương án chạy thử tiếp theo

### Phương án A — Test "0 dây" (Ưu tiên làm trước, an toàn tuyệt đối cho Pi 4)
Không cắm bất kỳ dây tín hiệu nào vào chân GPIO hay USB của Pi 4:
1. **Trên ESP32 (Serial `COM15`, 115200 baud):**
   - Gõ `do3_bypass 1` để ESP32 tạm bỏ qua chân `DO3` vật lý khi test Modbus TCP qua Wi-Fi.
2. **Trên Pi 4:**
   - Chạy một tiến trình giả lập `ADW300` qua cổng PTY ảo (`/dev/pts/X`) trên Pi để thay thế cho dây `USB-to-RS485`.
   - Cập nhật `/etc/zoe-ems/site.yaml`:
     - `pcs`, `bms`, `di`: `host: 192.168.4.103`, `port: 502`
     - `meter`: trỏ vào đường `/dev/pts/X` với `parity: N`
   - Khởi động `zoe-ems-guard.service` (có thể dùng `--bench-gpio` để xem log `BENCH DO3 STOP/PERMIT`, hoặc để `GPIO17` xuất không tải) và `zoe-ems-core.service`.

### Phương án B — Test phần cứng đầy đủ (Sau khi Phương án A ổn định)
1. **Đấu dây `DO3` (an toàn 3,3 V):**
   - Pi 4 pin 6 (`GND`) ↔ ESP32 `GND`.
   - Pi 4 pin 11 (`BCM GPIO17`) → qua điện trở bảo vệ nối tiếp `1 kΩ` → ESP32 `GPIO27` (có điện trở kéo xuống `10 kΩ` về `GND` phía ESP32).
   - **Không nối chung chân `5V` hay `3.3V` giữa Pi 4 và ESP32.**
   - Trên ESP32 tắt bypass: `do3_bypass 0`.
2. **Đấu RS485 (ADW300):**
   - Bench hiện tại dùng `/dev/ttyAMA0` và transceiver tự đổi chiều.
   - Nếu dùng USB-to-RS485 thay thế, điền `/dev/serial/by-id/...` vào `meter.port`. Cả hai cách dùng `9600 8E1`, Unit 1.

---

## 3. Danh sách kịch bản cần đo & nghiệm thu trên Pi 4 + ESP32
- [ ] **Kẹp công suất 2 chiều:** Yêu cầu `+50.000 W` và `-50.000 W` → `G2/G4` và `P_AC` xác nhận `±30.000 W`.
- [ ] **Đổi mode / thu hồi `lease`:** Xác nhận lệnh đang chờ bị hủy, `REMOTE` bị chặn khi đang ở `LOCAL` hoặc `MAINTENANCE`.
- [ ] **Bảo vệ `L3`:**
  - Gõ `di 1` trên ESP32 → đo độ trễ khóa lệnh và `STOP`.
  - Gõ `nmag -1` → xác nhận `FAULT N_MAG_SIGN` và `nmag=true`.
  - Gõ `drop_ack 2` → xác nhận `FAULT PCS_COMMAND_UNKNOWN`, không gửi lại mù quáng.
  - Thử `reset` khi chưa hết lỗi (phải từ chối) → xóa lỗi → `reset` → `enable` (2 bước tách biệt).
- [ ] **Bảo vệ `L1` trên ESP32:** Cắt `KEEPALIVE` hoặc dừng `core` trong khi vẫn đọc FC03 → xác nhận ESP32 tự dừng sau `1.200 ms`.
- [ ] **Bảo vệ `L2` (`zoe-ems-guard`):** `kill -9` tiến trình `zoe-ems-core` → xác nhận `guard` kích `DO3 STOP` (log `BENCH DO3 STOP` ở Phương án A hoặc đo mức `LOW` ở `GPIO27` ở Phương án B).
- [ ] **Tài nguyên Pi 4:** Theo dõi `memory.current`, `memory.peak`, `memory.events`, nhiệt độ CPU, `missed_cycles` và `max_cycle_lateness_ms`.

## 4. Kết quả kiểm thử tổng ngày 2026-12-07 (bản 1.20261207.145616, slot a)

| Hạng mục | Kết quả |
| --- | --- |
| 80 unit test trên Pi | OK |
| Preflight | READY (sau khi reset FAULT nhiệt còn chốt) |
| Web HTTPS | Phải đăng nhập (401 nếu chưa), cookie Secure/HttpOnly; STOP không cần đăng nhập |
| LOCAL → lease → Enable → SET_P 15 kW | ACK, đọc ngược 15 kW, CONFIRMED |
| ESP `di 1` (cháy) | FAULT `DI_FIRE`, Enable rơi ngay |
| Cloud qua MQTT TLS | status online, RTT 15 ms |
| `zoe-ems-failed@` | ghi jsonl + journal |
| Update | 2 slot, khóa 7c7c09e3d7a317b6, lịch sử có 1 lần tự rollback |
| HVAC | 25 °C / 65 %, làm mát và hút ẩm tắt, không lỗi |

Trạng thái bench sau test: MAINTENANCE, không FAULT, ESP `di 0`, `heat 0`, `humidity 65`, `hvac_fault 0`.

## Kiểm thử lại ngày 2026-12-08 (sau khi cắm lại Pi + ESP)
- ESP được cấp IP mới 192.168.4.103 (trước đó là .106). Đã sửa `config/site.bench.yaml` và deploy lại với `--bench-config` (cấu hình v8). Preflight: READY.
- Bản deploy mới có bản sửa nút "Giữ", tab Cập nhật (`zoe-ems-update-apply.path`), và bản sửa lỗi Station không trả lease khi bấm Dừng giữa chu kỳ.
- Unit test trên Pi: 85 bài OK (8 bỏ qua).
- Kịch bản tổng: 16/16 PASS (Web, Bench, LOCAL 15 kW, báo cháy, Station 40 kW, chống giành lease, Station trả lease ngay khi dừng, Cloud 10 kW, STOP).
- Tab Cập nhật trên Pi: engineer bị từ chối (409, có lý do); admin cài gói ký số vào slot trống; cài lại cùng bản bị từ chối ("not newer"); gói bị sửa payload bị từ chối ("payload hash mismatch"); quay về slot kia OK.

## Kiểm thử lại ngày 2026-12-10 (bản 1.20261210.9681, slot a)

**Sự cố trước khi test.** ESP đổi IP từ .103 sang **192.168.4.104** do DHCP cấp lại; địa chỉ .103 nay thuộc một thiết bị khác (MAC khác). Lúc đó Pi không đọc được PCS, BMS, DI và chốt FAULT `PCS_COMMAND_UNKNOWN`; chỉ công tơ RS485 vẫn đọc được.
- Đã sửa `config/site.bench.yaml`, cấu hình trên Pi lên v9.
- Nên đặt DHCP reservation cho MAC `f8:b3:b7:2a:bc:a8`.

**Deploy:** `deploy_pi4.sh --package --bench-config`.
- Gói ký bằng khóa 7c7c09e3d7a317b6, cài vào slot a, qua kiểm tra sức khỏe.
- Mã nguồn cũ trên Pi được giữ ở `~/zoe-ems-phase1.old-20261210-094144`.
- Thêm `.gitattributes` để file chạy trên Pi giữ xuống dòng LF và script `.sh` có quyền thực thi. Trên Windows, `git archive` đã đổi file sang CRLF làm Pi chạy hỏng script.

| Hạng mục | Kết quả |
| --- | --- |
| Unit test trên Pi | 85 bài OK (8 bỏ qua) |
| Preflight | READY 15/15 (sau khi reset FAULT cũ) |
| Kênh dữ liệu | PCS, BMS, DI, HVAC, công tơ đều GOOD |
| Web mới (giao diện mức 2) | Pi phục vụ `app.css`/`app.js` mới |
| Kịch bản tổng | 16/16 PASS: Web, Bench, LOCAL 15 kW, báo cháy → `DI_FIRE` + DO3 LOW, Station 40 kW (tủ thật 14,6 kW, tủ ảo 21,7 / 3,6 kW), Cloud không giành lease của Station, Station trả lease ngay, Cloud 10 kW và tự trả lease, STOP không cần đăng nhập |
| Cập nhật qua Web | Engineer bị từ chối (409). Admin cài 1.20261210.10189 vào slot b. Cài lại cùng bản bị từ chối ("not newer"). Gói bị sửa 1 byte payload bị từ chối ("payload hash mismatch"). Rollback về slot a OK. |

**Trạng thái bench sau test:**
- Pi chạy 1.20261210.9681 ở slot a; slot b là gói thử 1.20261210.10189.
- Tủ ở MAINTENANCE, không FAULT.
- ESP ở trạng thái chuẩn (`di 0`, `bms 3`).
