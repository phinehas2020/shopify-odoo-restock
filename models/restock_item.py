# -*- coding: utf-8 -*-
import logging
import uuid

import requests
from odoo import api, fields, models


_logger = logging.getLogger(__name__)


class ShopifyRestockItem(models.Model):
    _name = "shopify.restock.item"
    _description = "Shopify Restock Item"
    _order = "run_id desc, id desc"

    run_id = fields.Many2one("shopify.restock.run", string="Run", required=True, ondelete="cascade")
    run_timestamp = fields.Datetime(related="run_id.report_timestamp", store=True, index=True)
    location_id = fields.Many2one(
        related="run_id.location_id",
        store=True,
        readonly=True,
    )

    product_title = fields.Char(required=True)
    variant_title = fields.Char()
    sku = fields.Char(index=True)
    product_handle = fields.Char()
    product_url = fields.Char(string="Product URL")

    current_qty = fields.Integer(string="Current Qty")
    restock_level = fields.Integer(string="Restock Level")
    restock_amount = fields.Integer(string="Recommended Order")

    urgency = fields.Selection([
        ("high", "High"),
        ("medium", "Medium"),
        ("low", "Low"),
    ], default="low", index=True)

    product_id_global = fields.Char()
    variant_id_global = fields.Char()
    identity_key = fields.Char(index=True, copy=False)
    is_active_snapshot = fields.Boolean(
        string="Active Snapshot",
        default=True,
        index=True,
        copy=False,
    )
    superseded_by_item_id = fields.Many2one(
        comodel_name="shopify.restock.item",
        string="Superseded By",
        ondelete="set null",
        copy=False,
    )
    superseded_at = fields.Datetime(copy=False)
    superseded_reason = fields.Char(copy=False)

    todo_task_id = fields.Many2one(
        comodel_name="project.task",
        string="To-do Task",
        ondelete="set null",
    )
    task_state = fields.Char(
        string="Task Status",
        compute="_compute_task_state",
        store=False,
    )
    inventory_move_id = fields.Many2one(
        comodel_name="stock.move",
        string="Inventory Move",
        ondelete="set null",
    )
    inventory_transferred = fields.Boolean(string="Inventory Transferred", default=False, copy=False)
    inventory_transferred_at = fields.Datetime(copy=False)
    inventory_transferred_by = fields.Many2one(
        comodel_name="res.users",
        string="Transferred By",
        copy=False,
    )
    inventory_transfer_error = fields.Char(string="Transfer Error", copy=False)

    @api.depends("todo_task_id", "todo_task_id.state", "todo_task_id.stage_id")
    def _compute_task_state(self):
        for item in self:
            if not item.todo_task_id:
                item.task_state = "No Task"
            elif "state" in item.todo_task_id._fields and item.todo_task_id.state:
                item.task_state = item.todo_task_id.state
            elif item.todo_task_id.stage_id:
                item.task_state = item.todo_task_id.stage_id.name
            else:
                item.task_state = "Unknown"

    def _get_odoo_product(self):
        self.ensure_one()
        if not self.sku:
            return None
        return self.env["product.product"].sudo().search([("default_code", "=", self.sku)], limit=1)

    def _get_source_location(self):
        """Get the source location (warehouse where stock comes FROM)."""
        self.ensure_one()
        ICP = self.env["ir.config_parameter"].sudo()

        # First check for configured source/warehouse location
        source_param = ICP.get_param("odoo_shopify_restock.source_location_id")
        if source_param and str(source_param).isdigit():
            location = self.env["stock.location"].sudo().browse(int(source_param))
            if location.exists():
                return location

        # Fall back to main stock location
        try:
            return self.env.ref("stock.stock_location_stock")
        except Exception:
            return self.env["stock.location"].sudo().search([("usage", "=", "internal")], limit=1)

    def _get_destination_location(self):
        """Get the destination location (retail location where stock goes TO).

        This is the location being restocked - typically a retail store location.
        """
        self.ensure_one()

        # The Shopify location's linked Odoo location IS the destination
        # (this is the retail/store location that needs restocking)
        if self.location_id and self.location_id.odoo_location_id:
            return self.location_id.odoo_location_id

        # Fall back to global destination setting
        param = self.env["ir.config_parameter"].sudo().get_param(
            "odoo_shopify_restock.odoo_location_id"
        )
        if param and str(param).isdigit():
            location = self.env["stock.location"].sudo().browse(int(param))
            if location.exists():
                return location

        return None

    def _create_inventory_move(self, product, quantity, source_location, dest_location):
        """Create a stock move to transfer inventory from source to destination."""
        self.ensure_one()
        move_vals = {
            "name": f"Restock Transfer: {self.product_title} ({self.sku or product.display_name})",
            "product_id": product.id,
            "product_uom_qty": quantity,
            "product_uom": product.uom_id.id,
            "location_id": source_location.id,
            "location_dest_id": dest_location.id,
            "company_id": source_location.company_id.id or self.env.company.id,
            "origin": self.run_id.name or "",
            "reference": f"Restock: {self.product_title}",
        }
        move = self.env["stock.move"].sudo().create(move_vals)
        move._action_confirm()
        move._action_assign()
        if hasattr(move, "_set_quantity_done"):
            move._set_quantity_done(quantity)
        elif "quantity_done" in move._fields:
            move.quantity_done = quantity
        else:
            self.env["stock.move.line"].sudo().create({
                "move_id": move.id,
                "product_id": product.id,
                "product_uom_id": product.uom_id.id,
                "qty_done": quantity,
                "location_id": source_location.id,
                "location_dest_id": dest_location.id,
                "company_id": move.company_id.id,
            })
        # Odoo 18 only completes picked moves.  Setting the move quantity alone
        # leaves the move assigned and makes _action_done() silently skip it.
        if "picked" in move._fields:
            move.picked = True
            move.move_line_ids.picked = True
        move._action_done()
        move.invalidate_recordset(["state"])
        if move.state != "done":
            raise RuntimeError(
                f"Stock move {move.id} did not complete (state: {move.state})."
            )
        return move

    def _transfer_quantity_in_shopify(self, quantity):
        """Move available inventory from Fulfillment to Retail in Shopify."""
        self.ensure_one()
        ICP = self.env["ir.config_parameter"].sudo()
        store_domain = ICP.get_param("odoo_shopify_restock.store_domain") or ""
        access_token = ICP.get_param("odoo_shopify_restock.access_token") or ""
        api_version = ICP.get_param("odoo_shopify_restock.api_version") or "2026-01"
        source_location_numeric = ICP.get_param(
            "odoo_shopify_restock.source_location_id_numeric"
        )
        destination_location_numeric = (
            self.location_id.location_id_numeric
            if self.location_id and self.location_id.location_id_numeric
            else ICP.get_param("odoo_shopify_restock.location_id_numeric")
        )
        variant_numeric = (self.variant_id_global or "").strip().split("/")[-1]
        missing = [
            name
            for name, value in (
                ("store domain", store_domain),
                ("access token", access_token),
                ("Shopify source location", source_location_numeric),
                ("Shopify destination location", destination_location_numeric),
                ("Shopify variant", variant_numeric),
            )
            if not value
        ]
        if missing:
            raise RuntimeError(
                "Cannot update Shopify; missing " + ", ".join(missing) + "."
            )
        if str(source_location_numeric) == str(destination_location_numeric):
            raise RuntimeError(
                "Shopify source and destination locations must be different."
            )

        headers = {
            "Content-Type": "application/json",
            "X-Shopify-Access-Token": access_token,
        }
        base_url = f"https://{store_domain}/admin/api/{api_version}"
        variant_response = requests.get(
            f"{base_url}/variants/{variant_numeric}.json",
            headers=headers,
            timeout=30,
        )
        variant_response.raise_for_status()
        inventory_item_id = (
            (variant_response.json().get("variant") or {}).get("inventory_item_id")
        )
        if not inventory_item_id:
            raise RuntimeError(
                f"Shopify variant {variant_numeric} has no inventory item."
            )

        levels_response = requests.get(
            f"{base_url}/inventory_levels.json",
            headers=headers,
            params={
                "inventory_item_ids": int(inventory_item_id),
                "location_ids": ",".join(
                    [
                        str(source_location_numeric),
                        str(destination_location_numeric),
                    ]
                ),
            },
            timeout=30,
        )
        levels_response.raise_for_status()
        levels_before = {
            str(level.get("location_id")): int(level.get("available") or 0)
            for level in (levels_response.json().get("inventory_levels") or [])
        }
        source_before = levels_before.get(str(source_location_numeric), 0)
        destination_before = levels_before.get(
            str(destination_location_numeric), 0
        )
        if source_before < int(quantity):
            raise RuntimeError(
                "Shopify Fulfillment has "
                f"{source_before} available, but {int(quantity)} are required."
            )

        mutation = """
            mutation AdjustRestockInventory(
                $input: InventoryAdjustQuantitiesInput!,
                $idempotencyKey: String!
            ) {
                inventoryAdjustQuantities(input: $input)
                    @idempotent(key: $idempotencyKey) {
                    userErrors { field message code }
                    inventoryAdjustmentGroup {
                        createdAt
                        referenceDocumentUri
                        changes(quantityNames: ["available"]) {
                            name
                            delta
                        }
                    }
                }
            }
        """
        reference_uri = (
            f"gid://odoo-shopify-restock/RestockItem/{self.id}"
        )
        idempotency_key = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                (
                    f"{reference_uri}:two-location-adjust-v2:"
                    f"{inventory_item_id}:{int(quantity)}"
                ),
            )
        )
        move_response = requests.post(
            f"{base_url}/graphql.json",
            headers=headers,
            json={
                "query": mutation,
                "variables": {
                    "idempotencyKey": idempotency_key,
                    "input": {
                        "reason": "correction",
                        "name": "available",
                        "referenceDocumentUri": reference_uri,
                        "changes": [
                            {
                                "delta": -int(quantity),
                                "changeFromQuantity": source_before,
                                "inventoryItemId": (
                                    f"gid://shopify/InventoryItem/"
                                    f"{inventory_item_id}"
                                ),
                                "locationId": (
                                    f"gid://shopify/Location/"
                                    f"{source_location_numeric}"
                                ),
                            },
                            {
                                "delta": int(quantity),
                                "changeFromQuantity": destination_before,
                                "inventoryItemId": (
                                    f"gid://shopify/InventoryItem/"
                                    f"{inventory_item_id}"
                                ),
                                "locationId": (
                                    f"gid://shopify/Location/"
                                    f"{destination_location_numeric}"
                                ),
                            },
                        ],
                    },
                },
            },
            timeout=30,
        )
        move_response.raise_for_status()
        response_json = move_response.json()
        if response_json.get("errors"):
            raise RuntimeError(
                f"Shopify inventory transfer failed: {response_json['errors']}"
            )
        payload = (
            (response_json.get("data") or {}).get("inventoryAdjustQuantities")
            or {}
        )
        if payload.get("userErrors"):
            raise RuntimeError(
                f"Shopify inventory transfer failed: {payload['userErrors']}"
            )
        if not payload.get("inventoryAdjustmentGroup"):
            raise RuntimeError(
                "Shopify did not confirm the inventory transfer."
            )

        source_after = source_before - int(quantity)
        destination_after = destination_before + int(quantity)
        _logger.info(
            "Moved %s Shopify units for restock item %s: "
            "Fulfillment %s -> %s, Retail %s -> %s",
            int(quantity),
            self.id,
            source_before,
            source_after,
            destination_before,
            destination_after,
        )
        return {
            "source_before": source_before,
            "source_after": source_after,
            "destination_before": destination_before,
            "destination_after": destination_after,
        }

    def _dedupe_transfer_candidates(self):
        """Keep only the newest active snapshot per task/identity before transfer."""
        active_items = self.filtered(
            lambda item: item.is_active_snapshot and not item.inventory_transferred
        )
        if not active_items:
            return self.env["shopify.restock.item"]

        latest_by_key = {}
        duplicates_by_id = {}
        for item in active_items.sorted(lambda rec: rec.id, reverse=True):
            task_key = item.todo_task_id.id or item.id
            identity_piece = item.identity_key or f"item:{item.id}"
            dedupe_key = (task_key, identity_piece)
            if dedupe_key in latest_by_key:
                duplicates_by_id[item.id] = latest_by_key[dedupe_key].id
                continue
            latest_by_key[dedupe_key] = item

        if duplicates_by_id:
            now = fields.Datetime.now()
            for duplicate_id, keeper_id in duplicates_by_id.items():
                self.browse(duplicate_id).sudo().write({
                    "is_active_snapshot": False,
                    "superseded_by_item_id": keeper_id,
                    "superseded_at": now,
                    "superseded_reason": "deduped_before_transfer",
                })
            _logger.warning(
                "Deduped %s duplicate active restock snapshots before transfer: %s",
                len(duplicates_by_id),
                duplicates_by_id,
            )

        return self.browse([item.id for item in latest_by_key.values()])

    def action_transfer_inventory(self):
        """Transfer inventory from warehouse to retail location when restock task is completed."""
        for item in self._dedupe_transfer_candidates():
            if not item.is_active_snapshot:
                _logger.debug("Item %s snapshot is inactive, skipping transfer", item.id)
                continue
            if item.inventory_transferred:
                _logger.debug("Item %s already transferred, skipping", item.id)
                continue
            qty = int(item.restock_amount or 0)
            if qty <= 0:
                item.sudo().write({
                    "inventory_transfer_error": "No restock amount to transfer.",
                })
                _logger.warning("Restock item %s has no quantity to transfer", item.id)
                continue
            product = item._get_odoo_product()
            if not product:
                item.sudo().write({
                    "inventory_transfer_error": f"No Odoo product found for SKU '{item.sku or ''}'.",
                })
                _logger.warning("No Odoo product found for SKU '%s' (item %s)", item.sku, item.id)
                continue
            source_location = item._get_source_location()
            if not source_location:
                item.sudo().write({
                    "inventory_transfer_error": "No source location (warehouse) configured. Set Source Location in Shopify Restock settings.",
                })
                _logger.error("No source location configured for restock item %s", item.id)
                continue
            dest_location = item._get_destination_location()
            if not dest_location:
                item.sudo().write({
                    "inventory_transfer_error": "No destination location (retail) configured. Link Odoo location to Shopify location or set in settings.",
                })
                _logger.error("No destination location configured for restock item %s", item.id)
                continue
            available_qty = self.env["stock.quant"].sudo()._get_available_quantity(
                product, source_location
            )
            if available_qty < qty:
                item.sudo().write({
                    "inventory_transfer_error": (
                        f"Odoo Fulfillment has {available_qty:g} available, "
                        f"but {qty} are required."
                    ),
                })
                _logger.warning(
                    "Insufficient Odoo source inventory for restock item %s: "
                    "%s available, %s required",
                    item.id,
                    available_qty,
                    qty,
                )
                continue
            try:
                _logger.info(
                    "Transferring %s units of %s from %s to %s",
                    qty, product.display_name, source_location.complete_name, dest_location.complete_name
                )
                with self.env.cr.savepoint():
                    move = item._create_inventory_move(
                        product, qty, source_location, dest_location
                    )
                    shopify_transfer = item._transfer_quantity_in_shopify(qty)
            except Exception as e:
                _logger.exception("Inventory transfer failed for restock item %s", item.id)
                item.sudo().write({
                    "inventory_transfer_error": f"Transfer failed: {str(e)[:200]}",
                })
                continue
            transferred_by_uid = item.env.context.get("transferred_by_uid") or item.env.user.id
            transferred_at = fields.Datetime.now()
            item.sudo().write({
                "inventory_move_id": move.id,
                "inventory_transferred": True,
                "inventory_transferred_at": transferred_at,
                "inventory_transferred_by": transferred_by_uid,
                "inventory_transfer_error": False,
                "is_active_snapshot": False,
                "superseded_by_item_id": False,
                "superseded_at": transferred_at,
                "superseded_reason": "transferred",
            })
            _logger.info(
                "Successfully transferred restock item %s "
                "(move %s, Shopify transfer %s)",
                item.id,
                move.id,
                shopify_transfer,
            )
