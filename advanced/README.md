# Bonus · Day 24 · Track 3

Hai bài nâng cao (tùy chọn), làm sau khi `day24 run` đã chạy ổn với Evidence Gateway.

Cài thêm: `python -m pip install -e ".[dev,advanced]"`.

Chạy test bonus (không nằm trong `tests/` nên `pytest -q` ở gốc không gom):

```sh
python -m pytest advanced -q      # 9 test
```

---

## Bài 1 · MCP Apps — `case-review`

MCP server riêng (không phải Evidence Gateway), chỉ **đọc** `outputs/` và `traces/` để người vận
hành duyệt kết luận. Tool `review_case` gắn UI `ui://case-review/review.html`; `flag_case` chỉ cho
UI gọi (`_meta.ui.visibility = ["app"]`) và ghi `review/flags.jsonl` theo kiểu idempotent.

Chạy:

```sh
# stdio
python -m advanced.mcp_apps.case_review

# hoặc dựng in-process cho một host MCP Apps
python -c "from advanced.mcp_apps.case_review import build_server; build_server().run()"
```

Test in-process (`advanced/mcp_apps/test_case_review.py`) kiểm:

- `review_case` có `_meta.ui.resourceUri`, `flag_case` có `visibility=["app"]`;
- `read_resource("ui://case-review/review.html")` trả MIME `text/html;profile=mcp-app`;
- `review_case` phát hiện evidence ref không có `tool_result_consumed` (`orphan_evidence_refs`);
- `case_id = "../secrets"` bị từ chối;
- `flag_case` idempotent: gọi hai lần cùng `(case_id, reason_code)` chỉ tạo một dòng.

Preview/screenshot: `advanced/mcp_apps/preview_host.html` là host tối giản nạp `review.html` trong
iframe và đẩy một `ui/notifications/tool-result` mẫu. Mở qua HTTP server tĩnh:

```sh
python -m http.server 8078
# rồi mở http://127.0.0.1:8078/advanced/mcp_apps/preview_host.html
```

Ảnh: `advanced/screenshots/mcp-apps-review.png`.

Ràng buộc: `case_id` validate bằng `CASE_ID_PATTERN` trước khi đọc file (chặn path traversal),
`reason_code` theo `^[A-Z][A-Z0-9_]{2,79}$`, HTML tự chứa (không CDN), server không tạo hay sửa `ev_`.

---

## Bài 2 · AG-UI — timeline điều tra + chat

Web app hai khung. Backend chạy chính `solve_case` của bài nộp, bọc gateway và trace bằng lớp quan
sát (`ObservingGateway`, `ObservingTrace`) rồi stream **SSE** các event AG-UI:

- mỗi lời gọi MCP → `TOOL_CALL_START` / `TOOL_CALL_ARGS` / `TOOL_CALL_END` / `TOOL_CALL_RESULT`
  (result chỉ mang `{evidence_ref, domain, found}`, không gửi toàn bộ dữ liệu);
- mỗi `task_assigned` → `STEP_STARTED`, mỗi `handoff` / `policy_decided` → `STEP_FINISHED`;
- mỗi trace event → `STATE_DELTA` (`add /timeline/-`); output cuối → `STATE_DELTA` (`replace /output`);
- kết thúc bằng `RUN_FINISHED` hoặc `RUN_ERROR`.

Chạy demo:

```sh
day24 mock-server --fault-rate 0.05        # terminal 1
python -m advanced.ag_ui.app               # terminal 2 -> http://127.0.0.1:8077
```

Test (`advanced/ag_ui/test_ag_ui.py`):

- thứ tự event: `RUN_STARTED` đầu, `RUN_FINISHED`/`RUN_ERROR` cuối; mỗi `TEXT_MESSAGE_*` đủ
  START/CONTENT/END cùng `messageId`; mỗi `toolCallId` đủ START/ARGS/END/RESULT; `STEP_STARTED` và
  `STEP_FINISHED` khớp `stepName`;
- áp `STATE_SNAPSHOT` + mọi `STATE_DELTA` → `status="done"`, `output.case_id` đúng, timeline đủ 5 loại
  event bắt buộc (`task_assigned`, `tool_result_consumed`, `handoff`, `policy_decided`,
  `verification_completed`);
- chat trả lời chỉ từ output đã có;
- solver ném lỗi → stream kết thúc bằng `RUN_ERROR`.

Trace của demo ghi riêng vào `traces/agui-trace.jsonl`, không trộn vào trace nộp bài.

Ảnh: `advanced/screenshots/agui-timeline.png` (điều tra xong) và
`advanced/screenshots/agui-chat.png` (hỏi tiếp, trả lời từ output).

Ghi chú: retry nằm trong `ResilientGateway` nên trong suốt với UI; chạy `--fault-rate 0.05` vẫn hoàn
tất. `RUN_ERROR` chứa thông báo lỗi rõ, không treo stream.
