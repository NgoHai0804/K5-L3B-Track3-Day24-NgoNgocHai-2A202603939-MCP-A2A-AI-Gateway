# Báo cáo Day 24 · Track 3 · Ngô Ngọc Hải · 2A202603939

Fork: https://github.com/NgoHai0804/K5-L3B-Track3-Day24-NgoNgocHai-2A202603939-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `6b9e8a2`.

Hệ thống gọi MCP 418 lần khi không lỗi (`fault=0`: `requests=418`, `server_calls=418`).
`ResilientGateway` retry tối đa 3 lần cho mỗi lời gọi, có backoff.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Không tiêm lỗi nên không lời gọi nào thất bại. |
| `fault=0.05` | ~20 | 0 | 5% lời gọi lỗi tạm thời; retry che được. Case chỉ fallback khi cùng lời gọi lỗi cả 3 lần: 0,05³ = 0,0125% → kỳ vọng 418 × 0,0125% ≈ 0,05 case. |
| `fault=0.2` | ~100 | ~3 | 20% lời gọi lỗi. Fallback khi lỗi cả 3 lần: 0,2³ = 0,8% → kỳ vọng 418 × 0,8% ≈ 3,3 case. Số retry kỳ vọng ≈ 418 × (0,2 + 0,2²) ≈ 100. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

- `fault=0` và `fault=0.05`: đúng (0 fallback). Ở `fault=0.05` retry thực tế là 34, cao hơn kỳ vọng
  ~20 do 5% là xác suất ngẫu nhiên trên ~450 lời gọi (kỳ vọng ~22), dao động này bình thường.
- `fault=0.2`: retry 106 khớp kỳ vọng ~100, nhưng fallback chỉ 1 (dự đoán ~3). Đúng cơ chế (fallback
  chỉ xảy ra khi cùng lời gọi lỗi 3 lần liên tiếp = 0,8%); con số 1 so với 3 là ngẫu nhiên của 416 case.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `f200eb8488f0` | 418 | 418 | 0 | 0 | 0 |
| `fault=0.05` | `f200eb8488f0` | 418 | 452 | 34 | 0 | 0 |
| `fault=0.2` | `f200eb8488f0` | 416 | 522 | 106 | 1 | 1 |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Ở `fault=0.05` (418 request), retry che hết: 34 retry, 0 fallback, tức tỉ lệ case fallback = 0%.
  Ở `fault=0.2` (416 request), vẫn che gần hết: 106 retry nhưng chỉ 1 fallback = 0,24% số case. Vậy
  retry che được lỗi tới khoảng `fault=0.2`; fallback chỉ xuất hiện khi cùng một lời gọi lỗi 3 lần
  liên tiếp.
- `server_calls` lớn hơn `requests` đúng bằng số retry: 452 − 418 = 34 (`fault=0.05`) và
  522 − 416 = 106 (`fault=0.2`). Mỗi retry là một lời gọi thật gửi lại tới server, nên
  `server_calls = requests + retries`.
- Case fallback ở `fault=0.2`: `L3A_MOCK_055` (lẽ ra là `valid_split_payment`). `get_shipment` lỗi
  503 ba lần liên tiếp nên `ResilientGateway` raise `GatewayError(transient)`, CLI ghi
  `insufficient_evidence` cho case. Hệ quả: case mất kết luận nghiệp vụ (đáng ra `no_action`, hoàn 0)
  và thành `needs_investigation`, confidence thấp, chỉ trích được phần evidence đã nhận.

## 2. Naive so với resilient (`day24 simulate`)

Bảng `day24 simulate` (offline, không cần mạng):

| scenario | naive | resilient | calls (naive/resilient) | retry | dedup | llm | detail |
|---|---|---|---|---|---|---|---|
| happy_path | OK | OK | 4 / 4 | 0 | 0 | - | |
| transient_timeout | CRASH | OK | 2 / 3 | 1 | 0 | - | naive: TimeoutError get_payments |
| server_503_twice | CRASH | OK | 1 / 4 | 2 | 0 | - | naive: 503 get_order |
| hung_call | OK | OK | 2 / 3 | 1 | 0 | - | |
| full_outage | CRASH | FALLBACK | 2 / 4 | 2 | 0 | - | transient → insufficient_evidence |
| not_found | CRASH | FALLBACK | 1 / 1 | 0 | 0 | - | not_found → insufficient_evidence |
| bad_response | CRASH | FALLBACK | 2 / 2 | 0 | 0 | - | invalid_response → insufficient_evidence |
| duplicate_calls | OK | OK | 5 / 2 | 0 | 3 | - | |
| llm_primary_down | CRASH | OK | 1 / 1 | 0 | 0 | secondary | naive: LLMError overloaded |
| llm_bad_json | CRASH | OK | 1 / 1 | 0 | 0 | secondary | naive: ValueError no JSON |
| llm_all_down | CRASH | FALLBACK | 1 / 1 | 0 | 0 | rule_fallback | LLM down → rule |

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó:

- `duplicate_calls`: naive gọi 5 lần, resilient chỉ gọi 2 lần (dedup 3). Cơ chế: `idempotency_key()`
  băm `(case_id, tool, args)`; `ResilientGateway.call` tra `_results` trả lại kết quả đã cache, và
  `_inflight` để các lời gọi trùng đồng thời dùng chung một future → server không bị gọi thừa.
- `transient_timeout`: naive crash với `TimeoutError`; resilient retry (backoff + jitter) và trả OK
  sau 1 retry — `_call_with_retry` phân loại lỗi transient rồi thử lại.

## 3. Phân tích 3 case

### 3.1 Một case `insufficient_evidence`

`L3A_MOCK_007`. Khách: "I paid for order 17730abfa8d9d28e57620c6e99043790 and never heard back."
Coordinator giao `order-agent` gọi `get_order(order_id=17730abfa8d9d28e57620c6e99043790)`; evidence trả
`data.found=false` (kèm `warnings`) — đây là bằng chứng của sự vắng mặt. Kết luận
`primary_issue=insufficient_evidence`, `case_status=needs_investigation`, `confidence=0.2`, hoàn 0,
`evidence_refs=[ev_MOCK_kGUBYCDM5kOoegPlLaA8LTAetdV5-wla]`. Không gọi thêm tool vì đơn không tồn tại;
không đoán dữ liệu.

### 3.2 Một case có `data_conflicts`

`L3A_MOCK_021` (khách báo giao trễ 22 ngày). `get_order` và `get_shipment` lệch nhau ở thời điểm giao:
`order.order_delivered_customer_date = 2018-01-08 17:35:24`, còn `shipment.delivered_at =
2018-01-09 19:35:24`. Hỏi `get_policy(topic="data_sources")` → "Carrier tracking (shipment) is
authoritative over the order record", nên chọn nguồn `shipment`. Ghi `data_conflicts`:
`field=delivered_at`, `sources=[order, shipment]`, `selected_source=shipment`,
`resolution_code=CARRIER_AUTHORITATIVE`. Vẫn trễ (shipment giao sau `estimated_delivery_date`), và
`handed_to_carrier_at` (`2017-11-29 18:59:01`) sớm hơn `shipping_limit_date` (`2017-12-04 03:31:44`)
→ lỗi hãng vận chuyển: `late_delivery_logistics`, confidence 0.85, hoàn tiền ship `14.1` BRL.

### 3.3 Một case bạn làm sai hoặc không chắc

`L3A_MOCK_005` (`unavailable_order_paid`). Khách: "item out of stock and I was charged anyway."
Đơn `unavailable`, `get_order_items` trả `items: []` nên `seller_ids` rỗng (đúng theo GUIDE) và hệ
thống không gọi `get_seller` với id đoán. Điểm chưa chắc: bên chịu trách nhiệm — mình chọn
`party_type=seller, party_id=null` vì lỗi là hết hàng, nhưng cũng có thể coi là `platform`; không có
evidence để xác định seller cụ thể. Số tiền hoàn lấy theo policy `refund` ("full amount captured")
= 245,66 BRL. Sẽ hỏi coach cách quy trách nhiệm khi `items: []`.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm (refund, trừ tiền trùng, thu thừa, xung đột nguồn) | Các ca trừ tiền trùng/thu thừa và refund là dữ liệu sinh, nên quy tắc của mình chỉ đúng với cách tiêm của khoá học; dữ liệu bán lẻ thật có thể có hoàn tiền một phần hoặc nhiều loại tiền tệ. |
| Lời khiếu nại sinh từ mẫu câu | Mình phân loại theo loại vấn đề suy ra từ evidence chứ không tin lời khách; nếu câu thật mơ hồ hơn, `unsupported_claim`/`insufficient_evidence` có thể bị dùng sai. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi là 503 ngẫu nhiên không trạng thái; ở hệ nhiều dịch vụ thật, lỗi một phần và dữ liệu trễ có thể khác, nên số retry/fallback đo được chỉ mang tính minh hoạ cơ chế. |
| Chấm bằng scorer so với đáp án có sẵn | Điểm phản ánh khớp với đáp án của bộ case, không phải chất lượng chăm sóc khách hàng thật; các lựa chọn như bên chịu trách nhiệm có thể lệch đáp án dù lập luận đúng. |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

- Dùng trợ lý AI (Claude trong Kilo) để đọc đề, dựng khung `solve_case` và rà soát logic phân loại;
  mọi dòng trong `workflow.py` do mình đọc lại và chịu trách nhiệm giải thích.
- Tài liệu đã đọc: `README.md`, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`,
  `contracts/schemas/l3a-output-v2.schema.json`.
- Không trao đổi code hay số đo với bạn học khác.

## 6. Bonus (nếu làm)

Không làm bonus (MCP Apps, AG-UI) trong bài này.
