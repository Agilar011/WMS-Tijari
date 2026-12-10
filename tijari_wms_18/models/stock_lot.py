# -*- coding: utf-8 -*-

from odoo import fields, models

from .qr_report import make_branded_qr


class StockLot(models.Model):
    _inherit = 'stock.lot'

    qr_code_image = fields.Binary(string='Sign')

    def action_print_lot_number(self):
        for lot in self:
            lot.create_qrcode_name()
        ids = ','.join(str(i) for i in self.ids)
        return {
            'type': 'ir.actions.act_url',
            'url': '/print/lot_number?ids=%s' % ids,
            'target': 'new',
        }

    def create_qrcode_name(self):
        for record in self:
            if record.name:
                qr = record.create_qrcode(record.name)
                record.write({
                    'qr_code_image': qr
                })

    def create_qrcode(self, text):
        return make_branded_qr(text)
