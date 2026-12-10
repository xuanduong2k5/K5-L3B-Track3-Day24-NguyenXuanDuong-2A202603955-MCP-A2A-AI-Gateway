# Bonus Day 24

Hai ứng dụng chạy độc lập với quy trình nộp bài chính. Chỉ bind vào `127.0.0.1`: đây là demo
local không có xác thực, không đưa trực tiếp lên mạng hoặc dùng cho dữ liệu thật.

## Chuẩn bị

Chạy từ thư mục gốc repo, sau khi đã tải dữ liệu và tạo `.env` theo hướng dẫn bài chính:

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[advanced]"
.\.venv\Scripts\python.exe -m pytest -q advanced
```

MCP Apps đọc `outputs\*.json` và `traces\trace.jsonl` của lần chạy chính gần nhất. AG-UI cần
`inputs\`, `case-set.json`, `.env` và Evidence Gateway. Không cần khóa LLM; chat trả lời theo
quy tắc từ output trong phiên.

## 1. MCP Apps: Case Review

```powershell
.\.venv\Scripts\python.exe -m advanced.case_review.server
```

Lệnh trên chạy MCP server qua stdio cho host hỗ trợ MCP Apps. Để dùng host demo đi kèm:

```powershell
.\.venv\Scripts\python.exe -m uvicorn advanced.case_review.host:app --host 127.0.0.1 --port 8766
```

Mở `http://127.0.0.1:8766`, chọn case và bấm **Duyệt case**. Trong giao diện iframe có thể
đánh dấu bằng reason code viết hoa, ví dụ `MANUAL_REVIEW`. Cùng cặp case/lý do chỉ ghi một lần
trong `review\flags.jsonl`; output của bài chính không bị sửa. Host demo chạy một process; khóa
idempotency của flag chỉ đồng bộ giữa các request trong process đó.

`review_case` trả cả text và structured content; evidence không tìm thấy sự kiện
`tool_result_consumed` có danh sách agent rỗng, được UI hiển thị là “không liên kết”.
`flag_case` chỉ được khai báo hiển thị cho app (`_meta.ui.visibility=["app"]`); visibility là
metadata giao thức, không thay thế xác thực/ủy quyền nếu triển khai thật.

## 2. AG-UI: Agent Monitor

Chạy hai terminal riêng từ thư mục gốc. Terminal 1:

```powershell
.\.venv\Scripts\day24.exe mock-server --fault-rate 0.05
```

Terminal 2:

```powershell
.\.venv\Scripts\python.exe -m uvicorn advanced.ag_ui_demo.server:app --host 127.0.0.1 --port 8767
```

Mở `http://127.0.0.1:8767`, nhập `case_id` và điều tra. Timeline hiển thị event của trace và
retry nếu phát sinh; sau đó hỏi “Hoàn bao nhiêu?”, “Ai chịu trách nhiệm?” hoặc “Bằng chứng nào?”.
Lỗi được tiêm ngẫu nhiên nên có thể cần thử lại vài case để thấy retry. Kết quả chat chỉ dựa
trên output đã chạy của cùng `threadId`; trạng thái phiên nằm trong bộ nhớ và mất khi server
khởi động lại. Không nhập thông tin nhạy cảm vào câu hỏi.

AG-UI ghi trace demo vào `traces\agui-trace.jsonl`, không trộn với trace nộp bài. Tool event
chỉ gửi tên tool, case ID/chủ đề policy và tóm tắt evidence, không gửi dữ liệu gốc của nguồn.
Frontend nhận SSE qua `fetch`, áp dụng JSON Patch cho timeline, status và output. Khi đóng kết nối,
task điều tra được hủy.

## Kiểm thử và minh chứng

- `advanced/case_review/test_server.py`: client MCP in-process, metadata UI, resource,
  evidence chưa liên kết, path traversal và flag idempotent.
- `advanced/ag_ui_demo/test_server.py`: thứ tự event, retry giả lập, state snapshot/delta,
  chat cùng thread và `RUN_ERROR`.
- Ảnh chạy thật: [MCP Apps](screenshots/mcp-app.png) và [AG-UI](screenshots/ag-ui.png).
