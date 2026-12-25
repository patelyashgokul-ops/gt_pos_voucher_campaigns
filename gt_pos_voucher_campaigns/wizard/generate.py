from odoo import _, api, fields, models
from odoo.exceptions import AccessError

from ..models.campaign import require_manager


class GenerateWizard(models.TransientModel):
    _name = "gt.pos.voucher.generate.wizard"
    _description = "Generate Voucher Batch"
    _check_company_auto = True

    campaign_id = fields.Many2one("gt.pos.voucher.campaign", required=True, check_company=True)
    company_id = fields.Many2one(related="campaign_id.company_id", store=True)
    maximum_voucher_quantity = fields.Integer(related="campaign_id.maximum_voucher_quantity")
    issued_count = fields.Integer(related="campaign_id.issued_count")
    remaining_generation_quantity = fields.Integer(related="campaign_id.remaining_generation_quantity")
    marketing_partner_id = fields.Many2one("res.partner", required=True, check_company=True)
    quantity = fields.Integer(required=True, default=1)
    batch_name = fields.Char(required=True)
    batch_id = fields.Many2one("gt.pos.voucher.batch", readonly=True, copy=False)
    _inputs = {"campaign_id", "marketing_partner_id", "quantity", "batch_name"}

    @api.model_create_multi
    def create(self, vals_list):
        require_manager(self.browse())
        for vals in vals_list:
            if vals.keys() - self._inputs:
                raise AccessError(_("Invalid generation parameters."))
            vals["batch_id"] = False
        return super().create(vals_list)

    def write(self, vals):
        require_manager(self)
        self.lock_for_update()
        if vals.keys() - self._inputs or self.batch_id:
            raise AccessError(_("Submitted requests cannot be modified."))
        return super().write(vals)

    def action_issue(self):
        self.ensure_one()
        require_manager(self)
        with self.env.cr.savepoint():
            self.lock_for_update()
            batch = self.batch_id
            if not batch:
                # Never propagate caller defaults to internally created records.
                clean = self.with_context({}, allowed_company_ids=self.env.companies.ids,
                                          lang=self.env.lang)
                batch = clean.env["gt.pos.voucher.batch"]._issue(
                    clean.campaign_id, clean.marketing_partner_id, clean.quantity, clean.batch_name
                )
                super().write({"batch_id": batch.id})
            require_manager(batch)
            return {"type": "ir.actions.act_window", "res_model": batch._name,
                    "view_mode": "form", "res_id": batch.id, "target": "current"}
