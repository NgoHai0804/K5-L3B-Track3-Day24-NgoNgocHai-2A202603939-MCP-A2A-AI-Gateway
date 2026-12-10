# Architecture Record · Day 24 · Track 3

Mô tả thiết kế hệ multi-agent điều tra 100 khiếu nại. Code chính ở `src/student_agent/workflow.py`
(hàm `solve_case` và các hàm phụ). Không ghi prompt bí mật hay chain-of-thought.

## 1. System overview

```text
inputs/<case_id>.json
        │
        ▼
Coordinator (solve_case)
  ├── order-agent   ── get_order / get_order_items / get_seller
  ├── payment-agent ── get_payments
  ├── shipment-agent── get_shipment
  ├── refund-agent  ── get_refunds
  └── policy-agent  ── get_policy(topic)
        │                                   │
        │                                   └── MCP Evidence Gateway (world.json, audit)
        ▼
Verifier (verify_and_finalize)
        │
        ▼
outputs/<case_id>.json  +  traces/trace.jsonl  +  results/runs.csv
```

Coordinator không gọi tool trực tiếp: nó giao việc (`task_assigned`), nhận `handoff`, ghép output.
Mọi dữ liệu đi qua `gateway` (`ResilientGateway` bọc MCP client); verifier không gọi tool.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator (`solve_case`) | `case` | đọc `referenced_order_ids`, điều phối, ghép output, gọi verifier | ghi `task_assigned`, trả output dict |
| Order/Item (`order-agent`) | `order_id` | `get_order`; khi deliver, `get_order_items`; `get_seller` cho seller chịu trách nhiệm | `handoff(ORDER_FOUND/ITEMS_FOUND/SELLER_FOUND)`, trả order/items |
| Payment (`payment-agent`) | `order_id` | `get_payments`; tính tổng capture, dấu hiệu trùng/thu thừa | `handoff(PAYMENTS_CHECKED)` |
| Shipment (`shipment-agent`) | `order_id` | `get_shipment`; ngày giao, bàn giao, so với hạn | `handoff(SHIPMENT_CHECKED)` |
| Refund (`refund-agent`) | `order_id` | `get_refunds`; trạng thái pending/failed | `handoff(REFUNDS_CHECKED)` |
| Policy (`policy-agent`) | `case_id`, `topic` | `get_policy` cho `refund`/`refund_sla`/`late_delivery`/`payments` | `handoff`, `policy_decided` |
| Verifier (`verify_and_finalize`) | output nháp | kiểm tổng refund, ref, trạng thái, hành động | `verification_completed(PASS/DOWNGRADE_*)` |

Quyền gọi tool tối thiểu: order-agent không gọi `get_payments`; payment-agent không gọi `get_shipment`;
refund-agent chỉ `get_refunds`; policy-agent chỉ `get_policy`; verifier không gọi tool nào.
`get_seller` chỉ gọi với `seller_id` lấy từ `get_order_items` (đảm bảo trong scope của case).

## 3. Giao tiếp giữa các agent

- Message envelope tối thiểu: coordinator gửi `target` (tên agent) + `decision_code`; agent trả
  `handoff` với `decision_code`; evidence đi kèm qua `evidence_refs` ở `tool_result_consumed`.
- Tương quan: mọi bước dùng chung `case_id` (cũng là một phần của idempotency key), nên không lẫn
  evidence giữa các case.
- Điều kiện handoff: `ORDER_FOUND` khi `data.found=true`; `ORDER_NOT_FOUND` khi `found=false` →
  dừng nhánh và kết luận `insufficient_evidence`. Các bước chuyên trách chạy tuần tự, không vòng lặp.
- Timeout/vòng lặp: retry/timeout do `ResilientGateway` lo (Bước 5); luồng agent là DAG một lượt,
  không gọi vòng tròn nên không cần hop guard ở tầng này.
- Chỉ trace sự kiện/decision code quan sát được (`task_assigned`, `tool_result_consumed`, `handoff`,
  `policy_decided`, `verification_completed`); không trace nội dung suy luận hay dữ liệu cá nhân.

## 4. Evidence lifecycle

1. `gateway.call(tool, case_id, **args)` trả evidence `day26-mcp-evidence-v1`; MCP client validate
   theo `mcp-evidence-response-v1.schema.json` trước khi dùng.
2. Mỗi evidence được `consumed(agent, tool, evidence)` ghi `tool_result_consumed` với
   `evidence_refs=[evidence_ref]` và thêm vào danh sách `refs` của case.
3. `output.evidence_refs` = các ref đã trích (tối đa 30); mỗi ref trong output đều có một
   `tool_result_consumed` tương ứng.
4. `affected_entities` lấy trực tiếp từ evidence: `order_id`, `item_id`, `seller_id`,
   `payment_reference`, `shipment_id`.
5. Evidence không tái sử dụng giữa các case: CLI gọi `gateway.forget_case(case_id)` sau mỗi case.
6. Entity không tồn tại vẫn là evidence hợp lệ (`data.found=false`) và được trích khi kết luận
   `insufficient_evidence`.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Hết retry → `GatewayError(transient)`, CLI ghi `insufficient_evidence` cho case | `verification_completed` = `FALLBACK_TOOL_TRANSIENT` |
| Not found | Không: cache âm theo idempotency key | `insufficient_evidence` (bằng chứng vắng mặt) | `FALLBACK_TOOL_NOT_FOUND` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc (không dùng LLM trong bài này) | không trace prompt |
| Source conflict | Không (dữ liệu hai nguồn) | Chọn nguồn theo `get_policy("data_sources")` | ghi `data_conflicts` |
| Invalid specialist result | Không | Verifier hạ cấp kết luận (`insufficient_evidence`) | `verification_completed` = `DOWNGRADE_*` |

Chuỗi lỗi thật quan sát được từ server: `503 service unavailable, try again` (khớp
`TRANSIENT_MARKERS`); `... outside the scope of case ...` là `invalid_request` (không retry). Hai
marker này khớp với `resilience.py` nên không cần sửa.

Kiểm thử offline: `day24 simulate` và `pytest`. Retry có giới hạn và idempotent; không chuyển missing
evidence thành dữ liệu phỏng đoán.

## 6. Verification invariants

`verify_and_finalize` kiểm trước khi finalize; không đạt thì hạ cấp (không "sửa cho đẹp"):

- mọi `evidence_ref` trong output phải nằm trong tập ref đã nhận trong case này;
- tổng `refund_lines[].amount_brl` bằng `recommended_refund_brl` (làm tròn 2 chữ số);
- `case_status = no_action` thì tổng hoàn = 0; `action_required` thì có `resolution_actions`;
- `primary_issue = insufficient_evidence` đi với confidence thấp và hoàn 0;
- `confidence` trong [0, 1] và phản ánh mức chắc chắn;
- entity trong `affected_entities` lấy từ evidence đã nhận (đúng order/payment/shipment).

Vi phạm → output bị hạ xuống `insufficient_evidence`/`needs_investigation` với
`decision_code = DOWNGRADE_<LÝ_DO>`.

## 7. Reproducibility

- Python 3.12, `pip install -e ".[dev]"` (pin trong `pyproject.toml`: `mcp>=2,<3`,
  `jsonschema[format]>=4.25,<5`, `httpx2>=2,<3`, `python-dotenv>=1.1,<2`).
- Không dùng LLM (`LLM_PROVIDER` rỗng) → chỉ luật, kết quả tất định theo dữ liệu.
- Server local: `day24 mock-server` (127.0.0.1:8001/mcp); lỗi tiêm bằng `--fault-rate`.
- Lệnh chạy: `day24 run --note "..."`, `day24 validate`, `day24 simulate`, `day24 package`,
  `day24 verify --mssv <MSSV>`.
- Idempotency key = sha256 của `(case_id, tool, args)`; cache theo case, xoá sau mỗi case.
- Không ghi API key vào repo; `.env` chỉ ở máy local và đã bị `.gitignore`.
