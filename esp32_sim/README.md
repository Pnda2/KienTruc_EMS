# ESP32 BESS Simulator

Firmware độc lập cho ESP32 cổ điển 4 MB. Profile thanh ghi theo docs/ESP_SIMULATOR_CONTRACT.md ở gốc repo. Firmware khởi động với PCS stopped và bench bypass tắt. Dùng riêng trên LAN bench.

## Build và nạp

```powershell
$pio = "$env:USERPROFILE/.platformio/penv/Scripts/pio.exe"
& $pio run --project-dir esp32_sim
& $pio run --project-dir esp32_sim --target upload --upload-port COM15
& $pio device monitor --port COM15 --baud 115200
```

Thoát Serial Monitor trước khi nạp hoặc chạy probe. Firmware in menu và địa chỉ DHCP qua Serial 115200. Dùng lệnh `wifi <ssid> <password>` để lưu Wi-Fi vào NVS. Đặt SSID có dấu cách trong cặp nháy kép. Có thể copy file `include/wifi_config.example.h` thành `include/wifi_config.h` để cung cấp mặc định lúc build. NVS ưu tiên cấu hình đã lưu. Probe nhập mật khẩu qua prompt ẩn nếu chưa có biến môi trường ZOE_ESP_WIFI_PASSWORD.

## Chân kết nối

| Tín hiệu | ESP32 | Kết nối |
| --- | --- | --- |
| DO3 | GPIO27 | Pi 4 J8 chân 11 BCM17; GND chung; kéo xuống 10 kΩ ở ESP; LOW = STOP |
| LED | GPIO2 | Sáng khi PCS running |
| UART2 RX | GPIO25 | RO của transceiver MAX485 (qua cầu phân áp 5V → 3,3V, ví dụ 1 kΩ + 2 kΩ) |
| UART2 TX | GPIO26 | DI của transceiver MAX485 |
| UART2 /RE | GPIO4 | Chân /RE của MAX485 (LOW = nhận, HIGH = tắt nhận khi phát) |
| UART2 DE | GPIO5 | Chân DE của MAX485 (RTS tự động kéo HIGH khi phát) |

UART2 dùng 9600 8E1, Unit 1. Cặp A/B nối tới RS485 phía Pi (`/dev/ttyAMA0` qua transceiver TTL-RS485 tự động chuyển chiều hoặc USB-to-RS485). Dùng cầu phân áp bảo vệ chân GPIO ESP 3,3 V khi MAX485 cấp nguồn 5 V. Pi dùng IP DHCP in ra từ ESP cho ba mục PCS/BMS/DI trong site.yaml. Giữ riêng Unit 1/2/3 và TCP port 502.

## Kiểm chứng

```powershell
python esp32_sim/tools/probe.py --serial COM15 --reset
python esp32_sim/tools/probe.py --serial COM15 --ssid TEN_MANG
python esp32_sim/tools/probe.py --ip 192.168.4.X
```

Probe đọc PCS/BMS/DI, kiểm MBAP khi các kết nối đồng thời, kiểm START bị từ chối trong trạng thái DO3 LOW và quan sát SAMPLE_SEQ qua Serial. Với ESP độc lập, thêm `--exercise` để thử công suất hai chiều, mất ACK và L1. Chế độ này tạm bật bench bypass rồi đưa PCS về STOP và tắt bypass. Để nghiệm thu chân thật, dùng USB-to-RS485 đọc Unit 1 FC03 và đóng/mở tín hiệu DO3 từ Pi khi đang running.

Nếu probe từ Windows bị timeout, chạy lệnh Serial `selftest` khi ESP có IP, DO3 LOW và bypass bằng 0. Lệnh này kiểm thực tế server TCP qua loopback và codec RTU ngay trên ESP. Kết quả này dùng để phân biệt lỗi xử lý giao thức với lỗi đường LAN hoặc đường vật lý A/B.
