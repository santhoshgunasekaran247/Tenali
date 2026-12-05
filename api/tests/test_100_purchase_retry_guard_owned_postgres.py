"""Verify the corrective retry guard on a disposable PostgreSQL cluster."""
from sqlalchemy import text

import test_098_purchase_gst_payments_owned_postgres as support
import test_borrowing_gl_review_postgres as fixture


class TestPurchaseRetryGuard(support.TestPurchaseGstPayments):
    revision_target = "100_purchase_retry_guard_fix"

    def test_unrelated_retry_row_can_be_updated(self):
        from uuid import uuid4

        with fixture.BorrowingGLReviewPostgresTests.session(self) as db:
            request_id = str(uuid4())
            db.execute(text("""insert into posting_requests(company_id,operation,request_key,payload_hash,response)
                values(:company,'invoice',:request,repeat('a',64),cast('{}' as jsonb))"""),
                {"company": self.company, "request": request_id})
            db.execute(text("""update posting_requests set response=jsonb_build_object('checked',true)
                where company_id=:company and operation='invoice' and request_key=:request"""),
                {"company": self.company, "request": request_id})
