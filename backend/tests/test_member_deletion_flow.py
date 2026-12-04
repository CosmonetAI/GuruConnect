from types import SimpleNamespace
from uuid import uuid4

import pytest

from recorder import routes


class _Secret:
    def get_secret_value(self):
        return "test-service-role"


class _Connection:
    def __init__(self):
        self.calls = []

    async def execute(self, sql, params=()):
        self.calls.append((sql, params))


class _ConnectionContext:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, *args):
        return False


class _Database:
    def __init__(self, connection):
        self.connection_value = connection

    def connection(self):
        return _ConnectionContext(self.connection_value)


class _AuthResponse:
    status_code = 204


class _AuthClient:
    def __init__(self):
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def delete(self, url, **kwargs):
        self.calls.append(url)
        return _AuthResponse()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["salesperson", "receptionist", "dealer"])
async def test_member_deletion_flow_completes_for_each_non_owner_role(monkeypatch, role):
    organisation_id = uuid4()
    owner_id = uuid4()
    member_id = uuid4()
    connection = _Connection()
    settings = SimpleNamespace(
        supabase_url="https://example.supabase.co",
        supabase_service_role_key=_Secret(),
    )
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(db=_Database(connection), settings=settings)),
        state=SimpleNamespace(request_id="test"),
    )
    context = SimpleNamespace(
        role="owner",
        id=organisation_id,
        member_id=owner_id,
        user=SimpleNamespace(id=owner_id),
    )

    async def fake_one(connection_arg, sql, params=()):
        if "select role from members" in sql:
            return {"role": role}
        return None

    auth_client = _AuthClient()
    monkeypatch.setattr(routes, "one", fake_one)
    monkeypatch.setattr(routes.httpx, "AsyncClient", lambda **kwargs: auth_client)

    result = await routes.delete_member(member_id, request, context)

    statements = [sql.lower() for sql, _ in connection.calls]
    assert result == {"deleted": True, "user_id": str(member_id)}
    assert any("delete from members" in sql for sql in statements)
    assert auth_client.calls == [f"https://example.supabase.co/auth/v1/admin/users/{member_id}"]

    if role == "salesperson":
        assert any("delete from dealer_invoice_references" in sql and "account_member_id" in sql for sql in statements)
        assert any("update dealer_account_mappings" in sql and "books_contact_id=''" in sql for sql in statements)
        assert any("update guruconnect_enquiries set assigned_to" in sql for sql in statements)
        assert any("normalized_email" in sql and "normalized_phone" in sql for sql in statements)
    elif role == "dealer":
        assert any("delete from dealer_invoice_references" in sql and "dealer_id" in sql for sql in statements)
        assert not any("update guruconnect_enquiries set assigned_to" in sql for sql in statements)
    else:
        assert not any("update guruconnect_enquiries set assigned_to" in sql for sql in statements)

