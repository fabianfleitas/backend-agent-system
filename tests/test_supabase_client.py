from __future__ import annotations

import threading

from app.core import supabase as supabase_module


def test_get_supabase_client_is_thread_local(monkeypatch):
    created: list[object] = []

    def fake_create_client(url, key):
        client = object()
        created.append(client)
        return client

    monkeypatch.setattr("supabase.create_client", fake_create_client)
    monkeypatch.setattr(supabase_module.settings, "supabase_url", "https://example.test")
    monkeypatch.setattr(supabase_module.settings, "supabase_service_role_key", "service-key")

    results: dict[str, tuple[object, object]] = {}

    def worker(name: str):
        first = supabase_module.get_supabase_client()
        second = supabase_module.get_supabase_client()
        results[name] = (first, second)

    threads = [threading.Thread(target=worker, args=(f"t{i}",)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Cada thread reutiliza su propio cliente...
    for first, second in results.values():
        assert first is second
    # ...y threads distintos no comparten el mismo cliente.
    firsts = [pair[0] for pair in results.values()]
    assert len({id(c) for c in firsts}) == 3
    assert len(created) == 3
