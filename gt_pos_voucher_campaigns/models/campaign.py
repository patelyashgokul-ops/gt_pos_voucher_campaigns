import math
from collections import defaultdict
from uuid import uuid4

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


def require_manager(records):
    if not records.env.is_superuser() and not records.env.user.has_group(
        "gt_pos_voucher_campaigns.group_manager"
    ):
        raise AccessError(records.env._("Only campaign managers can perform this operation."))
    records.check_access("write")
    if any(r.company_id not in records.env.companies for r in records):
        raise AccessError(records.env._("Select the company of this record first."))


class VoucherStatistics(models.AbstractModel):
    _name = "gt.pos.voucher.statistics"
    _description = "Voucher Statistics"

    issued_count = fields.Integer(compute="_compute_counts")
    available_count = fields.Integer(compute="_compute_counts")
    reserved_count = fields.Integer(compute="_compute_counts")
    redeemed_count = fields.Integer(compute="_compute_counts")
    expired_count = fields.Integer(compute="_compute_counts")
    cancelled_count = fields.Integer(compute="_compute_counts")
    redemption_rate = fields.Float(compute="_compute_counts")

    @api.depends("voucher_ids.status", "voucher_ids.valid_until")
    def _compute_counts(self):
        key = "campaign_id" if self._name.endswith(".campaign") else "batch_id"
        totals = defaultdict(dict)
        for owner, state, count in self.env["gt.pos.voucher"]._read_group(
            [(key, "in", self.ids)], [key, "state"], ["__count"]
        ):
            totals[owner.id][state] = count
        for record in self:
            counts = totals[record._origin.id]
            record.issued_count = sum(counts.values())
            for state in ("available", "reserved", "redeemed", "expired", "cancelled"):
                record[state + "_count"] = counts.get(state, 0)
            record.redemption_rate = record.redeemed_count / (record.issued_count or 1)


class Campaign(models.Model):
    _name = "gt.pos.voucher.campaign"
    _description = "POS Voucher Campaign"
    _inherit = ["mail.thread", "gt.pos.voucher.statistics"]
    _check_company_auto = True
    _order = "id desc"

    name = fields.Char(required=True, tracking=True)
    reference = fields.Char(required=True, readonly=True, copy=False)
    company_id = fields.Many2one("res.company", required=True, index=True,
                                 default=lambda self: self.env.company, ondelete="restrict")
    currency_id = fields.Many2one(related="company_id.currency_id", store=True, depends=["company_id"])
    date_start = fields.Datetime(required=True, tracking=True, default=fields.Datetime.now)
    date_end = fields.Datetime(required=True, tracking=True)
    discount_type = fields.Selection([("fixed", "Fixed"), ("percentage", "Percentage")],
                                     required=True, default="fixed", tracking=True)
    discount_amount = fields.Monetary(tracking=True)
    discount_percentage = fields.Float(digits=(6, 2), tracking=True)
    maximum_discount_amount = fields.Monetary(string="Percentage Cap", tracking=True)
    minimum_order_amount = fields.Monetary(tracking=True)
    maximum_voucher_quantity = fields.Integer(required=True, tracking=True)
    allowed_pos_config_ids = fields.Many2many("pos.config", check_company=True, tracking=True,
                                              ondelete="restrict")
    state = fields.Selection([("draft", "Draft"), ("active", "Active"),
                              ("closed", "Closed"), ("cancelled", "Cancelled")],
                             default="draft", required=True, readonly=True, tracking=True)
    batch_ids = fields.One2many("gt.pos.voucher.batch", "campaign_id", readonly=True)
    voucher_ids = fields.One2many("gt.pos.voucher", "campaign_id", readonly=True)
    notes = fields.Text()
    remaining_generation_quantity = fields.Integer(compute="_compute_remaining")
    # Touch the locked row on every issue, including multiple issues by the same user.
    # A stale REPEATABLE READ snapshot must conflict instead of undercounting.
    issuance_revision = fields.Integer(readonly=True, copy=False)

    _reference_unique = models.Constraint("UNIQUE(reference)")
    _limits = models.Constraint("CHECK(date_end > date_start AND maximum_voucher_quantity > 0)")
    _editable = {"name", "company_id", "date_start", "date_end", "discount_type",
                 "discount_amount", "discount_percentage", "maximum_discount_amount",
                 "minimum_order_amount", "maximum_voucher_quantity", "allowed_pos_config_ids", "notes"}

    @api.depends("maximum_voucher_quantity", "issued_count")
    def _compute_remaining(self):
        for rec in self:
            rec.remaining_generation_quantity = rec.maximum_voucher_quantity - rec.issued_count

    @api.onchange("discount_type")
    def _clear_other_discount(self):
        if self.discount_type == "fixed":
            self.discount_percentage = self.maximum_discount_amount = 0
        else:
            self.discount_amount = 0

    @api.constrains("name", "date_start", "date_end", "discount_type", "discount_amount",
                    "discount_percentage", "maximum_discount_amount", "minimum_order_amount",
                    "maximum_voucher_quantity", "allowed_pos_config_ids", "state", "company_id")
    def _validate_terms(self):
        for rec in self:
            if not (rec.name or "").strip() or rec.date_end <= rec.date_start:
                raise ValidationError(_("Enter a name and an end time after the start."))
            if rec.maximum_voucher_quantity <= 0 or rec.minimum_order_amount < 0:
                raise ValidationError(_("Use a positive capacity and a nonnegative minimum."))
            fixed, pct, cap = rec.discount_amount, rec.discount_percentage, rec.maximum_discount_amount
            if not all(map(math.isfinite, (fixed, pct, cap, rec.minimum_order_amount))):
                raise ValidationError(_("Enter finite amounts."))
            if rec.discount_type == "fixed":
                if fixed <= 0 or pct or cap:
                    raise ValidationError(_("Only a positive fixed amount is allowed."))
            elif fixed or not 0 < pct <= 100 or cap < 0:
                raise ValidationError(_("Enter a percentage above 0 up to 100 and a positive cap or leave it empty."))
            if rec.currency_id != rec.company_id.currency_id:
                raise ValidationError(_("The campaign currency no longer matches the company."))
            stores = rec.with_context(active_test=False).allowed_pos_config_ids
            stores.check_access("read")
            if any(s.company_id != rec.company_id for s in stores):
                raise ValidationError(_("All stores must belong to the campaign company."))
            if rec.state == "active" and not stores.filtered("active"):
                raise ValidationError(_("Select at least one active point of sale."))

    @api.model_create_multi
    def create(self, vals_list):
        require_manager(self.browse())
        for vals in vals_list:
            if vals.keys() - self._editable:
                raise AccessError(_("Campaigns must be created as drafts."))
            start = fields.Datetime.to_datetime(vals.get("date_start") or fields.Datetime.now())
            end = fields.Datetime.to_datetime(vals.get("date_end"))
            if not end or end <= start or int(vals.get("maximum_voucher_quantity") or 0) <= 0:
                raise ValidationError(_("Enter a positive capacity and an end time after the start."))
            vals.update(state="draft", reference="CAM-" + uuid4().hex[:12].upper(), issuance_revision=0)
        records = super(Campaign, self.with_context(
            default_batch_ids=False, default_voucher_ids=False
        )).create(vals_list)
        require_manager(records)
        return records.with_env(self.env)

    def write(self, vals):
        require_manager(self)
        self.lock_for_update()
        if vals.keys() - self._editable or (vals.keys() - {"notes"} and any(
            rec.issuance_revision or rec.state in ("closed", "cancelled") for rec in self
        )):
            raise AccessError(_("Campaign terms are locked. Use the lifecycle actions for status changes."))
        result = super().write(vals)
        require_manager(self)
        return result

    @api.ondelete(at_uninstall=False)
    def _preserve_history(self):
        if any(rec.state != "draft" or rec.issuance_revision for rec in self):
            raise AccessError(_("Campaign history cannot be deleted."))

    def _transition(self, target, sources):
        self.ensure_one()
        require_manager(self)
        self.lock_for_update()
        if self.state not in sources:
            raise UserError(_("This campaign cannot change to that state."))
        if target == "active":
            if self.date_end <= fields.Datetime.now():
                raise UserError(_("An expired campaign cannot be activated."))
            self._validate_terms()
        if target in ("cancelled", "closed"):
            if self.env["gt.pos.voucher"].search_count(
                [("campaign_id", "=", self.id), ("status", "=", "reserved")], limit=1
            ):
                raise UserError(_("Reconcile reserved vouchers before cancellation or closure."))
        if target == "cancelled":
            for batch in self.batch_ids.filtered(lambda b: b.state == "issued"):
                batch.action_cancel()
        return super().write({"state": target})

    def action_activate(self):
        return self._transition("active", ("draft",))

    def action_close(self):
        return self._transition("closed", ("active",))

    def action_cancel(self):
        return self._transition("cancelled", ("draft", "active"))

    def _check_issuable(self):
        self.ensure_one()
        require_manager(self)
        if self.state != "active" or not self.date_start <= fields.Datetime.now() < self.date_end:
            raise UserError(_("Generation requires an active campaign within its validity period."))
        self._validate_terms()

    def _record_issue(self):
        super().write({"issuance_revision": self.issuance_revision + 1})

    def action_generate(self):
        self._check_issuable()
        return {"type": "ir.actions.act_window", "name": _("Generate Voucher Batch"),
                "res_model": "gt.pos.voucher.generate.wizard", "view_mode": "form",
                "target": "new", "context": {"default_campaign_id": self.id}}

    def _open_related(self, model, title):
        self.ensure_one()
        require_manager(self)
        return {"type": "ir.actions.act_window", "name": title, "res_model": model,
                "view_mode": "list,form", "domain": [("campaign_id", "=", self.id)]}

    def action_batches(self):
        return self._open_related("gt.pos.voucher.batch", _("Voucher Batches"))

    def action_vouchers(self):
        return self._open_related("gt.pos.voucher", _("Vouchers"))
