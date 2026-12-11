from forex_ai.dashboard.error_messages import describe_error, with_error_message


def test_two_layer_errors_keep_existing_fields():
    original = {"ok": False, "error": "AUTH_TOKEN_MISSING", "request_id": "fixture"}
    for status in (200, 403):
        assert with_error_message(status, original) == {
            **original, "message": "Không tìm thấy token trong cấu hình.",
        }
    assert "message" not in original
    assert with_error_message(200, {"ok": True, "error": None}) == {"ok": True, "error": None}


def test_error_message_does_not_echo_diagnostic_suffix_or_unknown_input():
    diagnostic = "sample-private-value"
    assert diagnostic not in describe_error(f"PREFLIGHT:{diagnostic}")
    assert diagnostic not in describe_error(diagnostic)


def test_update_rollback_message_also_explains_a_known_worker_blocker():
    message = describe_error("RELEASE_ROLLED_BACK:RELEASE_SCHEDULED_WORKERS_DRAIN_TIMEOUT")
    assert "Đã quay về bản cũ." in message
    assert "Có dịch vụ chưa dừng kịp" in message
    assert "unknown-private-detail" not in describe_error("RELEASE_ROLLED_BACK:unknown-private-detail")
