from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.main import app

TEST_ENGINE = create_engine(
    "sqlite://",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)


@event.listens_for(TEST_ENGINE, "connect")
def enable_test_foreign_keys(connection, _record):
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()
TestingSessionLocal = sessionmaker(
    autocommit=False, autoflush=False, bind=TEST_ENGINE
)


def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def client():
    Base.metadata.create_all(bind=TEST_ENGINE)
    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=TEST_ENGINE)


def setup_firm_and_client(client, firm_name="Test Firm"):
    firm_response = client.post("/api/firms", params={"name": firm_name})
    assert firm_response.status_code == 200
    payload = firm_response.json()
    headers = {"X-Firm-Key": payload["api_key"]}
    client_response = client.post(
        "/api/clients",
        params={"client_ref": "CLIENT001"},
        headers=headers,
    )
    assert client_response.status_code == 200
    return headers


def transaction_data(ref="TXN001", amount="1000.00", date="2026-11-20T10:00:00"):
    return {
        "client_ref": "CLIENT001",
        "transaction_ref": ref,
        "transaction_type": "deposit",
        "amount": amount,
        "currency": "INR",
        "transaction_date": date,
    }


def create_transaction(client, headers, data=None):
    return client.post(
        "/api/transactions",
        json=data or transaction_data(),
        headers=headers,
    )


def test_create_firm_returns_one_time_api_key(client):
    response = client.post("/api/firms", params={"name": "Northbridge"})
    assert response.status_code == 200
    assert response.json()["name"] == "Northbridge"
    assert len(response.json()["api_key"]) > 30


def test_firm_api_key_is_required(client):
    response = client.get("/api/transactions")
    assert response.status_code == 401

    response = client.get(
        "/api/transactions", headers={"X-Firm-Key": "not-a-valid-key"}
    )
    assert response.status_code == 401


def test_create_transaction(client):
    headers = setup_firm_and_client(client)
    response = create_transaction(client, headers)
    assert response.status_code == 200
    assert response.json()["message"] == "Transaction created"


def test_duplicate_transaction_rejected(client):
    headers = setup_firm_and_client(client)
    assert create_transaction(client, headers).status_code == 200
    assert create_transaction(client, headers).status_code == 409


def test_negative_amount_rejected(client):
    headers = setup_firm_and_client(client)
    response = create_transaction(
        client, headers, transaction_data(amount="-500")
    )
    assert response.status_code == 422


def test_invalid_currency_rejected(client):
    headers = setup_firm_and_client(client)
    data = transaction_data()
    data["currency"] = "XYZ"
    response = create_transaction(client, headers, data)
    assert response.status_code == 422


def test_tenant_isolation(client):
    firm_a_headers = setup_firm_and_client(client, "Firm A")
    assert create_transaction(client, firm_a_headers).status_code == 200

    firm_b_headers = setup_firm_and_client(client, "Firm B")
    response = client.get("/api/transactions", headers=firm_b_headers)
    assert response.status_code == 200
    assert response.json() == []

    # Firm B cannot authenticate by guessing Firm A's numeric database ID.
    wrong_headers = {"X-Firm-Key": "1"}
    assert client.get("/api/transactions", headers=wrong_headers).status_code == 401


def test_client_balance_uses_decimal_arithmetic(client):
    headers = setup_firm_and_client(client)
    create_transaction(client, headers)

    withdrawal = transaction_data(ref="TXN002", amount="200")
    withdrawal["transaction_type"] = "withdrawal"
    assert create_transaction(client, headers, withdrawal).status_code == 200

    response = client.get(
        "/api/clients/CLIENT001/balance", headers=headers
    )
    assert response.status_code == 200
    assert Decimal(str(response.json()["balances"]["INR"])) == Decimal("800.00")


def test_historical_balance_excludes_later_transactions(client):
    headers = setup_firm_and_client(client)
    create_transaction(
        client, headers,
        transaction_data(ref="TXN-OLD", amount="100", date="2026-10-01T10:00:00"),
    )
    create_transaction(
        client, headers,
        transaction_data(ref="TXN-NEW", amount="50", date="2026-11-10T10:00:00"),
    )

    response = client.get(
        "/api/clients/CLIENT001/balance/history",
        params={"as_of": "2026-10-31T23:59:59"},
        headers=headers,
    )
    assert response.status_code == 200
    assert Decimal(str(response.json()["balances"]["INR"])) == Decimal("100.00")


def test_bulk_import_allows_partial_success(client):
    headers = setup_firm_and_client(client)
    valid = transaction_data(ref="BULK-OK", amount="25")
    invalid_client = transaction_data(ref="BULK-BAD", amount="30")
    invalid_client["client_ref"] = "MISSING"

    response = client.post(
        "/api/transactions/bulk",
        headers=headers,
        json={"transactions": [valid, invalid_client]},
    )
    assert response.status_code == 200
    assert response.json()["total"] == 2
    assert response.json()["results"][0]["status"] == "success"
    assert response.json()["results"][1]["status"] == "rejected"



def test_bulk_import_rejects_invalid_row_without_blocking_valid_row(client):
    headers = setup_firm_and_client(client)
    valid = transaction_data(ref="BULK-VALID", amount="75")
    invalid = transaction_data(ref="BULK-INVALID", amount="-10")

    response = client.post(
        "/api/transactions/bulk",
        headers=headers,
        json={"transactions": [valid, invalid]},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert body["results"][0]["status"] == "success"
    assert body["results"][1]["status"] == "rejected"
    assert body["results"][1]["row"] == 2

    ledger = client.get("/api/transactions", headers=headers)
    assert len(ledger.json()) == 1


def test_reverse_transaction_preserves_original_and_restores_balance(client):
    headers = setup_firm_and_client(client)
    created = create_transaction(client, headers)
    original_id = created.json()["transaction_id"]

    reversal = client.post(
        f"/api/transactions/{original_id}/reverse",
        headers=headers,
        json={"reversal_ref": "TXN-REVERSAL"},
    )
    assert reversal.status_code == 200

    balance = client.get(
        "/api/clients/CLIENT001/balance", headers=headers
    )
    assert Decimal(str(balance.json()["balances"]["INR"])) == Decimal("0.00")

    transactions = client.get("/api/transactions", headers=headers).json()
    assert len(transactions) == 2
    assert transactions[0]["transaction_ref"] == "TXN001"
    assert transactions[1]["reversal_of_id"] == original_id


def test_duplicate_reversal_is_rejected(client):
    headers = setup_firm_and_client(client)
    original_id = create_transaction(client, headers).json()["transaction_id"]

    first = client.post(
        f"/api/transactions/{original_id}/reverse",
        headers=headers,
        json={"reversal_ref": "REV-1"},
    )
    second = client.post(
        f"/api/transactions/{original_id}/reverse",
        headers=headers,
        json={"reversal_ref": "REV-2"},
    )
    assert first.status_code == 200
    assert second.status_code == 409


def test_audit_log_records_transaction_and_reversal(client):
    headers = setup_firm_and_client(client)
    original_id = create_transaction(client, headers).json()["transaction_id"]
    client.post(
        f"/api/transactions/{original_id}/reverse",
        headers=headers,
        json={"reversal_ref": "AUDIT-REV"},
    )

    response = client.get("/api/audit-logs", headers=headers)
    assert response.status_code == 200
    actions = [entry["action"] for entry in response.json()]
    assert actions == ["CREATED", "REVERSED"]



def test_audit_logs_are_isolated_between_firms(client):
    firm_a_headers = setup_firm_and_client(client, "Audit Firm A")
    assert create_transaction(client, firm_a_headers).status_code == 200

    firm_b_headers = setup_firm_and_client(client, "Audit Firm B")
    response = client.get("/api/audit-logs", headers=firm_b_headers)
    assert response.status_code == 200
    assert response.json() == []


def test_historical_balance_includes_incoming_transfer(client):
    headers = setup_firm_and_client(client, "Historical Transfer Firm")
    client.post(
        "/api/clients",
        params={"client_ref": "CLIENT002"},
        headers=headers,
    )
    transfer = transaction_data(
        ref="HIST-TRANSFER",
        amount="90.25",
        date="2026-10-10T12:00:00",
    )
    transfer["transaction_type"] = "transfer"
    transfer["counterparty_client_ref"] = "CLIENT002"

    created = create_transaction(client, headers, transfer)
    assert created.status_code == 200

    response = client.get(
        "/api/clients/CLIENT002/balance/history",
        params={"as_of": "2026-10-31T23:59:59"},
        headers=headers,
    )
    assert response.status_code == 200
    assert Decimal(str(response.json()["balances"]["INR"])) == Decimal("90.25")


def test_same_transaction_reference_can_exist_in_different_firms(client):
    firm_a_headers = setup_firm_and_client(client, "Reference Firm A")
    firm_b_headers = setup_firm_and_client(client, "Reference Firm B")

    assert create_transaction(client, firm_a_headers).status_code == 200
    assert create_transaction(client, firm_b_headers).status_code == 200


def test_transfer_debits_source_and_credits_destination(client):
    headers = setup_firm_and_client(client, "Transfer Firm")
    destination = client.post(
        "/api/clients",
        params={"client_ref": "CLIENT002"},
        headers=headers,
    )
    assert destination.status_code == 200

    transfer = transaction_data(ref="TRANSFER-1", amount="125.50")
    transfer["transaction_type"] = "transfer"
    transfer["counterparty_client_ref"] = "CLIENT002"
    created = create_transaction(client, headers, transfer)
    assert created.status_code == 200
    transaction_id = created.json()["transaction_id"]

    source_balance = client.get(
        "/api/clients/CLIENT001/balance", headers=headers
    ).json()["balances"]["INR"]
    destination_balance = client.get(
        "/api/clients/CLIENT002/balance", headers=headers
    ).json()["balances"]["INR"]
    assert Decimal(str(source_balance)) == Decimal("-125.50")
    assert Decimal(str(destination_balance)) == Decimal("125.50")

    reversal = client.post(
        f"/api/transactions/{transaction_id}/reverse",
        headers=headers,
        json={"reversal_ref": "TRANSFER-REV"},
    )
    assert reversal.status_code == 200

    source_after = client.get(
        "/api/clients/CLIENT001/balance", headers=headers
    ).json()["balances"]["INR"]
    destination_after = client.get(
        "/api/clients/CLIENT002/balance", headers=headers
    ).json()["balances"]["INR"]
    assert Decimal(str(source_after)) == Decimal("0.00")
    assert Decimal(str(destination_after)) == Decimal("0.00")



def test_bulk_import_supports_valid_two_sided_transfer(client):
    headers = setup_firm_and_client(client, "Bulk Transfer Firm")
    client.post(
        "/api/clients",
        params={"client_ref": "CLIENT002"},
        headers=headers,
    )
    transfer = transaction_data(ref="BULK-TRANSFER", amount="45.75")
    transfer["transaction_type"] = "transfer"
    transfer["counterparty_client_ref"] = "CLIENT002"

    response = client.post(
        "/api/transactions/bulk",
        headers=headers,
        json={"transactions": [transfer]},
    )
    assert response.status_code == 200
    assert response.json()["succeeded"] == 1
    assert response.json()["rejected"] == 0

    source = client.get(
        "/api/clients/CLIENT001/balance", headers=headers
    ).json()["balances"]["INR"]
    destination = client.get(
        "/api/clients/CLIENT002/balance", headers=headers
    ).json()["balances"]["INR"]
    assert Decimal(str(source)) == Decimal("-45.75")
    assert Decimal(str(destination)) == Decimal("45.75")


def test_transfer_requires_counterparty_in_same_firm(client):
    headers = setup_firm_and_client(client, "Transfer Source Firm")
    transfer = transaction_data(ref="TRANSFER-MISSING")
    transfer["transaction_type"] = "transfer"
    transfer["counterparty_client_ref"] = "NOT-OWNED"

    response = create_transaction(client, headers, transfer)
    assert response.status_code == 404


def test_transfer_requires_counterparty_field(client):
    headers = setup_firm_and_client(client, "Transfer Validation Firm")
    transfer = transaction_data(ref="TRANSFER-NO-DEST")
    transfer["transaction_type"] = "transfer"

    response = create_transaction(client, headers, transfer)
    assert response.status_code == 422



def test_transaction_list_supports_bounded_pagination(client):
    headers = setup_firm_and_client(client, "Pagination Firm")
    for index in range(3):
        payload = transaction_data(
            ref=f"PAGE-{index}",
            amount=str(10 + index),
            date=f"2026-11-20T10:0{index}:00",
        )
        assert create_transaction(client, headers, payload).status_code == 200

    first_page = client.get(
        "/api/transactions", params={"limit": 2, "offset": 0}, headers=headers
    )
    second_page = client.get(
        "/api/transactions", params={"limit": 2, "offset": 2}, headers=headers
    )
    assert first_page.status_code == second_page.status_code == 200
    assert len(first_page.json()) == 2
    assert len(second_page.json()) == 1


def test_audit_log_list_supports_pagination(client):
    headers = setup_firm_and_client(client, "Audit Pagination Firm")
    for index in range(3):
        assert create_transaction(
            client, headers, transaction_data(ref=f"AUDIT-PAGE-{index}")
        ).status_code == 200

    response = client.get(
        "/api/audit-logs", params={"limit": 2, "offset": 1}, headers=headers
    )
    assert response.status_code == 200
    assert len(response.json()) == 2


def test_bulk_import_rejects_non_object_row_without_crashing(client):
    headers = setup_firm_and_client(client, "Malformed Bulk Firm")
    valid = transaction_data(ref="BULK-AFTER-MALFORMED")
    response = client.post(
        "/api/transactions/bulk",
        headers=headers,
        json={"transactions": [None, "not-an-object", valid]},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3
    assert body["succeeded"] == 1
    assert body["rejected"] == 2


def test_reversal_reference_cannot_be_blank(client):
    headers = setup_firm_and_client(client, "Blank Reversal Firm")
    transaction_id = create_transaction(client, headers).json()["transaction_id"]
    response = client.post(
        f"/api/transactions/{transaction_id}/reverse",
        headers=headers,
        json={"reversal_ref": "   "},
    )
    assert response.status_code == 422


def test_firm_cannot_reverse_another_firms_transaction(client):
    firm_a_headers = setup_firm_and_client(client, "Reverse Owner Firm")
    transaction_id = create_transaction(client, firm_a_headers).json()["transaction_id"]
    firm_b_headers = setup_firm_and_client(client, "Reverse Other Firm")

    response = client.post(
        f"/api/transactions/{transaction_id}/reverse",
        headers=firm_b_headers,
        json={"reversal_ref": "CROSS-TENANT-REVERSAL"},
    )
    assert response.status_code == 404


def test_bulk_reimport_is_idempotently_rejected(client):
    headers = setup_firm_and_client(client, "Idempotent Bulk Firm")
    row = transaction_data(ref="REPLAY-001", amount="125.00")

    first = client.post(
        "/api/transactions/bulk", headers=headers, json={"transactions": [row]}
    )
    replay = client.post(
        "/api/transactions/bulk", headers=headers, json={"transactions": [row]}
    )

    assert first.status_code == replay.status_code == 200
    assert first.json()["succeeded"] == 1
    assert replay.json()["rejected"] == 1
    assert replay.json()["results"][0]["reason"] == "Duplicate transaction"
    ledger = client.get("/api/transactions", headers=headers)
    assert len(ledger.json()) == 1


def test_future_transaction_date_is_rejected(client):
    headers = setup_firm_and_client(client, "Future Date Firm")
    response = create_transaction(
        client,
        headers,
        transaction_data(ref="FUTURE-001", date="2999-01-01T00:00:00"),
    )
    assert response.status_code == 422


def test_transaction_indexes_cover_firm_client_date_queries():
    from app.models import AuditLog, Transaction

    transaction_indexes = {index.name for index in Transaction.__table__.indexes}
    audit_indexes = {index.name for index in AuditLog.__table__.indexes}

    assert "ix_transactions_firm_client_date" in transaction_indexes
    assert "ix_transactions_firm_counterparty_date" in transaction_indexes
    assert "ix_audit_logs_firm_id_id" in audit_indexes


def test_monthly_summary_is_currency_aware_and_firm_scoped(client):
    headers = setup_firm_and_client(client, "Monthly Summary Firm")
    assert create_transaction(client, headers, transaction_data(
        ref="MONTH-DEPOSIT", amount="120.50", date="2026-10-05T10:00:00"
    )).status_code == 200
    withdrawal = transaction_data(
        ref="MONTH-WITHDRAWAL", amount="20.25", date="2026-10-15T10:00:00"
    )
    withdrawal["transaction_type"] = "withdrawal"
    assert create_transaction(client, headers, withdrawal).status_code == 200
    response = client.get(
        "/api/clients/CLIENT001/summary/monthly",
        params={"year": 2026, "month": 10}, headers=headers,
    )
    assert response.status_code == 200
    inr = response.json()["currencies"]["INR"]
    assert Decimal(str(inr["deposits"])) == Decimal("120.50")
    assert Decimal(str(inr["withdrawals"])) == Decimal("20.25")
    assert Decimal(str(inr["net_change"])) == Decimal("100.25")
    assert inr["transaction_count"] == 2


def test_monthly_summary_excludes_other_months(client):
    headers = setup_firm_and_client(client, "Monthly Boundary Firm")
    create_transaction(client, headers, transaction_data(
        ref="OCT-TXN", date="2026-10-31T23:59:59"
    ))
    create_transaction(client, headers, transaction_data(
        ref="NOV-TXN", date="2026-11-01T00:00:00"
    ))
    response = client.get(
        "/api/clients/CLIENT001/summary/monthly",
        params={"year": 2026, "month": 10}, headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["currencies"]["INR"]["transaction_count"] == 1


def test_support_lookup_requires_separate_support_secret(client, monkeypatch):
    headers = setup_firm_and_client(client, "Support Lookup Firm")
    create_transaction(client, headers)
    path = "/api/support/firms/1/clients/CLIENT001"
    monkeypatch.setenv("SUPPORT_API_KEY", "support-secret-for-tests")
    assert client.get(path).status_code == 403
    assert client.get(path, headers={"X-Support-Key": "wrong"}).status_code == 403
    response = client.get(
        path, headers={"X-Support-Key": "support-secret-for-tests"}
    )
    assert response.status_code == 200
    assert response.json()["client_ref"] == "CLIENT001"
    assert response.json()["transaction_count"] == 1
    assert "api_key" not in response.json()
