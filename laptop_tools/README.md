# Công cụ chạy trên laptop

> **Không có Pi và ESP?** Bấm đúp `run_demo.bat`, hoặc chạy `python laptop_tools/demo.py`. Lệnh này chạy cả 4 giao diện cùng một **tủ giả lập** ngay trên laptop:
> - Web EMS: http://127.0.0.1:9000 (đăng nhập `alice` / `alice-pass`)
> - Bench: 9001 · Station: 9002 · Cloud: 9003
>
> Thao tác giống hệt hệ thống thật, nên dùng để làm quen. Tủ giả lập chỉ mô phỏng gần đúng; muốn kiểm thử an toàn thì phải làm trên Pi. Tab Cấu hình chỉ xem được, không soạn hoặc duyệt được.

Các công cụ mô phỏng nằm ngoài tủ. Pi chỉ chạy EMS của tủ.

| Công cụ | Lệnh | Địa chỉ |
|---|---|---|
| Bench ESP | `python laptop_tools/bench_ui.py --port COM15` | http://127.0.0.1:9001 |
| Station | `python laptop_tools/station_ui.py` | http://127.0.0.1:9002 |
| Cloud (giả lập) | `python laptop_tools/cloud_ui.py` | http://127.0.0.1:9003 |

Cách nhanh nhất là bấm đúp `run_laptop.bat`.

```
LAPTOP                                 PI 192.168.4.108
Cloud UI   9003 ──MQTT TLS 8883──►  broker ─► zoe-ems-cloud ─┐
Station UI 9002 ──MQTT TLS 8883──►  broker ─────────────────┤─► Core (Safety, Arbiter) ─► ESP
Bench UI   9001 ──USB COM15──► ESP (giả lập cảm biến)        │   Web EMS 8443 (người vận hành)
```

## Bench ESP
Dùng để điều khiển ESP giả lập qua cáp USB.
- Xem trạng thái DO3, PCS, công suất, SOC, nhiệt độ và độ ẩm.
- Bật hoặc tắt báo động cháy, khí, ngập, MCCB; cờ BMS; lỗi HVAC.
- Đặt nhiệt độ, độ ẩm, SOC và tải.
- Nút **Về trạng thái chuẩn**.

Lưu ý:
- Phải đóng Serial Monitor trước, vì COM15 chỉ mở được một chương trình mỗi lúc.
- Trang chỉ mở được từ chính laptop (127.0.0.1).
- Cần cài `pyserial`.
- Bench chỉ giả lập cảm biến. Phản ứng của tủ (FAULT, cắt DO3) xem ở Web EMS `https://192.168.4.108:8443`. Lỗi đã chốt phải reset ở đó.

## Station
Mô phỏng ems-station chia một mục tiêu công suất cho 3 tủ: `tu1` là tủ thật (Pi, qua MQTT TLS), `tu2` và `tu3` là tủ ảo. Danh sách tủ nằm ở `config/station.bench.yaml`.

Chứng chỉ và mật khẩu nằm ở `laptop_tools/secrets/` (`web.crt`, `station.pass`). Không chia sẻ thư mục này.

Cách dùng:
1. Mở Station UI và bấm **▶ Chạy**. Station sẽ xin lease REMOTE cho tủ thật.
2. Trên Web EMS của tủ: chọn chế độ **REMOTE** → bấm **Enable** (bấm sau khi Station đã chạy, vì Enable cần có lease).
3. Nhập mục tiêu, hoặc bấm nút +40 / +20 / −20 kW. Số dương là xả, số âm là sạc.
4. Bấm **■ Dừng** để Station trả lease. Tủ thật dừng sau một TTL (3 s).

Thẻ của mỗi tủ cho biết tủ có sẵn sàng không; nếu chưa, thẻ hiện lý do (Chưa Enable, MAINTENANCE, Offline, FAULT). Station không giành lease của nguồn khác.

## Cloud (giả lập)
Đóng vai ZOE EMS Cloud. Kết nối MQTT TLS với user `cloud`, mật khẩu ở `secrets/cloud.pass`.
- **Giám sát:** site online hay offline, chế độ, Enable, lease, SOC, công suất PCS, công suất lưới, độ trễ (RTT), và 50 sự kiện gần nhất.
- **Gửi lệnh:** nhập công suất (W) và thời gian (s), rồi bấm ▶. Cloud xin lease REMOTE, giữ SET_P với TTL 5 s, hết giờ thì trả lease.
- **Trả lease / STOP:** dừng ngay.

Thứ tự khi thử:
1. Trên Web EMS của tủ, chọn **REMOTE**.
2. Trên Cloud UI, bấm **▶ Gửi lệnh**.
3. Quay lại Web EMS và bấm **Enable**.

Cloud không tự chọn REMOTE hay Enable được. Nếu người vận hành đổi chế độ, Cloud mất lease và dừng giữ lệnh; Cloud không giành lại lease. Cloud và Station dùng chung một lease REMOTE, nên tại mỗi thời điểm chỉ một bên điều khiển được tủ.

Thêm site: `python laptop_tools/cloud_ui.py --sites bench site2`.
