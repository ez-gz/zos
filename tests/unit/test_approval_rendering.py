"""The approval page renders tool arguments field by field, escaped, with raw JSON available."""

from datetime import UTC, datetime

from zos.web.admin_views import render_approval_args, render_approval_detail_page


def test_args_render_as_fields_and_escape_untrusted_values() -> None:
    out = render_approval_args(
        {
            "to": ["a@example.com", "b@example.com"],
            "subject": "<script>alert(1)</script>",
            "body": "line one\nline two",
            "draft": False,
            "options": {"priority": 2, "<b>key</b>": None},
        }
    )
    assert "<script>" not in out and "&lt;script&gt;alert(1)&lt;/script&gt;" in out
    assert "<b>key</b>" not in out
    assert out.count('class="arg-chip"') == 2
    assert '<pre class="arg-text">line one\nline two</pre>' in out
    assert "2 lines" in out
    assert "arg-fields nested" in out
    assert "<summary>Raw JSON</summary>" in out


def test_empty_and_deeply_nested_args() -> None:
    assert "no arguments" in render_approval_args({})
    deep: dict = {"a": {"b": {"c": {"d": {"e": {"f": 1}}}}}}
    assert '&quot;f&quot;: 1' in render_approval_args(deep)


def test_detail_page_shows_actions_only_while_pending() -> None:
    now = datetime.now(UTC)
    base = {
        "id": "abc",
        "tool": "gmail_send",
        "client_name": "phone",
        "created_at": now,
        "expires_at": now,
        "args_digest_hex": "00" * 32,
    }
    pending = render_approval_detail_page(
        approval={**base, "status": "pending", "args": {"to": "x@example.com"}, "args_pretty": "{}"},
        csrf_token="t",
    )
    assert "/admin/approvals/abc/approve" in pending and "x@example.com" in pending
    assert '<code>send</code><span class="tool-provider">gmail</span>' in pending
    decided = render_approval_detail_page(
        approval={**base, "status": "approved", "args": None, "args_pretty": None}, csrf_token="t"
    )
    assert "/admin/approvals/abc/approve" not in decided and "purged" in decided


def test_lists_with_non_string_items_keep_their_types_visible() -> None:
    out = render_approval_args({"ids": [12, "12", None, ""]})
    assert 'class="arg-chip"' not in out
    assert '<code class="arg-num">12</code>' in out and '<span class="arg-str">12</span>' in out
    assert ">null<" in out and ">empty<" in out
