# Hướng dẫn sử dụng hệ thống ZOE EMS (bench Pi 4 + ESP32)

Tài liệu này dành cho người lần đầu chạy hệ thống. Nên đọc theo thứ tự từ trên xuống.

> **Tập ở nhà, không có Pi và ESP:** bấm đúp `laptop_tools/run_demo.bat`. Bốn giao diện sẽ chạy trên laptop cùng một tủ giả lập.
> - **Web EMS:** http://127.0.0.1:9000 (không phải https và không phải 8443). Đăng nhập `alice` / `alice-pass`.
> - **Bench, Station, Cloud:** giữ nguyên cổng 9001, 9002, 9003.
>
> Mọi thao tác trong tài liệu này làm được y như vậy, trừ bước 2 của mục 3 (preflight trên Pi) và việc soạn hoặc duyệt cấu hình. Tab Cập nhật trong demo chỉ mô phỏng, không kiểm chữ ký.

Mục lục:

1. [Hệ thống gồm những gì](#1-hệ-thống-gồm-những-gì)
2. [Mấy khái niệm cần biết trước](#2-mấy-khái-niệm-cần-biết-trước)
3. [Bật hệ thống](#3-bật-hệ-thống)
4. [Giao diện 1: Web EMS của tủ](#4-giao-diện-1-web-ems-của-tủ-trên-pi)
5. [Giao diện 2: Bench ESP](#5-giao-diện-2-bench-esp-trên-laptop)
6. [Giao diện 3: Station](#6-giao-diện-3-station-trên-laptop)
7. [Giao diện 4: Cloud giả lập](#7-giao-diện-4-cloud-giả-lập-trên-laptop)
8. [Các bài thử mẫu](#8-các-bài-thử-mẫu-làm-theo-từng-bước)
9. [Khi gặp sự cố](#9-khi-gặp-sự-cố)
10. [Tắt hệ thống](#10-tắt-hệ-thống)

---

## 1. Hệ thống gồm những gì

Bench mô phỏng **một tủ pin**, cùng với **trạm** quản lý nhiều tủ và **cloud** quản lý từ xa.

```
   LAPTOP                                            PI 4 (192.168.4.108) = "bộ não của tủ"
 ┌──────────────────────────────┐                ┌───────────────────────────────────────┐
 │ ④ Cloud giả lập   :9003       │──MQTT (mạng)──►│ MQTT broker ─► bộ chuyển cloud ─┐     │
 │ ③ Station         :9002       │──MQTT (mạng)──►│                                  ▼     │
 │                               │                │ ① Web EMS :8443 ───────────► CORE     │
 │ ② Bench ESP       :9001       │                │                    (an toàn, ra lệnh) │
 └───────────┬──────────────────┘                └───────────────────────┬───────────────┘
             │ cáp USB (COM15)                                            │ Modbus qua WiFi
             ▼                                                            ▼
       ┌──────────────────────────────────────────────────────────────────────┐
       │ ESP32 (192.168.4.104) = giả lập PCS (bộ biến đổi), BMS (pin), cảm biến │
       │ cháy/khí/ngập, đồng hồ lưới, điều hòa – hút ẩm                         │
       └──────────────────────────────────────────────────────────────────────┘
```

| # | Giao diện | Chạy ở đâu | Địa chỉ | Dùng để làm gì | Ngoài thực tế là ai |
|---|---|---|---|---|---|
| ① | **Web EMS** | Pi | https://192.168.4.108:8443 | Xem và điều khiển **tủ này** | Kỹ thuật viên đứng tại tủ |
| ② | **Bench ESP** | Laptop | http://127.0.0.1:9001 | **Giả lập sự cố**: cháy, quá nhiệt, pin lỗi… | Không có, chỉ là công cụ thử |
| ③ | **Station** | Laptop | http://127.0.0.1:9002 | Chia một mức công suất tổng cho **nhiều tủ** | Bộ điều khiển trạm |
| ④ | **Cloud** | Laptop | http://127.0.0.1:9003 | **Giám sát và ra lệnh từ xa** | Trung tâm điều hành |

Quy tắc quan trọng nhất: **mọi lệnh xuống PCS đều phải đi qua CORE trên Pi.** Station và Cloud chỉ *đề nghị*. Core kiểm tra an toàn rồi mới thực hiện. Bench ESP không ra lệnh cho tủ; nó chỉ làm cho cảm biến "báo" sai để xem tủ phản ứng thế nào.

---

## 2. Mấy khái niệm cần biết trước

### Chế độ (mode): ai được phép điều khiển tủ

| Chế độ | Ý nghĩa | Ai ra lệnh công suất |
|---|---|---|
| **MAINTENANCE** | Bảo trì. **Tủ không phát công suất.** Khởi động luôn vào chế độ này. | Không ai |
| **LOCAL** | Điều khiển tay tại tủ | Người dùng Web EMS |
| **REMOTE** | Điều khiển từ xa | Station **hoặc** Cloud |
| **AUTO** | Tủ tự chạy theo chiến lược: cắt đỉnh tải, hoặc theo lịch | Chính tủ |

Chỉ người đứng tại tủ (Web EMS) mới **đổi được chế độ**. Cloud và Station không tự chuyển tủ sang REMOTE được.

### Lease: "quyền cầm lái" có thời hạn
- Muốn ra lệnh công suất ở LOCAL hoặc REMOTE thì phải **có lease**.
- Tại mỗi thời điểm **chỉ một bên** giữ lease.
- Hết thời hạn mà không gia hạn thì lease mất và PCS dừng.
- Station và Cloud **không giành lease của nhau**: bên nào đang giữ thì bên kia phải chờ.

### Enable: "mở khóa an toàn"
- PCS chỉ chạy khi đã bấm **Enable**. Enable chỉ bấm được khi: đã có lease, không có FAULT, và đang ở LOCAL, REMOTE hoặc AUTO.
- Khi có sự cố, Enable **tự rơi** và PCS dừng.

### Lệnh công suất (SET_P) và TTL
- **Số dương là xả** (pin phát ra lưới). **Số âm là sạc.** Đơn vị là W; 10 kW = 10000.
- Mỗi lệnh có **TTL**, ví dụ 5 s. Nếu không gửi lại trước khi hết TTL thì PCS dừng. Nhờ vậy, mất mạng hay đóng trình duyệt thì tủ tự dừng.

### FAULT: lỗi đã "chốt"
- Khi có sự cố (cháy, mất liên lạc PCS, quá nhiệt…), Core **dừng PCS và chốt FAULT**.
- Dù sự cố đã hết, FAULT vẫn giữ nguyên cho tới khi người vận hành **bấm Reset FAULT** trên Web EMS. Nhờ vậy không ai bỏ sót sự cố.

### Các lớp bảo vệ (từ thấp lên cao)
| Lớp | Nằm ở đâu | Làm gì |
|---|---|---|
| L1 | ESP (PCS) | 1,2 s không nhận lệnh thì tự dừng |
| L2 | Guard trên Pi | Cắt dây DO3 (dây "cho phép chạy") khi Core bị treo hoặc có FAULT |
| L3 | Safety trong Core | Kiểm tra cháy, khí, ngập, nhiệt độ, SOC, giới hạn BMS… |
| L4 | Strategy | Quyết định chạy bao nhiêu kW (cắt đỉnh, lịch, giảm dần khi SOC gần ngưỡng) |

---

## 3. Bật hệ thống

### Bước 1: Bật phần cứng
1. Cắm ESP32 vào laptop bằng cáp USB. ESP tự kết nối WiFi và lấy IP 192.168.4.104.
2. Bật Pi. Các dịch vụ tự chạy sau khoảng 30 giây.

### Bước 2: Kiểm tra Pi sẵn sàng (không bắt buộc, nên làm)
Trên laptop, mở PowerShell:
```
ssh ggpower@192.168.4.108
cd ~/zoe-ems-src && sudo /opt/zoe-ems/venv/bin/python scripts/preflight_pi4.py
```
Dòng cuối phải là **`READY`**. Nếu có dòng `[FAIL]`, xem [mục 9](#9-khi-gặp-sự-cố).

### Bước 3: Bật các công cụ trên laptop
1. **Tắt Arduino Serial Monitor**, nếu đang mở, vì COM15 chỉ một chương trình dùng được.
2. Bấm đúp **`laptop_tools\run_laptop.bat`**.
3. Ba cửa sổ đen hiện ra: Bench ESP, Station, Cloud. **Không đóng các cửa sổ này** trong lúc dùng.
4. Trình duyệt tự mở 3 tab: 9001, 9002, 9003.

### Bước 4: Mở Web EMS
1. Vào **https://192.168.4.108:8443**.
2. Trình duyệt sẽ cảnh báo "kết nối không riêng tư", vì chứng chỉ do tủ tự ký. Bấm **Nâng cao → Tiếp tục**.
3. Đăng nhập. Tài khoản thử gồm `admin`, `alice`, `bob`, mật khẩu là `<tên>-pass`, ví dụ `alice-pass`.

| Quyền | Được làm |
|---|---|
| viewer | Chỉ xem |
| operator | Thêm: đổi chế độ, cấp lease, Enable, ra lệnh công suất, Reset FAULT, sửa lịch |
| engineer | Thêm: soạn và duyệt cấu hình (không tự duyệt bản do chính mình soạn) |
| admin | Thêm: quản lý tài khoản, duyệt thay đổi cấu hình an toàn |

---

## 4. Giao diện 1: Web EMS của tủ (trên Pi)

**Địa chỉ:** https://192.168.4.108:8443. Đây là giao diện chính. Người vận hành tại tủ dùng nó để xem tủ và cầm lái.

### 4.1. Thanh trên cùng (luôn hiện)
| Thành phần | Ý nghĩa |
|---|---|
| Chấm xanh hoặc đỏ | Web có đang nói chuyện được với Core không |
| Tên người dùng, nút **Thoát** | Đăng xuất |
| Nút đỏ **■ STOP** | **Dừng PCS ngay lập tức.** Bấm được kể cả khi chưa đăng nhập. Dùng khi khẩn cấp. |

### 4.2. Dải số liệu (ngay dưới thanh trên)
| Ô | Ý nghĩa |
|---|---|
| Chế độ | MAINTENANCE / LOCAL / REMOTE / AUTO |
| PCS | Đang chạy hay đang dừng |
| Enable | Đã mở khóa an toàn chưa |
| SOC | % pin còn lại |
| Lệnh → Gửi | Công suất được yêu cầu, và công suất thực sự gửi xuống PCS sau khi Safety cắt bớt |
| Lưới | Công suất đang lấy từ lưới |
| FAULT | Tên lỗi đang chốt; để trống là không có lỗi |

Bên dưới là **luồng lệnh** qua 4 lớp: Strategy → Safety → Arbiter → Guard. Đọc dải này để biết lệnh đang bị chặn ở đâu.

### 4.3. Tab **Tổng quan**: điều khiển chính

**Khung "Điều khiển"** (thao tác từ trên xuống):

| # | Thành phần | Thao tác |
|---|---|---|
| 1 | Chọn chế độ + **Đổi chế độ** | Chọn chế độ trong danh sách, rồi bấm Đổi chế độ. Mỗi lần đổi, PCS dừng. |
| 2 | Chọn nguồn (LOCAL/REMOTE) + số giây + **Cấp lease** | Xin quyền cầm lái. Ô số giây là thời hạn lease, tối đa 3600. Khi đang giữ lease, nút đổi thành **Gia hạn lease**. |
| 3 | **Thu hồi** | Trả lease. PCS dừng. |
| 4 | **Reset FAULT** | Xóa lỗi đã chốt. Chỉ được khi nguyên nhân đã hết. |
| 5 | **Enable** | Mở khóa để PCS được chạy |
| 6 | Ô công suất (W) + ô TTL (s) + **Gửi SET_P** | Ra lệnh công suất |
| 7 | Ô **Giữ** | Tích thì trang tự gửi lại lệnh trước khi hết TTL, nên PCS chạy liên tục. **Bỏ tích trong lúc đang chạy** thì trang thôi gửi lại, và PCS dừng khi hết TTL (ví dụ sau 5 s). |
| 8 | Nút **+30k +10k 0 −10k −30k** | **Gửi ngay** mức công suất đó, không cần bấm Gửi SET_P (giống điền số rồi bấm Gửi SET_P). Bấm **0** để về 0 kW. |

**Khung "Cảnh báo":** danh sách cảnh báo đang có, ví dụ quá nhiệt hoặc lỗi HVAC.

**Khung "Tủ · làm mát / hút ẩm":** nhiệt độ và độ ẩm trong tủ, máy lạnh và máy hút ẩm đang bật hay tắt. Hai máy này chạy tự động; không có nút bấm.
- Làm mát bật khi tủ ≥ 32 °C, tắt khi ≤ 28 °C.
- Hút ẩm bật khi độ ẩm ≥ 70 %, tắt khi ≤ 60 %.
- Tủ ≥ 50 °C thì FAULT.

**Khung "Lệnh gần nhất":** kết quả lệnh cuối cùng gửi xuống PCS. `CONFIRMED` nghĩa là PCS đã nhận và đọc lại đúng giá trị.

### 4.4. Tab **Thiết bị**
- Bốn ô **L4 Strategy, L3 Safety, Arbiter, L2 Guard** cho biết từng lớp đang quyết định gì.
- Ô **Gateway** liệt kê số liệu từng thiết bị (PCS, BMS, đồng hồ, cảm biến) và thời điểm đọc gần nhất.
- Chỉ để xem, không có nút bấm.

### 4.5. Tab **Lịch**: lịch cho chế độ AUTO
- Không có khung giờ nào thì AUTO **cắt đỉnh**: tải vượt ngưỡng thì pin xả bù. Ngưỡng trên bench là 60 kW; tải giả lập của ESP là 80 kW, nên tủ xả khoảng 20 kW.
- **+ Khung:** thêm một khung giờ (giờ bắt đầu, giờ kết thúc, công suất).
- **Áp dụng:** lưu lịch. **Hoàn tác:** bỏ các thay đổi chưa lưu.

### 4.6. Tab **Cấu hình**: thay đổi tham số có kiểm soát
- Danh sách **phiên bản cấu hình**. Bấm vào một phiên bản để xem chi tiết.
- **Soạn nháp:** nhập thay đổi, rồi bấm **Tạo nháp**.
- **Một người khác** (engineer hoặc admin) bấm **Duyệt** hoặc **Từ chối**. Thay đổi cấu hình an toàn thì phải do admin duyệt.
- Bản đã duyệt thì bấm **Áp dụng** để có hiệu lực.
- **Quay về bản này:** tạo nháp để quay lại một phiên bản cũ.

### 4.7. Tab **Cập nhật**: cập nhật phần mềm (OTA)
Tab này **cập nhật code của chương trình**. Còn tab Cấu hình chỉ đổi tham số.

**Hai slot A/B:** máy có 2 chỗ chứa phần mềm.
- Một slot **đang chạy** (ô màu xanh).
- Slot còn lại giữ **bản trước đó**, để quay về khi cần.
- Bản mới luôn được cài vào slot **không chạy**, nên bản đang chạy không bị ghi đè.

| Thành phần | Ý nghĩa và thao tác |
|---|---|
| Ô **Slot A / Slot B** | Phiên bản trong mỗi slot. Ô xanh "đang chạy" là bản hiện tại. |
| Dòng trạng thái | Kết quả lần cập nhật gần nhất (✔ hoặc ✘ kèm lý do), hoặc "Đang cài…" |
| **Chọn tệp** + **Tải lên và cài** | Chọn gói `.zpkg`, bấm cài. **Chỉ admin**, và **PCS phải dừng** (STOP + MAINTENANCE). |
| **Quay về slot kia** | Chạy lại bản cũ ở slot còn lại |
| Bảng **Lịch sử** | Các lần cài, các lần tự quay về khi lỗi, các lần quay về tay |
| Dòng **Khóa ký tin cậy** | Những khóa có quyền ký gói cho máy này |

**Khi bấm "Tải lên và cài", hệ thống làm lần lượt:**
1. Tải gói lên Pi.
2. Kiểm tra **chữ ký số**. Gói không có chữ ký từ khóa tin cậy thì bị từ chối, chống cài phần mềm lạ.
3. Kiểm tra gói phải **mới hơn** bản đang chạy.
4. Cài vào slot trống, rồi chuyển sang slot đó.
5. Khởi động lại các dịch vụ. Web mất kết nối khoảng 1 phút rồi tự kết nối lại.
6. Kiểm tra sức khỏe. Nếu bản mới không chạy được thì **tự quay về bản cũ**, và Lịch sử ghi "Lỗi → tự quay về".

**Gói `.zpkg` lấy ở đâu:** người phát triển tạo gói bằng `python scripts/make_package.py build <phiên bản> --key keys/zoe-sign.pem --out dist`. Trong demo, có thể thử với tệp có sẵn `dist/zoe-ems-1.20261207.145616.zpkg`.

### 4.8. Tab **Tài khoản**
- **Đổi mật khẩu** của chính mình.
- Admin có thêm phần **Người dùng**: thêm hoặc khóa tài khoản và chọn quyền.

### 4.9. Tab **Nhật ký**
Mọi sự kiện đều được ghi lại: ai đổi chế độ, ai cấp lease, FAULT gì, lệnh PCS nào. Dùng để tra lại khi có chuyện.

---

## 5. Giao diện 2: Bench ESP (trên laptop)

**Địa chỉ:** http://127.0.0.1:9001. **Mục đích:** giả lập cảm biến báo sự cố, để kiểm tra tủ có tự bảo vệ đúng không.

> Bench chỉ thay đổi những gì ESP "báo lên". **Phản ứng của tủ** (FAULT, PCS dừng) phải xem ở **Web EMS**.

| Khung | Thành phần | Thao tác và ý nghĩa |
|---|---|---|
| **Trạng thái ESP** | DO3, PCS, Công suất AC, SOC, Nhiệt tủ, Độ ẩm, Làm mát / Hút ẩm | Chỉ xem, tự cập nhật mỗi 1,5 s. **DO3 = HIGH** nghĩa là Pi cho phép chạy; **LOW** nghĩa là bị cắt. |
| **Báo động (DI)** | 🔥 Cháy, 💨 Khí, 💧 Ngập, ⚡ MCCB | Bấm một lần để bật báo động (nút chuyển **đỏ**), bấm lần nữa để tắt |
| **BMS** | Cho sạc, Cho xả, Trip | **Xanh** = cho phép. Tắt "Cho xả" thì pin không xả được. Bật "Trip" (đỏ) nghĩa là pin báo lỗi nặng. |
| **Môi trường & pin** | Nhiệt thêm °C | Cộng thêm nhiệt cho tủ, ví dụ 10. Nhiệt tăng dần trong khoảng 30 s. |
| | Độ ẩm % | Đặt độ ẩm môi trường, ví dụ 80, để thấy máy hút ẩm tự bật |
| | SOC % | Đặt ngay mức pin, ví dụ 5, để thử ngưỡng pin cạn |
| | Tải W | Đặt tải tiêu thụ của tòa nhà, dùng cho chế độ AUTO cắt đỉnh |
| | Nút **Lỗi HVAC** | Giả lập máy lạnh hỏng: máy lạnh và hút ẩm ngừng, Web báo lỗi HVAC |
| | Nhập số rồi bấm **Đặt** | Gửi giá trị xuống ESP |
| | **↺ Về trạng thái chuẩn** | Tắt mọi báo động, BMS bình thường, độ ẩm 65 %, không nhiệt thêm, tải 0. **Bấm sau mỗi lần thử.** |

Góc trên bên phải hiện `COM15 · 192.168.4.104` khi đã kết nối với ESP. Nếu hiện lỗi, kiểm tra cáp USB và tắt Serial Monitor.

---

## 6. Giao diện 3: Station (trên laptop)

**Địa chỉ:** http://127.0.0.1:9002. **Mục đích:** mô phỏng bộ điều khiển trạm. Bạn đặt **một mức công suất tổng**, Station tự **chia cho 3 tủ**:
- `tu1`: tủ thật (Pi + ESP).
- `tu2`, `tu3`: tủ ảo do Station tự mô phỏng, luôn sẵn sàng.

Tủ còn nhiều pin thì được chia nhiều hơn, nhờ vậy pin các tủ dần bằng nhau.

| Thành phần | Thao tác và ý nghĩa |
|---|---|
| Ô **Mục tiêu tổng (W)** | Nhập số rồi nhấn Enter. Số dương là xả, số âm là sạc. |
| Nút **+40 kW, +20 kW, −20 kW, 0** | Đặt nhanh mục tiêu |
| Nút **▶ Chạy / ■ Dừng** | **Chạy:** Station bắt đầu chia và xin lease cho tủ thật. **Dừng:** trả lease, mọi tủ về 0. |
| **Thực tế** | Tổng công suất các tủ đang chạy |
| **Thiếu** | Phần không tủ nào nhận được (tủ đầy, hết pin hoặc chưa sẵn sàng) |
| **Thẻ mỗi tủ** | Công suất được chia, SOC (thanh xanh), mức tối đa, và với tủ thật thêm **PCS** là công suất PCS đọc lại thật |
| Nhãn trên thẻ | **Sẵn sàng** (đang nhận lệnh), **Chưa Enable**, **MAINTENANCE / LOCAL** (chưa chuyển REMOTE), **Offline**, **FAULT** |
| Dòng chữ cam dưới thẻ | Lý do tủ chưa nhận lệnh |
| **Biểu đồ 60 giây** | Đường đứt màu đen là mục tiêu; mỗi màu là một tủ |

**Để tủ thật tham gia**, phải làm **đúng thứ tự** sau:
1. Web EMS: chọn **REMOTE** → **Đổi chế độ**.
2. Station: bấm **▶ Chạy**. Chờ khoảng 2 s để Station nhận lease.
3. Web EMS: bấm **Enable**.

Nếu bấm Enable trước bước 2, Web báo *"active lease required"*: tủ chưa có lease nên chưa Enable được.

---

## 7. Giao diện 4: Cloud giả lập (trên laptop)

**Địa chỉ:** http://127.0.0.1:9003. **Mục đích:** đóng vai trung tâm điều hành ở xa, để **xem** tủ và **ra lệnh** công suất có thời hạn.

Mỗi site (hiện có `bench`) là một thẻ:

| Thành phần | Thao tác và ý nghĩa |
|---|---|
| Nhãn **Online / Offline / FAULT** | Tủ có đang kết nối với cloud không |
| **RTT** | Thời gian một lệnh đi và về (thường 15–60 ms) |
| Ô Chế độ, Enable, Lease, SOC, PCS, Lưới | Số liệu tủ gửi lên mỗi vài giây |
| Ô **W** và ô **s** | Công suất muốn chạy và trong bao lâu (5–3600 s) |
| **▶ Gửi lệnh** | Xin lease REMOTE → giữ lệnh công suất → hết giờ thì tự trả lease. **Bị khóa nếu tủ chưa ở REMOTE.** |
| Dòng nền tím "Đang giữ lệnh … còn … s" | Lệnh đang chạy |
| **Trả lease** | Dừng lệnh và trả quyền ngay |
| **STOP** | Dừng PCS |
| Dòng chữ xám | Kết quả lệnh cuối, ví dụ "chờ người vận hành Enable" hoặc "lease đang thuộc nguồn khác" |
| Bảng sự kiện | 50 sự kiện gần nhất tủ gửi lên (FAULT, đổi chế độ, cấp lease…) |

**Thứ tự để Cloud điều khiển tủ:**
1. Web EMS: **REMOTE** → Đổi chế độ.
2. Cloud: nhập W và s → **▶ Gửi lệnh**.
3. Web EMS: **Enable**.

Nếu **Station đang Chạy** thì Station đang giữ lease. Cloud sẽ báo *"lease REMOTE đang thuộc nguồn khác"* và không gửi lệnh. Muốn dùng Cloud thì bấm **■ Dừng** ở Station trước.

---

## 8. Các bài thử mẫu (làm theo từng bước)

Trước mỗi bài: Web EMS ở **MAINTENANCE**, không FAULT, và Bench đã bấm **Về trạng thái chuẩn**.

### Bài 1: Điều khiển tay 15 kW (chỉ dùng Web EMS)
1. Chọn **LOCAL** → **Đổi chế độ**.
2. Nguồn **LOCAL**, 1800 s → **Cấp lease**.
3. Bấm **Enable**.
4. Nhập `15000`, TTL `5`, tích **Giữ** → **Gửi SET_P**.
5. ✅ Ô PCS hiện đang chạy, "Lệnh gần nhất" là `CONFIRMED`, Bench ESP hiện công suất AC 15 kW.
6. Bấm **0**, rồi **Thu hồi**, rồi chọn **MAINTENANCE** → **Đổi chế độ**.

### Bài 2: Báo cháy
1. Làm bước 1–4 của Bài 1.
2. Trên Bench, bấm **🔥 Cháy**.
3. ✅ Trên Web: ô FAULT hiện `DI_FIRE`, Enable chuyển sang **Không**, PCS dừng. Trên Bench: DO3 = **LOW**.
4. Trên Bench, bấm **🔥 Cháy** lần nữa để tắt báo cháy.
5. Trên Web, bấm **Reset FAULT** → FAULT biến mất.
6. Chuyển về **MAINTENANCE**.

Thử tương tự với 💨 Khí (`DI_GAS`), 💧 Ngập (`DI_FLOOD`) và ⚡ MCCB (`DI_MCCB`).

### Bài 3: Quá nhiệt và máy lạnh
1. Trên Bench, đặt **Nhiệt thêm** = `10` → Đặt.
2. ✅ Khoảng 30 s sau, nhiệt tủ vượt 32 °C và **Làm mát = Bật** (xem ở Bench hoặc khung "Tủ" trên Web). Sau đó nhiệt hạ dần.
3. Bấm **Lỗi HVAC** → ✅ Web có cảnh báo lỗi HVAC, máy lạnh tắt.
4. Đặt **Nhiệt thêm** = `30` → Đặt. ✅ Vì máy lạnh hỏng, nhiệt tủ lên quá 50 °C thì tủ **FAULT `CABINET_TEMPERATURE`**.
5. Bấm **Về trạng thái chuẩn**, chờ nhiệt hạ dưới 50 °C, rồi **Reset FAULT** trên Web.

### Bài 4: Station chia 40 kW cho 3 tủ
1. Web: **REMOTE** → Đổi chế độ.
2. Station: bấm **+40 kW** → **▶ Chạy**.
3. Web: **Enable**.
4. ✅ Cả 3 thẻ đều **Sẵn sàng**, tổng "Thực tế" khoảng 40 kW, thẻ `tu1` có ô PCS gần bằng phần được chia.
5. Station: **■ Dừng**. Web: **MAINTENANCE**.

### Bài 5: Cloud ra lệnh 10 kW trong 30 s
1. Kiểm tra Station đang **Dừng**.
2. Web: **REMOTE** → Đổi chế độ.
3. Cloud: nhập `10000` W, `30` s → **▶ Gửi lệnh**.
4. Web: **Enable**.
5. ✅ Ô PCS trên Cloud hiện 10.0 kW. Sau 30 s, Cloud tự trả lease và PCS về 0.
6. Web: **MAINTENANCE**.

### Bài 6: Mất kết nối thì tủ tự dừng
1. Làm Bài 5 nhưng đặt `300` s.
2. Trong lúc đang chạy, **đóng cửa sổ đen "Cloud"**.
3. ✅ Khoảng 5 s sau (một TTL), PCS tự dừng. Tủ không chạy tiếp khi mất kết nối.
4. Bấm đúp `run_laptop.bat` để mở lại, hoặc chạy `python laptop_tools/cloud_ui.py`.

### Bài 7: Station và Cloud không giành quyền của nhau
1. Làm Bài 4 tới bước 4 (Station đang chạy).
2. Trên Cloud, bấm **▶ Gửi lệnh**.
3. ✅ Cloud báo "lease REMOTE đang thuộc nguồn khác". Station vẫn tiếp tục điều khiển bình thường.

---

## 9. Khi gặp sự cố

| Hiện tượng | Nguyên nhân thường gặp | Cách xử lý |
|---|---|---|
| Web hiện **MẤT KẾT NỐI CORE** | Dịch vụ Core trên Pi đang khởi động lại hoặc bị lỗi | Chờ 10 s. Nếu không hết: `ssh` vào Pi, chạy `sudo systemctl restart zoe-ems-core` |
| Web không mở được | Pi chưa bật hoặc sai mạng | Ping 192.168.4.108 |
| Preflight báo `pcs/bms/di data: no channels` sau khi cắm lại | **ESP được router cấp IP mới** (DHCP), Pi vẫn gọi IP cũ | Xem IP của ESP ở góc trên trang Bench, sửa `pcs/bms/di host` trong `config/site.bench.yaml` rồi deploy lại với `--bench-config`. Cách triệt để: **đặt IP cố định cho ESP trên router** (DHCP reservation). |
| Bấm **Enable** báo *active lease required* | Chưa có lease | Ở LOCAL: Cấp lease. Ở REMOTE: cho Station hoặc Cloud gửi lệnh trước |
| Bấm **Enable** báo *clear FAULT…* | Đang có FAULT hoặc đang ở MAINTENANCE | Reset FAULT, đổi chế độ |
| FAULT **PCS_COMMAND_UNKNOWN** hoặc **PCS_STOPPED_UNEXPECTEDLY** | WiFi giữa Pi và ESP chập chờn, khiến một lệnh xuống PCS không có trả lời. Core chọn dừng cho an toàn. | **Reset FAULT** rồi làm lại. Hay gặp hơn khi WiFi yếu; tủ thật dùng dây nên ít gặp. |
| FAULT **DI_FIRE / DI_GAS / DI_FLOOD / DI_MCCB** | Bench đang bật báo động | Tắt báo động trên Bench, rồi Reset FAULT |
| FAULT **CABINET_TEMPERATURE** | Nhiệt tủ quá cao (Bench đang cộng nhiệt) | Bench: Về trạng thái chuẩn, chờ nhiệt hạ, Reset FAULT |
| Bench báo "Không mở được COM15" | Serial Monitor đang mở, hoặc chưa cắm ESP | Đóng Serial Monitor, cắm lại cáp |
| Station hoặc Cloud hiện "MQTT/Broker: mất" | Pi tắt, hoặc thiếu file trong `laptop_tools/secrets/` | Kiểm tra Pi; file `web.crt`, `station.pass`, `cloud.pass` phải có |
| Thẻ Station có chữ "lease REMOTE đang thuộc nguồn khác" | Cloud đang giữ lease | Bấm Trả lease bên Cloud |
| Cloud có chữ "lease … nguồn khác (station?)" | Station đang Chạy | Bấm ■ Dừng bên Station |
| Trang laptop mở chậm khi gõ `localhost` | Windows thử IPv6 trước | Dùng `127.0.0.1` thay cho `localhost` |

Xem log trên Pi: `journalctl -u zoe-ems-core -f`. Các dịch vụ khác là `zoe-ems-web`, `zoe-ems-guard` và `zoe-ems-cloud`.

---

## 10. Tắt hệ thống

1. Web EMS: bấm **0** (nếu đang chạy), **Thu hồi**, chọn **MAINTENANCE**.
2. Bench: bấm **Về trạng thái chuẩn**.
3. Station: **■ Dừng** (nếu đang chạy). Đóng 3 cửa sổ đen trên laptop.
4. Tắt Pi đúng cách: `ssh ggpower@192.168.4.108` rồi `sudo poweroff`. Chờ đèn xanh trên Pi tắt hẳn rồi mới rút điện.

---

### Phụ lục: tài liệu khác
- Kỹ thuật, cài đặt, deploy, cập nhật phần mềm: [README.md](../README.md)
- Chi tiết công cụ trên laptop: [laptop_tools/README.md](../laptop_tools/README.md)
- Thay đổi kiến trúc và câu hỏi cho mentor: [Ghi_nhan_thay_doi_kien_truc_Phase1.md](Ghi_nhan_thay_doi_kien_truc_Phase1.md)
