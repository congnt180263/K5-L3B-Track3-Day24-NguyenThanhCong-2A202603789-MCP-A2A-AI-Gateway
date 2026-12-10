# Architecture Record · Day 24 · Track 3

Tài liệu mô tả thiết kế hệ thống multi-agent điều tra khiếu nại thương mại điện tử trong `src/student_agent/workflow.py`.

## 1. System overview

Luồng xử lý một case từ đầu vào tới kết quả cuối:

```text
inputs/<case_id>.json
   │
   ▼
Coordinator (đọc khiếu nại, phân loại ý định bằng từ khóa, điều phối)
   │
   ├── task_assigned ──► Order Agent ──► get_order, get_order_items (MCP)
   │                        │ (found=false -> hạ cấp insufficient_evidence)
   │                        ▼
   ├── task_assigned ──► Refund Agent ──► get_refunds (MCP)
   ├── task_assigned ──► Payment Agent ─► get_payments (MCP)
   ├── task_assigned ──► Shipment Agent ► get_shipment (MCP)
   ├── task_assigned ──► Policy Agent ──► get_policy (MCP: refund, late_delivery, refund_sla, payments, data_sources)
   │
   ▼ (mọi kết quả đi qua ResilientGateway + tool_result_consumed + handoff)
Verifier (kiểm tra 6 bất biến trước khi chốt)
   │
   ├── verification_completed (PASS hoặc DOWNGRADED_*)
   ▼
outputs/<case_id>.json + traces/trace.jsonl + results/runs.csv
```

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| `coordinator` | `case` (`case_id`, `referenced_order_ids`, `customer_message`) | Phân loại sơ bộ lời khiếu nại (`_classify_complaint`), giao việc có chọn lọc cho từng specialist, tổng hợp kết quả và chuyển cho verifier | `task_assigned`, `case_received`, `case_finalized` |
| `order-agent` | `case_id`, `order_id` | Gọi `get_order` và `get_order_items`; kiểm tra đơn có tồn tại (`found`), lấy `order_status`, danh sách item, `seller_ids`, `shipping_limit_date` | `ORDER_FOUND` hoặc `ORDER_NOT_FOUND` |
| `refund-agent` | `case_id`, `order_id` | Gọi `get_refunds` khi khiếu nại liên quan hoàn tiền hoặc đơn `canceled`/`unavailable`; xác định trạng thái `pending`/`failed` | `REFUNDS_CHECKED` hoặc `NO_REFUNDS_FOUND` |
| `payment-agent` | `case_id`, `order_id` | Gọi `get_payments`; tổng hợp số tiền đã capture, phát hiện trùng lặp `(authorization_id, payment_value)` hoặc thu thừa so với tổng `price + freight_value` | `PAYMENTS_CHECKED` |
| `shipment-agent` | `case_id`, `order_id` | Gọi `get_shipment`; kiểm tra ngày giao thực tế, ngày bàn giao hãng vận chuyển (`handed_to_carrier_at`), ngày hẹn (`estimated_delivery_date`) | `SHIPMENT_FOUND` hoặc `SHIPMENT_NOT_FOUND` |
| `policy-agent` | `case_id`, `topic` | Gọi `get_policy(topic)` (`refund`, `late_delivery`, `refund_sla`, `payments`, `data_sources`) để lấy luật hoàn tiền, SLA, trách nhiệm và nguồn ưu tiên khi có xung đột | `policy_decided` + `POLICY_APPLIED` / `DATA_CONFLICT_RESOLVED` |
| `verifier` | Bản nháp output + tập `evidence_refs` đã consume | Kiểm tra 6 bất biến đầu ra; hạ cấp về `insufficient_evidence` nếu vi phạm bất kỳ bất biến nào | `verification_completed` (`PASS` hoặc `DOWNGRADED_*`) |

Quyền gọi tool được tách biệt theo miền: `coordinator` và `verifier` không gọi MCP tool trực tiếp; mỗi specialist chỉ gọi tool thuộc miền của mình thông qua `ResilientGateway`.

## 3. Giao tiếp giữa các agent

- **Correlation**: mọi giao tiếp, lời gọi MCP và sự kiện trace đều gắn `case_id` của case đang xử lý; `ResilientGateway.forget_case(case_id)` xóa cache ngay khi kết thúc case để không rò rỉ dữ liệu giữa các case.
- **Message envelope & điều kiện handoff**:
  - `coordinator` phát `task_assigned(target, decision_code)` trước khi specialist chạy.
  - Specialist ghi `tool_result_consumed(tool_name, evidence_refs)` cho mỗi MCP response và kết thúc bằng `handoff(actor, target="coordinator", decision_code)`.
  - Nếu `order-agent` nhận `found=false`, quy trình dừng sớm các bước sau và chuyển thẳng sang `verifier` để chốt `insufficient_evidence`.
  - Nếu phát hiện xung đột `order.order_delivered_customer_date != shipment.delivered_at`, `coordinator` giao `policy-agent` tra cứu `get_policy(topic="data_sources")` và ưu tiên nguồn `shipment` theo chính sách.
- **Chống vòng lặp & timeout**: luồng thực thi là DAG có thứ tự cố định (`order -> refund/payment/shipment -> policy -> verifier`), không cho phép gọi đệ quy hay quay vòng lại specialist. Mỗi lời gọi MCP chịu `call_timeout = 60s` của `RetryPolicy`.
- **Bảo mật trace**: chỉ ghi `event_type`, `actor`, `target`, `decision_code`, `tool_name` và `evidence_refs`; không ghi prompt, chuỗi suy luận hay dữ liệu cá nhân.

## 4. Evidence lifecycle

1. **Validate contract**: `EvidenceGateway.call()` tự động kiểm tra mọi phản hồi MCP theo `contracts/schemas/mcp-evidence-response-v1.schema.json` trước khi trả về cho agent.
2. **Lưu & cô lập theo case**: `_CaseContext` giữ danh sách `evidence_refs` cục bộ cho từng `case_id` (loại trùng, tối đa 30 ref) và sao chép sâu (`copy.deepcopy`) từ `ResilientGateway` để tránh biến đổi chéo.
3. **Liên kết trace**: mỗi khi một specialist dùng một `evidence` để suy luận, `_CaseContext.consume()` lập tức emit `tool_result_consumed` với đúng `evidence_ref` đó.
4. **Mapping vào output**: verifier kiểm tra 100% `evidence_refs` trong output phải nằm trong tập ref đã được emit `tool_result_consumed` của chính `case_id` hiện tại; dữ liệu `found=false` vẫn được giữ lại làm bằng chứng cho sự vắng mặt.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff (`base_delay=0.5s`, `max_delay=8.0s`, `jitter=0.25`), `call_timeout=60s` (`resilience.py`) | Hết lần retry thì `GatewayError(transient)`, CLI chuyển sang `insufficient_evidence` (`fallback.py`), `confidence=0.2`, hoàn `0 BRL` | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found | Không: cache âm theo idempotency key (HTTP 404 hoặc `NOT_FOUND_MARKERS`); nếu server trả `data.found=false` thì coi là bằng chứng hợp lệ | Với `found=false`: trả `insufficient_evidence` kèm `evidence_ref` vừa nhận; với `GatewayError(not_found)`: CLI fallback | `handoff` (`ORDER_NOT_FOUND`) hoặc `FALLBACK_TOOL_NOT_FOUND` |
| Response sai evidence contract | Không (`ErrorKind.INVALID_RESPONSE`) | Fallback, không dùng dữ liệu hỏng | `verification_completed`, `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc (`_classify_complaint` dùng từ khóa/regex trong `workflow.py`) | Không trace prompt; chỉ dùng rule fallback xác định |
| Source conflict | Không retry; tra cứu `get_policy(topic="data_sources")` | Chọn nguồn `shipment` làm chuẩn theo chính sách và ghi nhận vào `data_conflicts` | `policy_decided` (`DATA_SOURCE_SHIPMENT_AUTHORITATIVE`) |
| Invalid specialist result | Không | Verifier phát hiện sai lệch và hạ cấp về `insufficient_evidence` / `needs_investigation`, hoàn `0 BRL`, `confidence=0.2` | `verification_completed` (`DOWNGRADED_*`) |

## 6. Verification invariants

Trước khi finalize mỗi case, `verifier` (`_verify_and_finalize`) kiểm tra đủ 7 điều kiện:
1. **Schema**: output tuân thủ `day24-l3a-output-v2` và khớp `case_id` đầu vào (được kiểm tra lại bởi `Contracts.validate_output`).
2. **Entity scope**: mọi entity trong `affected_entities` (`order_ids`, `item_ids`, `seller_ids`, `payment_references`, `shipment_ids`) được trích trực tiếp từ evidence của chính case đó.
3. **Evidence ownership & linkage**: mọi `evidence_ref` trong `output["evidence_refs"]` đều thuộc tập ref đã nhận và có event `tool_result_consumed` tương ứng trong trace.
4. **Money totals**: tổng `refund_lines[].amount_brl` làm tròn 2 chữ số thập phân phải bằng `financial_resolution.recommended_refund_brl`.
5. **Status/action consistency**: `case_status == "no_action"` bắt buộc `recommended_refund_brl == 0` và `refund_lines == []`; `case_status == "action_required"` bắt buộc có ít nhất 1 `resolution_actions`.
6. **Insufficient evidence rule**: khi `primary_issue == "insufficient_evidence"`, bắt buộc `case_status == "needs_investigation"` và `recommended_refund_brl == 0`.
7. **Confidence bounds**: `confidence` nằm trong đoạn `[0.0, 1.0]` và phản ánh độ chắc chắn thực tế (thấp `0.2–0.25` khi thiếu bằng chứng, cao `0.90–0.96` khi có bằng chứng đối chiếu đầy đủ).

## 7. Reproducibility

- **Chế độ suy luận**: Rules-only (`LLM_PROVIDER=` rỗng trong `.env`), hoàn toàn tất định dựa trên dữ liệu từ MCP Evidence Gateway và bộ luật trong `src/student_agent/workflow.py`.
- **Phụ thuộc & phiên bản**: Python `>=3.11` (chạy thực tế trên Python 3.14.6 trong `.venv`), các gói khóa trong `pyproject.toml` (`httpx2>=2,<3`, `jsonschema[format]>=4.25,<5`, `mcp>=2,<3`, `python-dotenv>=1.1,<2`, `pytest>=8.4,<9`, `ruff>=0.12,<1`).
- **Concurrency & giới hạn**: 100 case trong `case-set.json` chạy tuần tự từng case ở mức CLI, mỗi lời gọi MCP có `call_timeout=60s`, tối đa 3 lần thử lại.
- **Lệnh kiểm thử & tái lập**:
  - `pytest -q` và `day24 simulate` (kiểm tra offline, không cần server).
  - `day24 mock-server [--fault-rate F]` (terminal 1) và `day24 run --note "..."` + `day24 validate` (terminal 2).
  - `day24 package` và `day24 verify --mssv 2A202603789`.
