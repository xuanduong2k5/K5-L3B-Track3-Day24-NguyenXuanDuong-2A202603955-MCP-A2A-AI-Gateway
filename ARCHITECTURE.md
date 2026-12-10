# Bản ghi kiến trúc · Day 24 · Track 3

## 1. Tổng quan hệ thống

`day24 run` chuyển từng case đầu vào cho `solve_case`. Coordinator xác định các đơn hàng được
tham chiếu và giao việc thu thập bằng chứng qua `ResilientGateway` của MCP. Các specialist về
đơn hàng/sản phẩm, thanh toán, vận chuyển, hoàn tiền và chính sách trả kết quả evidence envelope
cho coordinator. Verifier kiểm tra kết quả đã ghép và ghi sự kiện trace trước khi CLI kiểm tra
schema rồi lưu output. Chỉ trích dẫn evidence nhận được trong chính case đó.

```text
Input -> Coordinator -> Order/Item, Payment, Shipment, Refund specialists
                      -> Policy specialist khi cần
                      -> Verifier -> Output và trace
                               \-> MCP Evidence Gateway -> evidence có audit
```

## 2. Quyền hạn và trách nhiệm của agent

| Actor | Đầu vào | Trách nhiệm | Tool và bàn giao |
| --- | --- | --- | --- |
| Coordinator | Case ID, khiếu nại, các order ID được tham chiếu | Giao việc, tập hợp kết quả specialist, xếp hạng phát hiện có căn cứ, tạo output | Không gọi tool trực tiếp; chuyển evidence cho verifier |
| Order/Item | Một order ID được tham chiếu | Xác nhận trạng thái đơn, tổng tiền item và lấy item/seller ID | `get_order`, `get_order_items`; trả hai evidence envelope |
| Payment | Một order ID được tham chiếu | Tính tổng tiền đã capture và kiểm tra các cặp authorization/amount trùng | `get_payments`; trả các dòng thanh toán và reference |
| Shipment | Một order ID được tham chiếu | So sánh thời điểm bàn giao/giao hàng với hạn vận chuyển và ngày dự kiến | `get_shipment`; trả tracking và thông tin hãng vận chuyển |
| Refund | Một order ID được tham chiếu | Kiểm tra trạng thái hoàn tiền đang chờ hay thất bại | `get_refunds`; trả các dòng refund |
| Policy | Chủ đề chính sách được chọn từ evidence | Cung cấp quy tắc hoàn tiền, thanh toán, giao hàng, SLA hoặc ưu tiên nguồn | `get_policy(topic)`; trả evidence chính sách |
| Verifier | Bản nháp output và evidence reference thu được trong case | Kiểm tra liên kết evidence, tính nhất quán issue/status, confidence và phép tính refund | Không gọi tool; ghi `verification_completed` vào trace |

Coordinator giao riêng từng miền dữ liệu cho specialist. Các lời gọi evidence chỉ dùng ID có trong
`referenced_order_ids` hoặc entity do gateway trả về; nội dung khiếu nại không phải quyền truy vấn
một entity.

## 3. Giao tiếp giữa các agent

Message envelope gồm case ID, order ID được tham chiếu, task code, kết quả tool và (khi thành công)
evidence envelope. Mọi assignment và handoff gắn với `case_id`; tool result chỉ được tiêu thụ sau
khi gateway trả về thành công. Specialist nhận một tác vụ giới hạn và chỉ trả kết quả một lần,
không có ủy quyền đệ quy hay vòng lặp handoff. Nếu `try_call` thất bại, specialist báo nguồn không
khả dụng thay vì biến lỗi thành evidence.

## 4. Vòng đời evidence

MCP client kiểm tra từng evidence envelope theo schema MCP evidence. Gateway tạo idempotency key
phạm vi case/tool/arguments, retry lỗi transient và xóa cache của case sau khi CLI xử lý xong case
đó. `solve_case` ghi nhận evidence reference khi agent tiêu thụ kết quả, chỉ đưa reference nhận
được vào output và ghi cùng các reference đó trong sự kiện verifier. Sau đó packager đối chiếu
reference đã trích dẫn với server audit. Không đọc evidence trực tiếp từ file server hoặc tái sử
dụng evidence giữa các case.

## 5. Chính sách xử lý lỗi

| Lỗi | Retry? | Fallback / cách xử lý | Trace |
| --- | --- | --- | --- |
| MCP timeout, lỗi mạng, 5xx hoặc 429 | Có; exponential backoff có jitter và giới hạn số lần, kèm timeout mỗi lần gọi trong `resilience.py` | `try_call` trả về kết quả nguồn không khả dụng; nếu thiếu evidence bắt buộc, output yêu cầu điều tra thủ công | Agent handoff với decision `*_UNAVAILABLE`; verifier ghi nhận kết quả |
| Không tìm thấy entity trong phạm vi case | Không; lỗi gateway vĩnh viễn được cache âm | Phản hồi hợp lệ `found=false` là evidence của sự vắng mặt; không thay bằng entity tự đoán | Kết quả thành công được tiêu thụ với reference do server cấp |
| Entity ngoài phạm vi hoặc request không hợp lệ | Không | Không retry hoặc truy vấn ID đoán; cần điều tra nếu lỗi này ngăn việc kết luận | Agent handoff báo nguồn không khả dụng |
| Evidence response không hợp lệ | Không | Từ chối response; không sử dụng nội dung của nó | Gateway error được xử lý như nguồn không khả dụng |
| LLM lỗi, timeout hoặc JSON sai | Không áp dụng; workflow này không dùng LLM | Chỉ dùng quy tắc xác định dựa trên evidence | Không ghi prompt hoặc nội dung model vào trace |
| Ngày giao trong order và shipment mâu thuẫn | Không | Gọi `get_policy(topic="data_sources")`; chỉ chọn nguồn khi policy chỉ rõ, nếu không thì hạ confidence và yêu cầu điều tra | `data_conflicts` ghi hai nguồn và cách xử lý theo policy |
| Thiếu policy hoặc evidence specialist không đủ | Không | Không suy đoán số tiền refund hay quy tắc; dùng `needs_investigation` và yêu cầu xem xét thủ công nếu ảnh hưởng kết quả | Verifier event ghi issue và evidence reference |

`ResilientGateway` chịu trách nhiệm retry và idempotency. Workflow không tự retry và không biến
nguồn lỗi thành một câu trả lời có vẻ thành công.

## 6. Bất biến của verifier

Trước khi finalize, workflow kiểm tra hoặc đảm bảo:

- Output tuân theo schema L3A và dùng cùng case ID với input.
- Mọi reference được trích dẫn đều đến từ MCP result thành công đã tiêu thụ trong case này.
- ID trong `affected_entities` lấy từ order, item, payment và shipment data do gateway trả về.
- Khi refund bằng 0, danh sách refund line rỗng; nếu lớn hơn 0, tổng các dòng sau khi làm tròn
  bằng số refund đề xuất và có policy tường minh hỗ trợ số tiền đó.
- `insufficient_evidence` có confidence thấp và không đề xuất refund.
- Confidence được giới hạn trong `[0, 1]`; xung đột nguồn chưa giải quyết làm giảm confidence và
  yêu cầu điều tra.
- Không đề xuất refund phụ thuộc policy khi evidence policy không có hoặc không rõ ràng.

CLI thực hiện kiểm tra JSON Schema cuối cùng sau khi `solve_case` trả về.

## 7. Khả năng tái lập

Workflow dùng quy tắc xác định, không gọi LLM và không dùng random seed. Idempotency, số lần
retry, backoff, timeout và thống kê MCP do `resilience.py` quản lý. Dependency được giới hạn
phiên bản trong `pyproject.toml`. Chạy từ thư mục gốc repo:
`day24 mock-server`, sau đó `day24 run --note "..."`, `day24 validate`, `day24 package` và
`day24 verify --mssv <MSSV>`. Tỷ lệ lỗi server và dữ liệu Olist/case local quyết định evidence và
số đo của lần chạy; cần có các dữ liệu này mới chạy được quy trình nộp bài từ đầu đến cuối.
