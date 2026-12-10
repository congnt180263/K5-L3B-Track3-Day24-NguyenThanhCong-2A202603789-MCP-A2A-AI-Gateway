# Báo cáo Day 24 · Track 3 · Nguyễn Thành Công · 2A202603789

Fork: https://github.com/congnt180263/K5-L3B-Track3-Day24-NguyenThanhCong-2A202603789-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `14eb204`

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Server không tiêm lỗi 503 (`fault_rate=0`), mọi lời gọi MCP hợp lệ thành công ngay ở lần thử đầu tiên nên không có retry và không có case nào bị fallback. |
| `fault=0.05` | ~15–25 | 0 | Với khoảng 350–450 lời gọi MCP trên 100 case và xác suất lỗi mỗi lần gọi `p = 0.05`, kỳ vọng có khoảng 18–23 lần lỗi 503 cần retry. Xác suất một lời gọi hỏng cả 3 lần liên tiếp là $0.05^3 = 0.000125$ (~0.05 case trên toàn bộ 400 calls), nên gần như chắc chắn `fallback_cases = 0`. |
| `fault=0.2` | ~85–115 | 2–4 | Với `p = 0.2`, mỗi lần gọi thành công trung bình tốn nhiều hơn 1 request (`E[calls] ≈ 1 / (1 - 0.2) = 1.25` nếu không giới hạn retry), tổng số retry trên ~400 logical requests khoảng 90–110 lần. Xác suất 1 tool call hỏng liên tiếp 3 lần là $0.2^3 = 0.008$ (0.8%); với ~4 tool calls/case (xác suất hỏng ít nhất 1 tool/case $\approx 1 - (1 - 0.008)^4 \approx 3.16\%$), kỳ vọng có khoảng 2–4 case rơi vào fallback. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

Cả 3 mức đều khớp sát với dự đoán:
- `fault=0`: dự đoán `retries = 0, fallback_cases = 0`, thực tế `retries = 0, fallback_cases = 0`.
- `fault=0.05`: dự đoán `retries = 15–25, fallback_cases = 0`, thực tế `retries = 22, fallback_cases = 0`.
- `fault=0.2`: dự đoán `retries = 85–115, fallback_cases = 2–4`, thực tế `retries = 100, fallback_cases = 3`.
Điểm đáng chú ý ở `fault=0.2` là `requests` giảm từ `416` (ở `fault=0` và `fault=0.05`) xuống `410`: do 3 case bị `GatewayError` sớm (`L3A_MOCK_008` ở `get_order`, `L3A_MOCK_076` ở `get_order_items`, `L3A_MOCK_043` ở `get_payments`), nên các bước specialist phía sau của 3 case đó không được thực thi (giảm 6 logical requests).

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `09dee4e2f246` | 416 | 416 | 0 | 0 | 0 |
| `fault=0.05` | `09dee4e2f246` | 416 | 438 | 22 | 0 | 0 |
| `fault=0.2` | `09dee4e2f246` | 410 | 510 | 100 | 3 | 3 |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào?
  Với `max_attempts = 3`, retry che phủ hoàn toàn ở điều kiện `fault=0.05` (`retries = 22`, `failures = 0`, `fallback_cases = 0` trên 416 logical requests). Sang điều kiện `fault=0.2`, dù retry xử lý thành công tới 100 lần lỗi 503, vẫn có 3 lời gọi hỏng cả 3 lần liên tiếp (`failures = 3`, `fallback_cases = 3` trên 410 logical requests).
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu?
  Mỗi lần gặp lỗi `503 service unavailable` (`ErrorKind.TRANSIENT`), `ResilientGateway._call_with_retry` thực hiện gọi lại server (`self.stats.server_calls += 1`) mà không tăng `self.stats.requests` (vì vẫn thuộc cùng một logical call). Do đó luôn có `server_calls = requests + retries` (khi `cache_hits = 0`): ở `fault=0.05`, `server_calls` lớn hơn `requests` đúng 22 lần (`438 - 416 = 22`, tăng 5.29%); ở `fault=0.2`, `server_calls` lớn hơn `requests` đúng 100 lần (`510 - 410 = 100`, tăng 24.39%).
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case?
  Ba case bị fallback ở `fault=0.2` là `L3A_MOCK_008` (lỗi `get_order` sau 3 lần thử), `L3A_MOCK_043` (lỗi `get_payments` sau 3 lần thử) và `L3A_MOCK_076` (lỗi `get_order_items` sau 3 lần thử). CLI buộc phải áp dụng `insufficient_evidence_output` (`primary_issue = "insufficient_evidence"`, `case_status = "needs_investigation"`, `confidence = 0.2`, `recommended_refund_brl = 0`), giữ cho 97 case còn lại không bị dừng, nhưng làm 3 case này mất kết luận nghiệp vụ thật (ví dụ `L3A_MOCK_008` thực chất là `payment_mismatch` hoàn `19.06 BRL` ở lần chạy `final` với `fault=0`).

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

- **Case**: `L3A_MOCK_007` (kết quả lần chạy `final` với `fault=0`).
- **Lời khách**: `"I paid for order 17730abfa8d9d28e57620c6e99043790 and never heard back. What happened?"` (`customer_id: null`).
- **Agent & tool**: `coordinator` phát `task_assigned` (`LOOKUP_ORDER`) cho `order-agent`. `order-agent` gọi `get_order(case_id="L3A_MOCK_007", order_id="17730abfa8d9d28e57620c6e99043790")`, nhận về `data.found = false` kèm cảnh báo `"entity not found in source system"` và `evidence_ref = ev_MOCK_8YuMh6XhPDvJ3WABlRHGJVatw8uFem_d`. Sau khi ghi `tool_result_consumed` và `handoff` (`ORDER_NOT_FOUND`), luồng chuyển sang `verifier` (`PASS`).
- **Kết luận & confidence**: `primary_issue = "insufficient_evidence"`, `case_status = "needs_investigation"`, `confidence = 0.25`, `recommended_refund_brl = 0.0`, `resolution_actions = ["ESCALATE_TO_MANUAL_REVIEW"]`, trích dẫn chính `ev_MOCK_8YuMh6XhPDvJ3WABlRHGJVatw8uFem_d` làm bằng chứng của sự vắng mặt.

### 3.2 Một case có `data_conflicts`

- **Case**: `L3A_MOCK_021` (kết quả lần chạy `final` với `fault=0`).
- **Lời khách**: `"Order be8e82214fcaada34c6b645f54e20737 arrived 22 days late. I want compensation."`
- **Agent & tool**:
  - `order-agent` gọi `get_order` (`ev_MOCK_1PfxDg0-agq24OfGkzV74NNlzrcvPrn6`) và `get_order_items` (`ev_MOCK_56-aSfiqmlEiJwNugWmJmKuyOAMc1U7H`).
  - `shipment-agent` gọi `get_shipment` (`ev_MOCK_d44HHc_4xtJOSjpWKV6sc1CV2mx1uup5`), phát hiện `order.order_delivered_customer_date` khác với `shipment.delivered_at`.
  - `policy-agent` gọi `get_policy(topic="data_sources")` (`ev_MOCK_XHtk7EEGFg6_Ye543mQQxZwDniWv58Yt`) xác nhận nguồn `shipment` có thẩm quyền cao hơn, ghi `data_conflicts` cho trường `delivered_at` (`selected_source = "shipment"`, `resolution_code = "PREFER_CARRIER_TRACKING"`), rồi gọi `get_policy(topic="late_delivery")` (`ev_MOCK_GExs0Vl3b8ToP5VmDwX6gOf3hSD2uatQ`).
- **Kết luận & confidence**: `primary_issue = "late_delivery_logistics"`, `case_status = "action_required"`, `confidence = 0.93`, bên chịu trách nhiệm là `logistics_provider` (`carrier_loggi`), hoàn tiền vận chuyển `14.1 BRL` (`REFUND_FREIGHT`).

### 3.3 Một case bạn làm sai hoặc không chắc

- **Case**: `L3A_MOCK_005` (`unavailable_order_paid`, kết quả lần chạy `final`).
- **Lời khách**: `"Order 68664ce4c84bcf1e6682d90992c7504d: item out of stock and I was charged anyway."`
- **Agent & tool**: `order-agent` gọi `get_order` (`ev_MOCK_hek9c0p1-bx8bwRGIGLwJruXK7_N9B1I`) và `get_order_items` (`ev_MOCK_b6V0ADcoO6YDXbMi_WDa3PDo3n4p7BXK`), nhận danh sách `items: []`; `refund-agent` gọi `get_refunds` (`ev_MOCK_1a50843TLwTkTmTB00G7vG7erlrSbpXM`); `payment-agent` gọi `get_payments` (`ev_MOCK_RFkpgNpJpAqijRoDZy4PSbB3uNpFQwfL`); `policy-agent` gọi `get_policy(topic="refund")` (`ev_MOCK_nFapcmc3B0jK6_NKnfnPeZM53zM3n8B8`).
- **Điểm không chắc & cách sửa**: Khi `get_order_items` trả về rỗng (`items: []`), hệ thống không có `seller_id` nên phải để `seller_ids = []` và `party_id = null` cho `responsible_parties` (`seller`), tránh gọi `get_seller` với id đoán. Tuy nhiên, trong `workflow.py`, điều kiện gọi `refund-agent` đang chạy cho cả đơn `unavailable` khiến phát sinh thêm 1 lời gọi `get_refunds` không thật sự cần thiết (`NO_REFUNDS_FOUND`). Nếu tối ưu theo tiêu chí `efficiency` (L3B), nên chỉ gọi `get_refunds` khi lời khiếu nại hỏi về hoàn tiền (`intent == "refund_status"`) hoặc đơn `canceled`. Kết luận hiện tại: `unavailable_order_paid`, `case_status = "action_required"`, `confidence = 0.95`, hoàn `245.66 BRL` (`ISSUE_FULL_REFUND`).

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
