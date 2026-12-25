import csv
import io
import logging
from datetime import timedelta
from unittest.mock import patch

from freezegun import freeze_time

from odoo import Command, fields
from odoo.exceptions import AccessError, UserError
from odoo.service.model import call_kw
from odoo.tests import TransactionCase, new_test_user, tagged

from ..models.voucher import Voucher, redact_codes


MODULE = "gt_pos_voucher_campaigns"
VOUCHER = "gt.pos.voucher"


@tagged("post_install", "-at_install")
class TestCampaign(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.a = cls.env.company
        cls.b = cls.env["res.company"].create({"name": "Voucher B"})
        cls.stores = cls.env["pos.config"].create({"name": "Central"})
        cls.stores |= cls.env["pos.config"].create({"name": "West"})
        cls.other = cls.env["pos.config"].with_company(cls.b).create({"name": "East", "payment_method_ids": []})
        cls.manager = new_test_user(cls.env, context={"no_reset_password": True},
                                    login="voucher_manager", groups=MODULE + ".group_manager",
                                    company_ids=[Command.set(cls.a.ids)], company_id=cls.a.id)
        cls.cashier = new_test_user(cls.env, context={"no_reset_password": True},
                                    login="voucher_cashier", groups=MODULE + ".group_user",
                                    company_ids=[Command.set(cls.a.ids)], company_id=cls.a.id)
        cls.partner, cls.partner_b = cls.env["res.partner"].create([
            {"name": "Mall", "company_id": False}, {"name": "Agency", "company_id": cls.b.id}
        ])
        cls.Campaign = cls.env[VOUCHER + ".campaign"].with_user(cls.manager)
        cls.Wizard = cls.env[VOUCHER + ".generate.wizard"].with_user(cls.manager)
        cls.now = fields.Datetime.now()
        cls.terms = dict(name="Mall promotion", date_start=cls.now - timedelta(days=1),
                         date_end=cls.now + timedelta(days=1), discount_amount=20,
                         minimum_order_amount=100, maximum_voucher_quantity=5,
                         allowed_pos_config_ids=[Command.set(cls.stores.ids)])
        cls.fixed = cls.Campaign.create(dict(cls.terms))
        cls.percent = cls.Campaign.create(dict(cls.terms, discount_type="percentage",
                                                discount_amount=0, discount_percentage=15,
                                                maximum_discount_amount=30))
        cls.fixed.action_activate()
        cls.request = cls.wizard(cls.fixed)
        cls.batch = cls.issue(cls.request)
        cls.codes = cls.batch.voucher_ids

    @classmethod
    def wizard(cls, campaign, quantity=3):
        return cls.Wizard.create(dict(campaign_id=campaign.id, batch_name="Launch",
                                      quantity=quantity, marketing_partner_id=cls.partner.id))

    @classmethod
    def issue(cls, wizard):
        action = wizard.action_issue()
        return wizard.env[action["res_model"]].browse(action["res_id"])

    def invalid(self, **changes):
        with self.assertRaises(UserError):
            self.Campaign.create(dict(self.terms, **changes))

    def test_01_installed(self):
        self.assertEqual(self.env["ir.module.module"].search([("name", "=", MODULE)]).state, "installed")

    def test_02_valid(self):
        self.assertEqual(self.percent.currency_id, self.a.currency_id)
        self.assertEqual(self.fixed.allowed_pos_config_ids.ids, self.stores.ids)
        self.invalid(name="  ")

    def test_03_range(self):
        self.invalid(date_end=self.terms["date_start"])

    def test_04_fixed(self):
        self.invalid(discount_amount=-1)
        self.invalid(discount_percentage=2)

    def test_05_percentage(self):
        for value in (0, -1, 101):
            self.invalid(discount_amount=0, discount_type="percentage", discount_percentage=value)

    def test_06_cap(self):
        self.invalid(maximum_discount_amount=2)
        self.invalid(discount_type="percentage", discount_amount=0, discount_percentage=5,
                     maximum_discount_amount=-1)

    def test_07_minimum(self):
        self.invalid(minimum_order_amount=-1)

    def test_08_quantity(self):
        self.invalid(maximum_voucher_quantity=0)
        for qty in (0, -1, 1001):
            with self.assertRaises(UserError):
                self.wizard(self.fixed, qty).action_issue()

    def test_09_company(self):
        self.invalid(allowed_pos_config_ids=[Command.set(self.other.ids)])
        with self.assertRaises(UserError):
            self.wizard(self.fixed).marketing_partner_id = self.partner_b.id

    def test_10_activation(self):
        self.percent.action_activate()
        self.assertEqual(self.percent.state, "active")
        empty = self.Campaign.create(dict(self.terms, allowed_pos_config_ids=[]))
        with self.assertRaises(UserError):
            empty.action_activate()

    def test_11_time(self):
        with freeze_time(self.now - timedelta(days=2)):
            self.percent.action_activate()
            with self.assertRaises(UserError):
                self.wizard(self.percent).action_issue()
        with freeze_time(self.terms["date_end"]):
            expired = self.Campaign.create(dict(self.terms))
            with self.assertRaises(UserError):
                expired.action_activate()
            with self.assertRaises(UserError):
                self.wizard(self.fixed, 1).action_issue()
            self.assertEqual(self.codes[0].state, "expired")
            self.assertEqual(self.fixed.expired_count, 3)
            with self.assertRaises(UserError):
                self.batch._csv()

    def test_12_issue(self):
        self.assertEqual(self.batch.state, "issued")
        self.assertEqual(self.batch.generated_quantity, 3)
        self.assertEqual(self.codes.marketing_partner_id.id, self.partner.id)
        self.assertEqual(self.batch.issued_by.id, self.manager.id)

    def test_13_unique(self):
        self.assertEqual(len(set(self.codes.mapped("normalized_code"))), 3)
        for voucher in self.codes:
            self.assertTrue(self.codes._normalize_code(voucher.code.lower()) == voucher.normalized_code)
        record = logging.LogRecord("odoo.sql_db", logging.ERROR, "", 0, "query %s",
                                   (self.codes[0].code,), None)
        redact_codes(record)
        self.assertEqual(record.getMessage(), "query [voucher]")
        with self.assertRaises(UserError):
            self.codes._normalize_code("GTV" + "0" * 20)
        with patch("odoo.addons.gt_pos_voucher_campaigns.models.voucher.random_code",
                   return_value=self.codes[0].code) as generator:
            with self.assertRaises(UserError):
                self.wizard(self.fixed, 1).action_issue()
            self.assertEqual(generator.call_count, 5)

    def test_14_capacity(self):
        self.codes[0].action_cancel()
        with self.assertRaises(UserError):
            self.wizard(self.fixed).action_issue()
        self.issue(self.wizard(self.fixed, 2))
        self.assertEqual(self.fixed.remaining_generation_quantity, 0)

    def test_15_duplicate(self):
        self.assertEqual(self.issue(self.request), self.batch)
        self.assertEqual(len(self.fixed.batch_ids), 1)

    # T16 requires committed fixtures and independent cursors. See .test/gt_pos_voucher_campaigns/race.py.
    def test_17_atomicity(self):
        wizard = self.wizard(self.fixed, 2)
        with patch.object(type(self.fixed), "_record_issue", side_effect=UserError("Injected failure")):
            with self.assertRaises(UserError):
                wizard.action_issue()
        self.assertFalse(wizard.batch_id)
        self.assertEqual(len(self.fixed.batch_ids), 1)
        self.assertEqual(len(self.fixed.voucher_ids), 3)

    def test_18_closed(self):
        self.fixed.action_close()
        with self.assertRaises(UserError):
            self.wizard(self.fixed, 1).action_issue()

    def test_19_cancelled(self):
        self.fixed.action_cancel()
        self.assertEqual(self.fixed.cancelled_count, 3)
        with self.assertRaises(UserError):
            self.wizard(self.fixed, 1).action_issue()

    def test_20_terms(self):
        for key in self.terms:
            with self.assertRaises(AccessError):
                self.fixed.write({key: self.terms[key]})
        with self.assertRaises(AccessError):
            self.batch.marketing_partner_id = self.partner_b.id

    def test_21_delete(self):
        for record in (self.codes, self.batch, self.fixed):
            with self.assertRaises(AccessError):
                record.unlink()

    def test_22_cancel(self):
        self.codes[0].action_cancel()
        self.assertEqual(self.codes[0].cancelled_by.id, self.manager.id)
        with self.assertRaises(UserError):
            self.codes[0].action_cancel()

    def test_23_batch_cancel(self):
        self.codes[0].action_cancel()
        reason = self.codes[0].cancellation_reason
        self.batch.action_cancel()
        self.assertEqual(self.batch.cancelled_count, 3)
        self.assertEqual(self.codes[0].cancellation_reason, reason)
        with self.assertRaises(UserError):
            self.batch._csv()

    def test_23_payment_uncertainty_and_history(self):
        # Seed Phase 2 history strictly in this rollback-only fixture.
        store = self.stores[0]
        session = self.env["pos.session"].create({"config_id": store.id})
        order = self.env["pos.order"].create(dict(session_id=session.id, company_id=self.a.id,
            amount_tax=0, amount_paid=0, amount_total=0, amount_return=0))
        claim = dict(reservation_order_uuid=order.uuid, reservation_session_id=session.id,
                     reservation_datetime=self.now, reservation_payment_started=True,
                     reservation_expiry=self.now + timedelta(minutes=1))
        super(Voucher, self.codes[0]).write(dict(claim, status="reserved"))
        with freeze_time(self.terms["date_end"]):
            self.assertEqual(self.codes[0].state, "reserved")
            for record in (self.fixed, self.batch, self.codes[0]):
                with self.assertRaises(UserError):
                    record.action_cancel()
        super(Voucher, self.codes[0]).write(dict(status="redeemed", redeemed_order_id=order.id,
            redeemed_pos_config_id=store.id, redeemed_datetime=self.now, discount_amount_applied=20))
        self.batch.action_cancel()
        self.assertEqual(self.codes[0].state, "redeemed")
        self.assertEqual(self.batch.cancelled_count, 2)
        self.assertEqual(self.fixed.redeemed_count, 1)
        self.assertAlmostEqual(self.fixed.redemption_rate, 1 / 3)
        with self.assertRaises(AccessError):
            self.codes[0].write({"status": "available"})

    def test_24_cashier_create(self):
        with self.assertRaises(AccessError):
            self.Campaign.with_user(self.cashier).create(dict(self.terms))

    def test_25_cashier_generate(self):
        with self.assertRaises(AccessError):
            self.request.with_user(self.cashier).action_issue()

    def test_26_cashier_inventory(self):
        with self.assertRaises(AccessError):
            self.codes.with_user(self.cashier).read(["code"])
        with self.assertRaises(AccessError):
            self.batch.with_user(self.cashier)._csv()

    def test_27_cashier_cancel(self):
        for record in (self.fixed, self.batch, self.codes[0]):
            with self.assertRaises(AccessError):
                record.with_user(self.cashier).action_cancel()

    def other_batch(self):
        campaign = self.env[self.Campaign._name].with_company(self.b).create(dict(
            self.terms, company_id=self.b.id, allowed_pos_config_ids=[Command.set(self.other.ids)]))
        campaign.action_activate()
        wizard = self.env[self.Wizard._name].with_company(self.b).create(dict(
            campaign_id=campaign.id, marketing_partner_id=self.partner_b.id, quantity=1, batch_name="East"))
        return self.issue(wizard)

    def test_28_isolation(self):
        batch = self.other_batch()
        for resource in (batch, batch.campaign_id, batch.voucher_ids):
            restricted = self.Campaign.env[resource._name].browse(resource.ids)
            self.assertFalse(restricted.search([("id", "in", resource.ids)]))
            with self.assertRaises(AccessError):
                restricted.read()

    def test_29_export_company(self):
        with self.assertRaises(AccessError):
            self.Campaign.env[self.batch._name].browse(self.other_batch().id)._csv()

    def test_30_export(self):
        self.codes[0].action_cancel()
        rows = list(csv.reader(io.StringIO(self.batch._csv().decode("utf-8-sig"))))
        self.assertEqual((len(rows), len(rows[0])), (3, 10))
        self.assertTrue({r[3] for r in rows[1:]} == set(self.codes[1:].mapped("code")))

    def test_31_formula(self):
        self.partner.name = " =SUM(1,2)"
        row = list(csv.reader(io.StringIO(self.batch._csv().decode("utf-8-sig"))))[1]
        self.assertTrue(row[2].startswith("'"))

    def test_32_protection(self):
        for record in (self.fixed, self.batch, self.codes):
            with self.assertRaises(AccessError):
                record.write({"state": "cancelled"})
        with self.assertRaises(AccessError):
            self.codes.create({"status": "redeemed"})
        wizard = self.wizard(self.fixed, 1).with_context(default_status="redeemed",
                                                        default_reservation_payment_started=True)
        self.assertFalse(self.issue(wizard).voucher_ids.reservation_payment_started)

    def test_33_rpc(self):
        with self.assertRaises(AccessError):
            call_kw(self.fixed.with_user(self.cashier), "action_generate", [[self.fixed.id]], {})

    def test_34_counts(self):
        self.codes[0].action_cancel()
        self.assertEqual((self.fixed.issued_count, self.fixed.available_count, self.fixed.cancelled_count,
                          self.fixed.remaining_generation_quantity, self.fixed.redemption_rate),
                         (3, 2, 1, 2, 0))

    def test_35_ui(self):
        for record in (self.fixed, self.batch, self.codes):
            for kind in ("list", "form", "search"):
                self.assertTrue(record.get_view(view_type=kind)["arch"])
        self.assertTrue(self.Wizard.get_view(view_type="form")["arch"])
        menu = self.env.ref(MODULE + ".menu_campaigns")
        self.assertEqual(menu.parent_id, self.env.ref("point_of_sale.menu_point_root"))
        self.assertEqual(len(menu.child_id), 3)

    def test_36_pos(self):
        if not self.a.chart_template:
            self.env["account.chart.template"].try_loading("generic_coa", company=self.a, install_demo=False)
        if not self.a.account_fiscal_country_id:
            self.a.account_fiscal_country_id = self.env.ref("base.us")
        store = self.env["pos.config"].create({"name": "POS smoke"})
        result = store.with_user(self.cashier).open_ui()
        self.assertIn("/pos/ui/", result["url"])
        self.assertFalse(any(name.startswith(VOUCHER)
                             for name in store.current_session_id._load_pos_data_models(store)))
