from unittest.mock import Mock, patch

from odoo.tests.common import TransactionCase, tagged

from ..models import restock_item


@tagged("post_install", "-at_install")
class TestRestockInventoryTransfer(TransactionCase):
    def setUp(self):
        super().setUp()
        self.source = self.env["stock.location"].create({
            "name": "TEST Restock Fulfillment",
            "usage": "internal",
        })
        self.destination = self.env["stock.location"].create({
            "name": "TEST Restock Retail",
            "usage": "internal",
        })
        self.location = self.env["shopify.restock.location"].create({
            "name": "TEST Shopify Retail",
            "location_id_global": "gid://shopify/Location/202",
            "location_id_numeric": "202",
            "odoo_location_id": self.destination.id,
        })
        self.run = self.env["shopify.restock.run"].create({
            "name": "TEST Restock Run",
            "location_id": self.location.id,
        })
        self.product = self.env["product.product"].create({
            "name": "TEST Wheat Pancakes",
            "default_code": "TEST-WHEAT-PANCAKES",
            "is_storable": True,
        })
        self.item = self.env["shopify.restock.item"].create({
            "run_id": self.run.id,
            "product_title": "TEST Wheat Pancakes",
            "variant_title": "1 lb",
            "sku": "TEST-WHEAT-PANCAKES",
            "restock_amount": 3,
            "variant_id_global": "gid://shopify/ProductVariant/55",
        })
        params = self.env["ir.config_parameter"].sudo()
        params.set_param("odoo_shopify_restock.source_location_id", self.source.id)
        params.set_param(
            "odoo_shopify_restock.source_location_id_numeric", "101"
        )
        params.set_param("odoo_shopify_restock.store_domain", "example.myshopify.com")
        params.set_param("odoo_shopify_restock.access_token", "test-token")
        params.set_param("odoo_shopify_restock.api_version", "2026-01")

    @staticmethod
    def _response(payload):
        response = Mock()
        response.json.return_value = payload
        return response

    def _shopify_get_responses(self, source, destination):
        return [
            self._response({"variant": {"inventory_item_id": 999}}),
            self._response({
                "inventory_levels": [
                    {"location_id": 101, "available": source},
                    {"location_id": 202, "available": destination},
                ],
            }),
        ]

    @patch.object(restock_item.requests, "post")
    @patch.object(restock_item.requests, "get")
    def test_shopify_source_shortage_allows_negative(self, mock_get, mock_post):
        mock_get.side_effect = self._shopify_get_responses(0, 4)
        mock_post.return_value = self._response({
            "data": {
                "inventoryAdjustQuantities": {
                    "userErrors": [],
                    "inventoryAdjustmentGroup": {"createdAt": "2026-07-31"},
                },
            },
        })

        result = self.item._transfer_quantity_in_shopify(
            3, expected_destination_after=7
        )

        self.assertEqual(result["source_after"], -3)
        self.assertEqual(result["destination_after"], 7)
        self.assertFalse(result["skipped"])
        changes = mock_post.call_args.kwargs["json"]["variables"]["input"]["changes"]
        self.assertEqual(changes[0]["delta"], -3)
        self.assertEqual(changes[0]["changeFromQuantity"], 0)

    @patch.object(restock_item.requests, "post")
    @patch.object(restock_item.requests, "get")
    def test_shopify_already_at_expected_destination_skips(self, mock_get, mock_post):
        mock_get.side_effect = self._shopify_get_responses(-10, 16)

        result = self.item._transfer_quantity_in_shopify(
            12, expected_destination_after=16
        )

        self.assertTrue(result["skipped"])
        self.assertEqual(result["source_before"], -10)
        self.assertEqual(result["source_after"], -10)
        self.assertEqual(result["destination_after"], 16)
        mock_post.assert_not_called()

    @patch.object(restock_item.requests, "post")
    @patch.object(restock_item.requests, "get")
    def test_shopify_destination_mismatch_blocks_adjustment(self, mock_get, mock_post):
        mock_get.side_effect = self._shopify_get_responses(20, 5)

        with self.assertRaisesRegex(
            RuntimeError,
            "Shopify Retail would become 17, but Odoo Retail will have 16",
        ):
            self.item._transfer_quantity_in_shopify(
                12, expected_destination_after=16
            )

        mock_post.assert_not_called()

    def test_odoo_transfer_allows_negative_and_records_warning(self):
        shopify_result = {
            "source_before": 0,
            "source_after": -3,
            "destination_before": 0,
            "destination_after": 3,
            "skipped": False,
        }
        with patch.object(
            type(self.item),
            "_transfer_quantity_in_shopify",
            autospec=True,
            return_value=shopify_result,
        ) as transfer_mock:
            self.item.action_transfer_inventory()

        self.assertTrue(self.item.inventory_transferred)
        self.assertEqual(self.item.inventory_move_id.state, "done")
        self.assertFalse(self.item.inventory_transfer_error)
        self.assertIn("Odoo", self.item.inventory_transfer_warning)
        self.assertIn(
            "Shopify Fulfillment 0 -> -3", self.item.inventory_transfer_warning
        )
        self.assertEqual(
            self.env["stock.quant"]._get_available_quantity(
                self.product, self.source, allow_negative=True
            ),
            -3,
        )
        self.assertEqual(
            self.env["stock.quant"]._get_available_quantity(
                self.product, self.destination, allow_negative=True
            ),
            3,
        )
        transfer_mock.assert_called_once_with(
            self.item, 3, expected_destination_after=3
        )
