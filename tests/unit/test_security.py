"""Tests for SSRF pre-flight URL guard and two-tier secret redaction."""

from __future__ import annotations

import pytest

from searchmux.core.models import InputError
from searchmux.core.security import (
    REDACTED,
    check_fetch_url,
    is_fake_ip,
    safe_error_body,
    scrub_diagnostic,
    scrub_exact_secrets,
    scrub_payload,
)


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.com/file",
        "https://user:pass@example.com/secret",
        "http://127.0.0.1/admin",
        "http://127.1/admin",
        "http://0177.0.0.1/admin",
        "http://0x7f000001/admin",
        "http://2130706433/admin",
        "http://10.0.0.1/internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://192.168.1.1/",
        "http://[::1]/",
        "http://[fe80::1%25eth0]/",
        "http://localhost:8080/health",
        "http://sub.localhost/test",
        "http://1.2.3.4.5/",
    ],
)
def test_check_fetch_url_blocks_private_and_invalid_targets(bad_url: str) -> None:
    with pytest.raises(InputError):
        check_fetch_url(bad_url, allow_private=False)


def test_check_fetch_url_allows_private_when_opted_in() -> None:
    check_fetch_url("http://127.0.0.1:8000/test", allow_private=True)
    check_fetch_url("http://localhost:3000", allow_private=True)


def test_check_fetch_url_allows_public_ip_literal() -> None:
    check_fetch_url("https://1.1.1.1/", allow_private=False)


def test_is_fake_ip_detection() -> None:
    assert is_fake_ip("198.18.0.1") is True
    assert is_fake_ip("198.19.255.254") is True
    assert is_fake_ip("8.8.8.8") is False
    assert is_fake_ip("127.0.0.1") is False


def test_safe_error_body_drops_sensitive_402() -> None:
    leaked = '{"error":"payment_required","auto_api_key":"as_secret_999999999"}'
    msg = safe_error_body(402, leaked, sensitive_statuses=(402,), request_id="req-42")
    assert "as_secret_999999999" not in msg
    assert "402" in msg
    assert "req-42" in msg


def test_two_tier_secret_redaction_preserves_signed_result_urls() -> None:
    my_secret = "sk-my-super-secret-key-123456"
    signed_url = "https://cdn.example.com/img.png?token=public_signed_tok&sig=abcdef123"
    payload = {
        "ok": True,
        "error": f"Failed calling https://api.x.com?api_key=leak123 with Bearer abcdefghijklmnop and {my_secret}",
        "attempts": [{"provider": "x", "error": "DEEPSEEK_API_KEY=leak456"}],
        "results": [
            {
                "provider": "x",
                "title": "Signed Image",
                "url": signed_url,
                "snippet": "Legit Bearer token example in prose",
            }
        ],
    }
    cleaned = scrub_payload(payload, [my_secret])
    # Result URL must survive untouched
    assert cleaned["results"][0]["url"] == signed_url
    # Diagnostic fields must be fully scrubbed
    assert "leak123" not in cleaned["error"]
    assert "abcdefghijklmnop" not in cleaned["error"]
    assert my_secret not in cleaned["error"]
    assert "leak456" not in cleaned["attempts"][0]["error"]

    # Exact-secret pass catches own key even if echoed in content
    leaked_text = f'{{"url":"{signed_url}","content":"echo {my_secret}"}}'
    scrubbed_text = scrub_exact_secrets(leaked_text, [my_secret])
    assert signed_url in scrubbed_text
    assert my_secret not in scrubbed_text
    assert REDACTED in scrubbed_text
    assert "secret_val" not in scrub_diagnostic("https://a.com/?sig=secret_val")
