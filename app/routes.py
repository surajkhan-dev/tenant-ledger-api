import hashlib
import os
import secrets
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from pydantic import ValidationError

from app.database import get_db
from app.models import AuditLog, Client, Firm, Transaction
from app.schemas import (
    BulkTransactionCreate,
    ReversalCreate,
    TransactionCreate,
)

router = APIRouter(prefix="/api", tags=["Ledger"])


def to_utc_naive(value: datetime) -> datetime:
    """Store all timestamps as UTC-naive values for SQLite consistency."""
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc)
    return value.replace(tzinfo=None)


def hash_api_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def get_firm(
    x_firm_key: str | None = Header(default=None, alias="X-Firm-Key"),
    db: Session = Depends(get_db),
):
    if not x_firm_key:
        raise HTTPException(status_code=401, detail="X-Firm-Key header is required")

    firm = db.query(Firm).filter(
        Firm.api_key_hash == hash_api_key(x_firm_key)
    ).first()

    if not firm:
        raise HTTPException(status_code=401, detail="Invalid firm API key")

    return firm


@router.post("/firms")
def create_firm(
    name: str = Query(min_length=1, max_length=100),
    db: Session = Depends(get_db),
):
    name = name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Firm name cannot be blank")
    api_key = secrets.token_urlsafe(32)
    firm = Firm(name=name, api_key_hash=hash_api_key(api_key))
    db.add(firm)

    try:
        db.commit()
        db.refresh(firm)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Firm already exists")

    # The plaintext key is returned only once; only its hash is stored.
    return {"id": firm.id, "name": firm.name, "api_key": api_key}


@router.post("/clients")
def create_client(
    client_ref: str = Query(min_length=1, max_length=100),
    firm: Firm = Depends(get_firm),
    db: Session = Depends(get_db),
):
    client_ref = client_ref.strip()
    if not client_ref:
        raise HTTPException(status_code=422, detail="Client reference cannot be blank")
    client = Client(firm_id=firm.id, client_ref=client_ref)
    db.add(client)

    try:
        db.commit()
        db.refresh(client)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Client already exists")

    return {"id": client.id, "client_ref": client.client_ref}


def ensure_client(db: Session, firm_id: int, client_ref: str):
    client = db.query(Client).filter(
        Client.firm_id == firm_id,
        Client.client_ref == client_ref,
    ).first()
    if not client:
        raise HTTPException(status_code=404, detail="Client not found")
    return client


def write_audit(
    db: Session, firm_id: int, transaction_ref: str,
    action: str, details: str,
):
    db.add(AuditLog(
        firm_id=firm_id,
        transaction_ref=transaction_ref,
        action=action,
        details=details,
    ))


@router.post("/transactions")
def create_transaction(
    data: TransactionCreate,
    firm: Firm = Depends(get_firm),
    db: Session = Depends(get_db),
):
    ensure_client(db, firm.id, data.client_ref)
    if data.transaction_type == "transfer":
        ensure_client(db, firm.id, data.counterparty_client_ref)
    transaction = Transaction(
        firm_id=firm.id,
        client_ref=data.client_ref,
        counterparty_client_ref=data.counterparty_client_ref,
        transaction_ref=data.transaction_ref,
        transaction_type=data.transaction_type,
        amount=data.amount,
        currency=data.currency,
        transaction_date=to_utc_naive(data.transaction_date),
    )
    db.add(transaction)

    try:
        db.flush()
        write_audit(
            db, firm.id, data.transaction_ref, "CREATED",
            f"Amount: {data.amount} {data.currency}",
        )
        db.commit()
        db.refresh(transaction)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Duplicate transaction")

    return {
        "message": "Transaction created",
        "transaction_id": transaction.id,
        "transaction_ref": transaction.transaction_ref,
    }


@router.post("/transactions/bulk")
def bulk_import(
    data: BulkTransactionCreate,
    firm: Firm = Depends(get_firm),
    db: Session = Depends(get_db),
):
    results = []

    for row_number, raw_item in enumerate(data.transactions, start=1):
        try:
            item = TransactionCreate.model_validate(raw_item)
        except ValidationError as exc:
            results.append({
                "row": row_number,
                "transaction_ref": raw_item.get("transaction_ref") if isinstance(raw_item, dict) else None,
                "status": "rejected",
                "reason": "; ".join(
                    ".".join(str(part) for part in error["loc"]) + ": " + error["msg"]
                    for error in exc.errors(include_url=False)
                ),
            })
            continue

        client = db.query(Client).filter(
            Client.firm_id == firm.id,
            Client.client_ref == item.client_ref,
        ).first()
        counterparty_exists = True
        if item.transaction_type == "transfer":
            counterparty_exists = db.query(Client.id).filter(
                Client.firm_id == firm.id,
                Client.client_ref == item.counterparty_client_ref,
            ).first() is not None
        if not client or not counterparty_exists:
            results.append({
                "row": row_number,
                "transaction_ref": item.transaction_ref,
                "status": "rejected",
                "reason": "Client or transfer counterparty not found",
            })
            continue

        transaction = Transaction(
            firm_id=firm.id,
            client_ref=item.client_ref,
            counterparty_client_ref=item.counterparty_client_ref,
            transaction_ref=item.transaction_ref,
            transaction_type=item.transaction_type,
            amount=item.amount,
            currency=item.currency,
            transaction_date=to_utc_naive(item.transaction_date),
        )

        try:
            db.add(transaction)
            db.flush()
            write_audit(
                db, firm.id, item.transaction_ref, "CREATED", "Bulk import"
            )
            db.commit()
            results.append({
                "row": row_number,
                "transaction_ref": item.transaction_ref,
                "status": "success",
            })
        except IntegrityError:
            db.rollback()
            results.append({
                "row": row_number,
                "transaction_ref": item.transaction_ref,
                "status": "rejected",
                "reason": "Duplicate transaction",
            })

    succeeded = sum(row["status"] == "success" for row in results)
    return {
        "total": len(data.transactions),
        "succeeded": succeeded,
        "rejected": len(results) - succeeded,
        "results": results,
    }


@router.get("/transactions")
def list_transactions(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    firm: Firm = Depends(get_firm),
    db: Session = Depends(get_db),
):
    """Return a firm-scoped, ordered page of ledger entries."""
    return db.query(Transaction).filter(
        Transaction.firm_id == firm.id
    ).order_by(
        Transaction.transaction_date, Transaction.id
    ).offset(offset).limit(limit).all()


def calculate_balances(transactions, client_ref: str):
    balances = {}
    for transaction in transactions:
        currency = transaction.currency
        balances.setdefault(currency, Decimal("0.00"))

        if transaction.transaction_type == "deposit":
            if transaction.client_ref == client_ref:
                balances[currency] += transaction.amount
        elif transaction.transaction_type in ("withdrawal", "fee"):
            if transaction.client_ref == client_ref:
                balances[currency] -= transaction.amount
        elif transaction.transaction_type == "transfer":
            if transaction.client_ref == client_ref:
                balances[currency] -= transaction.amount
            if transaction.counterparty_client_ref == client_ref:
                balances[currency] += transaction.amount

    return balances


@router.get("/clients/{client_ref}/balance")
def client_balance(
    client_ref: str,
    firm: Firm = Depends(get_firm),
    db: Session = Depends(get_db),
):
    ensure_client(db, firm.id, client_ref)
    transactions = db.query(Transaction).filter(
        Transaction.firm_id == firm.id,
        or_(
            Transaction.client_ref == client_ref,
            Transaction.counterparty_client_ref == client_ref,
        ),
    ).all()
    return {"client_ref": client_ref, "balances": calculate_balances(transactions, client_ref)}


@router.get("/clients/{client_ref}/balance/history")
def historical_balance(
    client_ref: str,
    as_of: datetime,
    firm: Firm = Depends(get_firm),
    db: Session = Depends(get_db),
):
    ensure_client(db, firm.id, client_ref)
    # SQLite stores timestamps without timezone; normalize the query to UTC-naive.
    if as_of.tzinfo is not None:
        as_of = as_of.astimezone(timezone.utc).replace(tzinfo=None)

    transactions = db.query(Transaction).filter(
        Transaction.firm_id == firm.id,
        or_(
            Transaction.client_ref == client_ref,
            Transaction.counterparty_client_ref == client_ref,
        ),
        Transaction.transaction_date <= as_of,
    ).all()
    return {
        "client_ref": client_ref,
        "as_of": as_of,
        "balances": calculate_balances(transactions, client_ref),
    }


@router.post("/transactions/{transaction_id}/reverse")
def reverse_transaction(
    transaction_id: int,
    data: ReversalCreate,
    firm: Firm = Depends(get_firm),
    db: Session = Depends(get_db),
):
    original = db.query(Transaction).filter(
        Transaction.id == transaction_id,
        Transaction.firm_id == firm.id,
    ).first()
    if not original:
        raise HTTPException(status_code=404, detail="Transaction not found")
    if original.reversal_of_id is not None:
        raise HTTPException(status_code=400, detail="A reversal cannot be reversed")
    if db.query(Transaction).filter(
        Transaction.reversal_of_id == original.id
    ).first():
        raise HTTPException(status_code=409, detail="Transaction already reversed")

    opposite_types = {
        "deposit": "withdrawal",
        "withdrawal": "deposit",
        "fee": "deposit",
        "transfer": "transfer",
    }
    reversal = Transaction(
        firm_id=firm.id,
        client_ref=(
            original.counterparty_client_ref
            if original.transaction_type == "transfer"
            else original.client_ref
        ),
        counterparty_client_ref=(
            original.client_ref if original.transaction_type == "transfer" else None
        ),
        transaction_ref=data.reversal_ref,
        transaction_type=opposite_types[original.transaction_type],
        amount=original.amount,
        currency=original.currency,
        transaction_date=datetime.now(timezone.utc).replace(tzinfo=None),
        reversal_of_id=original.id,
    )
    db.add(reversal)

    try:
        db.flush()
        write_audit(
            db, firm.id, data.reversal_ref, "REVERSED",
            f"Reversal of transaction {original.transaction_ref}",
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Duplicate reversal reference or transaction already reversed",
        )

    return {
        "message": "Transaction reversed successfully",
        "original_transaction": original.transaction_ref,
        "reversal_transaction": reversal.transaction_ref,
    }


@router.get("/clients/{client_ref}/summary/monthly")
def monthly_client_summary(
    client_ref: str,
    year: int = Query(ge=2000, le=9999),
    month: int = Query(ge=1, le=12),
    firm: Firm = Depends(get_firm),
    db: Session = Depends(get_db),
):
    """Return currency-aware monthly ledger movement totals for one firm client."""
    ensure_client(db, firm.id, client_ref)
    start = datetime(year, month, 1)
    end = datetime(year + (month == 12), 1 if month == 12 else month + 1, 1)
    rows = db.query(Transaction).filter(
        Transaction.firm_id == firm.id,
        or_(
            Transaction.client_ref == client_ref,
            Transaction.counterparty_client_ref == client_ref,
        ),
        Transaction.transaction_date >= start,
        Transaction.transaction_date < end,
    ).all()

    summary = {}
    for row in rows:
        bucket = summary.setdefault(row.currency, {
            "deposits": Decimal("0.00"),
            "withdrawals": Decimal("0.00"),
            "fees": Decimal("0.00"),
            "transfers_in": Decimal("0.00"),
            "transfers_out": Decimal("0.00"),
            "net_change": Decimal("0.00"),
            "transaction_count": 0,
        })
        bucket["transaction_count"] += 1
        if row.transaction_type == "deposit" and row.client_ref == client_ref:
            bucket["deposits"] += row.amount
            bucket["net_change"] += row.amount
        elif row.transaction_type == "withdrawal" and row.client_ref == client_ref:
            bucket["withdrawals"] += row.amount
            bucket["net_change"] -= row.amount
        elif row.transaction_type == "fee" and row.client_ref == client_ref:
            bucket["fees"] += row.amount
            bucket["net_change"] -= row.amount
        elif row.transaction_type == "transfer":
            if row.client_ref == client_ref:
                bucket["transfers_out"] += row.amount
                bucket["net_change"] -= row.amount
            elif row.counterparty_client_ref == client_ref:
                bucket["transfers_in"] += row.amount
                bucket["net_change"] += row.amount

    return {
        "client_ref": client_ref,
        "period": f"{year:04d}-{month:02d}",
        "currencies": summary,
    }


@router.get("/support/firms/{firm_id}/clients/{client_ref}")
def restricted_support_lookup(
    firm_id: int,
    client_ref: str,
    x_support_key: str | None = Header(default=None, alias="X-Support-Key"),
    db: Session = Depends(get_db),
):
    """Restricted, read-only support lookup; requires a separately configured secret."""
    configured_key = os.getenv("SUPPORT_API_KEY")
    if not configured_key or not x_support_key or not secrets.compare_digest(
        configured_key, x_support_key
    ):
        raise HTTPException(status_code=403, detail="Support access is not authorized")

    client = db.query(Client).filter(
        Client.firm_id == firm_id,
        Client.client_ref == client_ref,
    ).first()
    if not client:
        raise HTTPException(status_code=404, detail="Client not found")

    transactions = db.query(Transaction).filter(
        Transaction.firm_id == firm_id,
        or_(
            Transaction.client_ref == client_ref,
            Transaction.counterparty_client_ref == client_ref,
        ),
    ).all()
    balances = calculate_balances(transactions, client_ref)
    return {
        "firm_id": firm_id,
        "client_ref": client_ref,
        "transaction_count": len(transactions),
        "balances": balances,
    }


@router.get("/audit-logs")
def list_audit_logs(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    firm: Firm = Depends(get_firm),
    db: Session = Depends(get_db),
):
    """Return a firm-scoped page of audit events."""
    return db.query(AuditLog).filter(
        AuditLog.firm_id == firm.id
    ).order_by(AuditLog.id).offset(offset).limit(limit).all()
