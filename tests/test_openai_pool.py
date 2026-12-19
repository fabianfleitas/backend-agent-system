from __future__ import annotations

from app.integrations.openai_pool import clear_shared_openai_clients, get_shared_openai_client


def test_shared_openai_client_reuses_instance_for_same_config() -> None:
    clear_shared_openai_clients()
    first = get_shared_openai_client(api_key="test-key", base_url="https://example.test/v1", timeout=5.0, max_retries=1)
    second = get_shared_openai_client(api_key="test-key", base_url="https://example.test/v1", timeout=5.0, max_retries=1)
    assert first is second
    different = get_shared_openai_client(api_key="test-key", base_url="https://example.test/v1", timeout=9.0, max_retries=1)
    assert different is not first
    clear_shared_openai_clients()
