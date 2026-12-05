"""Protected configuration endpoints for manual cash ledger posting."""
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.dependencies import get_db
from app.services import cash_gl

router = APIRouter(prefix="/cash-gl")


class MappingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ledger_account_id: UUID


class ActivationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation: str


def _company(db: Session):
    return (db.info.get("tenant_context") or {}).get("company_id")


def _write(db, operation):
    try:
        result = operation()
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise


@router.get("")
def cash_gl_status(db: Session = Depends(get_db)):
    return cash_gl.status(db, _company(db))


@router.get("/activation-status")
def cash_gl_activation_status(db: Session = Depends(get_db)):
    return cash_gl.activation_status(db, _company(db))


@router.get("/counterparts")
def cash_gl_counterparts(db: Session = Depends(get_db)):
    return cash_gl.counterparts(db, _company(db))


@router.put("/mappings/{account_id}")
def map_account(account_id: UUID, payload: MappingInput, db: Session = Depends(get_db)):
    return _write(db, lambda: cash_gl.set_mapping(db, _company(db), account_id, payload.ledger_account_id))


@router.post("/activate")
def activate(payload: ActivationInput, db: Session = Depends(get_db)):
    return _write(db, lambda: cash_gl.activate(db, _company(db), payload.confirmation))
