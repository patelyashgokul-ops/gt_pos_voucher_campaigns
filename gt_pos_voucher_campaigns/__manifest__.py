# Copyright 2026 Golok Technology
{
    "name": "Single-Use POS Voucher Campaigns",
    "version": "20.0.1.0.0",
    "summary": "Issue and track promotional voucher batches by marketing partner",
    "description": "Manage promotional campaign terms, store eligibility, partner batches, secure codes and controlled CSV distribution.",
    "author": "Golok Technology",
    "support": "patelyash.gokul@gmail.com",
    "category": "Sales/Point of Sale",
    "price": 59.0,
    "currency": "USD",
    "license": "OPL-1",
    "depends": ["point_of_sale", "mail"],
    "data": [
        "security/security.xml",
        "security/ir.model.access.csv",
        "views/voucher_views.xml",
    ],
    "demo": ["data/demo.xml"],
    "application": True,
    "installable": True,
}
