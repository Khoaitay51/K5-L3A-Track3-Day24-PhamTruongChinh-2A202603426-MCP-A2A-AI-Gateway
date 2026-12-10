# Báo cáo Day 24 · Track 3 · Phạm Trường Chinh · 2A202603426

Fork: https://github.com/Khoaitay51/K5-L3A-Track3-Day24-PhamTruongChinh-2A202603426-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: <điền mã commit>

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Không tiêm lỗi 503 (`F = 0`), mọi lời gọi MCP đều thành công ngay lần thử đầu nên không phát sinh retry hay fallback. |
| `fault=0.05` | 15–22 (kỳ vọng ~18) | 0 | Với 343 request ở điều kiện bình thường và `RetryPolicy(max_attempts=3)`, số retry kỳ vọng là `343 * (0.05 + 0.05^2) ≈ 18`; xác suất lỗi cả 3 lần liên tiếp là `0.05^3 = 0.0125%` (kỳ vọng ~0.043 request), nên retry với exponential backoff + jitter che gần như hoàn toàn lỗi 5%. |
| `fault=0.2` | 70–95 (kỳ vọng ~82) | 2–4 (kỳ vọng ~3) | Với `F = 0.2` và `max_attempts = 3`, xác suất một request hết retry là `0.2^3 = 0.8%`; trên ~343 request kỳ vọng ~2.74 request raise `GatewayError(transient)` đẩy case tương ứng sang fallback `insufficient_evidence`, còn số retry kỳ vọng vào khoảng `343 * (0.2 + 0.2^2) ≈ 82` (có thể thấp hơn đôi chút nếu case dừng sớm khi fallback). |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

<điền đối chiếu>

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.05` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.2` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? <điền>
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? <điền>
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? <điền>

## 2. Naive so với resilient (`day24 simulate`)

<điền bảng kết quả `day24 simulate`>

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó: <điền>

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
