# -*- coding: utf-8 -*-
{
    "name": "Shopify Restock Alerts",
    "summary": "Fetch Shopify inventory, create restock tasks, and transfer inventory when completed",
    "version": "18.0.1.1.10",
    "category": "Inventory/Integration",
    "author": "Custom",
    "license": "Other proprietary",
    "website": "https://example.com",
    "images": ["static/description/icon.png"],
    "depends": ["base", "mail", "web", "hr", "stock", "project"],
    "data": [
        "security/ir.model.access.csv",
        "views/settings_view.xml",
        "views/run_button_view.xml",
        "views/wizard_views.xml",
        "views/location_views.xml",
        "views/items_views.xml",
        "views/menu.xml",
        "data/ir_cron.xml"
    ],
    "assets": {},
    "installable": True,
    "application": True,
    "post_init_hook": "post_init_hook",
}
