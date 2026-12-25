import logging
import re
import secrets

from psycopg2.errors import UniqueViolation

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools import SQL

from .campaign import require_manager


ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
FORMAT = re.compile(r"GTV[" + ALPHABET + r"]{20}")
STATES = [("available", "Available"), ("reserved", "Reserved"), ("redeemed", "Redeemed"),
          ("cancelled", "Cancelled")]


def redact_codes(record):
    # Odoo logs a failed SQL statement before a savepoint can catch a
    # concurrent unique violation. Also protect debug-level RPC arguments.
    message = record.getMessage()
    if "GTV" in message.upper():
        redacted = re.sub(FORMAT.pattern, "[voucher]", message, flags=re.IGNORECASE)
        if redacted != message:
            record.msg, record.args = redacted, ()
    return True


for logger_name in ("odoo.sql_db", "odoo.service.model"):
    logging.getLogger(logger_name).addFilter(redact_codes)


def random_code():
    return "GTV" + "".join(secrets.choice(ALPHABET) for _ in range(20))


class Voucher(models.Model):
    _name = "gt.pos.voucher"
    _description = "POS Campaign Voucher"
    _rec_name = "batch_id"
    _check_company_auto = True
    _order = "id desc"

    code = fields.Char(required=True, readonly=True, copy=False)
    normalized_code = fields.Char(required=True, readonly=True, copy=False)
    batch_id = fields.Many2one("gt.pos.voucher.batch", required=True, index=True,
                               ondelete="restrict", check_company=True)
    campaign_id = fields.Many2one(related="batch_id.campaign_id", store=True, index=True)
    company_id = fields.Many2one(related="batch_id.company_id", store=True, index=True)
    marketing_partner_id = fields.Many2one(related="batch_id.marketing_partner_id", store=True, index=True)
    currency_id = fields.Many2one(related="campaign_id.currency_id")
    issued_datetime = fields.Datetime(related="batch_id.issued_datetime")
    valid_from = fields.Datetime(related="campaign_id.date_start", store=True)
    valid_until = fields.Datetime(related="campaign_id.date_end", store=True, index=True)
    status = fields.Selection(STATES, required=True, index=True, readonly=True, string="Stored Status")
    state = fields.Selection(STATES + [("expired", "Expired")], compute="_compute_state",
                             compute_sql="_state_sql", compute_sudo=False)
    reservation_order_uuid = fields.Char(copy=False)
    reservation_session_id = fields.Many2one("pos.session", check_company=True, ondelete="restrict")
    reservation_datetime = fields.Datetime()
    reservation_expiry = fields.Datetime()
    reservation_payment_started = fields.Boolean()
    redeemed_order_id = fields.Many2one("pos.order", check_company=True, ondelete="restrict")
    redeemed_pos_config_id = fields.Many2one("pos.config", check_company=True, ondelete="restrict")
    redeemed_datetime = fields.Datetime()
    discount_amount_applied = fields.Monetary()
    cancelled_by = fields.Many2one("res.users", ondelete="restrict")
    cancelled_datetime = fields.Datetime()
    cancellation_reason = fields.Char()
    replacement_of_id = fields.Many2one("gt.pos.voucher", check_company=True, ondelete="restrict")
    notes = fields.Text()

    _code_unique = models.Constraint("UNIQUE(normalized_code)")
    _canonical = models.Constraint(
        "CHECK(code = normalized_code AND code ~ '^GTV[23456789ABCDEFGHJKLMNPQRSTUVWXYZ]{20}$')"
    )
    _order_unique = models.Constraint("UNIQUE(redeemed_order_id)")
    _claim_unique = models.Constraint("UNIQUE(reservation_order_uuid)")
    _lifecycle = models.Constraint("""
        CHECK ((status = 'cancelled') = (cancelled_datetime IS NOT NULL)
           AND (status = 'cancelled') = (cancelled_by IS NOT NULL)
           AND (status = 'redeemed') = (redeemed_order_id IS NOT NULL)
           AND (status = 'redeemed') = (redeemed_datetime IS NOT NULL)
           AND (status = 'redeemed') = (redeemed_pos_config_id IS NOT NULL)
           AND (status IN ('reserved','redeemed')) = (reservation_order_uuid IS NOT NULL)
           AND (status IN ('reserved','redeemed')) = (reservation_session_id IS NOT NULL)
           AND (status IN ('reserved','redeemed')) = (reservation_datetime IS NOT NULL)
           AND (NOT reservation_payment_started OR status IN ('reserved','redeemed')))
    """)

    @api.depends("status", "valid_until")
    def _compute_state(self):
        now = fields.Datetime.now()
        for voucher in self:
            voucher.state = ("expired" if voucher.status == "available" and voucher.valid_until <= now
                             else voucher.status)

    def _state_sql(self, table):
        return SQL("CASE WHEN %s = 'available' AND %s <= %s THEN 'expired' ELSE %s END",
                   table["status"], table["valid_until"], fields.Datetime.now(), table["status"])

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_("Vouchers can only be generated in batches."))

    def write(self, vals):
        require_manager(self)
        if vals.keys() - {"notes"}:
            raise AccessError(_("Voucher details cannot be changed manually."))
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _prevent_deletion(self):
        raise AccessError(_("Issued vouchers cannot be deleted."))

    @api.model
    def _normalize_code(self, value):
        code = value.strip() if isinstance(value, str) else ""
        if not code.isascii() or not FORMAT.fullmatch(code.upper()):
            raise ValidationError(self.env._("Invalid voucher format. Check the characters and length."))
        return code.upper()

    @api.model
    def _generate(self, batch):
        # Preflight collisions before ORM insertion. The global
        # existence check must include companies outside the manager's scope.
        for _attempt in range(5):
            codes = {self._normalize_code(random_code()) for _ in range(batch.requested_quantity)}
            if len(codes) != batch.requested_quantity:
                continue
            try:
                with self.env.cr.savepoint():
                    self.env.cr.execute(
                        "SELECT 1 FROM gt_pos_voucher WHERE normalized_code IN %s LIMIT 1",
                        [tuple(codes)], log_exceptions=False,
                    )
                    if self.env.cr.fetchone():
                        continue
                    return super().create([
                        {"batch_id": batch.id, "code": code, "normalized_code": code,
                         "status": "available"} for code in codes
                    ])
            except UniqueViolation as exc:
                if exc.diag.constraint_name != self._code_unique.full_name(self):
                    raise
        raise UserError(_("Could not allocate unique vouchers. Retry the batch."))

    def _check_no_reservation(self):
        if any(v.status == "reserved" for v in self):
            raise UserError(_("Reconcile reserved vouchers before cancellation or closure."))

    def _cancel(self, reason):
        require_manager(self)
        self.campaign_id.lock_for_update()
        self.lock_for_update()
        now = fields.Datetime.now()
        if any(v.status != "available" or v.valid_until <= now for v in self):
            raise UserError(_("Only available vouchers can be cancelled."))
        return super().write({"status": "cancelled", "cancelled_by": self.env.uid,
                              "cancelled_datetime": now, "cancellation_reason": reason})

    def action_cancel(self):
        self.ensure_one()
        return self._cancel(_("Cancelled by campaign manager"))
