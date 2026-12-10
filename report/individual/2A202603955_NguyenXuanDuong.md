# Báo cáo Day 24 · Track 3 · Nguyen Xuan Duong · 2A202603955

Fork: https://github.com/xuanduong2k5/K5-L3B-Track3-Day24-NguyenXuanDuong-2A202603955-MCP-A2A-AI-Gateway

## 0. Dự đoán trước thí nghiệm

Dự đoán lý thuyết trước lần chạy đầu tiên với `--note "fault=..."`; commit dự đoán có thể đối
chiếu trong lịch sử git. Dự đoán dựa trên lỗi độc lập, tối đa 3 lần gọi cho mỗi request và
588 request của lần chạy phát triển `dev-policy-fix` không tiêm lỗi; số request của thí nghiệm
có thể thay đổi khi lỗi làm thay đổi nhánh xử lý.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Cơ chế và giả định |
|---|---:|---:|---|
| `fault=0` | 0 | 0 | Không có lỗi tiêm nên không cần retry hay fallback. |
| `fault=0.05` | khoảng 31 | 0 | Số retry kỳ vọng gần `588 * (0.05 + 0.05^2)`; lỗi liên tiếp 3 lần rất hiếm. |
| `fault=0.2` | khoảng 141 | 0 | Số retry kỳ vọng gần `588 * (0.2 + 0.2^2)`; khoảng 5 request có thể lỗi cả 3 lần. Workflow dùng `try_call` để hạ cấp tại agent nên bộ đếm fallback của CLI không tăng. |

Đây là ước tính để kiểm tra sau này, không thay thế `results/runs.csv`. Các request thực tế và số
policy call phụ thuộc vào case set.

## 1. Thí nghiệm độ bền

Chưa chạy thí nghiệm MCP: workspace hiện không có `case-set.json`, input case, `.env` hoặc
`results/runs.csv`. Vì vậy không có `workflow_sha`/số liệu chạy thật để báo cáo.

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---:|---:|---:|---:|---:|
| `fault=0` | chưa chạy | chưa đo | chưa đo | chưa đo | chưa đo | chưa đo |
| `fault=0.05` | chưa chạy | chưa đo | chưa đo | chưa đo | chưa đo | chưa đo |
| `fault=0.2` | chưa chạy | chưa đo | chưa đo | chưa đo | chưa đo | chưa đo |

Sau khi commit dự đoán, chạy từng mức fault rồi thay các ô trên bằng số trong `results/runs.csv`.
Retry chỉ che lỗi transient nếu một lần gọi thành công trước giới hạn 3 attempts; khi lỗi cả
3 attempts, `try_call` trả lỗi cho agent để hạ cấp kết luận. `fallback_cases` do CLI đếm chỉ
tăng nếu `GatewayError` được ném ra ngoài workflow. `server_calls` có thể lớn hơn `requests` vì
mỗi request lỗi transient được gọi lại ở server.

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

Chưa thể phân tích ba case thật: không có file input, output hoặc trace trong workspace. Không tạo
`evidence_ref` giả và không suy diễn nội dung case.

### 3.1 `insufficient_evidence`

Chưa có `case_id`/MCP evidence để dẫn nguồn. Sau khi tải data và chạy server, chọn output có
`primary_issue=insufficient_evidence`; trích ref thực từ output/trace và giải thích phần dữ liệu
thiếu.

### 3.2 Case có `data_conflicts`

Chưa có case hoặc evidence thực. Khi chạy được, chọn conflict có ít nhất hai nguồn, trích
`get_policy(topic="data_sources")`, rồi nêu `selected_source` và tác động của chính sách đó.

### 3.3 Case sai hoặc chưa chắc

Chưa có output của case để xác định kết luận sai/không chắc. Không gán một case hay evidence
không tồn tại.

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

Chưa triển khai MCP Apps hoặc AG-UI.
