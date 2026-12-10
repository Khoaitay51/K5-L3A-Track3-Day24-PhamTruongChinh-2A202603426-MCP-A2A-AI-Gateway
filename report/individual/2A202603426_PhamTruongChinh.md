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

<điền case_id và phân tích>

### 3.2 Một case có `data_conflicts`

<điền case_id và phân tích>

### 3.3 Một case bạn làm sai hoặc không chắc

<điền case_id, vì sao sai hoặc không chắc, sẽ sửa thế nào>

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | <điền> |
| Lời khiếu nại sinh từ mẫu câu | <điền> |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | <điền> |
| Chấm bằng scorer so với đáp án có sẵn | <điền> |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

<điền>

## 6. Bonus (nếu làm)

<điền: bài nào, thư mục `advanced/...`, cách chạy, ảnh chụp hoặc GIF, test>
