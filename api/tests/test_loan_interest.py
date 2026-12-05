import unittest
from decimal import Decimal

from app.services.loan_interest import monthly_interest, split_instalment


class LoanInterestTests(unittest.TestCase):
    def test_monthly_interest_is_simple_interest_on_what_is_still_owed(self):
        self.assertEqual(monthly_interest(Decimal("20000"), Decimal("12")), Decimal("200.00"))
        self.assertEqual(monthly_interest(Decimal("3333"), Decimal("10.5")), Decimal("29.16"))
        self.assertEqual(monthly_interest(Decimal("0"), Decimal("12")), Decimal("0.00"))
        self.assertEqual(monthly_interest(Decimal("5000"), Decimal("0")), Decimal("0.00"))

    def test_instalment_pays_interest_first_then_the_loan(self):
        self.assertEqual(split_instalment(Decimal("20000"), Decimal("12"), Decimal("1000")),
                         (Decimal("800.00"), Decimal("200.00")))

    def test_small_instalment_covers_only_part_of_the_interest(self):
        self.assertEqual(split_instalment(Decimal("20000"), Decimal("12"), Decimal("150")),
                         (Decimal("0.00"), Decimal("150.00")))

    def test_last_instalment_never_repays_more_than_is_owed(self):
        self.assertEqual(split_instalment(Decimal("500"), Decimal("12"), Decimal("1000")),
                         (Decimal("500.00"), Decimal("5.00")))


if __name__ == "__main__":
    unittest.main()
