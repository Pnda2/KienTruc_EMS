# Hợp đồng Modbus và DO3 cho ESP Simulator Phase 1

Profile ZOE bench v1 dùng riêng cho ESP. Mọi địa chỉ bảng dưới là **offset PDU bắt đầu từ 0**. FC03 đọc holding registers, FC16 ghi nhiều holding registers. Mỗi register big-endian. INT32 dùng two’s complement, word cao trước. ESP trả coil/holding theo cấu hình này ngay từ khi boot. Các offset là profile mô phỏng của dự án, cần một profile thiết bị riêng khi tích hợp PCS/BMS/ADW300 thật.

## Địa chỉ và nhịp

| Thiết bị | Kênh mặc định | Unit | Poll từ Pi |
| --- | --- | --- | --- |
| PCS | TCP port 502 | 1 | FC03 offset 0, count 12 |
| BMS | TCP port 502 | 2 | FC03 offset 0, count 10 |
| DI | TCP port 502 | 3 | FC03 offset 0, count 1 |
| ADW300 giả lập | RS485 Modbus RTU 9600 8E1 | 1 | FC03 offset 0, count 4 |

IP mặc định mẫu là 192.168.10.50. Các endpoint TCP có thể cùng IP/port trên một ESP phân biệt theo Unit ID. Pi mở kết nối TCP ngắn cho từng giao dịch. ESP cần phục vụ nhiều kết nối đọc đồng thời, giữ MBAP transaction ID và unit, trả protocol ID 0 và length đúng. Chu kỳ poll mặc định mỗi thiết bị 150 ms. TCP deadline mặc định 250 ms gồm connect và phản hồi. ADW300 có nhịp poll riêng, deadline đọc mặc định 250 ms.

## PCS FC03

| Offset | Kiểu | Trường | Ý nghĩa |
| --- | --- | --- | --- |
| 0 | UINT16 | status | 0 stopped, 1 running, 2 fault |
| 1–2 | INT32 | G2 | Setpoint được ghi, W |
| 3–4 | INT32 | G4 | Setpoint PCS áp dụng, W |
| 5–6 | INT32 | P_AC | Công suất thực tại đầu AC, W |
| 7–8 | INT32 | P_DC | Công suất thực tại đầu DC, W |
| 9 | UINT16 | V_DC | 0,1 V/count |
| 10 | INT16 | I_DC | 0,1 A/count |
| 11 | UINT16 | command_echo | Sequence FC16 cuối cùng ESP xử lý |

PCS phải trả một snapshot nhất quán cho V_DC, I_DC và P_DC. Công suất PCS và I_DC **dương khi xả**, âm khi sạc. Với mô hình lý tưởng, có thể đặt V_DC = 400 V, I_DC = P_DC/400 và P_AC = P_DC. Để test đọc lại và thời gian thực thi riêng, G4 có thể cập nhật ngay trong khi P_AC chuyển theo mô hình, nhưng phải giữ tổ hợp P_DC và I_DC đồng nhất.

## PCS FC16

Pi ghi **nguyên block offset 32, count 4**.

| Offset | Kiểu | Trường | Ý nghĩa |
| --- | --- | --- | --- |
| 32 | UINT16 | sequence | Sequence giao dịch, wrap modulo 65536, có thể đổi khi core restart |
| 33 | UINT16 | opcode | 0 STOP, 1 START, 2 SET_P, 3 KEEPALIVE |
| 34–35 | INT32 | setpoint_w | W, dương xả, âm sạc. Gửi 0 với STOP, START, KEEPALIVE. |

- **STOP** hiệu lực cả khi đang dừng, đặt trạng thái stopped, G2/G4 bằng 0 và cập nhật echo.
- **START** chỉ được thực hiện khi DO3 cho phép và interlock mô phỏng sạch. Khởi động ở 0 W, cập nhật echo.
- **SET_P** có hiệu lực khi running và DO3 cho phép. Cập nhật G2/G4 và echo trước khi trả ACK. Khi bị từ chối, có thể trả Modbus exception hoặc giữ trạng thái và G2/G4 để core phát hiện qua đọc lại.
- **KEEPALIVE** là heartbeat L1 qua **chính block FC16**, khoảng 300 ms khi đang running. ESP chỉ làm mới deadline L1 khi chấp nhận START, SET_P hoặc KEEPALIVE. FC03 và traffic khác giữ nguyên deadline. ESP theo dõi bằng monotonic độc lập với server và dừng sau **1.200 ms** mất heartbeat trong bench. DO3 phải dừng độc lập, kể cả khi FC16 tiếp tục đến.
- Phản hồi FC16 chuẩn chỉ echo offset/count. Core đọc FC03 để phân biệt ACK, echo lệnh, G2/G4, trạng thái và số đo thực. Khi STOP, bench đưa công suất về 0. Core đòi PCS stopped và công suất báo về 0 trước khi cho phép chạy lại.

## BMS FC03

| Offset | Kiểu | Trường | Đơn vị |
| --- | --- | --- | --- |
| 0 | UINT16 | bit 0 cho sạc, bit 1 cho xả, bit 2 trip, bits khác 0 | bitmap |
| 1 | UINT16 | SOC | 0,1% |
| 2 | UINT16 | V cell thấp nhất | mV |
| 3 | UINT16 | V cell cao nhất | mV |
| 4 | INT16 | Nhiệt độ cao nhất | 0,1 °C |
| 5–6 | INT32 | Giới hạn sạc | W, độ lớn không âm |
| 7–8 | INT32 | Giới hạn xả | W, độ lớn không âm |
| 9 | INT16 | Nhiệt độ thấp nhất | 0,1 °C |

Fixture khởi động với flags 3, SOC 50%, cell 3,200–3,400 V, nhiệt độ 23–25 °C, giới hạn 30.000 W cả hai chiều.

**Giới hạn công suất giảm theo SOC** (như BMS thật):
- **Giới hạn sạc:** 30.000 W khi SOC ≤ 85%, giảm tuyến tính về 0 W tại 100%. Ví dụ 26.000 W ở 87%.
- **Giới hạn xả:** 30.000 W khi SOC ≥ 20%, giảm tuyến tính về 0 W tại 5%.

Ở SOC 50%, thanh ghi vẫn trùng fixture gốc. Firmware ESP và `scripts/bench_sim.py` dùng cùng công thức.

**SOC động.** Simulator tích phân công suất PCS vào năng lượng pin mỗi chu kỳ mẫu 200 ms. Dung lượng mặc định là 2.000 Wh ảo. Công suất dương (xả) làm SOC giảm, công suất âm (sạc) làm SOC tăng. SOC bị kẹp trong 0–100%. Ở mức 30 kW, SOC thay đổi khoảng 0,42%/s. Thanh ghi 1 trả SOC theo 0,1%. V cell thấp nhất bằng 3.000 mV + 0,4 × SOC(‰), V cell cao nhất lớn hơn 200 mV. Ở SOC 50% các giá trị này trùng fixture gốc. Khi SOC = 100%, ESP xóa bit 0 (cấm sạc). Khi SOC = 0%, ESP xóa bit 1 (cấm xả). Lệnh Serial `soc <0–100>` đặt SOC theo %. Lệnh `capacity <Wh>` đổi dung lượng và giữ nguyên SOC. `status` in thêm `soc` và `capacity_wh`.

Core kẹp xả về 0 khi SOC ≤ `min_soc`, và kẹp sạc về 0 khi SOC ≥ `max_soc` (safety.yaml, mẫu 15% và 90%). Trước ngưỡng đó, L4 tự giảm mềm công suất trong khoảng `strategy.soc_taper_pct` (mẫu 3%), về 0 W khi còn cách ngưỡng 0,5%.

Nếu giới hạn đổi **trong lúc PCS đang chạy** (SOC nhảy qua ngưỡng, BMS hạ giới hạn hay cấm một chiều), L3 xử lý như sau:
1. Lập tức gửi SET_P đã kẹp qua Arbiter.
2. Ghi sự kiện `derate`.
3. Chỉ chốt FAULT `APPLIED_POWER_OUTSIDE_ENVELOPE` nếu sau `derate_grace_s` (1 s) PCS vẫn ở ngoài miền cho phép.

## DI và ADW300 giả lập

DI FC03 offset 0 là bitmap **1 = trip**. Bit 0 cháy, bit 1 khí, bit 2 ngập, bit 3 MCCB. Các bit còn lại bằng 0. Với DI GPIO trên Pi, dùng cùng ngữ nghĩa active/trip và chọn cực tính riêng trong YAML.

| ADW300 FC03 offset | Kiểu | Trường | Ý nghĩa |
| --- | --- | --- | --- |
| 0–1 | INT32 | P_GRID | W, **dương nhập lưới**, âm phát ngược |
| 2 | UINT16 | SAMPLE_SEQ | Tăng mỗi lần có mẫu đo mới, wrap modulo 65536 |
| 3 | UINT16 | FLAGS | bit 0 xác nhận quy ước dấu và điểm đo, các bit còn lại 0 |

RTU dùng CRC16 Modbus, byte CRC thấp trước, khoảng im lặng tối thiểu 3,5 ký tự giữa các frame. Với RS485 half duplex, máy phát nhả DE sau khi TX xong. Fixture dùng P_GRID = P_LOAD − P_AC. SAMPLE_SEQ tăng theo **lần tạo mẫu**, kể cả khi P_GRID giữ nguyên. Để thử meterwatch, giữ sequence và snapshot đứng yên nhưng tiếp tục trả Modbus. Để thử metersign, xóa bit 0. ESP nên tạo mẫu ít nhất mỗi 200 ms cho mặc định bench.

Core giới hạn xả dựa trên P_GRID + P_AC trừ dự trữ nhập lưới backflow_ref_w. Nếu số đo P_GRID thấp hơn âm backflow_trip_w, core chốt BACKFLOW. Giá trị mẫu lần lượt là 1.000 W và 250 W.

### RS485 trên bench Pi 4 + ESP32

Pi 4 dùng PL011 tại `/dev/ttyAMA0`. BCM14 (J8 chân 8) là TX, BCM15 (J8 chân 10) là RX, nối tới transceiver TTL–RS485 tự đổi chiều. Cấu hình Core là `meter: {port: /dev/ttyAMA0, baud: 9600, parity: E, unit: 1}`. UART này dành cho Core và cần tắt serial console trên cổng đó.

| Tín hiệu MAX485 | Chân ESP32 theo `esp32_sim/include/board_config.h` |
| --- | --- |
| RO → UART2 RX | GPIO25 qua cầu phân áp 5 V xuống mức 3,3 V |
| DI ← UART2 TX | GPIO26 |
| /RE | GPIO4, LOW để nhận |
| DE | GPIO5, HIGH để phát |
| DO3 | GPIO27, LOW là STOP |

## DO3 trên Pi 4

```text
Pi 4 J8 pin 11, BCM GPIO17 ────── ESP32 GPIO27 (input 3,3 V)
                                  │
                                10 kΩ
                                  │
Pi 4 J8 pin 6, GND ───────────────┴── ESP GND
```

Mẫu YAML dùng line offset 17 và active_low=true. Xác nhận chip/line bằng gpioinfo trên máy. Đầu vào ESP **LOW = STOP, HIGH = permit**. Điện trở kéo xuống ở phía nhận đưa đầu vào về STOP khi line high impedance hoặc dây tín hiệu bị tháo. Pi gửi tín hiệu mức logic 3,3 V. Nếu đấu LED chỉ thị STOP, dùng điện trở hạn dòng và bố trí theo cực tính active-low. Nếu dùng relay, dùng mạch đệm cách ly hoặc driver phù hợp thay cho nối cuộn relay vào GPIO.

ESP đọc DO3 trước khi xử lý START/SET_P và theo dõi độc lập bằng GPIO interrupt hoặc polling có giới hạn. Khi DO3 LOW, ESP dừng ngay. Khi HIGH trở lại, ESP giữ stopped đến START mới. Kiểm tra mức logic trong bốn trạng thái guard chưa chạy, guard giữ STOP, permit và Pi mất nguồn. Mạch này dành cho bench ESP.
