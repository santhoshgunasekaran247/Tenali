from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.billing import InvoiceCreate
from app.schemas.general_ledger import LedgerLine
from app.schemas.purchases import PurchaseCreate

AccountType = Literal["asset", "liability", "equity", "income", "expense"]


class LedgerAccountInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    code: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
    name: str = Field(min_length=1, max_length=160)
    account_type: AccountType
    account_group: str | None = Field(default=None, max_length=40)


class LedgerAccountEditInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=1, max_length=160)
    account_group: str | None = Field(default=None, max_length=40)


class ManualVoucherInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    voucher_date: date
    description: str = Field(min_length=1, max_length=500)
    source_id: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
    lines: list[LedgerLine] = Field(min_length=2, max_length=500)

    @model_validator(mode="after")
    def balanced(self):
        if sum((line.debit for line in self.lines), start=Decimal(0)) != sum(
            (line.credit for line in self.lines), start=Decimal(0)
        ):
            raise ValueError("Voucher debits and credits must balance")
        return self


class ManualVoucherReversalInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    voucher_date: date
    description: str = Field(min_length=1, max_length=500)
    source_id: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


class StoreDailyClosePrepareInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    store_id: UUID
    business_date: date
    receivable_account_id: UUID | None = None
    revenue_account_id: UUID | None = None
    cgst_account_id: UUID | None = None
    sgst_account_id: UUID | None = None
    igst_account_id: UUID | None = None


class StoreDailyCloseInput(StoreDailyClosePrepareInput):
    notes: str = Field(default="", max_length=1000)
    lines: list[LedgerLine] = Field(default_factory=list, max_length=500)
    source_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    confirmation: Literal["CLOSE STORE DAY"]

    @model_validator(mode="after")
    def requires_sales_and_tender(self):
        if self.source_hash is None and (not any(line.debit > 0 for line in self.lines)
                or not any(line.credit > 0 for line in self.lines)):
            raise ValueError("A store close must include debit and credit lines")
        return self


class StoreDailyCloseReversalInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    voucher_date: date
    reason: str = Field(min_length=1, max_length=500)


class TestSalesPolicyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    receivable_account_id: UUID
    revenue_account_id: UUID
    confirmation: Literal["ENABLE TEST SERVICE ONLY"]


class TestPurchasePolicyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payable_account_id: UUID
    expense_account_id: UUID
    confirmation: Literal["ENABLE TEST SERVICE ONLY"]


class TestOpeningBalanceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    opening_date: date
    lines: list[LedgerLine] = Field(min_length=2, max_length=500)
    confirmation: Literal["POST TEST OPENING ONLY"]


class TestSalesGstInvoiceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mapping_id: UUID
    invoice: InvoiceCreate
    confirmation: Literal["POST TEST GST SERVICE ONLY"]


class TestPurchaseGstInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purchase: PurchaseCreate
    payable_account_id: UUID
    expense_account_id: UUID
    cgst_account_id: UUID | None = None
    sgst_account_id: UUID | None = None
    igst_account_id: UUID | None = None
    confirmation: Literal["POST TEST GST PURCHASE ONLY"]


class ProductPurchaseLedgerInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purchase: PurchaseCreate
    # Left empty, the company's standard "Suppliers we owe", stock and GST-input ledgers are used.
    payable_account_id: UUID | None = None
    inventory_account_id: UUID | None = None
    cgst_account_id: UUID | None = None
    sgst_account_id: UUID | None = None
    igst_account_id: UUID | None = None
    confirmation: Literal["POST PURCHASE AND RECEIVE GOODS"]


class ProductSaleLedgerInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invoice: InvoiceCreate
    mapping_id: UUID
    inventory_account_id: UUID
    cogs_account_id: UUID
    confirmation: Literal["POST SALE AND ISSUE GOODS"]


class LedgerSaleDefaultsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mapping_id: UUID
    inventory_account_id: UUID
    cogs_account_id: UUID


class StockWriteoffInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_key: str = Field(min_length=8, max_length=120)
    store_id: UUID
    product_id: UUID
    variant_id: UUID | None = None
    quantity: Decimal = Field(gt=0, max_digits=14, decimal_places=3)
    loss_account_id: UUID
    inventory_account_id: UUID | None = None
    reason: str = Field(min_length=3, max_length=500)
    confirmation: Literal["WRITE OFF STOCK"]


class SaleReturnLineInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line: int = Field(ge=1, le=200)
    quantity: Decimal = Field(gt=0, max_digits=17, decimal_places=6)


class ProductSaleReturnInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_key: str = Field(min_length=8, max_length=120)
    invoice_id: UUID
    lines: list[SaleReturnLineInput] = Field(min_length=1, max_length=200)
    refund_account_id: UUID
    reason: str = Field(min_length=3, max_length=500)
    confirmation: Literal["RETURN GOODS AND REFUND"]


class ProductPurchaseReturnInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_key: str = Field(min_length=8, max_length=120)
    purchase_id: UUID
    lines: list[SaleReturnLineInput] = Field(min_length=1, max_length=200)
    refund_account_id: UUID
    reason: str = Field(min_length=3, max_length=500)
    confirmation: Literal["RETURN GOODS TO SUPPLIER"]


class TestSalesGstMappingReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    receivable_account_id: UUID
    revenue_account_id: UUID
    cgst_account_id: UUID | None = None
    sgst_account_id: UUID | None = None
    igst_account_id: UUID | None = None
    notes: str = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def has_tax_mapping(self):
        if not any((self.cgst_account_id, self.sgst_account_id, self.igst_account_id)):
            raise ValueError("At least one output GST account is required")
        return self
