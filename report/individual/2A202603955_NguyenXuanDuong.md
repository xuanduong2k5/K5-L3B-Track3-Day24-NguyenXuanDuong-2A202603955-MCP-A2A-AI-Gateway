# Báo cáo Day 24 · Track 3 · Nguyen Xuan Duong · 2A202603955

Fork: https://github.com/xuanduong2k5/K5-L3B-Track3-Day24-NguyenXuanDuong-2A202603955-MCP-A2A-AI-Gateway

## 0. Dự đoán trước thí nghiệm

Dự đoán lý thuyết được ghi trong commit `e1cca44` trước lần chạy đầu tiên với
`--note "fault=..."`. Dự đoán dựa trên lỗi độc lập, tối đa 3 lần gọi cho mỗi request và
588 request của lần chạy phát triển `dev-policy-fix` không tiêm lỗi; số request của thí nghiệm
có thể thay đổi khi lỗi làm thay đổi nhánh xử lý.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Cơ chế và giả định |
|---|---:|---:|---|
| `fault=0` | 0 | 0 | Không có lỗi tiêm nên không cần retry hay fallback. |
| `fault=0.05` | khoảng 31 | 0 | Số retry kỳ vọng gần `588 * (0.05 + 0.05^2)`; lỗi liên tiếp 3 lần rất hiếm. |
| `fault=0.2` | khoảng 141 | 0 | Số retry kỳ vọng gần `588 * (0.2 + 0.2^2)`; khoảng 5 request có thể lỗi cả 3 lần. Workflow dùng `try_call` để hạ cấp tại agent nên bộ đếm fallback của CLI không tăng. |

Đối chiếu: ở `fault=0`, retry và fallback đều đúng 0. Ở `fault=0.05`, dự đoán khoảng 31 retry,
thực tế 29. Ở `fault=0.2`, dự đoán khoảng 141 retry, thực tế 147; dự đoán khoảng 5 request hết
retry, thực tế `failures=10`. Sai khác do lỗi được tiêm ngẫu nhiên và số request thực tế thay
đổi theo nhánh xử lý, không phải giá trị kỳ vọng cố định. Cả ba lần có `fallback_cases=0` như dự
đoán, nhưng điều đó không có nghĩa là mọi case đều có đủ evidence.

## 1. Thí nghiệm độ bền

Số liệu được lấy từ `results/runs.csv`, mỗi điều kiện chạy một lần với 100 case.
Hai lần `dev` và `dev-policy-fix` chạy trước commit dự đoán để kiểm tra workflow; sau `dev`,
workflow được sửa để đọc nội dung policy thực tế. Chúng không phải lần chạy thí nghiệm fault.

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---:|---:|---:|---:|---:|
| `fault=0` | `4106832c7419` | 588 | 588 | 0 | 0 | 0 |
| `fault=0.05` | `4106832c7419` | 588 | 617 | 29 | 0 | 0 |
| `fault=0.2` | `4106832c7419` | 584 | 731 | 147 | 10 | 0 |

Ở `fault=0.05`, cả 29 lần retry đều được xử lý mà không có request nào hết retry
(`failures=0`). Ở `fault=0.2`, có 147 retry và 10 request vẫn thất bại sau giới hạn 3 attempts.
Số `server_calls - requests` lần lượt là 0, 29 và 147 tại `fault=0`, `0.05` và `0.2`, tương
ứng các lần gọi lại; thí nghiệm này không có cache hit. `try_call` trả lỗi cho agent thay vì
ném ra CLI, nên `fallback_cases` vẫn 0 ở cả ba điều kiện.

Tại `fault=0.2`, trace ghi 9 case có nguồn không khả dụng và output `needs_investigation`:
`L3A_MOCK_005`, `016`, `024`, `030`, `038`, `040`, `055`, `087` và `092` (các ID rút gọn sau
ID đầu có cùng tiền tố `L3A_MOCK_`). Case `055` thiếu hai nguồn nên 10 lỗi phân bố trên 9 case.
Ví dụ case `038` không lấy được order và trở thành `insufficient_evidence`, confidence 0.2;
đây là hạ cấp ở agent, không phải fallback do CLI đếm. Lượt `final` sau đó chạy lại với
`fault=0`, có 588 request, 0 retry, 0 failures và 0 fallback trước khi đóng gói.

## 2. Mô phỏng offline: naive so với resilient

Các số bên dưới là output của `day24 simulate`, không phải phép chạy trên bộ 100 case.

| Kịch bản | Naive | Resilient | Metric quan sát được |
|---|---|---|---|
| `happy_path` | OK | OK | 4 server calls ở cả hai đường chạy. |
| `transient_timeout` | CRASH | OK | Resilient dùng 3 server calls và 1 retry. |
| `server_503_twice` | CRASH | OK | Resilient dùng 4 server calls và 2 retries. |
| `full_outage` | CRASH | FALLBACK | Resilient giới hạn ở 4 server calls, 2 retries rồi fallback. |
| `duplicate_calls` | OK | OK | Naive gọi server 5 lần; idempotency giảm còn 2, dedup 3. |

Ví dụ cụ thể là `duplicate_calls`: cùng một logical request bị gọi trùng 5 lần ở naive, trong khi
gateway resilient chỉ gửi 2 lần tới server. Cache idempotency và chia sẻ request đang chạy giảm
3 lần gọi trùng. Với `server_503_twice`, retry có giới hạn vượt qua hai lỗi transient; khi lỗi kéo
dài như `full_outage`, fallback giữ cho cả batch không crash nhưng case cần được điều tra thủ công.

## 3. Phân tích case khó

Các reference trong mục này lấy từ output và trace của lần chạy `final` không tiêm lỗi.

### 3.1 `insufficient_evidence`

**L3A_MOCK_007:** khách nói đã trả tiền nhưng không nhận phản hồi. Order agent gọi `get_order`,
nhận `found=false`, reference `ev_MOCK_q0hO-ffhraYuUswL1LVPNjTtPeUSWqqj`. Không có dữ liệu đơn
để xác nhận hay bác bỏ lời khách, nên verifier chọn `insufficient_evidence`, confidence 0.2,
refund 0 BRL và yêu cầu điều tra. Đây không phải `unsupported_claim`: không tìm thấy đơn không
chứng minh khách khai sai.

### 3.2 Case có `data_conflicts`

**L3A_MOCK_021:** khách nói giao trễ 22 ngày. Order agent dùng `get_order`, reference
`ev_MOCK_JUSh8mAwm-cv3uFKuHCcUSRbsn4b_xEn`, ghi ngày giao 08/01/2018; shipment agent dùng
`get_shipment`, reference `ev_MOCK_I_-P4XW-ln2LnBZzN6tT_DiM8hJ0fj3b`, ghi 09/01/2018.
Policy agent gọi `get_policy(data_sources)`, reference `ev_MOCK_55Ww_2nmpW7J0MT2c4ObewOzdZ2hUCm2`,
ưu tiên carrier tracking nên chọn `shipment`. So với ngày dự kiến 18/12/2017, ngày 09/01/2018
trễ 22 ngày lịch; thời điểm bàn giao 29/11/2017 trước hạn 04/12/2017. Kết luận là
`late_delivery_logistics`, confidence 0.82; theo policy giao trễ, hoàn phí vận chuyển 14.10 BRL.

### 3.3 Case sai hoặc chưa chắc

**L3A_MOCK_004:** khách nói đơn đã hủy và chưa được hoàn tiền. Refund agent gọi `get_refunds`,
reference `ev_MOCK_JyZo5n-nOaq_OEbIgMH-T9BaLJW8-2LO`; khoản 276.48 BRL đang `pending`, yêu cầu
ngày 17/09/2017 và dự kiến hoàn trước 02/10/2017. Policy agent gọi `get_policy(refund_sla)`,
reference `ev_MOCK__fWJ1eNi-fJQsXNYYWsmtuPVqPZ9kwOQ`; thời điểm nhận case là 24/09/2017,
vẫn trong hạn 15 ngày. Output chọn `refund_pending`, `no_action`, 0 BRL và confidence 0.82.
Điểm chưa chắc là workflow hiện không thực sự so sánh hạn SLA trước khi gán
`REFUND_WITHIN_SLA`, đồng thời `NO_ACTION_REQUIRED` chưa thể hiện việc thông báo ngày dự kiến
cho khách theo policy. Cần bổ sung so sánh ngày và hành động thông báo trước khi áp dụng ngoài
bộ case này.

## 4. Giới hạn mô phỏng

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu dựa trên cấu trúc Olist và được bổ sung tình huống của khóa học | Các payment/refund/conflict được bổ sung không đại diện cho tần suất trong sàn thương mại thật. |
| Lời khiếu nại được sinh từ mẫu câu | Kết quả phân loại không chứng minh khả năng hiểu mọi cách diễn đạt tự nhiên của khách hàng. |
| Gateway local và lỗi 503 được tiêm theo `--fault-rate` | Tỷ lệ lỗi trong mô phỏng không mô tả độ trễ, lỗi phụ thuộc tải hoặc tương quan lỗi của production. |
| Chấm bằng scorer so với đáp án có sẵn | Điểm chỉ đo mức khớp với đáp án của bộ lab, không xác nhận quyết định phù hợp với chính sách vận hành thật. |

## 5. Ghi nhận hỗ trợ

Đã dùng AI assistant trong Copilot SDK trong VS Code để hỗ trợ triển khai workflow, rà soát schema,
và đọc kết quả test; các quyết định cuối cùng cần được người nộp kiểm tra và giải thích. Tài liệu
đã đọc: `README.md`, `RULES.md`, `RUBRIC.md`, `docs/GUIDE.md`, `docs/mock-server.md`,
`docs/resilience.md`, `ARCHITECTURE.md` và `SUBMISSION.md`. Chưa ghi nhận trao đổi với người khác.

## 6. Bonus

### MCP Apps

Server và host demo nằm trong [`advanced/case_review/`](../../advanced/case_review/). Test
in-process kiểm tra metadata, MIME resource, evidence chưa liên kết, từ chối path traversal và
đánh dấu idempotent. Demo đã duyệt `L3A_MOCK_007`, `L3A_MOCK_021`, `L3A_MOCK_004` và đánh dấu
`L3A_MOCK_004` với lý do `MANUAL_REVIEW`, ghi vào `review/flags.jsonl` mà không sửa output.

![MCP Apps duyệt case](../../advanced/screenshots/mcp-app.png)

### AG-UI

Ứng dụng nằm trong [`advanced/ag_ui_demo/`](../../advanced/ag_ui_demo/); cách chạy và test ở
[`advanced/README.md`](../../advanced/README.md). Với mock server `fault_rate=0.05`, demo case
`L3A_MOCK_021` hiển thị 1 lần retry `get_order` rồi hoàn tất; chat trong cùng thread trả lời
refund 14.10 BRL từ output. Trace demo ghi riêng, không sửa trace dùng nộp bài.

![AG-UI timeline và chat](../../advanced/screenshots/ag-ui.png)
