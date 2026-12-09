# Đề xuất Kiến trúc Logic EMS cho BESS

**Bản thiết kế theo 15 chức năng của EMS Local, dùng để thảo luận với mentor và trưởng phòng**

Đề xuất tổ chức EMS tại trạm thành **bốn nhóm chức năng và bảy nhóm thực thi**. Thiết bị hiện trường cung cấp số đo và thực hiện lệnh. Edge tại trạm giữ quyền duyệt điểm đặt và tiếp tục vận hành khi mất Internet. Đường bảo vệ phần cứng tác động trực tiếp tại hiện trường. Phần mềm Edge có nhánh bảo vệ nhanh riêng để chặn lệnh và yêu cầu PCS dừng an toàn.

Phạm vi minh họa là **một trạm BESS** có BMS, PCS/Inverter, công tơ và hệ thống bảo vệ hiện trường. **Giảm đỉnh tải** là ví dụ kiểm chứng. Danh sách tín hiệu, giới hạn động, thời hạn phản hồi và hành vi thiết bị khi mất liên lạc sẽ được xác nhận trên thiết bị thực tế.

## 1. Bảng giải thích thuật ngữ

| Thuật ngữ | Hiểu đơn giản | Ví dụ trong tài liệu |
| --- | --- | --- |
| **Kiến trúc logic (Logical Architecture)** | Bản mô tả trách nhiệm của từng khối, thông tin trao đổi và cách chúng phối hợp. | Khối 5 duyệt điểm đặt, khối 2 là đầu mối gửi điểm đặt xuống PCS. |
| **EMS (Energy Management System)** | Hệ thống quản lý năng lượng, giám sát và quyết định cách vận hành. | Khi tải tăng, EMS tính công suất xả pin phù hợp. |
| **BESS (Battery Energy Storage System)** | Hệ thống lưu trữ điện bằng pin cùng thiết bị đi kèm. | Một trạm gồm pin, BMS, PCS, công tơ và các thiết bị bảo vệ. |
| **Device, Data, Meter, Relay** | Lần lượt là thiết bị hiện trường, dữ liệu, công tơ và rơ-le. | PCS là một thiết bị. Dữ liệu công tơ cho biết công suất lấy từ lưới. Rơ-le phát tín hiệu tác động khi phát hiện sự cố thuộc phạm vi bảo vệ. |
| **BMS (Battery Management System), cell** | BMS là bộ quản lý pin, theo dõi trạng thái và giới hạn pin. Cell là phần tử pin cơ bản trong cụm pin. | BMS có thể báo một cell quá nhiệt và cập nhật giới hạn xả của cụm pin. |
| **PCS (Power Conversion System), Inverter** | PCS là hệ thống biến đổi công suất để sạc/xả. Inverter là bộ nghịch lưu, cách gọi thường gặp ở thiết bị biến đổi dùng tại trạm. | PCS nhận yêu cầu xả 30 kW và trả lại công suất thực tế. |
| **PCCC** | Phòng cháy chữa cháy. | Hệ thống PCCC gửi trạng thái báo cháy để EMS hiển thị, đồng thời thực thi phần việc tại hiện trường theo thiết kế trạm. |
| **EMS Local, Edge** | Phần EMS chạy tại trạm, gần thiết bị. | Khi mất Internet, Edge vẫn đọc công tơ và điều độ theo luật tại chỗ. |
| **Backend, Cloud** | Backend là phần phục vụ phía sau giao diện. Cloud là môi trường máy chủ từ xa có thể chạy phần này. | Máy chủ Cloud nhận lịch sử của trạm và lưu gói cập nhật. |
| **UI (User Interface), UI Local** | Giao diện cho người dùng. UI Local là giao diện do Edge cung cấp tại trạm. | Kỹ sư mở UI Local để xem cảnh báo hoặc yêu cầu dừng. |
| **SCADA (Supervisory Control and Data Acquisition)** | Hệ thống giám sát và điều độ công nghiệp. | Phòng điều khiển nhà máy xem công suất BESS và gửi điểm đặt khi được cấp quyền. |
| **Modbus TCP, IEC 61850, OPC UA** | Các ví dụ về giao tiếp công nghiệp. Modbus TCP dùng TCP để vận chuyển dữ liệu Modbus theo thứ tự qua mạng. IEC 61850 chuẩn hóa cách mô tả và trao đổi dữ liệu điện lực. OPC UA là chuẩn trao đổi dữ liệu công nghiệp có cấu trúc. | Có thể dùng Modbus TCP để đọc thanh ghi, IEC 61850 để trao đổi trạng thái trong hệ thống điện hoặc OPC UA để xuất dữ liệu giám sát có tên và kiểu rõ ràng. |
| **I/O (Input/Output)** | Việc đọc dữ liệu vào và gửi lệnh ra. | Đọc công suất từ công tơ là đầu vào. Gửi điểm đặt xuống PCS là đầu ra. |
| **Channel** | Một điểm dữ liệu có ý nghĩa xác định, kèm đơn vị và thông tin chất lượng. | Điểm công suất tại điểm đấu nối mang giá trị 850 kW và mốc thời gian đo. |
| **Process Image** | Bản chụp dữ liệu dùng chung, giữ ổn định trong một lượt tính. | Bộ điều độ và bộ kiểm tra lệnh cùng dùng một bản chụp chứa giới hạn xả 30 kW. |
| **Cycle** | Một lượt điều khiển định kỳ gồm chốt dữ liệu, tính, duyệt và chuyển lệnh để gửi. | Đến đầu lượt tính, EMS lấy bản chụp mới rồi kiểm tra điểm đặt. |
| **Scheduler, Controller** | Scheduler sắp thứ tự xử lý. Controller là một khối thực hiện một nhiệm vụ điều khiển. | Bộ sắp thứ tự chạy bước áp giới hạn trước khi chốt kết quả của khối giảm đỉnh tải. |
| **Worker Thread, Async** | Luồng thực thi riêng và cách xử lý bất đồng bộ. Tác vụ gửi việc đi rồi tiếp tục theo nhịp của mình. | Vòng điều khiển chuyển một sự kiện cho luồng ghi Log rồi tiếp tục tính. |
| **Pub/Sub (Publish/Subscribe), Message Bus** | Phát/đăng ký nhận dữ liệu qua một kênh chung. Bên phát công bố sự kiện và các bên quan tâm nhận theo nhịp riêng. | Khi có cảnh báo, UI và Log đều nhận sự kiện mà mỗi bên xử lý độc lập. |
| **AI local, model** | AI local là phần trí tuệ nhân tạo chạy tại trạm. Model là mô hình dùng để tạo dự báo hoặc đề xuất. | Mô hình đọc lịch sử tải tại trạm và dự báo tải trong khoảng thời gian tiếp theo. |
| **Fallback** | Phương án dự phòng khi thiếu đầu vào hoặc một chức năng gặp lỗi. | Khi dự báo AI hết hạn, EMS chuyển sang luật cắt đỉnh dùng công tơ. |
| **CPU, RAM, Disk** | Lần lượt là bộ xử lý, bộ nhớ làm việc và ổ lưu dữ liệu của máy EMS. | Nếu AI dùng quá nhiều CPU hoặc RAM, EMS hạn chế tác vụ AI. Nếu Disk gần đầy, EMS giảm lưu số đo thường. |
| **Heartbeat, Watchdog** | Heartbeat là tín hiệu báo tiến độ hoặc còn hoạt động. Watchdog là bộ giám sát dùng tín hiệu đó để phát hiện treo và kích hoạt phục hồi. | Luồng AI ngừng báo tiến độ. Bộ giám sát khởi động lại riêng luồng AI sau khi đủ điều kiện. |
| **Timeout** | Thời gian chờ tối đa cho một phản hồi hoặc tín hiệu. | Hết thời gian chờ phản hồi PCS, EMS đánh dấu kết quả lệnh chưa xác nhận và đọc lại trạng thái. |
| **Log, Buffer** | Log là nhật ký. Buffer là bộ đệm giữ dữ liệu chờ xử lý hoặc gửi đi. | Log ghi ai yêu cầu xả pin. Bộ đệm giữ sự kiện trong lúc Cloud mất kết nối. |
| **Trip** | Tác động bảo vệ đưa thiết bị về trạng thái theo thiết kế an toàn của trạm. | Khi có sự cố đã được cấu hình, rơ-le tác động liên động hiện trường và EMS khóa phát lệnh. |
| **FRP (Fast Reverse Proxy), FRP Client, FRP Server, Tunnel** | FRP cung cấp đường hầm truy cập từ xa. Client tại trạm mở kết nối ra Server ở phía có địa chỉ truy cập được. Tunnel là đường truyền logic qua kết nối đó. | Kỹ sư mở UI Local qua FRP dù trạm thiếu IP tĩnh. IP là địa chỉ để nhận diện và định tuyến tới thiết bị trên mạng. |
| **OTA (Over-the-Air), OTA Agent, Rollback** | OTA là cập nhật qua mạng. OTA Agent là phần tải, xác minh và thực hiện cập nhật tại trạm. Rollback là quay về phiên bản đã dùng được. | Sau khi cài model mới, Edge kiểm tra kết quả. Nếu model lỗi, Edge quay về bản trước. |
| **Local-First** | Ưu tiên vận hành ngay tại trạm bằng dữ liệu, cấu hình và quyền cục bộ. | Cloud mất kết nối nhưng UI tại trạm và vòng điều độ vẫn chạy khi thiết bị còn sẵn sàng. |
| **OpenEMS** | Nền tảng quản lý năng lượng mã nguồn mở dùng làm mẫu tham khảo. | Kiến trúc này học cách dùng Channel, Process Image và Cycle từ OpenEMS. |
| **Mermaid, Sequence, kW** | Mermaid là cách viết sơ đồ bằng văn bản. Sequence là sơ đồ trình tự theo thời gian. kW là kilowatt, đơn vị công suất. | Sơ đồ trình tự cho thấy EMS duyệt 30 kW trước khi PCS nhận lệnh. |

Ví dụ về giao tiếp công nghiệp lấy theo các chuẩn được nêu trong yêu cầu. Loại kết nối cụ thể sẽ chọn theo thiết bị và SCADA của dự án.

## 2. Sơ đồ Kiến trúc Tổng thể

```mermaid
flowchart TB
    subgraph UI["Lớp UI · Người vận hành"]
        LOCAL["Kỹ sư tại trạm"]
        REMOTE["Kỹ sư từ xa"]
    end

    subgraph CLOUD["Lớp Backend / Cloud"]
        BACK["Giám sát và lịch sử Cloud"]
        PKG["Kho gói phần mềm và model"]
        FRPS["FRP Server"]
    end

    subgraph EDGE["Lớp Edge · EMS Local"]
        direction TB
        subgraph A["A · Giao tiếp và quản lý thiết bị BESS"]
            A1["1 · Nhận Data"]
            A2["2 · Truyền Lệnh"]
            A3["3 · Cấu hình thiết bị BESS"]
        end
        subgraph B["B · An toàn và điều khiển lõi"]
            B4["4 · Bảo vệ nhanh"]
            B5["5 · Điều phối và phân quyền lệnh"]
            B6["6 · Điều độ nền tảng và dự phòng"]
            B7["7 · AI local"]
        end
        subgraph C["C · Quản trị và dữ liệu tại chỗ"]
            C8["8 · Tài nguyên máy EMS"]
            C9["9 · Log và đệm đồng bộ"]
            C10["10 · Cảnh báo chủ động"]
            C11["11 · UI Local"]
        end
        subgraph D["D · Kết nối ngoài và vận hành từ xa"]
            D12["12 · Cổng tích hợp SCADA"]
            D13["13 · Đồng bộ Cloud"]
            D14["14 · OTA Agent"]
            D15["15 · FRP Client"]
        end
        HUB["Trục dữ liệu chung<br/>Channels · Process Image · Kênh sự kiện"]
    end

    SCADA["SCADA nhà máy hoặc điện lực"]
    subgraph SITE["Thiết bị và bảo vệ hiện trường"]
        DEV["BMS · PCS/Inverter · Công tơ<br/>Trạng thái rơ-le và PCCC"]
        SAFE["Bảo vệ vật lý<br/>BMS/PCS · Rơ-le · Liên động"]
    end

    DEV -. Số đo và phản hồi .-> A1
    A3 -. Cấu hình và giới hạn .-> A1
    A3 -. Cấu hình thiết bị đích .-> A2
    A3 -. Cấu hình và giới hạn .-> B5
    A1 -. Dữ liệu chuẩn hóa .-> HUB
    A1 ==>|"BẢO VỆ · Tín hiệu an toàn mới"| B4
    SAFE ==>|"BẢO VỆ · Tác động vật lý độc lập"| DEV
    SAFE ==>|"BẢO VỆ · Trạng thái trip"| B4
    B4 ==>|"BẢO VỆ · Khóa lệnh thường và yêu cầu dừng"| A2
    B4 ==>|"BẢO VỆ · Khóa điều độ"| B5
    B4 -. Sự kiện bảo vệ .-> HUB
    HUB -. Bản chụp theo chu kỳ .-> B5
    HUB -. Dữ liệu điều độ .-> B6
    HUB -. Dữ liệu dự báo .-> B7
    B7 -. Đề xuất có hạn dùng .-> HUB
    B6 -->|"Ứng viên điểm đặt"| B5
    B5 -->|"Lệnh đã duyệt"| A2
    A2 -->|"Lệnh tới PCS"| DEV
    B5 -. Kết quả duyệt .-> HUB
    A2 -. Kết quả gửi và thực thi .-> HUB
    C8 -. Sức khỏe máy EMS .-> HUB
    C8 -. Ngân sách AI .-> B7
    C8 -. Ngân sách ghi và dung lượng .-> C9
    C8 -. Dung lượng và ngân sách cập nhật .-> D14
    HUB -. Dữ liệu và sự kiện .-> C9
    HUB -. Bất thường .-> C10
    C10 -. Cảnh báo .-> HUB
    HUB -. Giám sát và cảnh báo .-> C11
    HUB -. Giám sát và cảnh báo .-> D12
    C9 -. Dữ liệu và cảnh báo chờ gửi .-> D13
    C10 -. Cảnh báo cần phát ngay .-> D13
    D13 -. Đồng bộ và gửi bù .-> BACK
    PKG -. Gói đã ký .-> D14
    D14 -->|"Yêu cầu chuyển bảo trì"| B5
    D14 -. Tiến độ cập nhật .-> HUB
    LOCAL <-->|"Mạng nội bộ"| C11
    REMOTE <-->|"Phiên vận hành từ xa"| FRPS
    D15 <-->|"Đường hầm do Edge mở"| FRPS
    D15 <-->|"Chỉ giao diện được cho phép"| C11
    C11 -->|"Yêu cầu cấu hình đã xác thực"| A3
    C11 -->|"Yêu cầu điều khiển đã xác thực"| B5
    SCADA <-->|"Giám sát và điều độ"| D12
    D12 -->|"Yêu cầu điều khiển đã xác thực"| B5

    %% Năm liên kết bảo vệ đứng ở vị trí 5–9, đếm từ 0.
    linkStyle 5,6,7,8,9 stroke:#E36A38,stroke-width:5px;
```

**Cách đọc.** **Nét đứt** biểu thị dữ liệu hoặc sự kiện. **Nét liền mảnh** biểu thị yêu cầu, lệnh hoặc phiên kết nối. **Nét cam đậm có nhãn BẢO VỆ** biểu thị luồng bảo vệ ưu tiên. Các số **1–15** là chức năng Edge. Trục dữ liệu chung và vòng điều khiển là cơ chế phối hợp giữa các chức năng đó. Cạnh **4 → 2** cho thấy yêu cầu dừng phần mềm đi thẳng tới đầu mối phát lệnh. Đường **bảo vệ hiện trường → thiết bị** là đường tác động độc lập.

**Ba lớp được phân theo trách nhiệm.** Lớp UI là nơi kỹ sư tương tác. Dịch vụ phục vụ UI Local là chức năng 11 trong Edge và dùng được qua mạng nội bộ hoặc phiên FRP được cấp phép. Cloud giữ dữ liệu và gói cập nhật. SCADA là hệ thống công nghiệp bên ngoài, có thể chạy trên mạng riêng của nhà máy. Quyền duyệt lệnh sạc/xả nằm tại Edge. [OpenEMS Introduction](https://openems.github.io/openems.io/openems/latest/introduction.html) · [Tài liệu FRP](https://gofrp.org/en/docs/overview/)

## 3. Kiến trúc thực thi và cơ chế chạy song song

### Bảy nhóm thực thi bên trong Edge

Các nhóm dưới đây biểu diễn **bảy nhịp và ranh giới thực thi logic**. Số luồng phần mềm hoặc tiến trình cụ thể được quyết định sau khi đo tải và trễ trên máy EMS. Một nhóm có thể cần nhiều tác vụ nền độc lập.

| Nhóm thực thi | Chức năng chính | Chạy khi nào | Cơ chế giữ độc lập |
| --- | --- | --- | --- |
| **1. Đọc và ghi thiết bị** | **1, 2**, dùng cấu hình **3**. | Đọc theo từng thiết bị hoặc sự kiện. Gửi khi có lệnh hợp lệ. | Mỗi kết nối có thời hạn chờ riêng. Đọc và ghi có hàng đợi hữu hạn. Với liên kết buộc tuần tự, giới hạn thời gian giao dịch và ưu tiên yêu cầu dừng ở lượt gửi hợp lệ gần nhất. |
| **2. Bảo vệ nhanh** | **4** và đường ưu tiên tới **2**. | Ngay khi nhận tín hiệu an toàn hoặc đến hạn kiểm tra mất liên lạc. | Khóa phát lệnh ngoài Cycle. Dành tài nguyên và đường chuyển yêu cầu dừng riêng tại Edge. Bảo vệ vật lý vẫn tác động theo đường hiện trường. |
| **3. Vòng điều khiển định kỳ** | **5, 6**. | Mỗi Cycle. | Đọc một bản chụp và các đề xuất còn hiệu lực. Phát đầu ra theo thời hạn của chu kỳ. Khi quá hạn, áp dụng phương án dự phòng đã xác định. |
| **4. AI nền** | **7**. | Theo lịch hoặc khi đủ dữ liệu mới. | Có giới hạn CPU, RAM và thời gian tính. Công bố kết quả khi sẵn sàng. Vòng điều khiển dùng kết quả đang có hoặc luật **6**. |
| **5. Giám sát sức khỏe máy EMS** | **8**. | Đo tài nguyên theo nhịp riêng và theo dõi tiến độ dịch vụ. | Giảm tải nền, phát hiện treo và phục hồi từng dịch vụ. Đối với chức năng điều khiển, xác lập lại dữ liệu, quyền và trạng thái thiết bị trước khi cho phát lệnh. |
| **6. Nhật ký, cảnh báo, giao diện** | **9, 10, 11**, và tác vụ áp dụng cấu hình **3**. | Ghi theo lô nhỏ hoặc sự kiện. Đẩy cảnh báo theo sự kiện. UI đọc theo nhịp hiển thị. | Ghi đĩa, cập nhật UI và xử lý cảnh báo có hàng đợi riêng. Cấu hình được áp dụng theo phiên bản được duyệt. |
| **7. Kết nối ngoài và cập nhật** | **12, 13, 14, 15**. | SCADA theo nhịp tích hợp, Cloud theo lô, OTA theo kế hoạch, FRP theo phiên. | Mỗi kết nối có trạng thái, hạn chờ và giới hạn riêng. Đồng bộ, tải gói và kết nối lại chia sẻ tài nguyên theo ngân sách **8**. |

### Một nguồn dữ liệu, nhiều bên đọc độc lập

1. **Nhận và chuẩn hóa.** Chức năng 1 cập nhật các Channel ngay khi nhận được giá trị hợp lệ. Bộ ghi dữ liệu lưu thời điểm đo hoặc nhận, nguồn và chất lượng. Bản tin cũ tới trễ được xử lý theo thứ tự của nguồn. Tín hiệu an toàn đồng thời được chuyển thẳng sang chức năng 4.
2. **Chốt tại đầu Cycle.** Chức năng 5 và 6 dùng cùng phiên bản Process Image và cấu hình. Bản chụp ổn định trong một lượt tính. Mỗi tín hiệu vẫn có độ tuổi riêng. Ví dụ, dữ liệu công tơ vừa cập nhật và giới hạn BMS đã hết hạn có thể cùng xuất hiện trong bản chụp. Khi đó cổng phát lệnh phụ thuộc giới hạn BMS phải chuyển sang hành vi dự phòng.
3. **Phân phát song song.** UI đọc trạng thái mới nhất. AI đọc dữ liệu cần cho dự báo. Log nhận sự kiện để lưu cục bộ và Cloud đọc phần chờ gửi từ Log. Chức năng 10 nhận sự kiện bất thường gốc và phát loại sự kiện cảnh báo riêng. UI và SCADA nhận cảnh báo ngay khi đường tương ứng sẵn sàng. Cloud nhận cảnh báo qua nhánh gửi ngay của chức năng 13. Log vẫn lưu cùng mã cảnh báo để gửi bù nếu lần gửi ngay thất bại.
4. **Giới hạn tài nguyên và hàng đợi.** Chức năng 8 dành ngân sách cho I/O, bảo vệ và Cycle. Khi tải cao, hệ thống giảm nhịp AI, giảm mẫu số đo thường hoặc hoãn tải OTA và gửi bù Cloud. Log dành dung lượng riêng cho sự kiện bảo vệ và lịch sử lệnh trong phạm vi lưu giữ đã chốt. Khi dung lượng vượt ngưỡng, Edge báo cáo phần dữ liệu bị giảm hoặc mất thay vì coi như đã lưu đầy đủ.

**Lý do chọn mô hình kết hợp.** Cycle làm cho quá trình tính và kiểm tra điểm đặt dễ tái hiện. Phát/đăng ký nhận sự kiện giúp UI, cảnh báo, AI và Log nhận dữ liệu độc lập. Nếu dùng sự kiện cho toàn bộ đường điều khiển, nhóm sẽ phải tự quy định thứ tự khi nhiều dữ liệu đến cùng lúc, cách tạo trạng thái nhất quán và cách giải quyết hàng đợi đầy. Thiết kế này dùng kênh sự kiện cục bộ theo logic, có thể hiện thực bằng vùng đệm trong tiến trình hoặc cơ chế truyền sự kiện phù hợp. [OpenEMS Edge Architecture, mục 2 và 5–7](https://openems.github.io/openems.io/openems/latest/edge/architecture.html)

### Những thời hạn phải đo trên hệ thống

Chốt riêng **thời hạn trip hiện trường**, **độ trễ chặn lệnh tại Edge**, **nhịp đọc từng thiết bị**, **chu kỳ điều độ**, **độ mới tối đa của tín hiệu thiết yếu**, **hạn xác nhận lệnh và thực thi** và **thời hạn quyền từ xa**. Các mốc này cần được kiểm chứng khi AI, Log, UI, Cloud và OTA cùng chịu tải. Chu kỳ **khoảng một giây** là ví dụ thường dùng trong tài liệu OpenEMS và có thể dùng trong mô phỏng điều độ. Hạn tác động bảo vệ được xác định riêng từ thiết kế an toàn của trạm và khả năng thiết bị. [OpenEMS Edge Architecture, mục 1, 3 và 5](https://openems.github.io/openems.io/openems/latest/edge/architecture.html) · [NIST SP 800-82 Rev. 3, mục 2.3.7](https://nvlpubs.nist.gov/nistpubs/SpecialPublications/NIST.SP.800-82r3.pdf#page=42)

## 4. Giải thích từng chức năng và đối chiếu OpenEMS

### A. Giao tiếp và quản lý thiết bị BESS

| Chức năng | Trách nhiệm, đầu vào và đầu ra | Đối chiếu OpenEMS |
| --- | --- | --- |
| **1. Nhận Data** | Đọc BMS, PCS, công tơ, rơ-le và PCCC theo giao diện được phép. Chuẩn hóa đơn vị, quy ước dấu, mốc thời gian và chất lượng. Đầu ra là số đo, trạng thái, giới hạn, lỗi và phản hồi lệnh. Tín hiệu an toàn có nhánh chuyển trực tiếp sang **4**. | Học cách trừu tượng thiết bị, Channel và giao tiếp bất đồng bộ. Bổ sung quy tắc độ mới và chất lượng theo tín hiệu của trạm. |
| **2. Truyền Lệnh** | Là đầu mối duy nhất của phần mềm Edge gửi lệnh xuống từng PCS. Nhận lệnh thường từ **5** hoặc yêu cầu dừng ưu tiên từ **4**. Kiểm tra lại khóa, phiên quyền, hạn lệnh và giới hạn còn hiệu lực trước khi gửi. Theo dõi riêng **đã nhận** và **đã thực hiện** bằng trạng thái hoặc số đo. Khi chưa rõ kết quả, đối chiếu trạng thái thiết bị trước khi cân nhắc gửi lại. | Học pha Ghi của Cycle và lớp giao tiếp thiết bị. Thiết kế riêng đường ưu tiên, xác nhận thực thi và xử lý lệnh hết hạn. |
| **3. Cấu hình thiết bị BESS** | Quản lý danh sách, hãng, loại thiết bị, cổng kết nối, điểm dữ liệu, quy ước dấu và giới hạn thiết kế. Đầu vào là thay đổi được phân quyền qua **11**. Đầu ra là cấu hình đã kiểm tra, theo phiên bản, cho **1**, **2** và **5**. Giới hạn động do BMS/PCS cung cấp qua **1**. Thay đổi ảnh hưởng tới điều khiển được áp dụng khi điều kiện vận hành cho phép. | Học cấu hình thành phần và giao diện thiết bị. Bổ sung mô hình cấu hình, giới hạn thiết kế và điều kiện áp dụng của trạm. |

[OpenEMS Core Concepts](https://openems.github.io/openems.io/openems/latest/coreconcepts.html) · [OpenEMS Edge Configuration](https://openems.github.io/openems.io/openems/latest/edge/configuration.html)

### B. An toàn và điều khiển lõi

| Chức năng | Trách nhiệm, đầu vào và đầu ra | Đối chiếu OpenEMS |
| --- | --- | --- |
| **4. Bảo vệ** | Nhận tín hiệu quá áp, quá dòng, quá nhiệt, trip phần cứng và hết hạn liên lạc BMS. Kiểm tra khi có dữ liệu mới hoặc đến hạn kiểm tra. Theo từng nguyên nhân, chọn giới hạn vận hành, khóa lệnh hoặc yêu cầu dừng. Khi phải dừng, đặt khóa ngay, loại lệnh thường đang chờ và chuyển yêu cầu dừng qua nhánh ưu tiên tới **2**. Bảo vệ vật lý tại hiện trường vẫn tác động trực tiếp theo ma trận nguyên nhân–hành động được phê duyệt. | Học cách tôn trọng giới hạn thiết bị. Bổ sung nhánh xử lý nhanh ngoài Cycle và liên kết với bảo vệ hiện trường. |
| **5. Điều phối và phân quyền lệnh** | Quản lý chế độ **Tự động, Tại chỗ, Từ xa SCADA/FRP và Bảo trì**. Nhận yêu cầu từ **6**, **11**, **12** và trạng thái khóa từ **4**. Với điểm đặt, kiểm tra nguồn đang giữ quyền của PCS và giới hạn vận hành. Với dừng khẩn vận hành, kiểm tra quyền dừng riêng theo chế độ. Đầu ra là lệnh được duyệt hoặc lý do từ chối. | Học cách xếp thứ tự Controller bằng Scheduler. Bổ sung quyền theo chế độ, phiên giữ quyền và thứ tự theo loại lệnh. |
| **6. Điều độ nền tảng và dự phòng** | Chạy luật có thể vận hành bằng nguồn tại chỗ, như cắt đỉnh từ công tơ hoặc lịch sạc giờ thấp điểm lưu trên Edge. Nhận số đo, giới hạn, lịch và đề xuất AI còn hiệu lực. Đầu ra là ứng viên điểm đặt cho **5**. Khi AI lỗi hoặc thiếu đầu vào từ xa, dùng luật cục bộ nếu tín hiệu thiết yếu vẫn hợp lệ. | Học cấu trúc Controller cho bài toán như cắt đỉnh tải. Thiết kế riêng luật cơ sở, lịch và điều kiện chuyển dự phòng. |
| **7. AI local** | Dùng dữ liệu và model cục bộ để dự báo tải hoặc giá điện và đề xuất sạc/xả. Kết quả có mốc tạo, hạn dùng, phiên bản model và trạng thái kết quả. Chức năng **6** sử dụng đề xuất hợp lệ để lập ứng viên. AI chạy theo ngân sách **8**. | Học cách tách chức năng xử lý khỏi giao tiếp thiết bị. Thiết kế riêng vòng đời model, giới hạn chạy nền và cách loại đề xuất cũ. |

[OpenEMS Edge Architecture, mục 1 và 3–7](https://openems.github.io/openems.io/openems/latest/edge/architecture.html) · [DOE Energy Storage Handbook, chương 15](https://www.sandia.gov/app/uploads/sites/163/2023/01/ESHB2020_Ch15_ESMS_Nguyen.pdf)

### C. Quản trị hệ thống và dữ liệu tại chỗ

| Chức năng | Trách nhiệm, đầu vào và đầu ra | Đối chiếu OpenEMS |
| --- | --- | --- |
| **8. Tài nguyên máy EMS** | Đo CPU, RAM, Disk và nhiệt độ hộp máy EMS. Đặt giới hạn cho **7**, **9**, **13**, **14**. Khi thiếu tài nguyên, giảm tải nền trước. Bộ Watchdog theo dõi tiến độ, phục hồi từng dịch vụ và giới hạn số lần thử. Nếu dịch vụ điều khiển cần phục hồi, quyền phát lệnh chỉ trở lại sau khi xác lập trạng thái mới. Số đo, ngân sách và sự kiện phục hồi được chuyển cho **10** để cảnh báo. | Thiết kế riêng chính sách đặt ngân sách, cảnh báo ngưỡng và tự phục hồi của máy EMS. |
| **9. Log và đệm đồng bộ** | Lưu số liệu, lệnh, từ chối, kết quả thực thi, chuyển quyền, sự kiện và trạng thái cập nhật. Cung cấp lịch sử tại chỗ và dữ liệu chờ **13** gửi. Ưu tiên lưu sự kiện bảo vệ và lệnh khi gần đầy đĩa. Theo dõi vị trí Cloud đã xác nhận để gửi tiếp khi mạng phục hồi. | Học cách tách lịch sử khỏi vòng điều khiển. Thiết kế riêng dung lượng lưu ngoại tuyến và mức ưu tiên giữ dữ liệu. |
| **10. Cảnh báo chủ động** | Nhận sự kiện lỗi pin, mất dữ liệu, quá tài nguyên, đầy đĩa và trạng thái mạng. Phân mức, hợp nhất cảnh báo lặp, lưu thời điểm phát sinh và khôi phục. Đẩy cảnh báo qua **11**, **12** và **13** khi từng đường sẵn sàng. **4** sở hữu quyết định bảo vệ. **10** sở hữu việc thông báo và theo dõi cảnh báo. | Thiết kế riêng phân mức, chống lặp, đường phát và ưu tiên cảnh báo của trạm. |
| **11. UI Local** | Xác thực và phân quyền người dùng, hiển thị trạng thái, cảnh báo và nguồn đang giữ quyền. Yêu cầu cấu hình đi tới **3**. Yêu cầu điều khiển đi tới **5** cùng thông tin phiên đã xác thực để phân biệt người vận hành tại trạm và người vận hành từ xa qua **15**. | Học cách tách lớp UI khỏi lõi điều khiển. Thiết kế quyền tại trạm và hành vi khi mất Internet. |

[OpenEMS Introduction](https://openems.github.io/openems.io/openems/latest/introduction.html) · [OpenEMS Core Concepts](https://openems.github.io/openems.io/openems/latest/coreconcepts.html)

### D. Giao tiếp ngoài và vận hành từ xa

| Chức năng | Trách nhiệm, đầu vào và đầu ra | Đối chiếu OpenEMS |
| --- | --- | --- |
| **12. Cổng tích hợp SCADA** | Chuyển trạng thái, cảnh báo và kết quả lệnh ra SCADA. Chuẩn hóa điểm đặt và yêu cầu dừng khẩn vận hành thành hai loại yêu cầu, kèm nguồn đã xác thực, thiết bị đích và hạn dùng. Chức năng **5** kiểm tra quyền tương ứng. Modbus TCP, IEC 61850 và OPC UA là ví dụ để chọn theo thiết bị, mạng và yêu cầu dự án. | Học cách đặt kết nối bên ngoài qua một khối tích hợp để yêu cầu vẫn chịu kiểm tra tại Edge. |
| **13. Đồng bộ Cloud** | Đọc dữ liệu chưa gửi từ **9** theo chu kỳ. Khi **10** báo sự kiện và kết nối sẵn sàng, gửi cảnh báo ngay trong nhánh ưu tiên. Giới hạn tốc độ gửi bù. Dùng mã bản ghi để Cloud nhận diện dữ liệu hoặc cảnh báo gửi lặp. Hàng đợi phục vụ dữ liệu giám sát và nhật ký. | Học mô hình Edge–Backend. Bổ sung lưu đệm bền vững, ưu tiên cảnh báo và gửi bù theo xác nhận. |
| **14. OTA Agent** | Nhận gói phần mềm hoặc model, hỏi **8** về dung lượng và ngân sách, xác minh chữ ký và khả năng tương thích. Chuẩn bị gói trong nền. Bản cập nhật có ảnh hưởng điều khiển chỉ được kích hoạt sau khi **5** xác nhận trạng thái bảo trì thích hợp. Edge kiểm tra sau cài và giữ bản trước để quay lui tại trạm. Tải dở qua mạng được lưu trạng thái hoặc tải lại theo chính sách. | Thiết kế riêng chu trình cập nhật phần mềm và model, điều kiện bảo trì và quay lui. |
| **15. FRP Client** | Chủ động kết nối tới FRP Server để kỹ sư truy cập **11** qua đường hầm, kể cả khi trạm thiếu IP tĩnh. Giới hạn đích truy cập ở UI Local, xác thực hai đầu đường hầm, mã hóa kết nối và ghi nhật ký phiên. UI xác thực người dùng, kiểm tra vai trò và chuyển lệnh qua **5**. | Thiết kế riêng kênh truy cập FRP. Mẫu phân lớp Edge–Backend–UI của OpenEMS giúp xác định ranh giới dịch vụ. |

[OpenEMS Edge Architecture, mục 3 và 4](https://openems.github.io/openems.io/openems/latest/edge/architecture.html) · [OpenEMS Backend Architecture](https://openems.github.io/openems.io/openems/latest/backend/architecture.html) · [Tài liệu FRP](https://gofrp.org/en/docs/overview/)

## 5. Luồng phối hợp và trọng tài lệnh

**Thứ tự ưu tiên là Bảo vệ → Dừng khẩn vận hành → Điều khiển tay có giữ quyền → Thuật toán/AI.** Thứ tự áp dụng theo **loại lệnh đủ điều kiện**. Với điểm đặt sạc/xả thông thường, mỗi PCS có tối đa một nguồn giữ quyền tại một thời điểm. Chế độ vận hành quyết định nguồn đó.

| Mức | Nguồn | Cách quyết định |
| --- | --- | --- |
| **1. Bảo vệ** | **4** và đường bảo vệ vật lý. | Khóa mọi lệnh thường mà sự cố ảnh hưởng. Hạ giới hạn hoặc yêu cầu dừng theo tình trạng. Khi có trip, bảo vệ hiện trường quyết định tác động vật lý. Khóa Edge chỉ được gỡ sau khi đủ điều kiện khôi phục. |
| **2. Dừng khẩn vận hành** | Người vận hành hoặc SCADA có quyền dừng khẩn trong chế độ hiện tại. | Edge kiểm tra quyền dừng độc lập với quyền điểm đặt. Lệnh dừng được duyệt sẽ ưu tiên tại **2** và làm hết hiệu lực điểm đặt thường đang chờ. Edge giữ trạng thái dừng đến khi đủ điều kiện khôi phục và có thao tác cho chạy lại được phép. Trip vật lý tác động qua đường bảo vệ hiện trường. |
| **3. Điều khiển tay có giữ quyền** | UI Local tại trạm, SCADA hoặc một phiên UI qua FRP. | Chỉ nguồn đang giữ quyền của PCS trong chế độ hiện tại được gửi điểm đặt. Edge kiểm tra nguồn và phiên từ thông tin kết nối, xác thực tại trạm. Mọi điểm đặt vẫn chịu giới hạn thiết bị và trạng thái bảo vệ. |
| **4. Thuật toán/AI** | **6** dùng luật cục bộ và đề xuất **7** còn hiệu lực. | Được xét ở chế độ Tự động. Mọi ứng viên đều qua **5** và các giới hạn bảo vệ. |

### Quyền điểm đặt theo chế độ

| Chế độ | Nguồn giữ quyền và phạm vi thao tác |
| --- | --- |
| **Tự động** | Chức năng **6** giữ quyền điểm đặt. Người vận hành hoặc SCADA dùng quyền dừng riêng nếu được cấp. |
| **Tại chỗ** | Người vận hành tại trạm qua **11** giữ quyền điểm đặt. Edge chặn yêu cầu sạc/xả từ SCADA và phiên UI qua FRP. |
| **Từ xa** | Edge cấp quyền điểm đặt cho **SCADA hoặc một phiên UI qua FRP** theo cấu hình và quy trình bàn giao của trạm. Khi kỹ sư có quyền chuyển sang Tại chỗ hoặc Bảo trì, Edge thu hồi quyền điểm đặt từ xa. |
| **Bảo trì** | Người vận hành tại trạm qua **11** giữ quyền thao tác bảo trì đã được duyệt. Edge khóa điểm đặt sạc/xả thông thường từ mọi nguồn, kể cả UI tại trạm. Thao tác bảo trì chịu điều kiện bảo vệ và cô lập theo quy trình của trạm. |

**Bàn giao và quyền dừng.** Khi vào Tại chỗ hoặc Bảo trì, Edge chặn chuyển lại Từ xa qua SCADA hoặc FRP. Chuyển lại Từ xa cần bàn giao được xác nhận tại trạm theo quy trình. Khi đổi chế độ hoặc đổi nguồn, Edge thu hồi phiên quyền cũ và vô hiệu các yêu cầu đang chờ. Với lệnh đã gửi, Edge đối chiếu trạng thái PCS trước khi cho nguồn mới phát điểm đặt. Quyền dừng từ xa ở từng chế độ do trạm phê duyệt riêng và chỉ cho phép thao tác dừng. Nguyên tắc này phù hợp với hướng dẫn giới hạn truy cập từ xa theo nhu cầu vận hành và bảo toàn các kiểm soát an toàn tại chỗ. [NIST SP 800-82 Rev. 3, hướng dẫn truy cập từ xa](https://nvlpubs.nist.gov/nistpubs/SpecialPublications/NIST.SP.800-82r3.pdf#page=140)

**Hai lần kiểm tra liên tiếp.** Chức năng **5** kiểm tra quyền, trạng thái, độ mới tín hiệu và miền giới hạn để duyệt điểm đặt. Chức năng **2** kiểm tra lại khóa, hạn dùng, phiên quyền và ràng buộc mới nhất ngay trước khi gửi. Nếu khóa hoặc quyền thay đổi sau lúc duyệt, lệnh chờ mất hiệu lực. Trường hợp trip xảy ra khi lệnh đã rời Edge được xử lý bởi liên động hiện trường. Nhật ký ghi nguồn, điểm đặt yêu cầu, điểm đặt duyệt, lý do giới hạn hoặc từ chối và kết quả.

**Ví dụ bàn giao quyền.** Ở chế độ Từ xa, SCADA đang giữ quyền và yêu cầu xả 50 kW. Chức năng **5** có thể duyệt mức 30 kW nếu đây là giới hạn hiện thời và chính sách cho phép giảm điểm đặt. Khi kỹ sư chuyển sang Tại chỗ, Edge vô hiệu điểm đặt SCADA còn chờ và từ chối điểm đặt mới từ SCADA hoặc FRP. Sau khi xác nhận trạng thái PCS, Edge xét điểm đặt từ UI tại trạm. Nếu SCADA gửi yêu cầu dừng khẩn, Edge chỉ duyệt khi SCADA có quyền dừng riêng trong chế độ Tại chỗ. Khi **4** phát khóa trip, **2** chặn điểm đặt thường và ưu tiên yêu cầu dừng của Bảo vệ.

## 6. Ba kịch bản kiểm chứng

### 6.1 Sạc hoặc xả tối ưu bình thường

**Điều kiện thử.** Trạm ở chế độ Tự động. Công tơ cho thấy cần xả 50 kW để đạt mục tiêu giảm đỉnh. Giới hạn xả khả dụng sau khi quy đổi về cùng điểm đo là 30 kW. Kịch bản mô phỏng áp dụng chính sách giảm điểm đặt theo giới hạn.

```mermaid
sequenceDiagram
    participant D as Thiết bị BESS
    participant R as 1 Nhận Data
    participant S as Trục dữ liệu chung
    participant A as 7 AI local
    participant C as 5 Điều phối và 6 Điều độ
    participant T as 2 Truyền Lệnh
    participant L as 9 Log và 11 UI

    par Đọc dữ liệu và điều độ theo nhịp riêng
        D-->>R: Số đo công tơ, giới hạn BMS, trạng thái PCS
        R-)S: Cập nhật giá trị, mốc thời gian và chất lượng
        C->>S: Chốt bản chụp tại đầu chu kỳ
        S-->>C: Trạng thái hợp lệ, giới hạn xả 30 kW và đề xuất nếu có
        C->>C: Tính 50 kW, kiểm tra quyền và duyệt 30 kW
        C-)L: Công bố quyết định và lý do giới hạn
        C-)T: Gửi điểm đặt đã duyệt kèm hạn dùng
        T->>T: Kiểm tra lại khóa và quyền
        T->>D: Gửi điểm đặt xả tới PCS
        D-->>T: Xác nhận đã nhận lệnh
        D-->>R: Trả công suất và trạng thái thực tế
        R-)S: Cập nhật dữ liệu kiểm chứng thực thi
        S-)L: Hiển thị và lưu kết quả
    and AI chạy nền
        S-->>A: Dữ liệu đã có cho dự báo
        A-)S: Công bố đề xuất có hạn dùng khi tính xong
    end
```

**Tiêu chí đạt.** PCS nhận đúng 30 kW. UI phân biệt xác nhận nhận lệnh và xác nhận thực thi qua công suất đo. Log nối được đề xuất 50 kW, điểm đặt 30 kW và kết quả. Khi buộc AI chạy quá lâu hoặc dừng, chức năng **6** vẫn hoàn thành Cycle bằng luật nền tảng trong ngân sách đã chốt. Chiều sạc được kiểm tra tương tự với giới hạn sạc.

### 6.2 Quá nhiệt hoặc quá dòng cần ngắt khẩn

**Điều kiện thử.** Mô phỏng tín hiệu quá nhiệt hoặc quá dòng tại thiết bị phù hợp với ma trận nguyên nhân–hành động. Có một điểm đặt cũ đang chờ gửi. Đo riêng thời điểm tác động vật lý và thời điểm Edge khóa phát lệnh.

```mermaid
sequenceDiagram
    participant H as Bảo vệ vật lý tại hiện trường
    participant P as PCS và cơ cấu chấp hành
    participant G as 4 Bảo vệ Edge
    participant T as 2 Truyền Lệnh
    participant C as 5 Điều phối lệnh
    participant N as 10 Cảnh báo và 9 Log
    participant U as 11 UI và 12 SCADA

    H->>H: Phát hiện điều kiện trip được mô phỏng
    par Tác động vật lý tại hiện trường
        H->>P: Kích hoạt liên động theo thiết kế trạm
        P-->>H: Phản hồi trạng thái tác động
    and Khóa và dừng qua Edge
        H-)G: Tín hiệu an toàn qua đường giám sát nhanh
        G->>G: Đặt khóa bảo vệ ngay khi nhận sự kiện
        G-)T: Hủy lệnh thường đang chờ và ưu tiên yêu cầu dừng
        G-)C: Công bố khóa điều độ
        T->>P: Gửi dừng an toàn nếu kết nối lệnh còn khả dụng
        G-)N: Công bố sự kiện bảo vệ
        N-)U: Phát cảnh báo theo các đường còn sẵn sàng
    end
    U->>C: Gửi tiếp yêu cầu điểm đặt để kiểm chứng
    C-->>U: Từ chối do khóa bảo vệ
    C-)N: Ghi kết quả từ chối
```

**Tiêu chí đạt.** Đường phần cứng đáp ứng hạn tác động đã duyệt kể cả khi Edge bị treo trong bài thử có kiểm soát. Khi Edge nhận tín hiệu, lệnh thường đang chờ bị loại và yêu cầu dừng có ưu tiên cao nhất tại đầu mối **2**. Thiết bị thực hiện hành động theo thiết kế trạm ngay cả khi đường gửi lệnh phần mềm đã lỗi. UI hiển thị trạng thái xác nhận hoặc chưa xác nhận tác động. Khôi phục chỉ diễn ra sau khi kiểm tra điều kiện an toàn và thực hiện quy trình giải khóa được duyệt.

### 6.3 Mất Internet tại trạm

**Điều kiện thử.** Cắt Internet trong khi nguồn điện, mạng nội bộ và thiết bị BESS còn hoạt động. Một phiên FRP đang giữ quyền và OTA đang tải gói. Nếu SCADA dùng mạng công nghiệp riêng, kiểm tra thêm biến thể SCADA vẫn kết nối.

```mermaid
sequenceDiagram
    participant X as Cloud và FRP Server
    participant W as 13 Đồng bộ 14 OTA và 15 FRP
    participant C as 4 Bảo vệ 5 Điều phối và 6 Điều độ
    participant D as Thiết bị qua 1 và 2
    participant R as 7 AI local và 8 Tài nguyên
    participant L as 9 Log và 10 Cảnh báo
    participant U as 11 UI Local

    W--xX: Mất đường truyền Internet
    par Edge tiếp tục chạy ở trạm
        W-)C: Báo phiên FRP đã gián đoạn
        C->>C: Thu hồi quyền khi hết hạn rồi áp dụng chế độ dự phòng
        loop Các chu kỳ trong thời gian mất Internet
            D-->>C: Số đo, giới hạn và tín hiệu bảo vệ
            R-)C: Đề xuất AI còn hiệu lực nếu có
            C->>D: Duyệt và phát điểm đặt theo chế độ đang có quyền
            C-)L: Lưu sự kiện và kết quả điều khiển
            L-)U: Cập nhật vận hành và cảnh báo mất Internet
        end
    and Kết nối ngoài bị gián đoạn
        W->>W: Tạm dừng tải OTA và ghi trạng thái tải
        W-)L: Giữ dữ liệu chưa được Cloud xác nhận
    end
    W->>X: Kết nối lại
    W->>L: Đọc bản ghi chờ gửi theo vị trí đã xác nhận
    W->>X: Gửi bù tới Cloud theo mã bản ghi và giới hạn tốc độ
    X-->>W: Xác nhận dữ liệu đã tiếp nhận
    W->>L: Cập nhật vị trí đồng bộ
    Note over W,C: Phiên từ xa đã gián đoạn phải được cấp lại quyền
```

**Tiêu chí đạt.** Nhóm A tiếp tục đọc và gửi lệnh hợp lệ. Nhóm B duy trì bảo vệ và dùng luật cục bộ khi cần. Nhóm C vận hành tại trạm, kể cả xác thực UI Local, giám sát tài nguyên, cảnh báo và Log. Nhóm D đánh dấu các kết nối Internet bị gián đoạn. SCADA đang giữ quyền trong chế độ Từ xa có thể duy trì quyền khi mạng riêng, phiên và chế độ vẫn hợp lệ. Lệnh từ phiên FRP cũ hết hiệu lực theo hạn đã cấu hình. Cloud nhận lại dữ liệu còn trong đệm mà vòng điều khiển vẫn giữ nhịp. Gói OTA chỉ được xem xét kích hoạt sau khi tải đủ và kiểm tra hợp lệ.

### Các quyết định cần chốt với mentor và trưởng phòng

1. **Cấu hình thiết bị và bảo vệ.** Chốt danh sách tín hiệu, phản hồi, giới hạn và hành vi PCS khi mất EMS. Thống nhất ma trận trip, thời hạn tác động và điều kiện giải khóa.
2. **Quyền và dự phòng.** Chốt cách bàn giao giữa Tự động, Tại chỗ, Từ xa và Bảo trì, quyền dừng tại chỗ và từ xa theo từng chế độ, cùng điều kiện cho phép chạy lại sau dừng. Kiểm chứng lệnh SCADA/FRP bị chặn khi chuyển sang Tại chỗ hoặc Bảo trì và chốt chế độ dự phòng khi mất quyền hoặc dữ liệu thiết yếu.
3. **Ngân sách máy EMS.** Chốt nhịp điều độ, bộ nhớ và thời gian lưu ngoại tuyến, ngưỡng tài nguyên, điều kiện tự phục hồi và điều kiện bảo trì cho OTA.
4. **Tiêu chí kiểm chứng.** Dùng ba kịch bản trên để kiểm tra cả luồng điều khiển lẫn trạng thái hiển thị, nhật ký, độ trễ bảo vệ và khả năng chịu tải nền.
