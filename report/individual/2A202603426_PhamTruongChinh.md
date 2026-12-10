# Báo cáo Day 24 · Track 3 · Phạm Trường Chinh · 2A202603426

Fork: https://github.com/Khoaitay51/K5-L3A-Track3-Day24-PhamTruongChinh-2A202603426-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `624c468`

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Không tiêm lỗi 503 (`F = 0`), mọi lời gọi MCP đều thành công ngay lần thử đầu nên không phát sinh retry hay fallback. |
| `fault=0.05` | 15–22 (kỳ vọng ~18) | 0 | Với 343 request ở điều kiện bình thường và `RetryPolicy(max_attempts=3)`, số retry kỳ vọng là `343 * (0.05 + 0.05^2) ≈ 18`; xác suất lỗi cả 3 lần liên tiếp là `0.05^3 = 0.0125%` (kỳ vọng ~0.043 request), nên retry với exponential backoff + jitter che gần như hoàn toàn lỗi 5%. |
| `fault=0.2` | 70–95 (kỳ vọng ~82) | 2–4 (kỳ vọng ~3) | Với `F = 0.2` và `max_attempts = 3`, xác suất một request hết retry là `0.2^3 = 0.8%`; trên ~343 request kỳ vọng ~2.74 request raise `GatewayError(transient)` đẩy case tương ứng sang fallback `insufficient_evidence`, còn số retry kỳ vọng vào khoảng `343 * (0.2 + 0.2^2) ≈ 82` (có thể thấp hơn đôi chút nếu case dừng sớm khi fallback). |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

- Ở `fault=0`: thực tế `retries = 0`, `fallback_cases = 0` — khớp hoàn toàn với dự đoán (`0` và `0`).
- Ở `fault=0.05`: thực tế `retries = 17`, `fallback_cases = 0` — nằm gọn trong khoảng dự đoán (`15–22` retries và `0` fallback_cases).
- Ở `fault=0.2`: thực tế `retries = 68`, `fallback_cases = 1` (`L3A_MOCK_090`), đều hơi thấp hơn khoảng dự đoán (`70–95` retries và `2–4` fallback_cases). Nguyên nhân là dao động ngẫu nhiên của phép thử Bernoulli độc lập trên 343 request: với xác suất vượt quá 3 lần thử $p = 0.2^3 = 0.008$, độ lệch chuẩn là $\sigma = \sqrt{343 \times 0.008 \times 0.992} \approx 1.65$, nên giá trị `1` nằm trong khoảng $\approx 1.05\sigma$ quanh kỳ vọng `2.74`; đồng thời số lần bị tiêm lỗi 503 thực tế trong lần chạy này ít hơn kỳ vọng một chút nên `retries = 68` sát cận dưới `70`.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `a51c82afb1c1` | 343 | 343 | 0 | 0 | 0 |
| `fault=0.05` | `a51c82afb1c1` | 343 | 360 | 17 | 0 | 0 |
| `fault=0.2` | `a51c82afb1c1` | 343 | 411 | 68 | 1 | 1 |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? Với `RetryPolicy(max_attempts=3)`, cơ chế retry che hoàn toàn lỗi ở mức `fault=0` (`retries=0`, `fallback_cases=0`) và `fault=0.05` (`retries=17`, `failures=0`, `fallback_cases=0`, 100/100 case giải bình thường). Khi tăng lên `fault=0.2`, dù retry đã cứu được đa số lỗi tạm thời (`retries=68`), vẫn bắt đầu xuất hiện `failures=1` và `fallback_cases=1` vì xác suất một lời gọi gặp 503 cả 3 lần liên tiếp là $0.2^3 = 0.8\%$.
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? Do mỗi workflow chạy `cache_hits=0` và `inflight_joins=0`, mỗi lần `ResilientGateway` thử lại một lỗi 503 tạm thời sẽ gửi thêm đúng 1 lời gọi tới server, tạo quan hệ `server_calls = requests + retries`. Cụ thể: ở `fault=0`, `server_calls - requests = 0` (`343` so với `343`); ở `fault=0.05`, `server_calls` lớn hơn `requests` đúng **17** lần gọi (`360` vs `343`, tăng `4.96%`); ở `fault=0.2`, `server_calls` lớn hơn `requests` đúng **68** lần gọi (`411` vs `343`, tăng `19.83%`).
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? Ở `fault=0.2`, duy nhất case **`L3A_MOCK_090`** bị fallback tại bước `get_policy` sau 3 lần thử (`GatewayError: get_policy [transient] after 3 attempt(s): ... 503 service unavailable, try again`). Thay vì giữ kết luận bình thường ở `fault=0` (`refund_pending`), CLI đã ghi kết luận an toàn từ `fallback.py`: `primary_issue = "insufficient_evidence"`, `case_status = "needs_investigation"`, `confidence = 0.2`, `cause_code = "TOOL_TRANSIENT"`, `recommended_refund_brl = 0`, `evidence_refs = []` và `resolution_actions = ["ESCALATE_TO_MANUAL_REVIEW"]` để tránh suy đoán khi thiếu chính sách xác thực.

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

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó: Ở kịch bản **`server_503_twice`** (`get_order` trả lỗi 503 hai lần rồi mới thành công), nhánh `naive` `CRASH` ngay tại lời gọi đầu tiên (`calls=1`, `RuntimeError: 503 service unavailable`). Trong `resilience.py`, hàm `classify()` ánh xạ thông điệp chứa `"503"`/`"unavailable"` thành `ErrorKind.TRANSIENT`, và `_call_with_retry()` cùng `RetryPolicy(max_attempts=3)` thực hiện thử lại có `delay()` (exponential backoff + jitter), giúp vượt qua 2 lần lỗi (`retry=2`, `calls=4`) và trả kết quả `OK`. Ngoài ra ở kịch bản **`duplicate_calls`** (3 agent gọi song song + 1 lần gọi lại `get_order`), nhánh `naive` gửi cả 5 lời gọi ra server (`calls=5`), còn `ResilientGateway` dùng `idempotency_key(case_id, tool_name, arguments)` kết hợp `_inflight` (`asyncio.shield` gộp lời gọi đồng thời) và `_results` (cache theo case) để giảm xuống chỉ còn `calls=2` (`dedup=3`).

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

- **Case**: `L3A_MOCK_007` (kênh `chat`, `received_at = 2018-06-01T00:00:00Z`, lần chạy `final` với `fault=0`).
- **Lời khách nói**: `"I paid for order 17730abfa8d9d28e57620c6e99043790 and never heard back. What happened?"`
- **Quá trình điều tra & `evidence_ref`**:
  - `coordinator` giao `order-agent` (`LOOKUP_ORDER`) gọi `get_order(order_id="17730abfa8d9d28e57620c6e99043790")`.
  - MCP Gateway trả `data.found = false` kèm `evidence_ref = ev_MOCK_1cz4rUKsSN9JlZHgH9Xjal0oMcjXcRv_` (**bằng chứng của sự vắng mặt**). `order-agent` phát `tool_result_consumed` và `handoff(ORDER_NOT_FOUND)`.
  - Vì đơn hàng không tồn tại trong hệ thống nguồn, `coordinator` không gọi thêm tool khác và không đoán dữ liệu, chuyển thẳng sang `verifier` (`PASS`).
- **Kết luận & vì sao**: `primary_issue = "insufficient_evidence"`, `case_status = "needs_investigation"`, `confidence = 0.25`, `cause_code = "ORDER_NOT_FOUND"`, `recommended_refund_brl = 0.0`, `resolution_actions = ["ESCALATE_TO_MANUAL_REVIEW"]`. Đây là `insufficient_evidence` (chứ không phải `unsupported_claim`) vì **không có bản ghi đơn hàng** để xác nhận hay bác bỏ lời khai đã thanh toán của khách, khác với trường hợp có đầy đủ dữ liệu giao hàng nói ngược lời khách.

### 3.2 Một case có `data_conflicts`

- **Case**: `L3A_MOCK_046` (kênh `web_form`, `received_at = 2018-04-19T05:18:26Z`, lần chạy `final` với `fault=0`).
- **Lời khách nói**: `"Order fe0f1672afc3d22359c77f44d5c1e5b1 arrived 18 days late. I want compensation."`
- **Quá trình điều tra & `evidence_ref`**:
  - `order-agent` gọi `get_order` (`ev_MOCK_d8iZoVfsf1VhMbUE10p4UUiZA2HEwbU2`): ghi nhận `order_delivered_customer_date = "2018-04-17 00:18:26"`, `order_estimated_delivery_date = "2018-04-05 00:00:00"`.
  - `shipment-agent` gọi `get_shipment` (`ev_MOCK_JLaVhKE_opDT8doUChTlOm8MSBU2fqr6`, `shipment_id = "shp_ff2f6f08b083707d"`): ghi nhận `delivered_at = "2018-04-18 05:18:26"` (lệch 1 ngày so với bảng `order`), `handed_to_carrier_at = "2018-03-19 16:54:30"` → phát `handoff(DELIVERY_LATE_SOURCE_CONFLICT)`.
  - `policy-agent` gọi `get_policy(topic="data_sources")` (`ev_MOCK_rfKHV_UG8cmu9taPRbiO2wsdy5UI1bPv`) xác định `shipment` là nguồn chuẩn, và `get_policy(topic="late_delivery")` (`ev_MOCK_mzaq91NvwFTzU6UBjnI9dfsZ4nauupN4`) lấy quy tắc hoàn phí vận chuyển.
  - `order-agent` gọi `get_order_items` (`ev_MOCK_Q4DNCeFPhymM-ZYbLN0ZIl27knIXt9UP`): item `fe0f1672afc3d22359c77f44d5c1e5b1#1`, `seller_id = "128639473a139ac0f3e5f5ade55873a5"`, `shipping_limit_date = "2018-03-19 04:27:59"`, `freight_value = 18.23`.
  - `verifier` kiểm tra toàn bộ 5 ref và phát `verification_completed(PASS)`.
- **Kết luận & vì sao**: `primary_issue = "late_delivery_seller"`, `case_status = "action_required"`, `confidence = 0.9` (giảm từ `0.94` xuống `0.90` vì có xung đột nguồn), `recommended_refund_brl = 18.23` BRL (`entity_id = "fe0f1672afc3d22359c77f44d5c1e5b1"`), `responsible_parties = [{"party_type": "seller", "party_id": "128639473a139ac0f3e5f5ade55873a5"}]`, và ghi `data_conflicts` (`field="delivered_at"`, `sources=["order", "shipment"]`, `selected_source="shipment"`, `resolution_code="PREFER_CARRIER_TRACKING"`). Lý do: theo ngày lịch `2018-04-18 > 2018-04-05` là giao trễ (thực tế trễ 13 ngày, ít hơn mức 18 ngày khách nói), và mốc bàn giao `2018-03-19 16:54:30` tuy cùng ngày nhưng **muộn giờ** so với `shipping_limit_date = 2018-03-19 04:27:59` nên lỗi thuộc seller.

### 3.3 Một case bạn làm sai hoặc không chắc

- **Case**: `L3A_MOCK_033` (kênh `email`, `received_at = 2018-05-22T19:32:22Z`, lần chạy `final` với `fault=0`).
- **Lời khách nói**: `"Order cdd1432a23108f3aff0acc23792b8285 arrived more than a week late, I want a refund of the shipping."`
- **Quá trình điều tra & `evidence_ref`**:
  - `order-agent` gọi `get_order` (`ev_MOCK_tDvI7OY0BjE_8VLc8exFI3sytbofMM-d`).
  - `shipment-agent` gọi `get_shipment` (`ev_MOCK_ZfqX_SBZrsIwKsyFKr5WQnSQ7TfSmpmy`, `shipment_id = "shp_cb47682e62f91775"`): `handed_to_carrier_at = "2018-05-17 14:56:00"`, `delivered_at = "2018-05-18 19:32:22"`, `estimated_delivery_date = "2018-05-23 00:00:00"`.
  - `policy-agent` gọi `get_policy(topic="late_delivery")` (`ev_MOCK_tS7c6ZS2EerSU5QciEevY3alsFXz1P2Z`).
  - `verifier` kiểm tra và phát `verification_completed(PASS)`.
- **Vì sao dễ sai / từng không chắc & cách sửa**:
  - **Cái bẫy của case này**: Nếu xem `get_order_items` trước, `shipping_limit_date` là `2018-05-17 03:15:15`, tức seller bàn giao muộn hơn hạn ~11 giờ (`2018-05-17 14:56:00`). Nếu vội xét `handed_to_carrier_at > shipping_limit_date` trước khi kiểm tra xem đơn có giao trễ tới khách hay không, hệ thống sẽ phân loại sai sang `late_delivery_seller` và hoàn phí ship sai quy định.
  - **Tương tự ở mốc phát triển CP3**, khi chưa có `refund-agent`, các case có `order_status = "canceled"` và đang có refund (`L3A_MOCK_004`, `L3A_MOCK_047`) từng bị gộp vào `canceled_order_paid` (28 case ở CP3, sau khi tách `refund-agent` ở CP4 giảm về đúng 10 `canceled_order_paid`, 9 `refund_pending`, 9 `refund_failed`).
  - **Cách xử lý chuẩn trong `workflow.py`**: Luôn kiểm tra điều kiện giao trễ theo **ngày lịch** (`delivered_at.date() > estimated_delivery_date.date()`) trước. Ở `L3A_MOCK_033`, `2018-05-18 <= 2018-05-23` (giao **sớm 5 ngày** so với hẹn), bác bỏ hoàn toàn khiếu nại trễ hơn 1 tuần của khách nên kết luận cuối là `primary_issue = "unsupported_claim"`, `case_status = "no_action"`, `confidence = 0.94`, `recommended_refund_brl = 0.0`, `resolution_actions = ["SHARE_DELIVERY_PROOF", "CLOSE_NO_ACTION"]`.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Các mẫu hoàn tiền, trừ trùng, thu thừa và xung đột nguồn là dữ liệu được tiêm theo kịch bản sạch hơn thực tế; quy tắc phân loại đạt 0 fallback trên `fault=0` không đồng nghĩa bao phủ hết ngoại lệ kế toán/hoàn tiền của một sàn thương mại điện tử đang vận hành thật. |
| Lời khiếu nại sinh từ mẫu câu | Bộ phân loại định tuyến theo từ khoá tiếng Anh hoạt động chính xác với mẫu câu đồng nhất của 100 case, nhưng sẽ dễ định tuyến sai hoặc bỏ sót ý định nếu gặp tin nhắn khách hàng đa ngôn ngữ, viết tắt, sai chính tả hoặc gộp nhiều vấn đề trong một đoạn văn tự do. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi tiêm là 503 ngẫu nhiên độc lập (`fault=0.05` và `fault=0.2`), chưa mô phỏng nghẽn mạng dây chuyền (correlated outages), lỗi sập database kéo dài hay độ trễ phân tán nhiều microservice thật, nên ngưỡng retry `max_attempts=3` có thể chưa đủ khi xảy ra sự cố hạ tầng thực tế. |
| Chấm bằng scorer so với đáp án có sẵn | Scorer đánh giá theo bộ nhãn và ràng buộc cố định của benchmark thay vì thẩm định chất lượng giao tiếp và phán xét tình huống xám của nhân viên CSKH thật, nên điểm số cao trên tập kiểm thử không bảo đảm trải nghiệm xử lý khiếu nại ngoài thực tế. |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

- **Công cụ AI đã sử dụng**: Trợ lý AI Antigravity (mô hình Gemini) hỗ trợ thiết kế cấu trúc multi-agent trong `src/student_agent/workflow.py`, đối chiếu schema, xử lý phân kỳ git và tổng hợp tài liệu `ARCHITECTURE.md` cùng báo cáo; toàn bộ mã nguồn, logic nghiệp vụ và kết quả thí nghiệm đã được tự kiểm tra lại trực tiếp qua `day24 validate`, `pytest -q` và `day24 verify`.
- **Tài liệu đã đọc**: [README.md](../../README.md), [CHECKPOINTS.md](../../CHECKPOINTS.md), [RUBRIC.md](../../RUBRIC.md), [RULES.md](../../RULES.md), [SUBMISSION.md](../../SUBMISSION.md), [docs/GUIDE.md](../../docs/GUIDE.md), [docs/mock-server.md](../../docs/mock-server.md), [docs/resilience.md](../../docs/resilience.md) và các schema trong `contracts/schemas/`.
- **Trao đổi**: Làm việc độc lập theo quy định bài cá nhân, không sao chép mã nguồn, kết quả chạy hay báo cáo từ học viên khác.

## 6. Bonus (nếu làm)

Không thực hiện phần bonus nâng cao (MCP Apps / AG-UI) trong bài nộp này; tập trung hoàn thiện đầy đủ luồng multi-agent, verifier, thí nghiệm độ bền và đóng gói chuẩn cho phần bắt buộc.
