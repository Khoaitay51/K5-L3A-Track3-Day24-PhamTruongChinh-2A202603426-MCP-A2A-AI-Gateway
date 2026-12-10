# Architecture Record · Day 24 · Track 3

Tài liệu mô tả kiến trúc hệ thống multi-agent điều tra khiếu nại thương mại điện tử trong `src/student_agent/workflow.py`, phối hợp qua `ResilientGateway` (MCP Evidence Gateway) và ghi vết bất biến theo schema `day24-trace-event-v1` / `day24-l3a-output-v2`.

## 1. System overview

Hệ thống chạy tuần tự cho từng case trong `inputs/<case_id>.json`:

```text
inputs/<case_id>.json
   │
   ▼
day24 run (CLI: emit case_received)
   │
   ▼
Coordinator (solve_case + _CaseContext)
   ├─► order-agent     ──► get_order, get_order_items, get_seller
   ├─► refund-agent    ──► get_refunds
   ├─► payment-agent   ──► get_payments
   ├─► shipment-agent  ──► get_shipment
   └─► policy-agent    ──► get_policy(topic)
          │                     │
          │                     ▼
          │             ResilientGateway (idempotency + retry + timeout)
          │                     │
          │                     ▼
          │             MCP Evidence Gateway (day24 mock-server + audit)
          ▼
       Verifier (_run_verifier: kiểm tra bất biến, phát verification_completed)
          │
          ▼
outputs/<case_id>.json + traces/trace.jsonl (CLI: emit case_finalized) + results/runs.csv
```

Mọi dữ liệu nghiệp vụ đều đi qua `ResilientGateway` tới MCP server; không có thành phần nào đọc trực tiếp file dữ liệu nội bộ của server.

## 2. Agent ownership

Nguyên tắc phân quyền tối thiểu (*least privilege*): chỉ agent chuyên trách của miền nào mới gọi tool của miền đó; Coordinator và Verifier không gọi bất kỳ MCP tool nào.

| Actor | Input | Trách nhiệm | Quyền gọi MCP tool | Output / handoff |
| --- | --- | --- | --- | --- |
| `coordinator` | `case` (`case_id`, `received_at`, `referenced_order_ids`, `customer_message`) | Điều phối theo trạng thái đơn và nội dung khiếu nại; tổng hợp `draft` output | Không gọi tool | `task_assigned` tới từng specialist và `verifier`; xuất output cuối |
| `order-agent` | `case_id`, `order_id` | Tra cứu đơn hàng, kiểm tra tồn tại (`found`), đọc item, tính tổng tiền hàng + phí ship, lấy seller khi đơn `unavailable` có item | `get_order`, `get_order_items`, `get_seller` | `ORDER_FOUND`, `ORDER_NOT_FOUND`, `ORDER_ITEMS_LOADED` kèm `evidence_refs` |
| `refund-agent` | `case_id`, `order_id`, `received_at` | Kiểm tra bản ghi hoàn tiền, trạng thái (`failed`/`pending`) và đối chiếu SLA (`expected_by` vs `received_at`) | `get_refunds` | `NO_REFUND_RECORD`, `REFUND_FAILED`, `REFUND_PENDING_WITHIN_SLA`, `REFUND_PENDING_OVERDUE` |
| `payment-agent` | `case_id`, `order_id`, `order_status`, `items_info`, `customer_message` | Lọc giao dịch `captured`, phát hiện đơn huỷ/hết hàng đã thu tiền, trừ trùng (`authorization_id` + số tiền), thu thừa (`captured_total > expected_total`) hoặc trả nhiều phần hợp lệ | `get_payments` | `CANCELED_ORDER_PAID`, `UNAVAILABLE_ORDER_PAID`, `DUPLICATE_CHARGE`, `PAYMENT_MISMATCH`, `VALID_SPLIT_PAYMENT`, `PAYMENT_NO_ANOMALY` |
| `shipment-agent` | `case_id`, `order_id`, `order_data` | Đọc vận đơn, kiểm tra giao trễ theo ngày lịch (`delivered_at.date() > estimated_delivery_date.date()`), phát hiện xung đột `delivered_at` giữa order và shipment | `get_shipment` | `SHIPMENT_NOT_FOUND`, `DELIVERY_LATE[_SOURCE_CONFLICT]`, `DELIVERY_ON_TIME[_SOURCE_CONFLICT]` |
| `policy-agent` | `case_id`, `topic` (`refund`, `refund_sla`, `payments`, `late_delivery`, `data_sources`) | Lấy quy tắc nghiệp vụ chính thức cho kết luận hoặc giải quyết xung đột nguồn dữ liệu | `get_policy` | `policy_decided` (`POLICY_<TOPIC>_APPLIED`) + `handoff` (`POLICY_<TOPIC>_READY`) |
| `verifier` | `_CaseContext`, `draft` output | Kiểm tra chéo toàn bộ bất biến trước khi chốt; giữ nguyên hoặc hạ cấp kết luận nếu vi phạm | Không gọi tool | `verification_completed` (`PASS` hoặc `DOWNGRADED_<REASON>`) |

## 3. Giao tiếp giữa các agent

- **Message envelope & Correlation**: Mỗi case khởi tạo một `_CaseContext(case_id, trace)` để gắn mọi lời gọi và trace event đúng `case_id`, tránh rò rỉ ngữ cảnh chéo case. Dữ liệu giao nhận giữa Coordinator và các specialist là các Python `dict` có cấu trúc cố định (kết quả nghiệp vụ + `ref`/`refs` đã nhận từ gateway).
- **Điều kiện handoff**:
  - `order-agent` trả `ORDER_NOT_FOUND` khi `data.found=false` → Coordinator rẽ thẳng sang nhánh `insufficient_evidence` và đưa qua `verifier`.
  - Đơn `canceled` đi qua `refund-agent` trước; chỉ khi `NO_REFUND_RECORD` mới chuyển sang `payment-agent`.
  - Khiếu nại giao hàng đi qua `shipment-agent`; nếu phát hiện xung đột ngày giao thì gọi `policy-agent(topic="data_sources")`; chỉ khi `DELIVERY_LATE` mới gọi thêm `order-agent` (`FETCH_ORDER_ITEMS`) để xác định `late_delivery_seller` vs `late_delivery_logistics`.
  - Khiếu nại thanh toán kiểm tra `duplicate_charge` trước bằng `payment-agent`, chỉ gọi `get_order_items` khi cần tính `expected_total` cho `payment_mismatch` hoặc `valid_split_payment`.
- **Timeout & Chống vòng lặp**: Luồng điều phối là đồ thị có hướng không chu trình (DAG) tuần tự: mỗi specialist được giao tối đa một nhiệm vụ cho mỗi pha, không gọi ngược lại Coordinator hay specialist khác. Mỗi lời gọi MCP qua `ResilientGateway` bị giới hạn bởi `call_timeout = 60.0s` và `max_attempts = 3`.
- **Quan sát qua Trace**: Chỉ ghi sự kiện có thể kiểm chứng (`task_assigned`, `tool_result_consumed`, `handoff`, `policy_decided`, `verification_completed`) với `actor`, `target`, `decision_code`, `tool_name`, `evidence_refs`; tuyệt đối không ghi prompt, chuỗi suy luận riêng (CoT) hay thông tin cá nhân/API key.

## 4. Evidence lifecycle

1. **Xác thực hợp đồng MCP**: `mcp_gateway.py` kiểm tra mọi phản hồi tool theo schema `day24-mcp-evidence-v1` (có `evidence_ref` khớp `^ev_[A-Za-z0-9_-]{20,96}$`, `result_hash`, `domain`, `data`).
2. **Ghi nhận tiêu thụ (`tool_result_consumed`)**: Ngay khi nhận được evidence, `_CaseContext.consumed()` lưu `evidence_ref` vào tập `ctx.consumed_refs` của riêng case đó và phát event `tool_result_consumed` kèm `actor`, `tool_name`, `evidence_refs`.
3. **Liên kết vào output**: Coordinator chỉ đưa các `evidence_ref` thật sự phục vụ kết luận của case vào `output["evidence_refs"]` (loại trùng, tối đa 30 ref), đồng thời trích các entity (`order_ids`, `item_ids`, `seller_ids`, `payment_references`, `shipment_ids`) trực tiếp từ `data`. Evidence `found=false` vẫn có `evidence_ref` hợp lệ và được trích dẫn làm bằng chứng cho `insufficient_evidence`.
4. **Cách ly giữa các case**: `idempotency_key(case_id, tool, args)` băm kèm `case_id`, và `cli.py` gọi `gateway.forget_case(case_id)` trong khối `finally` sau mỗi case nên evidence không bao giờ bị dùng lại giữa hai case khác nhau.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter (`0.5s` → `8.0s`), `call_timeout = 60s` (`resilience.py`) | Hết retry thì raise `GatewayError(transient)`, CLI ghi `insufficient_evidence` (`fallback.py`, `confidence=0.2`, refund `0`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found | Không: cache âm theo `idempotency_key` (`PERMANENT_KINDS`) hoặc `data.found=false` từ server | Nếu `data.found=false` ở `get_order`/`get_shipment`, agent trích dẫn chính `evidence_ref` đó để kết luận `insufficient_evidence`; nếu tool lỗi `not_found`, CLI hoặc `try_call` hạ cấp | `handoff` (`ORDER_NOT_FOUND`/`SHIPMENT_NOT_FOUND`) hoặc `FALLBACK_TOOL_NOT_FOUND` |
| Response sai evidence contract | Không (`INVALID_RESPONSE`) | Fallback an toàn, loại bỏ dữ liệu hỏng | `verification_completed`, `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover sang provider phụ với circuit breaker (`llm_gateway.py`) | Rule-based workflow mặc định không phụ thuộc LLM (`LLM_PROVIDER` trống) | Không trace prompt; chỉ ghi `provider` nếu dùng LLM |
| Source conflict (`order` vs `shipment` `delivered_at`) | Không retry | Gọi `policy-agent` với `get_policy(topic="data_sources")`, chọn `shipment.delivered_at` làm nguồn chuẩn, ghi vào `data_conflicts` (`resolution_code="PREFER_CARRIER_TRACKING"`) và giảm nhẹ `confidence` (`0.94` → `0.90`) | `handoff` (`DELIVERY_LATE_SOURCE_CONFLICT`), `policy_decided` (`POLICY_DATA_SOURCES_APPLIED`), `verification_completed` (`PASS`) |
| Invalid specialist result (vi phạm invariant ở Verifier) | Không retry | `_run_verifier` từ chối chốt và hạ cấp toàn bộ output về `insufficient_evidence` / `needs_investigation`, `confidence=0.25`, `recommended_refund_brl=0.0`, `refund_lines=[]`, `resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"]` | `verification_completed` với `decision_code="DOWNGRADED_<REASON>"`, `attributes={"passed": false, "downgraded": true}` |

Kiểm thử offline: `day24 simulate` và `pytest -q` (chi tiết tại `docs/resilience.md`). Retry luôn có cận trên và idempotent; không bao giờ biến dữ liệu thiếu thành giá trị phỏng đoán.

## 6. Verification invariants

Trước khi trả kết quả về CLI để validate theo JSON Schema `day24-l3a-output-v2`, `_run_verifier` kiểm tra 5 nhóm bất biến bắt buộc:

1. **Evidence ownership & linkage**: Khi có `order_ids`, `evidence_refs` không được rỗng; mọi `ref` trong `output["evidence_refs"]` phải khớp regex `^ev_[A-Za-z0-9_-]{20,96}$` và nằm trong `ctx.consumed_refs` (đã được `tool_result_consumed` trong chính case hiện tại).
2. **Money totals**: `recommended_refund_brl >= 0`, mọi `refund_lines[].amount_brl >= 0`, và `abs(round(sum(amount_brl), 2) - round(recommended_refund_brl, 2)) <= 0.01`.
3. **Status / action / issue consistency**:
   - `case_status == "no_action"` bắt buộc `recommended_refund_brl == 0.0` và `refund_lines == []`.
   - `case_status == "action_required"` bắt buộc có ít nhất một mã trong `resolution_actions`.
   - `primary_issue == "insufficient_evidence"` bắt buộc đi với `case_status == "needs_investigation"`, `recommended_refund_brl == 0.0`, `refund_lines == []` và `confidence <= 0.4`.
4. **Entity scope & responsibility**: Mọi `refund_lines[].entity_id` (khi khác `null`) phải thuộc tập `order_ids ∪ payment_references ∪ ctx.known_refund_ids`; mọi `responsible_parties` có `party_type == "seller"` phải có `party_id` thuộc `affected_entities.seller_ids`.
5. **Confidence bounds**: `0.0 <= confidence <= 1.0`, phản ánh mức độ chắc chắn thực tế (`0.95` cho duplicate/refund failed, `0.93–0.94` cho các case rõ ràng, `0.90` khi có `data_conflicts`, `0.20–0.25` khi thiếu chứng cứ).

## 7. Reproducibility

- **Cấu hình suy luận**: Workflow chạy hoàn toàn bằng bộ luật xác định (`LLM_PROVIDER=` rỗng trong `.env`), không cần GPU và không phụ thuộc mô hình LLM bên ngoài.
- **Môi trường & phụ thuộc**: Python 3.12.3 trong `.venv`, cài đặt từ `pyproject.toml` (`httpx2>=2,<3`, `jsonschema[format]>=4.25,<5`, `mcp>=2,<3`, `python-dotenv>=1.1,<2`, `pytest>=8.4,<9`, `ruff>=0.12,<1`).
- **Concurrency & Retry**: Xử lý tuần tự từng case (`concurrency = 1`), `RetryPolicy(max_attempts=3, base_delay=0.5, max_delay=8.0, jitter=0.25, call_timeout=60.0)` trong `src/student_agent/resilience.py`.
- **Dữ liệu & Lệnh tái lập**:
  1. Khởi chạy server sạch: `day24 mock-server` (`http://127.0.0.1:8001/mcp`, `fault_rate=0.0`).
  2. Chạy toàn bộ 100 case: `day24 run --note "final"` (lưu số đo vào `results/runs.csv`).
  3. Kiểm tra hợp lệ: `day24 validate` và `pytest -q`.
  4. Đóng gói & tự kiểm: `day24 package` và `day24 verify --mssv 2A202603426`.
- **Bảo mật**: `MCP_API_KEY` được nạp từ `.env` (đã chặn bởi `.gitignore`), không lưu khoá API hay token trong mã nguồn, trace hoặc tài liệu.
