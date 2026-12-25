from odoo import http
from odoo.http import request
from odoo.http.stream import content_disposition


class BatchExport(http.Controller):
    @http.route("/gt/voucher/batch/<int:batch_id>/csv", type="http", auth="user", methods=["GET"])
    def export_csv(self, batch_id):
        batch = request.env["gt.pos.voucher.batch"].browse(batch_id)
        data = batch._csv()
        return request.make_response(data, headers=[
            ("Content-Type", "text/csv; charset=utf-8"),
            ("Content-Disposition", content_disposition(f"vouchers-{batch.reference}.csv")),
            ("Cache-Control", "private, no-store"),
            ("X-Content-Type-Options", "nosniff"),
        ])
