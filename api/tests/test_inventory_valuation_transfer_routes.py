import unittest
from unittest.mock import patch
from uuid import uuid4

from app.services import inventory_valuation_transfer as adapters


class InventoryValuationTransferRouteTests(unittest.TestCase):
    class Database:
        def __init__(self):
            self.commits = 0
            self.rollbacks = 0

        def commit(self):
            self.commits += 1

        def rollback(self):
            self.rollbacks += 1

    class Service:
        def __init__(self):
            self.db = InventoryValuationTransferRouteTests.Database()
            self.company_id = uuid4()

        def transfer_stock(self, payload):
            return {"operation": "legacy_transfer", "payload": payload}

        def reverse_transfer(self, transfer_id, notes):
            return {"operation": "legacy_reversal", "id": transfer_id, "notes": notes}

    def test_unfenced_company_keeps_existing_transfer_path(self):
        service = self.Service()
        payload = object()
        with patch.object(adapters, "is_test_inventory_fenced", return_value=False):
            result = adapters.transfer_for_company(service, payload)
        self.assertEqual(result, {"operation": "legacy_transfer", "payload": payload})

        transfer_id = uuid4()
        with patch.object(adapters, "is_test_inventory_fenced", return_value=False):
            result = adapters.reverse_transfer_for_company(service, str(transfer_id), "Correction")
        self.assertEqual(result, {"operation": "legacy_reversal", "id": str(transfer_id), "notes": "Correction"})

    def test_fenced_company_uses_atomic_valuation_adapters(self):
        service = self.Service()
        payload = object()
        transfer_result = {"operation": "valued_transfer"}
        reverse_result = {"operation": "valued_reversal"}
        transfer_id = uuid4()
        with (
            patch.object(adapters, "is_test_inventory_fenced", return_value=True),
            patch.object(adapters, "transfer_with_valuation", return_value=transfer_result) as transfer,
            patch.object(adapters, "reverse_transfer_with_valuation", return_value=reverse_result) as reverse,
        ):
            self.assertIs(adapters.transfer_for_company(service, payload), transfer_result)
            self.assertIs(adapters.reverse_transfer_for_company(service, str(transfer_id), "Correction"), reverse_result)
        self.assertEqual(service.db.commits, 2)
        self.assertEqual(service.db.rollbacks, 0)
        transfer.assert_called_once_with(service, payload)
        reverse.assert_called_once_with(service, str(transfer_id), "Correction")

    def test_failed_fenced_transfer_rolls_back_the_database_transaction(self):
        service = self.Service()
        with (
            patch.object(adapters, "is_test_inventory_fenced", return_value=True),
            patch.object(adapters, "transfer_with_valuation", side_effect=RuntimeError("failed")),
            self.assertRaisesRegex(RuntimeError, "failed"),
        ):
            adapters.transfer_for_company(service, object())
        self.assertEqual(service.db.commits, 0)
        self.assertEqual(service.db.rollbacks, 1)


if __name__ == "__main__":
    unittest.main()
