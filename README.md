# ZOE EMS Phase 1

Demo một PCS/BMS và công tơ ADW300 giả lập trên ESP, điều khiển từ Raspberry Pi 4. Hai dịch vụ điều khiển là Core và Guard. Các dịch vụ phụ trên Pi gồm Web (HTTPS), zoe-ems-cloud (MQTT), config-apply, update-apply và failed@. Trên laptop có Bench/Station/Cloud UI và chế độ demo không cần Pi (xem `laptop_tools/README.md`). Cấu hình mặc định dành cho bench, cần điền endpoint và xác nhận cực tính DO3 trước khi cấp quyền chạy.

| Đường dẫn | Nội dung |
| --- | --- |
| zoe_ems/core/ | Channel, Cycle, Strategy, Safety, Arbiter, SQLite và Local API |
| zoe_ems/guard/ | Heartbeat độc lập và GPIO dừng |
| config/, systemd/ | YAML mẫu; unit Core, Guard, Web, Cloud, config-apply, update-apply, failed@ |
| laptop_tools/ | Bench UI (9001), Station UI (9002), Cloud UI (9003), demo không cần Pi (9000) |
| scripts/ | Cài đặt Pi, simulator ngoài core và smoke test Linux |
| tests/ | Kiểm thử Phase 1 |
| docs/Huong_dan_van_hanh.md | **Bắt đầu từ đây:** hệ thống làm gì, cách chạy, các chức năng |
| docs/ESP_SIMULATOR_CONTRACT.md | Bảng thanh ghi và sơ đồ DO3 cho ESP |

## Chạy trên máy dev Linux

Tại thư mục gốc dự án, tạo môi trường và chạy bộ test. Script smoke tạo cấu hình tạm, khởi động simulator TCP/PTY, hai tiến trình EMS và CLI qua Unix socket. DO3 trong smoke ghi trạng thái ra log. Bộ test trên Windows vẫn chạy các kịch bản TCP, SQLite và watchdog bằng loopback, riêng PTY cần Linux.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m unittest discover -v
python -m scripts.demo_smoke
```

Để chạy simulator riêng và thao tác CLI thủ công, dùng `python -m scripts.bench_sim --port 15020`. Copy hai file YAML vào thư mục cấu hình dev. Đặt host 127.0.0.1, port 15020 cho PCS/BMS/DI và điền PTY mà simulator in ra. Thêm `parity: N` trong mục meter chỉ khi dùng PTY. Đặt paths.runtime và paths.database vào thư mục tạm riêng, điền user hiện tại cho cả hai trường ipc. Mở hai terminal tại gốc dự án, chạy lần lượt:

```sh
python -m zoe_ems.guard.daemon --config /path/to/dev-config --bench-gpio
python -m zoe_ems.core.daemon --config /path/to/dev-config
```

Đọc trạng thái bằng `python -m zoe_ems.cli --socket /path/to/run/core.sock status`.

## Triển khai trên Pi 4

1. **Cài lần đầu** (cần Internet cho apt): copy dự án vào thư mục staging trên Pi Debian 13 aarch64, rồi chạy `sudo bash scripts/install_pi4.sh`. Script tạo /opt/zoe-ems, /etc/zoe-ems và /var/lib/zoe-ems.
2. **Cấu hình:** điền IP, port, unit, đường serial, chip/line GPIO vào /etc/zoe-ems/site.yaml. Với bench, dùng `config/site.bench.yaml` và `config/safety.bench.yaml`. Mỗi tham số trong safety.yaml có nhãn nguồn gốc:
   - `[ARCH]`: theo kiến trúc;
   - `[DESIGN]`: lựa chọn của dự án;
   - `[DEVICE]`: phải lấy theo datasheet thiết bị thật.
3. **Cập nhật code (không cần Internet):** cài bằng gói đã ký (xem mục "Cập nhật có ký số" bên dưới):
   `sudo bash scripts/deploy_pi4.sh --package zoe-ems-<ver>.zpkg [--trust-key keys/zoe-sign.pub.pem] [--bench-config]`.
   `--dev-code` chép thẳng code chưa ký và chỉ dành cho máy dev. Script chạy test, kiểm tra config, cài unit, TLS và broker, rồi cài gói vào slot A/B có kiểm tra sức khỏe. Khi có `--bench-config`, script còn chạy `config-adopt`.
4. **Kiểm tra trước khi demo:** `sudo /opt/zoe-ems/venv/bin/python scripts/preflight_pi4.py`. Script kiểm tra config, ba dịch vụ, đồng hồ NTP, memory cgroup, chip GPIO, cổng RS485, chất lượng dữ liệu PCS/BMS/meter/DI và chốt FAULT. In `READY` khi mọi thứ ổn.
5. **Memory cgroup:** Raspberry Pi OS tắt memory cgroup mặc định, khiến `MemoryMax` không có tác dụng. Thêm `cgroup_enable=memory cgroup_memory=1` vào cuối dòng `/boot/firmware/cmdline.txt` rồi reboot. Bench đã bật ngày 2026-12-07.
6. **ESP32:** đặt DHCP reservation trên router cho ESP, vì mỗi lần đổi IP thì Core mất thiết bị. Nếu preflight báo lỗi Modbus TCP, kiểm tra IP trước tiên.

Xem log bằng `journalctl -u zoe-ems-core -u zoe-ems-guard -f`. Chỉ tài khoản vận hành mới nên thuộc nhóm zoe-ems. Thao tác CLI:

```sh
cd /opt/zoe-ems
sudo venv/bin/python -m zoe_ems.cli status
sudo venv/bin/python -m zoe_ems.cli mode LOCAL
sudo venv/bin/python -m zoe_ems.cli grant LOCAL 1800
# Đợi status báo reconciled=true, xử lý nguyên nhân FAULT nếu có.
sudo venv/bin/python -m zoe_ems.cli enable
sudo venv/bin/python -m zoe_ems.cli set LOCAL TOKEN_TU_GRANT 50000 --ttl 8
sudo venv/bin/python -m zoe_ems.cli grant LOCAL 1800 --renew TOKEN_TU_GRANT   # gia hạn, PCS không dừng
sudo venv/bin/python -m zoe_ems.cli status
sudo venv/bin/python -m zoe_ems.cli stop
```

Khởi động luôn vào MAINTENANCE với khóa phát lệnh. Đổi mode/cấp lại hoặc thu hồi lease đều yêu cầu xác nhận PCS về trạng thái dừng rồi enable lại. `reset` chỉ xóa FAULT khi dữ liệu an toàn và đã đối chiếu dừng. `enable` là thao tác riêng. Để thử REMOTE, đổi mode rồi grant REMOTE và gửi set REMOTE qua CLI cục bộ. Từ xa trong demo chỉ là nguồn giả.

Mẫu thay DI Modbus bằng GPIO:

```yaml
di:
  type: gpio
  chip: /dev/gpiochip0
  fire:  {line: 5, active_low: true}
  gas:   {line: 6, active_low: true}
  flood: {line: 13, active_low: true}
  mccb:  {line: 19, active_low: true}
```

Các line cần mạch đầu vào và bias ngoài phù hợp trạng thái trip. DI GPIO đánh thức bảo vệ theo cạnh tín hiệu, đồng thời được kiểm tra mức định kỳ. Với DI Modbus, bảo vệ xử lý ngay khi lần đọc nhận được trip hoặc thiếu dữ liệu.

## Web (HTTPS + đăng nhập, M2)

`deploy_pi4.sh` bật Web cùng Core và Guard. Truy cập **`https://<IP_PI>:8443`** từ LAN bench. Lần deploy đầu, script tạo chứng chỉ tự ký trong `/etc/zoe-ems/tls/` (root, 0600) và in ra fingerprint SHA-256. Trình duyệt sẽ cảnh báo chứng chỉ, khi đó so fingerprint rồi chấp nhận. Xóa thư mục `tls/` rồi deploy lại để tạo chứng chỉ mới. systemd chuyển key cho Web qua `LoadCredential`, nên user động của Web không đọc trực tiếp được `/etc/zoe-ems/tls`. Không còn cổng HTTP 8080.

- **Đăng nhập.** Dùng tài khoản của configapi (M1). Phiên nằm trong cookie `HttpOnly; Secure; SameSite=Strict`, trang không đọc được token. Web gắn token vào mọi lệnh gửi tới Core, và Core kiểm tra vai trò:

  | Vai trò | Được làm |
  |---|---|
  | viewer | xem trạng thái |
  | operator | đổi chế độ, lease, SET_P, lịch, Reset, Enable |
  | engineer | thêm soạn nháp, duyệt và áp dụng cấu hình |
  | admin | thêm duyệt nháp đổi `safety.yaml` và quản lý người dùng |

  Audit ghi tên người dùng (`user`). Lệnh không có token (CLI trên Pi) vẫn dùng quyền socket như Phase 1.
- **STOP luôn dùng được, kể cả ở màn đăng nhập.** Đây là thiết kế fail-safe.
- **Phiên mất khi Core khởi động lại**, kể cả sau khi áp dụng cấu hình, vì phiên chỉ lưu trong RAM của Core. Trang sẽ quay lại màn đăng nhập.
- **Panel "Cấu hình có quản trị".** Hiện danh sách phiên bản. Bấm vào một bản để xem diff và các nút Duyệt, Từ chối, Áp dụng, Quay về. Nút nào không hợp vai trò hoặc luật 4 mắt thì bị tắt, và Core vẫn kiểm tra lại. Khung soạn nháp nhận mỗi dòng một thay đổi `site|safety khóa.chấm giá_trị`.
- **Panel "Tài khoản".** Đổi mật khẩu của chính mình. Admin thêm hoặc khóa người dùng ở đây.

Nếu không cần Web, chạy `sudo systemctl disable --now zoe-ems-web.service`. Nếu không cần Web, chạy `sudo systemctl disable --now zoe-ems-web.service`. Web chạy riêng, dùng group `zoe-ems` để gọi LocalApi qua Unix socket và có giới hạn 64 MiB.

Nếu Pi đã chạy Core và Guard, cài riêng Web từ thư mục staging để giữ hai dịch vụ đang hoạt động:

```sh
sudo install -d /opt/zoe-ems/zoe_ems/web/static
sudo install -m 0644 zoe_ems/web/*.py /opt/zoe-ems/zoe_ems/web/
sudo install -m 0644 zoe_ems/web/static/* /opt/zoe-ems/zoe_ems/web/static/
sudo install -m 0644 systemd/zoe-ems-web.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start zoe-ems-web.service
```

Để chạy trực tiếp trên Pi, dùng Python trong venv của dự án. Từ thư mục cài đặt hoặc thư mục gốc dự án, chạy:

```sh
python -m zoe_ems.web.server --host 127.0.0.1 --port 8443 --cert web.crt --key web.key
# chỉ để dev, không TLS:
python -m zoe_ems.web.server --host 127.0.0.1 --port 8080 --insecure-http
```

Trên máy dev Linux với Core dùng socket riêng, thêm `--socket /path/to/run/core.sock` và mở `http://127.0.0.1:8080`. Dùng địa chỉ bind `127.0.0.1` khi chỉ thử trên máy dev. Có thể chạy Web riêng trên Windows để xem trạng thái mất Core. Các bài kiểm thử dùng LocalApi giả lập qua Unix socket trên Linux và TCP loopback riêng trong test khi Python thiếu AF_UNIX. Cổng Web cho phép các máy có đường tới cổng điều khiển qua LocalApi, vì vậy chỉ bật trên LAN bench tin cậy.

Web xếp các khối theo sơ đồ kiến trúc: Strategy L4 → Safety L3 → Arbiter, cạnh đó là Guard L2 và DO3. Trang hiển thị luật đang chạy, lệnh yêu cầu và lệnh được duyệt kèm lý do kẹp, thanh SOC có vạch min/max, cùng nhật ký audit gần nhất (`GET /api/events`) và hash cấu hình. Panel "Lịch AUTO" cho thêm, xóa và áp dụng các khung giờ (bắt đầu, kết thúc, W, dương là xả). Core kiểm tra bằng cùng quy tắc với `site.yaml` và ghi audit `schedule_changed`. Lịch chỉ áp dụng được khi hệ thống chưa Enable, và là **lịch tạm trong RAM**: restart Core thì quay về lịch trong `site.yaml`. Các tham số Strategy khác (ngưỡng cắt đỉnh, ramp) chỉ đọc trên Web. Muốn đổi, sửa YAML rồi restart Core. Để demo trên bench, dùng `config/site.bench.yaml` (ramp 5 kW/chu kỳ, ngưỡng cắt đỉnh 60 kW) làm `/etc/zoe-ems/site.yaml`.

Unit Core đặt `WatchdogSec=5`. Core chỉ báo `WATCHDOG=1` khi cả ba luồng cycle, safety và writer còn tiến độ, nên systemd khởi động lại Core khi bị treo. Trong lúc đó Guard vẫn giữ DO3 ở STOP.

Mã lease và bộ đếm hiển thị cho quyền được cấp trong tab hiện tại. Nếu cấp quyền qua CLI hoặc tab khác, giao diện thấy nguồn quyền từ Core. STOP trên Web là yêu cầu dừng qua Core. Khi Core mất kết nối, kiểm tra Guard và tín hiệu DO3 trên Pi để xác nhận tác động.

## EMS Cloud qua MQTT (zoe-ems-cloud, M3)

**Thành phần**
- `zoe-ems-cloud` là adapter northbound, chạy thành tiến trình riêng (giống Guard). Adapter chỉ nói chuyện với Core qua LocalApi với `origin=cloud`, nên mọi lệnh từ cloud đều đi qua Safety L3 và Arbiter.
- Client MQTT 3.1.1 tự viết (`zoe_ems/mqtt.py`), không cần pip.
- Trên bench, broker Mosquitto chạy ngay trên Pi để đóng vai EMS Cloud. Khi triển khai thật, broker thuộc về cloud; chỉ cần sửa `broker.*` trong `/etc/zoe-ems/cloud/cloud.yaml`.

**Cài đặt.** Chạy một lần `sudo apt install mosquitto`, rồi `deploy_pi4.sh`. Script sẽ:
- tạo user broker `gateway` cho adapter và `cloud` cho EMS Cloud, mật khẩu ngẫu nhiên;
- ghi mật khẩu của `cloud` vào `/etc/zoe-ems/cloud/ems-cloud.pass` (chỉ root đọc được);
- mở cổng 1883 chỉ cho localhost, và cổng 8883 có TLS cho LAN (dùng cùng chứng chỉ với Web). File ACL tách quyền đọc/ghi của hai user.

**"Giao thức ZOE" bản tạm v1** (chờ tài liệu từ mentor). Mọi topic có tiền tố `zoe/<site_id>/`. Gói tin gửi lên có dạng `{"v":1,"site","ts","type","data"}`.

| Topic | Chiều | Nội dung |
|---|---|---|
| `status` | gateway → cloud | retained, `online` hoặc `offline` (offline là MQTT will) |
| `telemetry` | gateway → cloud | QoS 0, mỗi 5 s: chế độ, Enable, SOC, P lưới, P PCS, lệnh, luật, phiên bản cấu hình |
| `event` | gateway → cloud | QoS 1, mỗi bản ghi audit một gói, có `id` để cloud loại bản trùng |
| `cmd` | cloud → gateway | `{"v":1,"id","ts","action",...}`. `action` là `status`, `stop`, `grant {seconds, lease?}`, `set {power_w, ttl, lease}` hoặc `revoke` |
| `reply` | gateway → cloud | `{"id","ok","error" hoặc kết quả}` |

**Luật** (Core kiểm tra, adapter kiểm tra lần nữa):
- Cloud chỉ dùng được nguồn REMOTE.
- Cloud không đổi được chế độ, không Enable hay Reset được, và không thu hồi được lease LOCAL.
- Người vận hành tại trạm phải chọn chế độ REMOTE và Enable thì lệnh cloud mới có tác dụng (local-first).
- Lệnh có `ts` lệch quá 30 s bị từ chối. Lệnh trùng `id` bị bỏ qua.
- Mất adapter hoặc mất broker thì setpoint REMOTE hết TTL và PCS dừng.

**Giả lập EMS Cloud từ máy dev.** Chép `/etc/zoe-ems/tls/web.crt` và `ems-cloud.pass` về thư mục hiện tại (tên file là `cloud.pass`), rồi chạy:

```sh
python scripts/cloud_sim.py --host <IP_PI> watch                                   # xem telemetry và event
python scripts/cloud_sim.py --host <IP_PI> run --power 10000 --ttl 5 --seconds 30  # lease REMOTE, giữ SET_P, thu hồi
python scripts/cloud_sim.py --host <IP_PI> stop
```

## ems-station: chia công suất cho nhiều tủ (M4)

**Vị trí.** `zoe_ems/station.py` là bộ điều khiển cấp trạm, đứng ngoài các gateway như trong sơ đồ. Station nhận một mục tiêu công suất tổng (dương là xả, âm là sạc) và chia cho các tủ mỗi giây. Tủ thật là một gateway ZOE, station nói chuyện với nó qua MQTT ở topic `zoe/<site>/station/cmd` với `origin=station`, nên chịu cùng giới hạn như cloud. Tủ ảo là mô hình SOC chạy ngay trong station, để demo nhiều tủ khi chỉ có một Pi.

**Cách chia.** Chỉ những tủ đang ở REMOTE, đã Enable, không FAULT, có dữ liệu mới và còn trong cửa sổ SOC mới được chia.
- Khi xả, trọng số là `giới hạn × (SOC − soc_min)`. Khi sạc, trọng số là `giới hạn × (soc_max − SOC)`. Nhờ vậy SOC các tủ dần bằng nhau.
- Mỗi tủ bị kẹp ở giới hạn của nó. Với tủ thật, giới hạn lấy từ BMS qua telemetry. Phần dư được chia lại cho các tủ khác.
- Phần không tủ nào nhận được thì báo là "thiếu".

**Lease.**
- Station xin lease REMOTE một lần. Sau đó chỉ gia hạn, và gửi SET_P mỗi chu kỳ với TTL 3 s.
- **Station không giành lại lease.** Status và telemetry có `lease_id`, là hash ngắn của token. Nếu lease REMOTE thuộc nguồn khác (cloud chẳng hạn), station đánh dấu tủ đó là không sẵn sàng và chờ.
- Core từ chối gia hạn bằng token đã hết hiệu lực (`lease to renew is no longer valid`), thay vì lặng lẽ cấp lease mới. Muốn nhận quyền thì phải xin lease mới một cách rõ ràng.
- Station chết thì mỗi tủ dừng sau một TTL. Khi kết thúc bình thường, station trả lease.

**Cách chạy.** Deploy tạo user broker `station`, mật khẩu ở `/etc/zoe-ems/cloud/ems-station.pass`. Chép file này thành `station.pass` cùng với `web.crt`, rồi chạy:

```sh
python -m zoe_ems.station --config config/station.bench.yaml --target 40000 --seconds 60
```

Người vận hành tại trạm vẫn phải chọn REMOTE và Enable cho tủ thật.

## Hành vi điều khiển

- **Lease là phiên làm việc của người vận hành**, tối đa `lease_max_s` (3.600 s):
  - Cấp lease mới, tức là bàn giao quyền, thì luôn dừng PCS.
  - Người đang giữ lease gửi kèm mã của mình thì được **gia hạn mà PCS không dừng**. Trên Web, nút tự đổi thành "Gia hạn lease".
- **TTL của SET_P là cơ chế dead-man:**
  - Ô "Giữ lệnh" trên Web tự gửi lại lệnh sau mỗi 0,4×TTL. Gửi lại cùng công suất chỉ kéo dài TTL, không ghi thêm dòng audit.
  - Đóng tab hoặc mất mạng thì PCS dừng sau một TTL.
  - TTL tối đa là `manual_ttl_max_s`.
  - Ví dụ: sạc 1 giờ, hoặc sạc tới khi đầy, bằng cách cấp lease 3.600 s, gửi SET_P âm và để tab mở.
- **Dừng mềm theo SOC (L4):** trong khoảng `soc_taper_pct` trước `min_soc`/`max_soc`, Strategy giảm công suất tuyến tính, về 0 W khi còn cách ngưỡng 0,5%. Sạc "tới đầy" vì vậy dừng êm ở khoảng 89,5% thay vì FAULT.
- **Cắt đỉnh có nạp lại:** khi `recharge: true`, tải thấp hơn `peak_target_w − recharge_band_w` thì nạp, tối đa `recharge_max_w`. Khoảng trễ này tránh dao động giữa xả và nạp.
- **Derate ở L3:** khi giới hạn thay đổi dưới một điểm đặt đang chạy (BMS giảm, SOC chạm ngưỡng, khoảng trống chống phát ngược thu hẹp):
  - Arbiter gửi ngay lệnh đã kẹp và ghi audit `derate`.
  - Chỉ FAULT nếu sau `derate_grace_s` PCS vẫn ở ngoài miền cho phép.
- **Dữ liệu thiếu khi đang nghỉ:** khi PCS dừng và chưa Enable, `*_DATA_INVALID` không chốt FAULT, chỉ chặn Enable. Khi đã Enable thì vẫn FAULT như cũ.
- **Kết nối Modbus TCP:** mỗi thiết bị giữ một kết nối lâu dài, có khóa. Có lỗi thì đóng kết nối, lần sau tự kết nối lại.
- **KEEPALIVE:** một lần mất KEEPALIVE chỉ được đếm (`keepalive_lost`), không FAULT, vì nó không đổi điểm đặt. Nếu mất liên tục, L1 trên ESP dừng PCS và L3 báo `PCS_STOPPED_UNEXPECTEDLY`.
- **Đồng hồ:** Pi không có RTC. Khi kernel báo chưa đồng bộ NTP (`adjtimex`), AUTO bỏ qua các khung lịch, chỉ cắt đỉnh.
- **Audit:** mục `audit` trong site.yaml quy định thời gian lưu giữ:
  - Sự kiện thường xuyên (`pcs_result`, `manual_request`, `derate`, …) giữ `routine_days`.
  - Sự kiện bảo vệ và vận hành (fault, mode, enable, lease, boot) giữ `keep_days`.
  - Khi vượt `max_rows`, các sự kiện thường xuyên cũ nhất bị xóa trước.
  - Core dọn mỗi giờ, checkpoint WAL và giới hạn file WAL ở 4 MiB.

## Cấu hình có quản trị (configver + configapi, M1)

Từ M1, không sửa tay `/etc/zoe-ems/*.yaml` nữa. Mọi thay đổi đi theo luồng draft → duyệt → áp dụng:

- **Phiên bản:** mọi phiên bản `site.yaml` + `safety.yaml` nằm trong `/var/lib/zoe-ems/config.db`. Lần boot đầu, Core nhập file đang chạy thành v1. Mỗi lần boot, Core so hash các file trong `/etc` để biết đang chạy phiên bản nào. Status có `configver.applied`; nếu ai đó sửa tay file thì `managed: false`.
- **Vai trò:**

  | Vai trò | Được làm |
  |---|---|
  | viewer | xem danh sách và chi tiết phiên bản |
  | operator | như viewer (vận hành, không đổi cấu hình) |
  | engineer | tạo draft, rollback, duyệt/từ chối draft của người khác, áp dụng |
  | admin | như engineer, thêm quản lý user và duyệt thay đổi `safety.yaml` |

- **Ba luật:**
  - *Bốn mắt:* người tạo draft không tự duyệt được.
  - *Khóa bảo vệ:* draft đổi `safety.yaml` phải được admin duyệt.
  - *Chỉ áp dụng khi PCS dừng và chưa Enable.* Trong lúc chờ áp dụng, Enable bị chặn.
- **Áp dụng:** Core ghi bản đã duyệt vào `/var/lib/zoe-ems/config-apply/`. `zoe-ems-config-apply.path` (chạy bằng root) kiểm tra hash, validate, cài vào `/etc` (giữ bản trước là `.prev`), rồi restart Core. Core boot vào MAINTENANCE như mọi lần. Nếu lỗi, không file nào bị thay, Core ghi audit `config_apply_failed` và tiếp tục chạy bản cũ.
- **Rollback** là một draft lấy nội dung từ phiên bản đã từng chạy, vẫn phải qua duyệt.
- **Lưu ý:** file trong `/etc` sau khi áp dụng do configver sinh ra nên không còn chú thích. Bản có chú thích nằm ở `config/*.yaml` trong repo.

```sh
cd /opt/zoe-ems
sudo venv/bin/python -m zoe_ems.cli user-add admin admin            # root, lần đầu: nhập mật khẩu
sudo venv/bin/python -m zoe_ems.cli login admin                     # trả về token
sudo venv/bin/python -m zoe_ems.cli user-add --token T alice engineer
sudo venv/bin/python -m zoe_ems.cli config-draft --token TA --set site:strategy.peak_target_w=50000 --note "giảm ngưỡng"
sudo venv/bin/python -m zoe_ems.cli config-show --token TB 2
sudo venv/bin/python -m zoe_ems.cli config-approve --token TB 2     # người khác duyệt
sudo venv/bin/python -m zoe_ems.cli config-apply --token TB 2
sudo venv/bin/python -m zoe_ems.cli config-list --token TB
sudo venv/bin/python -m zoe_ems.cli config-rollback --token TB 1
sudo venv/bin/python -m zoe_ems.cli user-password --token T alice   # đổi mật khẩu
```

`sudo` xóa biến môi trường, nên truyền token bằng `--token`. Lịch AUTO chỉnh trên Web vẫn là lịch tạm trong RAM, không đi qua configver.

## Nghiệm thu trên Pi

- Quan sát DO3 dừng từ lúc boot, khi treo core hoặc guard chết, khi tháo dây tín hiệu và khi Pi mất điện. Đo thời gian guard tác động và timeout L1 trên ESP riêng.
- Chạy kịch bản xả/sạc yêu cầu ±50.000 W với giới hạn ±30.000 W. Xem ACK, G2/G4, trạng thái PCS và công suất đo trong status/audit.
- Bơm DI sau đầu Cycle, đóng băng sequence ADW300 và làm sai N-mag. Sau khi core báo FAULT, giải nguyên nhân, restart và xác nhận thao tác reset và enable riêng.
- Đo RAM peak và memory.events từ cgroup của core dưới tải demo. Xem nhiệt độ, disk, cycle lateness và missed cycles qua CLI. Khi còn ít dung lượng, chương trình giảm telemetry rồi chốt DISK_LOW tại ngưỡng cấu hình. Ghi đĩa quan trọng theo sự kiện và chuyển trạng thái. Lần refresh PCS và KEEPALIVE không tạo bản ghi audit riêng, trừ khi KEEPALIVE bị mất (`KEEPALIVE_LOST`).
- Thử cắt nguồn có kiểm soát với thẻ demo để kiểm replay outbox. Trạng thái khóa lúc boot áp dụng cả khi mất điện trước commit. Các ngưỡng của safety.yaml là thông số bench cần xác nhận lại khi dùng thiết bị thật.

## Hồ sơ thiết bị và HVAC (M5)

- **Hồ sơ thiết bị:** địa chỉ và cách giải mã thanh ghi nằm trong `zoe_ems/profiles/*.yaml`, và site.yaml chọn hồ sơ qua khóa `profile`. Bản `zoe261_bench.yaml` là hồ sơ tạm, khớp với ESP. Khi có datasheet thật, chỉ cần viết hồ sơ mới mà không sửa code. Kiểu trường có `u16`, `s16`, `s32`, `bits`; tùy chọn có `div`, `allowed`, `mask`, `min`.
- **HVAC:** thiết bị là unit RTU 3 trên cùng bus RS485 với công tơ. Supervisor bật hoặc tắt làm mát và hút ẩm theo trễ, với các ngưỡng `hvac.cooling_on_c/off_c` và `dehum_on_pct/off_pct` trong site.yaml. HVAC là thiết bị phụ: mất dữ liệu HVAC chỉ sinh cảnh báo, không dừng PCS.
- **Bảo vệ nhiệt tủ:** vượt `cabinet_temp_warn_c` thì sinh cảnh báo; vượt `cabinet_temp_trip_c` thì Safety chốt FAULT `CABINET_TEMPERATURE`.
- **Cảnh báo:** status có `alarms`, và mỗi lần một cảnh báo bật hoặc tắt đều được ghi audit.
- **Lệnh ESP để thử:** `heat <W>`, `humidity <%>`, `hvac_fault 0|1`.

## Cập nhật có ký số A/B (M6)

```sh
python scripts/make_package.py keygen keys                   # một lần; giữ kín keys/zoe-sign.pem
python scripts/make_package.py build 1.20261207.1500 --key keys/zoe-sign.pem --out dist
sudo /opt/zoe-ems/venv/bin/python -m zoe_ems.update status
sudo /opt/zoe-ems/venv/bin/python -m zoe_ems.update install gói.zpkg   # PCS phải đang dừng
sudo /opt/zoe-ems/venv/bin/python -m zoe_ems.update rollback
sudo /opt/zoe-ems/venv/bin/python -m zoe_ems.update revoke <key_id>
```

Trước khi cài, `update` kiểm tra:
- chữ ký và danh sách khóa thu hồi;
- phiên bản phải mới hơn bản đang chạy;
- hash của gói và của từng file;
- mọi file Python biên dịch được.

Sau đó `update` chuyển symlink `/opt/zoe-ems/zoe_ems` sang slot còn lại, restart các dịch vụ và theo dõi sức khỏe trong 40 s. Nếu không đạt, nó tự quay về slot cũ.

**Cài qua Web (tab Cập nhật, chỉ admin):**
1. Web hỏi Core `update_begin`. Core kiểm vai trò admin và PCS đang dừng; nếu từ chối, Web trả 409.
2. Web ghi gói vào `/var/lib/zoe-ems-web/upload.zpkg` và tính sha256.
3. Core ghi `/var/lib/zoe-ems/update-apply/request.json`.
4. `zoe-ems-update-apply.path` kích unit root chạy `update apply-request`. Unit này kiểm sha/size, cài hoặc rollback, rồi ghi `result.json`.

Web và Core không có quyền root. Khóa tin cậy chỉ root thêm được, trong `/etc/zoe-ems/trust/`.

## Vận hành (M7)

- Mỗi unit có `OnFailure=zoe-ems-failed@%n`. Khi một unit hỏng, sự cố được ghi vào journal ở mức CRIT, vào `/var/lib/zoe-ems-failed/failures.jsonl` và vào audit của Core. Status hiện 5 sự cố gần nhất trong `unit_failures`.
- Tài khoản hệ thống được khai báo trong `sysusers.d`. Journal lưu bền, tối đa 200 MB, giữ 30 ngày.
- Chạy `--bench-gpio` hoặc dùng GPIO giả phải có file miễn trừ `/etc/zoe-ems/guard-waiver.json` với nội dung `{reason, host, expires, by}`, hạn tối đa 30 ngày. Hết hạn thì Guard không chạy.
