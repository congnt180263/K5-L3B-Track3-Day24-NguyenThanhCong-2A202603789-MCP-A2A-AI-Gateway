# Báo cáo Day 24 · Track 3 · Nguyễn Thành Công · 2A202603789

Fork: https://github.com/congnt180263/K5-L3B-Track3-Day24-NguyenThanhCong-2A202603789-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: [điền mã commit sau khi chạy git commit -m "Du doan thi nghiem"]

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Server không tiêm lỗi 503 (`fault_rate=0`), mọi lời gọi MCP hợp lệ thành công ngay ở lần thử đầu tiên nên không có retry và không có case nào bị fallback. |
| `fault=0.05` | ~15–25 | 0 | Với khoảng 350–450 lời gọi MCP trên 100 case và xác suất lỗi mỗi lần gọi `p = 0.05`, kỳ vọng có khoảng 18–23 lần lỗi 503 cần retry. Xác suất một lời gọi hỏng cả 3 lần liên tiếp là $0.05^3 = 0.000125$ (~0.05 case trên toàn bộ 400 calls), nên gần như chắc chắn `fallback_cases = 0`. |
| `fault=0.2` | ~85–115 | 2–4 | Với `p = 0.2`, mỗi lần gọi thành công trung bình tốn nhiều hơn 1 request (`E[calls] ≈ 1 / (1 - 0.2) = 1.25` nếu không giới hạn retry), tổng số retry trên ~400 logical requests khoảng 90–110 lần. Xác suất 1 tool call hỏng liên tiếp 3 lần là $0.2^3 = 0.008$ (0.8%); với ~4 tool calls/case (xác suất hỏng ít nhất 1 tool/case $\approx 1 - (1 - 0.008)^4 \approx 3.16\%$), kỳ vọng có khoảng 2–4 case rơi vào fallback. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

[Chờ kết quả chạy 3 thí nghiệm fault=0, 0.05, 0.2 để đối chiếu]

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | [chờ chạy] | [chờ chạy] | [chờ chạy] | [chờ chạy] | [chờ chạy] | [chờ chạy] |
| `fault=0.05` | [chờ chạy] | [chờ chạy] | [chờ chạy] | [chờ chạy] | [chờ chạy] | [chờ chạy] |
| `fault=0.2` | [chờ chạy] | [chờ chạy] | [chờ chạy] | [chờ chạy] | [chờ chạy] | [chờ chạy] |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? [Chờ số liệu thực tế từ runs.csv]
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? [Chờ số liệu thực tế từ runs.csv]
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? [Chờ số liệu thực tế từ runs.csv]

## 2. Naive so với resilient (`day24 simulate`)

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó:
- Kịch bản `server_503_twice`: ở chế độ `naive`, `SimulatedEvidenceGateway` ném `RuntimeError("503 service unavailable")` ngay ở lần gọi `get_order` đầu tiên (`calls = 1`), khiến toàn bộ case **CRASH**. Ở chế độ `resilient`, `ResilientGateway` phân loại lỗi chứa chuỗi `"503"` / `"unavailable"` thuộc `ErrorKind.TRANSIENT`, thực hiện retry tối đa `max_attempts = 3` với exponential backoff (`RetryPolicy.delay`), giúp `get_order` thành công ở lần thử thứ 3 (`retries = 2`, `server_calls = 4`) và hoàn thành case ở trạng thái `OK`.
- Kịch bản `duplicate_calls`: khi 3 lời gọi `get_order` chạy song song và 1 lời gọi tuần tự sau đó, `naive` gọi server tới 5 lần (`calls = 5`). `ResilientGateway` dùng `idempotency_key(case_id, tool_name, arguments)` kết hợp `_inflight` join và cache `_results`, giảm xuống chỉ còn 2 lần gọi server (`calls = 2`, `dedup = 3`).

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

[Chờ chạy `day24 run --note "dev"` để trích đúng case_id và evidence_ref thực tế]

### 3.2 Một case có `data_conflicts`

[Chờ chạy `day24 run --note "dev"` để trích đúng case_id và evidence_ref thực tế]

### 3.3 Một case bạn làm sai hoặc không chắc

[Chờ chạy `day24 run --note "dev"` để phân tích case cụ thể]

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Các tình huống hoàn tiền, trừ tiền trùng, thu thừa hay xung đột nguồn là dữ liệu được bổ sung có chủ đích, không phản ánh đầy đủ tỷ lệ lỗi thực tế hay các trường hợp biên phức tạp (nhiều đơn hàng liên quan, hoàn tiền một phần nhiều đợt) ngoài hệ thống thật. |
| Lời khiếu nại sinh từ mẫu câu | Bộ phân loại bằng từ khóa (`_classify_complaint`) hoạt động chính xác trên các mẫu câu tiếng Anh cố định trong bộ 100 case, nhưng sẽ giảm độ chính xác nếu gặp tin nhắn khách hàng thật đa ngôn ngữ, viết tắt, sai chính tả hoặc diễn đạt mơ hồ. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi 503 được tiêm độc lập trên từng request theo xác suất đều, chưa mô phỏng lỗi dây chuyền (cascading failure), nghẽn cổ chai mạng kéo dài hay lỗi phụ thuộc giữa nhiều microservice thật. |
| Chấm bằng scorer so với đáp án có sẵn | Điểm số đánh giá mức độ khớp với bộ quy tắc và đáp án chuẩn của bài lab, không đo được mức độ hài lòng thực tế của khách hàng hoặc chi phí vận hành khi nhân viên chăm sóc khách hàng xử lý các case bị hạ cấp `needs_investigation`. |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

- Công cụ AI: sử dụng trợ lý AI trong IDE (Antigravity) để đọc hiểu kiến trúc repo, hỗ trợ thiết kế luồng multi-agent trong `src/student_agent/workflow.py`, kiểm tra lint/schema và rà soát cấu trúc tài liệu `ARCHITECTURE.md` cùng báo cáo; toàn bộ logic xử lý và số đo thực nghiệm đều do bản thân kiểm tra, chạy trực tiếp và hiểu rõ từng dòng code.
- Tài liệu đã đọc: `README.md`, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`, `RUBRIC.md`, `RULES.md`, `contracts/schemas/l3a-output-v2.schema.json`.
