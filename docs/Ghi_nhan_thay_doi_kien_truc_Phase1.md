# Ghi nhận Chốt Kiến trúc & Các Thay đổi tại Phase 1 (Demo Raspberry Pi 4)

Tài liệu này ghi nhận bản chốt kiến trúc triển khai **Phase 1 trên Raspberry Pi 4**, lấy sơ đồ gốc của mentor ([diagram_mt.jpg](file:///c:/TaiLieu/Thuc_Tap/Thang2/Tuan1/Thu5/docs/diagrams/diagram_mt.jpg)) làm chuẩn và đối chiếu với đề xuất 15 chức năng ([De_xuat_kien_truc_logic_EMS_cho_BESS.md](file:///c:/TaiLieu/Thuc_Tap/Thang2/Tuan1/Thu5/docs/De_xuat_kien_truc_logic_EMS_cho_BESS.md)) cùng mô hình OpenEMS.

---

## 1. Phạm vi triển khai Phase 1 trên Raspberry Pi 4

- **Ngôn ngữ & dịch vụ:** Dùng Python gọn nhẹ. Bản chốt ban đầu chỉ có 2 dịch vụ điều khiển:
  1. `zoe-ems-core.service` (đặt `MemoryHigh=160M`, `MemoryMax=200M`).
  2. `zoe-ems-guard.service` (tiến trình bảo vệ L2 độc lập).

  *Cập nhật 2026-12-08:* sau M1–M7, Pi chạy thêm các dịch vụ phụ. Mỗi dịch vụ là một ô trong sơ đồ hoặc một bước cần quyền root:
  - `zoe-ems-web`: HTTPS 8443, `MemoryMax=96M`.
  - `zoe-ems-cloud`: adapter MQTT.
  - `mosquitto`: broker, đóng vai EMS Cloud trên bench.
  - `zoe-ems-config-apply.path` và `zoe-ems-update-apply.path`: unit root oneshot.
  - `zoe-ems-failed@`: báo hỏng dịch vụ.

  Hai dịch vụ điều khiển vẫn chỉ là Core và Guard.
- **Thiết bị giả lập (Simulator):** Sử dụng **ESP bên ngoài** để giả lập PCS, BMS, đồng hồ ADW300 và tín hiệu DI, giao tiếp với Pi 4 qua Modbus TCP / USB-to-RS485 / dây tín hiệu DO3 thật (thay vì chạy simulator bằng phần mềm trên Pi 4).
- **Không tích hợp AI ở Phase 1:** Loại bỏ hoàn toàn AI (và bỏ cả stub AI) trong Phase 1; `Strategy L4` chỉ chạy các luật nền tảng (`manual`, `schedule`, `peak_shaving`, `ramp`). Sẽ bổ sung module AI ở các pha sau khi lõi đã ổn định.

---

## 2. Bảng đối chiếu các thay đổi so với kiến trúc gốc của Mentor (`diagram_mt.jpg`)

| Hạng mục | Kiến trúc gốc của Mentor | Bản chốt Phase 1 (Demo Pi 4) | Ghi chú / Lý do |
| :--- | :--- | :--- | :--- |
| **Cơ chế nhịp trong `core`** | Mô tả đọc định kỳ → `Mô hình thiết bị` → `L4` → `L3` → `Arbiter`. | Áp dụng **OpenEMS `Cycle 1s` + `Process Image`** (bản chụp bất biến) cho `Strategy L4`; tách **`Safety L3` chạy tức thời theo sự kiện (event-driven)** khi có DI trip, dữ liệu an toàn mới hoặc hết deadline. | Đảm bảo `L4` tính toán trên dữ liệu nhất quán trong 1 lượt, đồng thời `L3` phản ứng ngay không bị trễ theo chu kỳ 1 giây. |
| **Đường đi của lệnh** | `lệnh HMI / web` và `Strategy L4` đều đi qua `Safety L3` rồi vào `Arbiter`; riêng `ems-station` truyền `lease` vào `Arbiter`. | Giữ nguyên quy tắc mọi lệnh công suất đi qua `Safety L3` → `Arbiter`. Diễn giải rõ cạnh `4 → 2` (trong đề xuất 15 chức năng) thành: `Safety L3` chốt khóa và **đánh thức `Arbiter`** để gửi `STOP` ưu tiên; `Arbiter` kiểm tra lại lần 2 (khóa, độ mới dữ liệu, quyền, TTL) trước khi ghi. | Bảo toàn nguyên tắc **một cửa ghi duy nhất** tại `Arbiter`, tránh hai master Modbus. |
| **Cơ chế `L2` (`zoe-ems-guard`)** | Một đường `nhịp` chung từ `ems-core` sang `zoe-ems-guard`; kích `GPIO 497 pcs_stop` (trên RK3568). | Nâng cấp nhịp qua **Unix domain socket** (`/run/zoe-ems/`) theo dõi **tiến độ 3 đường**: `Cycle`, `Safety L3` và `Đầu ghi (writer)`. Dùng **`libgpiod`** trên Pi 4 (cấu hình chân GPIO qua YAML để dễ chuyển về `GPIO 497` khi lên RK3568). Giữ trạng thái DỪNG ngay từ lúc khởi động. | Tránh trường hợp `core` vẫn trả lời IPC nhưng luồng ghi PCS bị treo ngầm; dễ chuyển đổi phần cứng Pi 4 ↔ RK3568. |
| **Hành vi khi `core` khởi động lại** | Ghi `Restart · dừng -> SET_P 0`. | Khi khởi động lại, `core` vào trạng thái **khóa phát lệnh với `lease` trống**; chỉ cho chạy sau khi khôi phục `state.db`, xác nhận dữ liệu + PCS và có thao tác cho phép chạy lại. | Chặt chẽ hơn về an toàn sau sự cố hoặc khởi động lại đột ngột. |
| **Quyền & 4 chế độ vận hành** | Có `lease` từ `ems-station` và `lệnh HMI / web`. | Bổ sung **ma trận 4 chế độ** (`Tự động / Tại chỗ / Từ xa / Bảo trì`) trong `Arbiter`. Phase 1 bỏ `ems-station`, dùng nguồn giả lập để test `Từ xa` và thu hồi `lease`. | Đảm bảo tại mỗi thời điểm chỉ có 1 nguồn giữ quyền `SET_P`; chặn lệnh từ xa khi đang `Tại chỗ` hoặc `Bảo trì`. |
| **`Strategy · L4`** | `manual · schedule · peak_shaving · ramp · luật L5, RiseGuard`. | Phase 1 giữ `manual`, `schedule`, `peak_shaving`, `ramp`. Đẩy `luật L5` và `RiseGuard` sang Phase 2 (trừ phần ràng buộc bảo vệ bắt buộc do mentor chốt đưa vào `Safety L3`). | Giữ gọn lõi điều độ Phase 1 trong giới hạn tài nguyên. |
| **Lưu trữ `SQLite` & Tài nguyên** | `state.db`, `audit.db`, `MemoryMax 200M`. | Áp dụng cho **cả Pi 4 và hệ thống thực**: telemetry 1s giữ trong RAM (ring buffer); `state.db` ghi theo chuyển trạng thái (`WAL + synchronous=FULL`) kèm `event_id` đồng bộ sang `audit.db`. Đặt mốc cảnh báo `MemoryHigh=160M` để giảm tải nền trước khi chạm `200M`. | Bảo vệ thẻ nhớ SD (Pi 4) và eMMC (RK3568), tránh nghẽn I/O và mất đồng bộ giữa 2 file DB khi mất điện. |
| **Các dịch vụ & giao diện phụ** | Đủ `zoe-ems-cloud`, `zoe-ems-update` (`ed25519`), `Web/configapi` (4 mắt), `Làm mát · hút ẩm`. | *Bản chốt ban đầu:* đẩy Cloud, OTA và Web 4 mắt sang Phase 2. *Thực tế 2026-12-08:* đã làm trong Phase 1:<br>• M1: configapi 4 mắt.<br>• M2: Web HTTPS.<br>• M3: zoe-ems-cloud + MQTT.<br>• M4: ems-station.<br>• M5: HVAC.<br>• M6: update ed25519 A/B, cài được qua Web.<br>Còn lại cho Phase 2:<br>• OTA đẩy từ cloud.<br>• SCADA/FRP thật.<br>• Tủ thật. | Lõi L1–L4 đã ổn định trên bench nên làm tiếp các khối quanh lõi. Xem mục 5–13. |

---

## 3. Các điểm cần xác nhận nhanh với Mentor trước khi code
1. Trong `luật L5` và `RiseGuard`, có phần ràng buộc bảo vệ bắt buộc nào cần đưa vào `Safety L3` ngay ở Phase 1 không?
2. Xác nhận chính sách sau `Restart`: đồng ý chuyển sang **khóa phát lệnh + chờ thao tác cho chạy lại** thay vì chỉ gửi `SET_P 0`.
3. Xác nhận tạm bỏ thiết bị `Làm mát · hút ẩm` (RS485) khỏi phạm vi Simulator Phase 1.
4. **Lỗi đọc đơn lẻ trên bench Wi-Fi.** Đo trên bench, 300 lần đọc Modbus TCP từ Pi 4 sang ESP32 không mất gói nào. Trung vị 17 ms, p99 khoảng 300 ms, vượt `io_timeout_s = 0,25 s`. Mặc định, một lần đọc không có phản hồi đã chốt FAULT `*_DATA_INVALID`, nên bench dừng sau vài giây. Bench dùng `config/safety.bench.yaml` với `tolerate_poll_errors: true`. Khi đó lần đọc không có phản hồi giữ mẫu trước, và thiết bị im lặng quá `device_age_s = 0,9 s` (đồng hồ `meter_age_s = 1 s`) vẫn chốt FAULT. Dữ liệu sai định dạng vẫn chốt FAULT ngay. Đọc lại PCS sau lệnh ghi giữ nguyên kiểm tra. Cần mentor xác nhận có bật tùy chọn này trên thiết bị thật hay không. Mặc định trong `config/safety.yaml` là tắt.
5. **Chính sách derate ở L3.** Trước đây, khi giới hạn thay đổi dưới một điểm đặt đang chạy (BMS hạ giới hạn, SOC chạm ngưỡng), Core chốt FAULT ngay. Như vậy BMS thật, vốn hạ giới hạn liên tục, sẽ gây FAULT liên tục. Từ 2026-12-07, L3 kẹp ngay qua Arbiter và ghi audit `derate`. Chỉ FAULT `APPLIED_POWER_OUTSIDE_ENVELOPE` khi PCS vẫn ở ngoài miền cho phép sau `derate_grace_s = 1 s`. Cần mentor xác nhận.
6. **Lease và TTL.** Kiến trúc chỉ có `lease` và TTL, không có con số. Giá trị trước đây (lease tối đa 60 s, gia hạn thì dừng PCS) là lựa chọn tự đặt khi xây hệ thống. Bản mới:
   - lease là phiên làm việc, tối đa 3.600 s;
   - người giữ lease gia hạn mà PCS không dừng;
   - bàn giao lease cho nguồn khác vẫn dừng PCS;
   - TTL của SET_P là dead-man (tối đa 60 s), Web tự gửi lại lệnh khi tab còn mở.
7. **KEEPALIVE mất một lần không FAULT.** KEEPALIVE không đổi điểm đặt. Nếu mất liên tục, L1 trên ESP dừng PCS sau 1,2 s và L3 báo `PCS_STOPPED_UNEXPECTEDLY`.

---

## 4. Rà soát toàn dự án ngày 2026-12-07

Khung giữ nguyên: Core, Guard L2 và Web tách tiến trình; L1–L4; Arbiter là cửa ghi duy nhất; `state.db`/`audit.db`; Cycle 1 s cộng Safety theo sự kiện. Các thay đổi dưới đây chỉ nằm trong phần chi tiết mà sơ đồ không quy định.

| Hạng mục | Trước | Sau | Lý do |
| :--- | :--- | :--- | :--- |
| Lease / TTL | Lease ≤ 60 s. Gia hạn = bàn giao = dừng PCS. TTL viết cứng ≤ 60 s. | Lease ≤ 3.600 s, người giữ gia hạn không dừng. TTL lấy từ YAML, Web tự gửi lại. | Không vận hành được "sạc 1 giờ". |
| L4 theo SOC | Không có. Chạm `min_soc`/`max_soc` khi đang chạy thì FAULT. | Giảm tuyến tính trong `soc_taper_pct` (3%), về 0 W trước ngưỡng 0,5%. | "Sạc tới đầy" là thao tác bình thường, không phải sự cố. |
| Peak shaving | Chỉ xả. | Nạp lại khi tải < ngưỡng − `recharge_band_w`, có trễ. | Chạy lâu thì pin cạn. |
| L3 khi giới hạn đổi | FAULT ngay. | Derate ngay. FAULT nếu sau 1 s vẫn ngoài miền. | BMS thật hạ giới hạn liên tục. |
| Modbus TCP | Mở kết nối mới cho mỗi yêu cầu (khoảng 20 lần/s). | Một kết nối lâu dài cho mỗi thiết bị, có khóa, lỗi thì đóng và kết nối lại. | Lỗi đọc trên Wi-Fi giảm khoảng 4 lần. PCS thật thường giới hạn số kết nối. |
| KEEPALIVE timeout | FAULT `PCS_COMMAND_UNKNOWN`. | Đếm `keepalive_lost`, không FAULT. | Lệnh này không đổi trạng thái. L1 vẫn bảo vệ. |
| Dữ liệu thiếu khi nghỉ | FAULT chốt cả khi PCS dừng và chưa Enable. | Chỉ chặn Enable. FAULT khi đã Enable. | Lúc nghỉ không có gì cần bảo vệ, và Enable vẫn kiểm tra lại. |
| Audit | Không giới hạn. WAL khoảng 7 MB. | Lưu giữ 2 mức (3/90 ngày), trần số dòng, checkpoint WAL, `journal_size_limit` 4 MiB. | Thẻ SD: dung lượng và độ mòn. |
| `MemoryMax=200M` | Không có tác dụng (memory cgroup tắt). | Bật `cgroup_enable=memory`. Core khoảng 17 MiB. | Giới hạn trong sơ đồ phải thực sự áp dụng. |
| Triển khai | Chỉ có `install_pi4.sh` (cần apt). Core/Guard không tự khởi động. | `deploy_pi4.sh` (offline, có test, giữ bản cũ), `preflight_pi4.py`, tự khởi động lúc boot (vào MAINTENANCE). | Mất điện thì hệ thống tự lên lại ở trạng thái khóa. |
| Lịch và đồng hồ | Pi không có RTC, boot offline thì giờ sai. | Chưa đồng bộ NTP thì bỏ qua lịch, chỉ cắt đỉnh. | Tránh chạy sai khung giờ. |
| Simulator BMS | Giới hạn cố định 30 kW. | Giảm theo SOC (sạc từ 85%, xả dưới 20%). | Demo thấy L3 kẹp theo BMS. |
| Tham số | Không rõ nguồn gốc. | Gắn nhãn `[ARCH]` / `[DESIGN]` / `[DEVICE]` trong `safety.yaml`. | Cho mentor biết số nào cần chốt bằng datasheet. |

---

## 5. M1: `config · configver` và `API · configapi` (2026-12-07)

| Khối trong sơ đồ | Mô phỏng trên Pi |
| :--- | :--- |
| `configver`: safety.yaml, site.yaml, phiên bản, rollback | `zoe_ems/core/configver.py`, `config.db`. Phiên bản nhận diện bằng hash file. Rollback là một draft mới. |
| `configapi`: bốn mắt, khóa bảo vệ, draft/approved, users | `zoe_ems/core/configapi.py`. Có 4 vai trò; mật khẩu băm scrypt; phiên 8 giờ; khóa đăng nhập sau 5 lần sai; audit mọi thao tác. |
| systemd `config-apply.path` | `zoe-ems-config-apply.path` + `.service` (root). Core không ghi được `/etc` (`ProtectSystem=strict`), nên bước cài file tách sang unit riêng. |

**Đề xuất bổ sung cho sơ đồ:**
1. *Khóa bảo vệ* được hiểu là: thay đổi `safety.yaml` cần admin duyệt.
2. Chỉ áp dụng cấu hình khi PCS dừng và chưa Enable.
3. Áp dụng xong thì Core restart vào trạng thái khóa.
4. Phiên bản đang chạy được xác định bằng hash, nên phát hiện được việc sửa tay file.

Cần mentor xác nhận cách hiểu "khóa bảo vệ" này.


## 6. M2: Web operator HTTPS + đăng nhập (2026-12-07)

- Khối "Web operator" của sơ đồ đã có HTTPS, tại cổng 8443 với chứng chỉ tự ký. Người dùng đăng nhập bằng tài khoản configapi.
- Web không tự quyết quyền hạn. Web gắn token phiên vào lệnh, và Core kiểm tra vai trò rồi ghi tên người dùng vào audit.
- **Đề xuất bổ sung cho kiến trúc mentor:**
  - STOP luôn dùng được mà không cần đăng nhập, theo nguyên tắc fail-safe.
  - Phiên chỉ lưu trong RAM của Core, nên Core khởi động lại thì phải đăng nhập lại.
- **Cần mentor xác nhận:**
  - Có cần chứng chỉ do CA nội bộ cấp thay cho chứng chỉ tự ký không?
  - Viewer có được bấm STOP không? Hiện tại STOP mở cho mọi người.
  - Phiên có cần giữ qua lần Core khởi động lại không?

## 7. M3: `zoe-ems-cloud` và EMS Cloud qua MQTT (2026-12-07)

- `zoe-ems-cloud` chạy thành **tiến trình riêng**, đúng như ô của nó trong sơ đồ. Adapter chỉ đi vào Core qua LocalApi với `origin=cloud`, nên vẫn giữ nguyên "một cửa ghi": lệnh cloud đi qua Safety rồi Arbiter.
- Trên bench, broker Mosquitto chạy trên Pi để đóng vai EMS Cloud. Broker có TLS 8883, user và ACL riêng.
- "Giao thức ZOE" hiện là **bản tạm v1 do mình đặt**: topic `zoe/<site>/{status, telemetry, event, cmd, reply}`. Xem README.
- **Đề xuất bổ sung cho kiến trúc mentor:**
  - **Local-first:**
    - cloud chỉ dùng được nguồn REMOTE;
    - cloud không đổi được chế độ, không Enable hay Reset được;
    - chỉ người vận hành tại trạm mới chuyển được sang REMOTE.
  - **An toàn khi mất cloud:** setpoint REMOTE hết TTL thì PCS tự dừng. Đã đo: dừng đúng 5 s sau lệnh cuối.
  - **Chống lặp và lệnh cũ:** mỗi lệnh có `id` để chống chạy lặp, có `ts` để chặn lệnh cũ.
  - **Event có `id`:** cloud dùng để loại bản trùng khi adapter gửi lại sau mất kết nối.
- **Hạn chế:** event chưa gửi được chỉ còn trong bộ đệm gần nhất của Core. Nếu mất kết nối lâu, phần cũ hơn chỉ còn trong `audit.db`, chưa gửi bù lên cloud.
- **Cần mentor cung cấp hoặc xác nhận:**
  - Tài liệu giao thức ZOE: topic, định dạng, QoS.
  - Broker thật: địa chỉ, cách xác thực, có dùng chứng chỉ client không.
  - Cloud có được Enable từ xa không? Hiện tại là không.
  - Có cần gửi bù toàn bộ audit sau khi mất mạng lâu không?

## 8. M4: `ems-station`, chia công suất nhiều tủ qua lease (2026-12-07)

- `ems-station` đứng ngoài gateway. Với mỗi tủ, station là một master REMOTE: đi qua `zoe-ems-cloud` với `origin=station`, rồi qua Safety và Arbiter của tủ đó.
- Station chia công suất theo SOC và giới hạn BMS, kẹp từng tủ rồi chia lại phần dư (water-filling). Trên bench có một tủ thật và hai tủ ảo.
- **Đề xuất bổ sung cho kiến trúc mentor:**
  - **Không giành lease:**
    - gia hạn bằng token cũ thì bị từ chối;
    - status công bố `lease_id` (hash) để mỗi master biết lease có phải của mình không;
    - chỉ một lệnh grant rõ ràng mới chuyển quyền (handover, PCS dừng).
  - **Mỗi tủ tự bảo vệ:** station chết thì mỗi tủ dừng sau một TTL. Station không thể Enable; người vận hành tại trạm quyết định.
- **Cần mentor xác nhận:**
  - ems-station có chạy trên một máy riêng của trạm không?
  - Có bao nhiêu tủ, và mục tiêu trạm lấy từ đâu (cloud, lịch, đo tại điểm đấu nối)?
  - Cloud và station cùng là nguồn REMOTE. Có cần thứ tự ưu tiên giữa hai nguồn này không?

## 9. M5: Hồ sơ thiết bị và HVAC (2026-12-07)

- **Hồ sơ thiết bị (`zoe_ems/profiles/*.yaml`):** địa chỉ, kiểu và hệ số của thanh ghi chuyển từ code sang file hồ sơ. Đổi sang thiết bị thật chỉ cần viết hồ sơ mới. Bản `zoe261_bench.yaml` là hồ sơ **tạm**, khớp với ESP.
- **HVAC:** thiết bị là unit RTU 3 trên bus RS485 của công tơ. Supervisor điều khiển làm mát và hút ẩm theo trễ, và sinh các cảnh báo (`alarms`). HVAC là thiết bị phụ, mất dữ liệu chỉ cảnh báo. Vượt nhiệt tủ thì Safety chốt FAULT `CABINET_TEMPERATURE`.
- **Cần mentor cung cấp hoặc xác nhận:**
  - bảng Modbus thật của PCS, BMS và HVAC;
  - các ngưỡng nhiệt và ẩm của tủ;
  - HVAC nằm trên bus RS485 riêng hay chung với công tơ.

## 10. M6: Cập nhật có ký số, slot A/B (2026-12-07)

- **Gói `.zpkg`:** gồm manifest, chữ ký ed25519 và payload. Pi chỉ tin các khóa trong `/etc/zoe-ems/trust`, và có thể thu hồi khóa.
- **Kiểm tra trước khi cài:** hash, phiên bản mới hơn, và mọi file biên dịch được. Sau khi chuyển slot, nếu kiểm tra sức khỏe thất bại thì tự quay lại slot cũ. Đã thử với gói sửa đổi, khóa bị thu hồi và bản build hỏng.
- **Cần mentor xác nhận:** ai giữ khóa ký; cập nhật từ cloud (OTA) hay chỉ cài tại chỗ; có cập nhật firmware ESP/PCS trong cùng quy trình không.

## 11. M7: Vận hành (2026-12-07)

- **Báo hỏng dịch vụ:** `OnFailure` gọi `zoe-ems-failed@` để ghi sự cố vào journal (CRIT), vào file jsonl và vào audit của Core.
- **Tài khoản và log:** tài khoản hệ thống khai báo trong `sysusers.d`. Journal lưu bền, tối đa 200 MB, giữ 30 ngày.
- **Miễn trừ Guard có hạn:** chế độ GPIO giả cần file miễn trừ có hạn (tối đa 30 ngày). Hết hạn thì Guard không chạy.
- **Cần mentor xác nhận:** sự cố dịch vụ có cần đẩy lên cloud hoặc gửi SMS không; thời gian lưu log theo yêu cầu của dự án.

## 12. Cập nhật qua Web và công cụ trên laptop (2026-12-08)

**Tab Cập nhật trên Web EMS (bổ sung cho M6):**
- Chỉ admin cài được, và PCS phải đang dừng. Engineer bị từ chối (409).
- Đặc quyền tách giống config-apply:
  1. Web nhận file vào `StateDirectory` của nó.
  2. Core kiểm quyền và ghi `request.json`.
  3. `zoe-ems-update-apply` chạy bằng root để cài.
- Kết quả và lịch sử hiện trên tab; mỗi lần cài đều có audit `update_requested`/`update_result`.
- Khóa ký không sinh trên Web:
  - khóa bí mật nằm trên máy phát triển (`keys/zoe-sign.pem`);
  - Pi chỉ giữ khóa công khai trong `/etc/zoe-ems/trust/`;
  - chỉ root thêm hoặc thu hồi được khóa.

**Công cụ trên laptop (`laptop_tools/`):** các công cụ này đứng ở vị trí của những khối ngoài tủ trong sơ đồ.

| Công cụ | Đóng vai | Ghi chú |
| :--- | :--- | :--- |
| Bench UI (9001) | Thiết bị hiện trường: DI, BMS, nhiệt, tải | Điều khiển ESP qua USB (COM). Không đi qua Pi. |
| Station UI (9002) | `ems-station` | Water-filling cho 1 tủ thật và 2 tủ ảo, `origin=station`, không giành lease. |
| Cloud UI (9003) | ZOE EMS Cloud (phía vận hành) | Gửi lệnh REMOTE qua MQTT. Từ chối grant khi lease REMOTE đang thuộc Station. |
| `demo.py` (9000) | Cả tủ: Core giả + ESP giả | Chạy Web EMS thật, không cần Pi. Không kiểm chữ ký gói. |

**Sửa lỗi:** bỏ tích "Giữ" trên trang Điều khiển trước đây không dừng việc gửi lại lệnh. Đã sửa: PCS dừng sau tối đa một TTL.

**Kết quả ngày 2026-12-08:**
- Preflight READY.
- 85 test đạt trên Pi.
- Kịch bản tổng 16/16 đạt.
- Cài qua Web: cài thành công; gói giả mạo và gói cùng phiên bản bị từ chối; rollback hoạt động.

## 13. Hạn chế của bench so với hệ thống thật

| Hạn chế | Ảnh hưởng | Hướng xử lý |
| :--- | :--- | :--- |
| ESP nối Pi qua WiFi, IP cấp bằng DHCP (đã đổi .106 → .103) | Ping có lúc 360 ms, mất 2% gói, gây FAULT `PCS_COMMAND_UNKNOWN` / `PCS_STOPPED_UNEXPECTEDLY` | Đặt IP tĩnh hoặc DHCP reservation; dùng LAN hoặc RS485. Không nới logic an toàn. |
| Broker MQTT chạy trên Pi | Không thử được trường hợp tủ mất Internet nhưng cloud vẫn sống | Chuyển broker ra laptop hoặc VPS. |
| Cloud UI chỉ có lệnh P / trả lease / STOP | Chưa có dashboard nhiều site, lịch sử, OTA | Phase 2, theo giao thức ZOE do mentor cung cấp. |
| Station có 1 tủ thật, 2 tủ ảo | Tủ ảo không có L1/L2 thật | Thêm ESP thứ hai. |
| Hồ sơ thanh ghi `zoe261_bench.yaml` là tạm | Chưa khớp PCS/BMS/HVAC thật | Cần bảng Modbus thật. |
| GPIO dùng libgpiod trên Pi | Chưa thử với GPIO 497 trên RK3568 | Đổi chân trong YAML rồi thử trên RK3568. |

## 14. Chưa làm

- **M8 (L5 / RiseGuard):** sơ đồ chỉ ghi tên trong ô `Strategy · L4`, không có định nghĩa. Cần mentor mô tả chức năng, đầu vào, và lớp này là luật điều độ (L4) hay ràng buộc bảo vệ (L3).
- **OTA từ cloud:** có thể dùng lại luồng `update-apply`, nhưng cần mentor chốt có cho phép hay không.
- **Gửi bù sự kiện từ `audit.db`** sau khi mất kết nối lâu.
