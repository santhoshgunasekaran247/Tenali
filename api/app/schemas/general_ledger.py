from datetime import date
from decimal import Decimal, localcontext
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

AccountType = Literal["asset", "liability", "equity", "income", "expense"]

# Mirrors gl_accounts_group_matches_type (migration 119).
ACCOUNT_GROUPS: dict[str, tuple[str, ...]] = {
    "asset": ("bank_accounts", "cash_in_hand", "sundry_debtors", "stock_in_hand", "loans_and_advances",
              "tax_receivable", "fixed_assets", "investments", "deposits", "current_assets"),
    "liability": ("sundry_creditors", "secured_loans", "unsecured_loans", "duties_and_taxes",
                  "provisions", "current_liabilities"),
    "equity": ("capital_account", "reserves_and_surplus"),
    "income": ("sales_accounts", "direct_incomes", "indirect_incomes"),
    "expense": ("purchase_accounts", "direct_expenses", "indirect_expenses"),
}


def validate_group(account_type: str, group: str | None) -> str | None:
    if group is not None and group not in ACCOUNT_GROUPS[account_type]:
        raise ValueError(f"Group {group} is not valid for {account_type} ledgers")
    return group


class LedgerAccountCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    code: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=160)
    account_type: AccountType
    account_group: str | None = Field(default=None, max_length=40)

    @model_validator(mode="after")
    def _group_matches_type(self):
        validate_group(self.account_type, self.account_group)
        return self


class LedgerAccountUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str | None = Field(default=None, min_length=1, max_length=160)
    account_group: str | None = Field(default=None, max_length=40)


class LedgerLine(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: UUID
    debit: Decimal = Field(default=Decimal("0"), ge=0, max_digits=14, decimal_places=2, allow_inf_nan=False)
    credit: Decimal = Field(default=Decimal("0"), ge=0, max_digits=14, decimal_places=2, allow_inf_nan=False)

    @field_validator("debit", "credit", mode="before")
    @classmethod
    def reject_float(cls, value):
        if isinstance(value, (float, bool)):
            raise ValueError("Money must be supplied as a decimal string, integer or Decimal")
        return value

    @model_validator(mode="after")
    def one_side(self):
        if (self.debit > 0) == (self.credit > 0):
            raise ValueError("Exactly one of debit or credit must be positive")
        return self


class VoucherCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    voucher_date: date
    description: str = Field(min_length=1, max_length=500)
    source_type: str = Field(min_length=1, max_length=80)
    source_id: str = Field(min_length=1, max_length=200)
    lines: list[LedgerLine] = Field(min_length=2, max_length=500)

    @model_validator(mode="after")
    def balanced(self):
        with localcontext() as context:
            context.prec = max(context.prec, 32)
            if sum((line.debit for line in self.lines), Decimal(0)) != sum(
                (line.credit for line in self.lines), Decimal(0)
            ):
                raise ValueError("Voucher debits and credits must balance")
        return self


class VoucherReversal(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    voucher_date: date
    description: str = Field(min_length=1, max_length=500)
    source_type: str = Field(min_length=1, max_length=80)
    source_id: str = Field(min_length=1, max_length=200)
