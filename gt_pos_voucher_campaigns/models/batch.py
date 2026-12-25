import csv
import io
from uuid import uuid4

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError

from .campaign import require_manager


def csv_cell(value):
    text = str(value)
    if text.lstrip(" \t\r\n\v\f\ufeff").startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")) or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text


class Batch(models.Model):
    _name = "gt.pos.voucher.batch"
    _description = "Marketing Partner Voucher Batch"
    _inherit = "gt.pos.voucher.statistics"
    _check_company_auto = True
    _order = "id desc"

    name = fields.Char(required=True)
    reference = fields.Char(required=True, readonly=True)
    campaign_id = fields.Many2one("gt.pos.voucher.campaign", required=True, index=True,
                                  ondelete="restrict", check_company=True)
    company_id = fields.Many2one(related="campaign_id.company_id", store=True, index=True)
    currency_id = fields.Many2one(related="campaign_id.currency_id")
    marketing_partner_id = fields.Many2one("res.partner", required=True, check_company=True,
                                           index=True, ondelete="restrict")
    requested_quantity = fields.Integer(required=True)
    generated_quantity = fields.Integer(related="issued_count", string="Generated Quantity")
    issued_datetime = fields.Datetime(required=True)
    issued_by = fields.Many2one("res.users", required=True, ondelete="restrict")
    voucher_ids = fields.One2many("gt.pos.voucher", "batch_id", readonly=True)
    notes = fields.Text()
    state = fields.Selection([("draft", "Draft"), ("issued", "Issued"), ("cancelled", "Cancelled")],
                             required=True, readonly=True)
    _positive = models.Constraint("CHECK(requested_quantity > 0)")
    _reference_unique = models.Constraint("UNIQUE(reference)")

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_("Issue batches from a campaign."))

    def write(self, vals):
        require_manager(self)
        if vals.keys() - {"notes"}:
            raise AccessError(_("Issued batch details are immutable."))
        return super().write(vals)

    @api.model
    def _issue(self, campaign, partner, quantity, name):
        require_manager(campaign)
        campaign.lock_for_update()
        campaign._check_issuable()
        partner.ensure_one()
        partner.check_access("read")
        if not partner.active or (partner.company_id and partner.company_id != campaign.company_id):
            raise UserError(_("Select an active marketing partner in the campaign company or a shared contact."))
        if not (name or "").strip() or not 1 <= quantity <= 1000:
            raise UserError(_("Enter a batch name and request 1 to 1,000 vouchers per batch."))
        vouchers = self.env["gt.pos.voucher"]
        used = vouchers.search_count([("campaign_id", "=", campaign.id)])
        if used + quantity > campaign.maximum_voucher_quantity:
            raise UserError(_("Only %s vouchers remain within this campaign limit.",
                              campaign.maximum_voucher_quantity - used))
        batch = super().create({
            "name": name.strip(), "reference": "BAT-" + uuid4().hex[:12].upper(),
            "campaign_id": campaign.id, "marketing_partner_id": partner.id,
            "requested_quantity": quantity, "issued_datetime": fields.Datetime.now(),
            "issued_by": self.env.uid, "state": "draft",
        })
        vouchers._generate(batch)
        super(Batch, batch).write({"state": "issued"})
        campaign._record_issue()
        return batch

    @api.ondelete(at_uninstall=False)
    def _preserve_history(self):
        raise AccessError(_("Issued batches cannot be deleted."))

    def action_cancel(self):
        self.ensure_one()
        require_manager(self)
        self.campaign_id.lock_for_update()
        self.lock_for_update()
        if self.state != "issued":
            raise UserError(_("Only issued batches can be cancelled."))
        self.voucher_ids._check_no_reservation()
        unused = self.voucher_ids.filtered(lambda v: v.state == "available")
        if unused:
            unused._cancel(_("Batch cancelled"))
        return super().write({"state": "cancelled"})

    def _check_export(self):
        self.ensure_one()
        require_manager(self)
        if self.state != "issued":
            raise UserError(_("Only issued batches can be exported."))
        self.campaign_id._check_issuable()
        self.marketing_partner_id.check_access("read")
        self._check_company()

    def action_export(self):
        self._check_export()
        return {"type": "ir.actions.act_url", "url": f"/gt/voucher/batch/{self.id}/csv",
                "target": "download"}

    def _csv(self):
        self._check_export()
        vouchers = self.env["gt.pos.voucher"].search([
            ("batch_id", "=", self.id), ("state", "=", "available")
        ], order="id")
        if not vouchers:
            raise UserError(_("This batch has no available vouchers."))
        campaign = self.campaign_id
        stream = io.StringIO(newline="")
        writer = csv.writer(stream, quoting=csv.QUOTE_ALL)
        writer.writerow(["Campaign Reference", "Batch Reference", "Marketing Partner",
                         "Voucher Code", "Valid From", "Valid Until", "Discount Type",
                         "Discount Value", "Maximum Discount", "Minimum Purchase Amount"])
        value = campaign.discount_amount if campaign.discount_type == "fixed" else campaign.discount_percentage
        for voucher in vouchers:
            writer.writerow(map(csv_cell, [
                campaign.reference, self.reference, self.marketing_partner_id.name, voucher.code,
                voucher.valid_from.isoformat() + "Z", voucher.valid_until.isoformat() + "Z",
                campaign.discount_type, value, campaign.maximum_discount_amount or "",
                campaign.minimum_order_amount,
            ]))
        return stream.getvalue().encode("utf-8-sig")
