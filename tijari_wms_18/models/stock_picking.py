import base64
import re
import traceback
import qrcode
import io
import logging 
import json
import requests
from collections import defaultdict
from lxml import etree
from odoo import models, api, fields, _
from odoo.exceptions import AccessError, ValidationError, UserError
from odoo.tools import float_compare
from odoo.addons.tijari_wms_18.controllers.controllers import WmsApiController
from odoo.tools.float_utils import float_is_zero, float_round
from odoo.tools import SQL
from markupsafe import Markup, escape

_logger = logging.getLogger(__name__)
_OPERATOR_VALIDATION_WRITE_TOKEN = object()
_BACKORDER_CREATE_TOKEN = object()
_DOCUMENT_ONLY_STOCK_OVERRIDE_TOKEN = object()
class StockPicking(models.Model):
    _name = 'stock.picking'
    _inherit = ['stock.picking', 'approval.mixin']

    @api.depends('name', 'origin')
    def _compute_display_name(self):
        super()._compute_display_name()
        for picking in self:
            picking.display_name = picking.origin

    wave_split_parent_id = fields.Many2one(
        'stock.picking', string='Wave Split From', copy=False, readonly=True,
        index=True, ondelete='set null',
    )
    wave_split_ids = fields.One2many(
        'stock.picking', 'wave_split_parent_id', string='Wave Split Transfers',
        copy=False,
    )
    has_wave_splits = fields.Boolean(
        string='Has Wave Splits', compute='_compute_wave_split_status', store=True,
    )
    has_incomplete_wave_splits = fields.Boolean(
        string='Has Incomplete Wave Splits',
        compute='_compute_wave_split_status', store=True,
    )

    _STATE_SORT_ORDER = [
        'draft',
        'waiting',
        'confirmed',
        'assigned',
        'waiting_response',
        'return_shipment',
        'done',
        'cancel',
    ]

    def _order_to_sql(self, order, query, alias=None, reverse=False):
        sql = super()._order_to_sql(order, query, alias=alias, reverse=reverse)
        if order == self._order:
            alias = alias or self._table
            direction = SQL('DESC') if reverse else SQL('ASC')
            whens = SQL(' ').join(
                SQL("WHEN %s THEN %s", key, idx)
                for idx, key in enumerate(self._STATE_SORT_ORDER)
            )
            state_sort = SQL(
                "CASE COALESCE(%s, %s) %s ELSE %s END %s",
                SQL.identifier(alias, 'wms_state'),
                SQL.identifier(alias, 'state'),
                whens,
                len(self._STATE_SORT_ORDER),
                direction,
            )
            return SQL("%s, %s", state_sort, sql)
        return sql

    @api.model
    def name_search(self, name='', args=None, operator='ilike', limit=100):
        if not self.env.context.get('search_by_origin') or not name:
            return super().name_search(
                name=name, args=args, operator=operator, limit=limit,
            )

        domain = (args or []) + [('origin', operator, name)]
        pickings = self.search_fetch(domain, ['origin', 'name'], limit=limit)
        return [
            (picking.id, f"{picking.origin} ({picking.name})")
            for picking in pickings.sudo()
        ]

    @api.depends('state', 'wave_split_ids', 'wave_split_ids.state')
    def _compute_wave_split_status(self):
        for picking in self:
            picking.has_wave_splits = bool(picking.wave_split_ids)
            picking.has_incomplete_wave_splits = bool(picking.wave_split_ids) and any(
                split.state not in ('done', 'cancel')
                for split in (picking | picking.wave_split_ids)
            )

    @api.model
    def _get_operator_validation_workflow_context(self):
        """Allow trusted workflow and scan methods to carry internal writes.

        The identity token cannot be recreated from a client supplied context;
        this private helper is used by manufacturing workflow entry points.
        """
        if not self.env.user.has_group('tijari_wms_18.group_operator'):
            return {}
        elevated_groups = (
            'tijari_wms_18.group_warehouse_manager',
            'tijari_wms_18.group_warehouse_head',
            'tijari_wms_18.group_warehouse_admin',
            'tijari_wms_18.group_it_staff',
            'stock.group_stock_manager',
            'base.group_system',
        )
        if any(self.env.user.has_group(group) for group in elevated_groups):
            return {}
        return {
            '_tijari_operator_validation_write_token': _OPERATOR_VALIDATION_WRITE_TOKEN,
        }

    @api.model
    def get_view(self, view_id=None, view_type='form', **options):
        result = super().get_view(view_id=view_id, view_type=view_type, **options)
        restricted_list = self.env.ref(
            'tijari_wms_18.view_stock_picking_list_no_manual_create',
            raise_if_not_found=False,
        )
        if (
            view_type == 'list'
            and restricted_list
            and view_id == restricted_list.id
            and (
                self.env.user.has_group('stock.group_stock_manager')
                or self.env.user.has_group('base.group_system')
            )
        ):
            arch = etree.fromstring(result['arch'].encode())
            arch.set('create', 'true')
            result['arch'] = etree.tostring(arch, encoding='unicode')

        # Matrix read access applies to the picking document itself. Operators
        # may edit only the notebook pages granted to their role, except in the
        # dedicated Over-Receipt action, which allows document edits.
        elevated_groups = (
            'tijari_wms_18.group_warehouse_manager',
            'tijari_wms_18.group_warehouse_head',
            'tijari_wms_18.group_warehouse_admin',
            'tijari_wms_18.group_it_staff',
            'stock.group_stock_manager',
            'base.group_system',
        )
        is_limited_operator = (
            self.env.user.has_group('tijari_wms_18.group_operator')
            and not any(self.env.user.has_group(group) for group in elevated_groups)
        )
        # Creation on stock.picking and edits outside permitted notebook pages
        # stay restricted even when an action does not preserve its context.
        if view_type in ('list', 'form') and is_limited_operator:
            arch = etree.fromstring(result['arch'].encode())
            arch.set('create', 'false')
            if self.env.context.get('default_stock_lebih'):
                # The dedicated Over-Receipt action grants operators access
                # to edit these documents; other pickings retain the normal
                # operator restrictions below.
                arch.set('delete', 'false')
                arch.set('edit', 'true')
                result['arch'] = etree.tostring(arch, encoding='unicode')
                return result
            if view_type == 'list':
                arch.set('edit', 'false')
                arch.set('delete', 'false')
                for button in arch.xpath('.//header//button'):
                    button.set('invisible', '1')
                result['arch'] = etree.tostring(arch, encoding='unicode')
                return result

            writable_pages = {
                'page_picker', 'page_packer_operation', 'page_putaway',
                'detail_product', 'packed_items', 'note', 'Notes', 'extra',
                'extra_info', 'additional_info', 'page_notes',
            }
            writable_page_labels = {
                'Unpacked Item Details', 'Packed Item', 'Additional Info',
                'Additional Information', 'Notes',
            }
            for field_node in arch.xpath('.//field'):
                page = field_node.getparent()
                while page is not None and page.tag != 'page':
                    page = page.getparent()
                if page is None or (
                    page.get('name') not in writable_pages
                    and page.get('string') not in writable_page_labels
                ):
                    field_node.set('readonly', '1')
            for button in arch.xpath('.//header//button'):
                if button.get('name') == 'button_validate':
                    # Apply the picker-only Validate restriction only to
                    # Operation Receipts. Other operation screens retain
                    # their normal validation conditions.
                    invisible = button.get('invisible')
                    receipt_picker_restriction = (
                        "picking_type_name == 'Receipts' and not show_putaway_page"
                    )
                    button.set(
                        'invisible',
                        f"({invisible}) or ({receipt_picker_restriction})"
                        if invisible else receipt_picker_restriction,
                    )
                elif button.get('name') in {
                    'action_print_warehouse_receipt',
                    'action_print_warehouse_pick',
                    'action_print_warehouse_pack',
                    'action_print_warehouse_transfer',
                    'delivery_slip_pack',
                    'action_send_email_hasil_picking',
                    'action_send_email_hasil_pick',
                    'action_send_email_hasil_pack',
                    'action_send_email_hasil_transfer',
                }:
                    # Operators can print and email BA documents for each operation;
                    # retain each button's own state/type visibility.
                    continue
                else:
                    button.set('invisible', '1')
            result['arch'] = etree.tostring(arch, encoding='unicode')
        return result

    @api.model
    def default_get(self, fields_list):
        vals = super().default_get(fields_list)
        if (
            self.env.context.get('default_stock_lebih')
            and 'approval_type_id' in fields_list
            and not vals.get('approval_type_id')
        ):
            approval_type = self.env.ref(
                'tijari_wms_18.approval_type_over_receipt', raise_if_not_found=False,
            )
            if approval_type:
                vals['approval_type_id'] = approval_type.id
        if self.env.context.get('default_stock_lebih') and 'picking_type_id' in fields_list and not vals.get('picking_type_id'):
            # The Over-Receipt menu creates a normal inbound receipt.
            warehouse_id = (
                self.env.context.get('default_warehouse_id')
                or self.env.user.warehouse_id.id
            )
            domain = [
                ('code', '=', 'incoming'),
                ('name', '=', 'Receipts'),
                ('operation_category', '=', 'receive'),
                ('company_id', '=', self.env.company.id),
            ]
            PickingType = self.env['stock.picking.type']
            picking_type = PickingType.search(
                domain + ([('warehouse_id', '=', warehouse_id)] if warehouse_id else []),
                limit=1,
            )
            if not picking_type:
                picking_type = PickingType.search(domain, order='warehouse_id, id', limit=1)
            if picking_type:
                vals['picking_type_id'] = picking_type.id
        if (
            self.env.context.get('default_stock_lebih')
            and 'location_id' in fields_list
            and not vals.get('location_id')
            and not self.env.context.get('default_location_id')
        ):
            picking_type_id = (
                vals.get('picking_type_id')
                or self.env.context.get('default_picking_type_id')
            )
            picking_type = self.env['stock.picking.type'].browse(picking_type_id).exists()
            source_location = picking_type.default_location_src_id if picking_type else False
            if not source_location:
                source_location = self.env.ref(
                    'stock.stock_location_suppliers', raise_if_not_found=False,
                )
            if source_location:
                vals['location_id'] = source_location.id
        if self.env.context.get('default_stock_lebih') and 'location_dest_id' in fields_list and not self.env.context.get('default_location_dest_id'):
            warehouse_id = self.env.context.get('default_warehouse_id') or self.env.user.warehouse_id.id
            location_domain = [
                ('usage', '=', 'internal'),
                ('name', 'ilike', 'Finish Good'),
                ('company_id', 'in', [self.env.company.id, False]),
            ]
            if warehouse_id:
                location_domain.append(('warehouse_id', '=', warehouse_id))
            finish_goods = self.env['stock.location'].search(location_domain, order='id', limit=1)
            if finish_goods:
                vals['location_dest_id'] = finish_goods.id
        return vals

    @api.depends('picking_type_id', 'partner_id', 'stock_lebih')
    def _compute_location_id(self):
        super()._compute_location_id()
        for picking in self:
            if not picking.stock_lebih or picking.state in ('done', 'cancel'):
                continue
            warehouse_id = (
                picking.picking_type_id.warehouse_id.id
                or self.env.context.get('default_warehouse_id')
                or self.env.user.warehouse_id.id
            )
            domain = [
                ('usage', '=', 'internal'),
                ('name', 'ilike', 'Finish Good'),
                ('company_id', 'in', [picking.company_id.id, False]),
            ]
            if warehouse_id:
                domain.append(('warehouse_id', '=', warehouse_id))
            finish_goods = self.env['stock.location'].search(
                domain, order='id', limit=1,
            )
            if finish_goods:
                picking.location_dest_id = finish_goods

    stock_lebih = fields.Boolean(
        string='Stock Lebih',
        default=False,
        copy=False,
        index=True,
        help='Dokumen khusus untuk penerimaan SOTR dengan quantity berlebih.',
    )
    over_receipt_transaction_type = fields.Selection(
        [
            ('receipt_sotr', 'Receipt SOTR'),
            ('inventory_receive', 'Inventory Receive'),
        ],
        string='Tipe Transaksi Over-Receipt',
        copy=False,
        tracking=True,
    )
    picking_id = fields.Many2one(
        'stock.picking',
        string='Source Document',
        copy=False,
        check_company=True,
        domain="[('company_id', '=', company_id), ('picking_type_id.group_view', '=', 'receive')]",
    )

    @api.onchange('picking_id')
    def _onchange_over_receipt_source_document(self):
        for picking in self:
            if picking.stock_lebih:
                picking.origin = picking.picking_id.origin or False

    ref_sotr = fields.Char(
        string='Ref. No. Document',
        copy=False,
        tracking=True,
    )

    approval_type_id = fields.Many2one(
        'approval.type',
        string='Approval Type',
        domain="[('approval_model_id.model', '=', 'stock.picking')]",
    )

    # Memberi label unik untuk menghindari warning 'Same label: Type (Acumatica)'
    adt_receipt_nbr = fields.Char(string='Receipt Nbr (Acumatica)')
    adt_vendor_code = fields.Char(string='VendorID (Acumatica)')
    adt_partner_ref = fields.Char(string='Vendor Ref (Acumatica)')
    adt_branch_warehouse = fields.Char(string='Branch (Acumatica)')
    adt_actual_qty = fields.Float(string='Control Qty (Acumatica)')
    adt_is_hold = fields.Boolean(string='Hold (Acumatica)')
    adt_inventory_ref = fields.Char(string='Inventory Ref Nbr (Acumatica)')
    adt_acumatica_write_date = fields.Datetime(string='Last Modified (Acumatica)')
    adt_header_location_code = fields.Char(string='Header Location (Acumatica)')
    adt_post_period = fields.Char(string='Post Period (Acumatica)')
    adt_status = fields.Char(string='Status (Acumatica)')
    adt_total_qty = fields.Float(string='Qty Total (Acumatica)')

    adt_type = fields.Char(string='Tipe Transaksi')

    adt_external_ref = fields.Char(string='External Ref (Acumatica)')
    adt_warehouse_code = fields.Char(string='Warehouse (Acumatica)')
    adt_external_id = fields.Char(string='UUID Header Acumatica', index=True)
    adt_to_warehouse_code = fields.Char(string='To Warehouse (Acumatica)')
    adt_from_warehouse_code = fields.Char(string='From Warehouse (Acumatica)')
    adt_description = fields.Char(string='Description (Acumatica)')
    adt_order_type = fields.Char(string='Order Type (Acumatica)')
    adt_order_nbr = fields.Char(string='Order Nbr (Acumatica)')
    adt_change_item_ref_nbr = fields.Char(string='Change Item Ref. Nbr (Acumatica)')
    adt_is_document_only = fields.Boolean(string='Is Document Only', index=True, copy=False)
    is_document_only_outbound = fields.Boolean(
        string='Document Only Outbound',
        compute='_compute_is_document_only_outbound',
    )
    operation_category = fields.Selection(related='picking_type_id.operation_category', string='Operation Category', store=True, readonly=True)
    worklist_group_view = fields.Selection(
        related='picking_type_id.group_view',
        string='Worklist Group View',
        store=True,
        readonly=True,
        index=True,
    )
    adt_destination_location_address = fields.Char(string='Destination Address')
    qr_code_image = fields.Binary(string='Sign')

    adt_actual_amount = fields.Float(string='Control Amount (Acumatica)')
    adt_total_amount = fields.Float(string='Total Amount (Acumatica)')

    adt_receipt_type = fields.Char(string='Receipt Type (Acumatica)')
    adt_trans_type = fields.Char(string='Trans Type (Acumatica)')
    sync_state = fields.Selection([
        ('ready', 'Ready'),
        ('not_ready', 'Not Ready'),
    ], string='Sync State', default='ready', readonly=True, help='Data acumatica yg tidak sesuai dengan master yg ada di wms akan masuk ke state Not Ready, dan record tidak bisa di proses sampai data master nya sudah sinkron.')

    sync_message = fields.Char(string='Sync Message', readonly=True, help='Keterangan jika ada data acumatica yang tidak sesuai dengan master yang ada di wms.')
    adt_shipment_status = fields.Char(string='Shipment Status (Acumatica)')
    destination_location = fields.Char(string='to delete field')
    created_by = fields.Char(string='Created by')
    approved_by = fields.Char(string='Approved by')
    created_by_id = fields.Many2one("res.users", string='Created by')
    approved_by_id = fields.Many2one("res.users", string='Approved by')
    user_ids = fields.Many2many(
        comodel_name="res.users",
        relation="stock_picking_user_rel",
        column1="picking_id",
        column2="user_id",
        string="Responsible Users",
        domain=[("share", "=", False)],
        compute="_compute_user_ids",
        store=True,
    )


    pick_responsible_ids = fields.Many2many(
        comodel_name="res.users",
        relation="stock_picking_pick_responsible_rel",
        column1="picking_id",
        column2="user_id",
        string="Assigned Picker",
    )

    pack_responsible_ids = fields.Many2many(
        comodel_name="res.users",
        relation="stock_picking_pack_responsible_rel",
        column1="picking_id",
        column2="user_id",
        string="Assigned Packer",
    )

    do_responsible_ids = fields.Many2many(
        comodel_name="res.users",
        relation="stock_picking_do_responsible_rel",
        column1="picking_id",
        column2="user_id",
        string="Assigned Loader",
    )

    putaway_responsible_ids = fields.Many2many(
        comodel_name="res.users",
        relation="stock_picking_putaway_responsible_rel",
        column1="picking_id",
        column2="user_id",
        string="Assigned Putaway",
        domain=[("share", "=", False)],
    )

    show_picker_page = fields.Boolean(
        compute="_compute_show_picker_page",
    )

    show_packer_page = fields.Boolean(
        compute='_compute_show_packer_page',
    )

    show_delivery_page = fields.Boolean(
        compute='_compute_show_delivery_page',
    )

    show_putaway_page = fields.Boolean(
        compute="_compute_show_putaway_page",
    )

    can_edit_pack_responsible_ids = fields.Boolean(string='can edit')

    @api.depends("pick_responsible_ids")
    def _compute_show_picker_page(self):
        user = self.env.user
        is_warehouse_operator = user.has_group("tijari_wms_18.group_operator")
        for picking in self:
            picking.show_picker_page = (
                not is_warehouse_operator
                or user in picking.pick_responsible_ids
            )

    @api.depends('pack_responsible_ids')
    def _compute_show_packer_page(self):
        user = self.env.user
        is_warehouse_operator = user.has_group('tijari_wms_18.group_operator')
        for picking in self:
            picking.show_packer_page = (
                not is_warehouse_operator
                or user in picking.pack_responsible_ids
            )

    @api.depends('do_responsible_ids')
    def _compute_show_delivery_page(self):
        user = self.env.user
        is_warehouse_operator = user.has_group('tijari_wms_18.group_operator')
        for picking in self:
            picking.show_delivery_page = (
                not is_warehouse_operator
                or user in picking.do_responsible_ids
            )

    @api.depends("putaway_responsible_ids")
    def _compute_show_putaway_page(self):
        user = self.env.user
        is_warehouse_operator = user.has_group("tijari_wms_18.group_operator")
        for picking in self:
            picking.show_putaway_page = (
                not is_warehouse_operator
                or user in picking.putaway_responsible_ids
            )

    @api.model
    def _get_responsible_carry_over_fields(self):
        """Fields that describe "who is responsible" for this transfer.

            Kept in one place because they are carried forward to the
            next transfer(s) in the chain (e.g. Pick -> Pack -> Delivery Order).

            Putaway is intentionally excluded because it is assigned
            independently on the receiving/putaway process.
        """
        return [
            'pick_responsible_ids',
            'pack_responsible_ids',
            'do_responsible_ids',
            'user_ids',
        ]

    @api.model
    def _get_assignment_notification_fields(self):
        return (
            'pick_responsible_ids',
            'pack_responsible_ids',
            'do_responsible_ids',
            'putaway_responsible_ids',
        )

    @api.onchange('pick_responsible_ids')
    def _onchange_pick_responsible_ids(self):
        for picking in self:
            if 'Pick' not in (picking.picking_type_name or '') :
                continue

            old_picker_ids = set(picking._origin.pick_responsible_ids.ids)
            new_picker_ids = set(picking.pick_responsible_ids.ids)
            packer_ids = set(picking.pack_responsible_ids.ids)

            # Picker ditambah → Packer ikut tambah
            packer_ids.update(new_picker_ids - old_picker_ids)

            # Picker dihapus → Packer ikut hapus
            packer_ids.difference_update(old_picker_ids - new_picker_ids)

            picking.pack_responsible_ids = [(6, 0, list(packer_ids))]

    @api.depends(
        "pick_responsible_ids",
        "pack_responsible_ids",
        "do_responsible_ids",
        "putaway_responsible_ids",
    )
    def _compute_user_ids(self):
        for picking in self:
            picking.user_ids = (
                picking.pick_responsible_ids
                | picking.pack_responsible_ids
                | picking.do_responsible_ids
                | picking.putaway_responsible_ids
            )

    all_moves_picked = fields.Boolean(
        compute='_compute_all_moves_picked',
    )
    allowed_putaway_product_ids = fields.Many2many(
        'product.product',
        compute='_compute_allowed_putaway_product_ids',
    )
    scan_product_button = fields.Boolean(string='Scan Product')
    scan_product_by_lot_button = fields.Boolean(
        string='Scan Product By Lot',
        compute='_compute_scan_product_by_lot_button',
    )
    putaway_product_id = fields.Many2one(
        'product.product', string="Product Name")
    putaway_scan_code = fields.Char(
        string="Scan Handheld",
        help="Bisa diisi dari scanner handheld atau diketik manual.",
    )
    allowed_putaway_lot_ids = fields.Many2many(
        'stock.lot',
        compute='_compute_allowed_putaway_lot_ids',
    )
    putaway_lot_id = fields.Many2one(
        comodel_name="stock.lot",
        string="LOT Number",
        readonly=False,
        domain="[('id', 'in', allowed_putaway_lot_ids)]",
    )
    putaway_lot_code = fields.Char(string="LOT Number", readonly=True)
    putaway_move_line_ids = fields.Many2many(
        comodel_name="stock.move.line",
        string="Stock Move Lines",
        compute='_compute_putaway_values',
        readonly=False,
    )
    putaway_move_ids = fields.Many2many(
        comodel_name="stock.move",
        string="Putaway Stock Moves",
        compute='_compute_putaway_move_ids',
    )
    putaway_progress_status = fields.Selection(
        [
            ('finished', 'Finished'),
            ('unfinished', 'Unfinished'),
        ],
        string='Status',
        compute='_compute_putaway_progress_status',
    )
    putaway_qty_finish = fields.Float(
        string='Quantity Dipenuhi',
        compute='_compute_putaway_qty_finish',
    )
    allowed_picker_product_ids = fields.Many2many(
        'product.product',
        compute='_compute_allowed_picker_product_ids',
    )
    scan_picker_product_button = fields.Boolean(string='Scan Product')
    scan_picker_product_by_lot_button = fields.Boolean(
        string='Scan Product By Lot',
        compute='_compute_scan_product_by_lot_button',
    )
    picker_product_id = fields.Many2one(
        'product.product',
        string="Product Name",
    )
    picker_scan_code = fields.Char(
        string="Scan Handheld",
        help="Bisa diisi dari scanner handheld atau diketik manual.",
    )
    allowed_picker_lot_ids = fields.Many2many(
        'stock.lot',
        compute='_compute_allowed_picker_lot_ids',
    )
    picker_lot_id = fields.Many2one(
        'stock.lot',
        string="LOT Number",
        domain="[('id', 'in', allowed_picker_lot_ids)]",
        readonly=False,
    )
    picker_progress_status = fields.Selection(
        [
            ('finished', 'Finished'),
            ('unfinished', 'Unfinished'),
        ],
        string='Status',
        compute='_compute_picker_progress_status',
    )
    picker_qty_finish = fields.Float(
        string='Quantity Dipenuhi',
        compute='_compute_picker_qty_finish',
    )
    picker_move_ids = fields.Many2many(
        comodel_name="stock.move",
        string="Stock Moves",
        compute='_compute_picker_values',
        readonly=True,
    )

    filtered_move_ids = fields.One2many(
        comodel_name="stock.move",
        inverse_name="picking_id",
        string="Filtered Stock Moves",
        compute='_compute_filtered_move_ids',
    )

    allowed_unpacked_product_ids = fields.Many2many(
        comodel_name="product.product",
        compute="_compute_allowed_unpacked_product_ids",
    )
    allowed_unpacked_lot_ids = fields.Many2many(
        comodel_name="stock.lot",
        compute="_compute_allowed_unpacked_lot_ids",
    )
    unpacked_product_id = fields.Many2one(
        comodel_name="product.product",
        string="Filter Product",
        domain="[('id', 'in', allowed_unpacked_product_ids)]",
    )
    unpacked_lot_id = fields.Many2one(
        comodel_name="stock.lot",
        string="Filter Lot",
        domain="[('id', 'in', allowed_unpacked_lot_ids)]",
    )
    unpacked_lot_code = fields.Char(string="Filter Lot Code")
    unpacked_scan_code = fields.Char(string="Scan Handheld")
    filtered_unpacked_move_ids = fields.One2many(
        comodel_name="stock.move",
        inverse_name="picking_id",
        string="Filtered Unpacked Moves",
        compute="_compute_filtered_unpacked_move_ids",
    )

    filtered_picker_move_ids = fields.Many2many(
        comodel_name="stock.move",
        string="Ordered Picker Moves",
        compute='_compute_filtered_picker_move_ids',
    )

    def _compute_scan_product_by_lot_button(self):
        for picking in self:
            picking.scan_product_by_lot_button = True
            picking.scan_picker_product_by_lot_button = True

    available_package_ids = fields.Many2many(
        "stock.quant.package",
        compute="_compute_available_package_ids",
        string="Available Packages",
    )

    scanned_package_id = fields.Many2one(
        "stock.quant.package",
        string="Package Number",
    )

    package_scan_code = fields.Char(
        string="Scan Handheld",
        help="Masukkan kode package dari scanner handheld atau ketik manual.",
        store=False,
    )

    filtered_package_level_id = fields.Many2one(
        'stock.package_level',
        string='Filtered Package Level',
        readonly=True
    )

    @api.onchange('scanned_package_id')
    def _onchange_scanned_package_id(self):
        for picking in self:
            picking.filtered_package_level_id = False

            if not picking.scanned_package_id:
                continue

            package_level = picking.package_level_ids.filtered(
                lambda p: p.package_id == picking.scanned_package_id
            )[:1]

            if package_level:
                picking.filtered_package_level_id = package_level

    @api.onchange('package_scan_code')
    def _onchange_package_scan_code(self):
        scan_records = self.with_context(
            **self._get_operator_validation_workflow_context(),
        )
        for picking in scan_records:
            if not picking.package_scan_code:
                continue
            values = picking._get_scanned_package_values(picking.package_scan_code)
            picking.update(values['values'])
            picking.package_scan_code = False

    scan_package_button = fields.Boolean(string="Scan Package")

    filtered_package_level_ids = fields.One2many(
        "stock.package_level",
        compute="_compute_filtered_package_level_ids",
    )

    def _sync_adt_quantities_from_moves(self):
        for picking in self:
            picking.with_context(
                _tijari_operator_validation_write_token=_OPERATOR_VALIDATION_WRITE_TOKEN,
            ).update({
                'adt_total_qty': sum(picking.move_ids.mapped('product_uom_qty'))
            })

    def action_reset_scan_filters(self):
        """Clear scan inputs and selectors that filter picking operation lines."""
        self.write({
            'putaway_scan_code': False,
            'putaway_product_id': False,
            'putaway_lot_id': False,
            'putaway_lot_code': False,
            'picker_scan_code': False,
            'picker_product_id': False,
            'picker_lot_id': False,
            'unpacked_scan_code': False,
            'unpacked_product_id': False,
            'unpacked_lot_id': False,
            'unpacked_lot_code': False,
            'package_scan_code': False,
            'scanned_package_id': False,
            'filtered_package_level_id': False,
        })

    @api.depends("package_level_ids")
    def _compute_available_package_ids(self):
        for picking in self:
            picking.available_package_ids = (
                picking.package_level_ids.mapped("package_id")
            )

    @api.depends(
        "package_level_ids",
        "package_level_ids.status",
        "scanned_package_id",
    )
    def _compute_filtered_package_level_ids(self):

        for picking in self:

            if not picking.scanned_package_id:

                picking.filtered_package_level_ids = (
                    picking.package_level_ids.sorted(
                        key=lambda package_level: (
                            package_level.status == "finished",
                            package_level.id,
                        )
                    )
                )

            else:

                picking.filtered_package_level_ids = (
                    picking.package_level_ids.filtered(
                        lambda p:
                        p.package_id
                        == picking.scanned_package_id
                    ).sorted(
                        key=lambda package_level: (
                            package_level.status == "finished",
                            package_level.id,
                        )
                    )
                )

    def write(self, vals):
        changed_assignment_fields = [
            field_name for field_name in self._get_assignment_notification_fields()
            if field_name in vals and not self.env.context.get(
                'skip_assignment_chat_notification'
            )
        ]
        assignment_fields = (
            list(self._get_assignment_notification_fields())
            if changed_assignment_fields else []
        )
        old_assignment_user_ids = {
            picking.id: {
                field_name: set(picking[field_name].ids)
                for field_name in assignment_fields
            }
            for picking in self
        }
        is_operator_validation_write = (
            self.env.context.get('_tijari_operator_validation_write_token')
            is _OPERATOR_VALIDATION_WRITE_TOKEN
        )
        if (
            not self.env.su
            and not is_operator_validation_write
            and self.env.user.has_group('tijari_wms_18.group_operator')
            and not any(self.env.user.has_group(group) for group in (
                'tijari_wms_18.group_warehouse_manager',
                'tijari_wms_18.group_warehouse_head',
                'tijari_wms_18.group_warehouse_admin',
                'tijari_wms_18.group_it_staff',
                'stock.group_stock_manager',
                'base.group_system',
            ))
        ):
            protected_pickings = self.filtered(
                lambda picking: (
                    not picking.internal_transfer_order_id
                    and not picking.stock_lebih
                )
            )
            # allowed_operator_fields = {
            #     'note', 'desc_note', 'note_ba', 'carrier_id',
            #     'carrier_tracking_ref', 'weight', 'shipping_weight',
            #     'move_type', 'sale_id', 'batch_id', 'user_ids',
            #     'pick_responsible_ids', 'pack_responsible_ids',
            #     'do_responsible_ids', 'putaway_responsible_ids',
            #     'picker_scan_code', 'picker_product_id', 'picker_lot_id',
            #     'putaway_scan_code', 'putaway_product_id', 'putaway_lot_id', 'putaway_lot_code',
            #     'putaway_move_line_ids',
            #     'unpacked_scan_code', 'unpacked_product_id', 'unpacked_lot_id',
            #     'unpacked_lot_code', 'package_scan_code', 'scanned_package_id',
            #     'filtered_package_level_id', 'filtered_move_ids', 'filtered_package_level_ids'
            # }
            # blocked_operator_fields = set(vals) - allowed_operator_fields
            # if protected_pickings and blocked_operator_fields:
            #     _logger.warning(
            #         "Warehouse Operator picking write blocked: uid=%s picking_ids=%s fields=%s",
            #         self.env.uid,
            #         protected_pickings.ids,
            #         sorted(blocked_operator_fields),
            #     )
            #     raise AccessError(_(
            #         'Warehouse Operator hanya dapat mengubah field pada notebook '
            #         'yang diizinkan; field dokumen lainnya hanya dapat dibaca.'
            #     ))

        result = super().write(vals)
        if 'picking_id' in vals:
            source_picking = self.env['stock.picking'].browse(
                vals.get('picking_id')
            ).exists()
            source_origin = source_picking.origin or False
            over_receipts = self.filtered('stock_lebih')
            to_sync = over_receipts.filtered(
                lambda picking: picking.origin != source_origin
            )
            if to_sync:
                to_sync.write({'origin': source_origin})
        if (
            not self.env.context.get('skip_user_ids_sync')
            and 'user_id' in vals
            and 'user_ids' not in vals
        ):
            self._sync_user_ids_from_user_id()

        if self._get_responsible_carry_over_fields_set() & set(vals):
            self._propagate_responsible_to_next_transfers()
        if 'adt_is_document_only' not in vals and ({'origin', 'adt_type'} & set(vals)):
            self._set_acumatica_document_only_flag()
        if not self.env.context.get('skip_document_only_picking_type_sync') and (
            {'adt_is_document_only', 'picking_type_id', 'origin', 'adt_type'} & set(vals)
        ):
            self._set_document_only_picking_type()
        if assignment_fields:
            notifier = self.env['wms.assignment.notification.mixin']
            documents_by_user = notifier._group_new_responsible_users(
                self, assignment_fields, old_assignment_user_ids,
            )
            notifier._send_assignment_chat_notifications(documents_by_user)
        return result

    def unlink(self):
        if (
            not self.env.su
            and self.env.user.has_group('tijari_wms_18.group_operator')
            and not any(self.env.user.has_group(group) for group in (
                'tijari_wms_18.group_warehouse_manager',
                'tijari_wms_18.group_warehouse_head',
                'tijari_wms_18.group_warehouse_admin',
                'tijari_wms_18.group_it_staff',
                'stock.group_stock_manager',
                'base.group_system',
            ))
            and self.filtered(lambda picking: not picking.internal_transfer_order_id)
        ):
            raise AccessError(_('Warehouse Operator tidak dapat menghapus dokumen picking.'))
        return super().unlink()

    def _sync_user_ids_from_user_id(self):
        for picking in self.filtered(lambda record: record.user_id and record.user_id not in record.user_ids):
            picking.with_context(skip_user_ids_sync=True).write({
                'user_ids': [(4, picking.user_id.id)],
            })

    @api.model
    def _get_responsible_carry_over_fields_set(self):
        return set(self._get_responsible_carry_over_fields())

    def _propagate_responsible_to_next_transfers(self):
        """Carry pick/pack/do responsible + user_ids forward onto the next
        transfer(s) already created in the chain (e.g. Pick -> Pack -> DO),
        so users don't have to re-enter them there.

        Only fills fields that are still empty on the target picking - it
        never overwrites values a user (or an earlier propagation) already
        set on the downstream transfer.
        """
        fields_to_copy = self._get_responsible_carry_over_fields()
        for picking in self:
            next_transfers = picking._get_next_transfers()
            if not next_transfers:
                continue
            for target in next_transfers:
                vals = {}
                for field_name in fields_to_copy:
                    source_ids = picking[field_name].ids
                    if not source_ids or target[field_name]:
                        continue
                    vals[field_name] = [(6, 0, source_ids)]
                if vals:
                    target.with_context(
                        tijari_responsible_sync=True,
                        skip_assignment_chat_notification=True,
                    ).write(vals)

    def action_detailed_operations(self):
        action = super().action_detailed_operations()
        action.setdefault('context', {})
        action['context']['picking_type_name'] = self.picking_type_name
        return action

    @staticmethod
    def _document_only_value(value):
        if isinstance(value, bool):
            return value
        if value in (False, None, ''):
            return False
        return str(value).strip().lower() in ('true', '1', 'yes', 'y', 'document only')

    def _set_acumatica_document_only_flag(self):
        staging_specs = [
            ('acumatica.receipt.line', 'receipt_nbr', 'document_only'),
            ('acumatica.transfer.line', 'reference_nbr', 'document_only'),
            ('acumatica.receipt.change.item.line', 'reference_nbr', 'document_only'),
            ('acumatica.inventory.recieved.line', 'reference_nbr', 'document_only'),
            ('acumatica.shipment.line', 'shipment_nbr', 'document_only'),
            ('acumatica.shipment.gi.staging', 'adt_ShipmentNbr', 'adt_DocumentOnly'),
            ('acumatica.issue.line', 'reference_nbr', 'document_only'),
            ('acumatica.inventory.issue.line', 'reference_nbr', 'document_only'),
            ('acumatica.issue.po.return.line', 'reference_nbr', 'document_only'),
            ('acumatica.transfer.shipment.line', 'shipment_nbr', 'document_only'),
            ('acumatica.transfer.one.step.line', 'reference_nbr', 'document_only'),
            ('acumatica.transfer.two.step.line', 'reference_nbr', 'document_only'),
            ('acumatica.direct.transfer.staging', 'adt_ReferenceNbr', 'adt_DocumentOnly'),
            ('acumatica.vendor.return.direct.transfer.staging', 'adt_ReferenceNbr', 'adt_DocumentOnly'),
            ('acumatica.receipt.external.line', 'reference_nbr', 'document_only'),
            ('acumatica.toko.pegang.do.line', 'reference_nbr', 'document_only'),
        ]
        candidates = self.filtered(
            lambda picking: not picking.adt_is_document_only and picking.origin
        )
        document_only_origins = set()
        origins = list(set(candidates.mapped('origin')))
        if origins:
            # The old implementation issued one ORM search for every staging
            # model and every picking.  These are fixed internal model/field
            # names, so one UNION query preserves the same existence check
            # while avoiding a long chain of network round trips to AlloyDB.
            union_parts = []
            params = []
            accepted_values = ['true', '1', 'yes', 'y', 'document only']
            for model_name, reference_field, document_field in staging_specs:
                if model_name not in self.env.registry.models:
                    continue
                Model = self.env[model_name].sudo()
                if reference_field not in Model._fields or document_field not in Model._fields:
                    continue
                table = Model._table
                reference_column = Model._fields[reference_field].name
                document_column = Model._fields[document_field].name
                identifiers = (table, reference_column, document_column)
                if not all(re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', value) for value in identifiers):
                    continue
                union_parts.append(
                    f'SELECT "{reference_column}"::text AS origin '
                    f'FROM "{table}" '
                    f'WHERE "{reference_column}" = ANY(%s) '
                    f'AND lower(trim("{document_column}"::text)) = ANY(%s)'
                )
                params.extend([origins, accepted_values])
            if union_parts:
                self.env.cr.execute(' UNION ALL '.join(union_parts), params)
                document_only_origins = {row[0] for row in self.env.cr.fetchall()}

        to_mark = candidates.filtered(
            lambda picking: picking.origin in document_only_origins
        )
        if to_mark:
            to_mark.sudo().with_context(skip_document_only_sync=True).write({
                'adt_is_document_only': True,
            })
        self._set_document_only_picking_type()

    def _get_document_only_operation(self):
        self.ensure_one()
        picking_type_code = self.picking_type_id.code
        if picking_type_code == 'incoming':
            return 'direct_receipt'
        if picking_type_code == 'outgoing':
            return 'direct_delivery_order'

        adt_type = (self.adt_type or '').strip().lower()
        if 'po return' in adt_type:
            return 'direct_delivery_order'
        if any(token in adt_type for token in ('receipt', 'transfer in', 'return')):
            return 'direct_receipt'
        if any(token in adt_type for token in ('issue', 'shipment', 'delivery', 'transfer out')):
            return 'direct_delivery_order'
        return False

    def _set_document_only_picking_type(self):
        PickingType = self.env['stock.picking.type'].sudo()
        for picking in self:
            if not picking.adt_is_document_only:
                continue
            if not picking.picking_type_id.is_document_only_api:
                operation = picking._get_document_only_operation()
                if operation:
                    warehouse = (
                        picking.picking_type_id.warehouse_id
                        or picking.location_dest_id.warehouse_id
                        or picking.location_id.warehouse_id
                    )
                    document_only_type = PickingType.resolve_document_only_picking_type(
                        target_operation_type=operation,
                        document_only=True,
                        warehouse_code=warehouse.code if warehouse else False,
                    )
                    if document_only_type and document_only_type != picking.picking_type_id:
                        picking.with_context(
                            skip_document_only_picking_type_sync=True,
                            skip_document_only_sync=True,
                        ).sudo().write({
                            'picking_type_id': document_only_type.id,
                        })
            picking._adt_preserve_document_only_destination()

    def _adt_get_document_only_destination(self):
        self.ensure_one()
        Location = self.env['stock.location'].sudo()
        warehouse = (
            self.picking_type_id.warehouse_id
            or self.location_id.warehouse_id
            or self.location_dest_id.warehouse_id
        )
        domain = [
            ('name', '=', 'Document Only'),
            ('is_document_only', '=', True),
            ('usage', '=', 'internal'),
        ]
        if warehouse:
            domain.append(('warehouse_id', '=', warehouse.id))
            location = Location.search(domain, order='id', limit=1)
        else:
            domain.extend([
                ('company_id', 'in', [self.company_id.id, False]),
            ])
            locations = Location.search(domain, order='id', limit=2)
            if len(locations) > 1:
                raise UserError(_(
                    'Picking %s tidak terhubung ke warehouse dan memiliki lebih '
                    'dari satu lokasi Document Only. Hubungkan operation type '
                    'ke warehouse agar lokasi tujuan dapat ditentukan.'
                ) % self.display_name)
            location = locations[:1]

        if not location:
            warehouse_name = warehouse.display_name if warehouse else self.company_id.display_name
            raise UserError(_(
                'Lokasi tujuan Document Only dengan flag is_document_only '
                'tidak ditemukan untuk %s.'
            ) % (warehouse_name or self.display_name))
        return location

    def _adt_get_document_only_virtual_location(self, warehouse):
        self.ensure_one()
        virtual_root = self.env.ref(
            'stock.stock_location_locations_virtual', raise_if_not_found=False
        )
        if not virtual_root:
            virtual_root = self.env['stock.location'].sudo().search([
                ('name', '=', 'Virtual Locations'),
                ('usage', '=', 'view'),
                ('company_id', 'in', [self.company_id.id, False]),
            ], limit=1)
        if not virtual_root:
            raise UserError(_('Root lokasi "Virtual Locations" tidak ditemukan.'))

        # Reuse an already-mapped virtual location when present. Acumatica's
        # building virtual locations are children of this root and named by
        # warehouse code (for example Virtual Locations/WH33).
        candidates = self.env['stock.location'].sudo().search([
            ('location_id', '=', virtual_root.id),
            ('usage', 'in', ('inventory', 'transit')),
            ('company_id', 'in', [self.company_id.id, False]),
        ])
        if warehouse:
            warehouse_code = (warehouse.code or '').strip().upper()
            virtual_location = candidates.filtered(
                lambda location: location.name.strip().upper()
                == warehouse_code
            )[:1]
            if virtual_location:
                return virtual_location

        # Some imported documents already carry their mapped virtual endpoint.
        current_locations = self.location_id | self.location_dest_id
        return current_locations.filtered(
            lambda location: location.location_id == virtual_root
            and location.usage in ('inventory', 'transit')
        )[:1]

    def _adt_get_document_only_flow_locations(self, document_only_location):
        self.ensure_one()
        order = self.internal_transfer_order_id
        if order and order.transaction_type == 'intra_warehouse':
            # Intra-warehouse Document Only transfers remain entirely inside
            # the warehouse's Document Only stock location.
            return document_only_location, document_only_location

        is_outbound = self._is_document_only_outbound()
        warehouse = document_only_location.warehouse_id or self.picking_type_id.warehouse_id
        if order:
            if is_outbound:
                warehouse = (
                    order._get_destination_warehouse()
                    or order._get_source_warehouse()
                    or warehouse
                )
            else:
                warehouse = (
                    order._get_source_warehouse()
                    or order._get_destination_warehouse()
                    or warehouse
                )
        virtual_location = self._adt_get_document_only_virtual_location(warehouse)
        if not virtual_location:
            warehouse_name = warehouse.display_name if warehouse else self.display_name
            raise UserError(_(
                'Lokasi virtual untuk %s tidak ditemukan di bawah Virtual Locations.'
            ) % warehouse_name)

        if is_outbound:
            return document_only_location, virtual_location
        return virtual_location, document_only_location

    def _adt_preserve_document_only_destination(self):
        for picking in self:
            if not picking.adt_is_document_only:
                continue
            document_only_location = picking._adt_get_document_only_destination()
            source_location, destination_location = (
                picking._adt_get_document_only_flow_locations(document_only_location)
            )
            picking.with_context(
                skip_document_only_sync=True,
                skip_document_only_picking_type_sync=True,
            ).sudo().write({
                'location_id': source_location.id,
                'location_dest_id': destination_location.id,
                'adt_dest_location_id': destination_location.id,
            })
            picking.move_ids.sudo().with_context(
                skip_document_only_sync=True,
            ).write({
                'location_id': source_location.id,
                'location_dest_id': destination_location.id,
                'adt_dest_location_id': destination_location.id,
            })
            picking.move_line_ids.sudo().write({
                'location_id': source_location.id,
                'location_dest_id': destination_location.id,
            })

    def _is_document_only_outbound(self):
        self.ensure_one()
        adt_type = (self.adt_type or '').strip().lower()
        return (
            self.picking_type_id.code == 'outgoing'
            or any(token in adt_type for token in (
                'issue', 'shipment', 'delivery', 'transfer out',
            ))
        )

    def _is_document_only_stock_flow(self):
        self.ensure_one()
        return bool(
            self.adt_is_document_only
            or (
                self._is_document_only_outbound()
                and self.location_id.is_document_only
            )
        )

    @api.depends(
        'adt_is_document_only',
        'picking_type_id.code',
        'adt_type',
        'location_id.is_document_only',
    )
    def _compute_is_document_only_outbound(self):
        for picking in self:
            picking.is_document_only_outbound = (
                picking._is_document_only_stock_flow()
                and picking._is_document_only_outbound()
            )

    def _get_document_only_outbound_stock_shortages(self):
        self.ensure_one()
        if not self._is_document_only_stock_flow() or not self._is_document_only_outbound():
            return []

        source_location = (
            self.location_id
            if self.location_id.is_document_only
            else self._adt_get_document_only_destination()
        )
        Quant = self.env['stock.quant'].sudo()
        moves = self.move_ids.filtered(lambda move: move.state not in ('done', 'cancel'))
        shortages = []
        for product in moves.mapped('product_id'):
            product_moves = moves.filtered(lambda move: move.product_id == product)
            required = sum(product_moves.mapped('product_qty'))
            available = Quant._get_available_quantity(
                product,
                source_location,
                strict=False,
            )
            # Quant availability excludes this picking's own reservations.
            # Count only unpicked reservation lines; automatic validation can
            # prefill picked quantities, which are not proof that stock exists.
            for line in product_moves.mapped('move_line_ids').filtered(
                lambda item: not item.picked and item.location_id == source_location
            ):
                available += line.product_uom_id._compute_quantity(
                    line.quantity,
                    product.uom_id,
                )
            missing = required - available
            if float_compare(missing, 0.0, precision_rounding=product.uom_id.rounding) > 0:
                shortages.append({
                    'product': product,
                    'required': required,
                    'available': available,
                    'missing': float_round(
                        missing,
                        precision_rounding=product.uom_id.rounding,
                    ),
                    'uom': product.uom_id,
                })
        return shortages

    def _format_document_only_shortages(self, shortages, html=False):
        self.ensure_one()
        lines = []
        for shortage in shortages:
            product_name = shortage['product'].display_name
            uom_name = shortage['uom'].display_name
            missing = format(shortage['missing'], '.2f')
            if html:
                lines.append(
                    '<li>%s — kurang %s %s (perlu %s, tersedia %s)</li>' % (
                        escape(product_name),
                        missing,
                        escape(uom_name),
                        format(shortage['required'], '.2f'),
                        format(shortage['available'], '.2f'),
                    )
                )
            else:
                lines.append(
                    '• %s — kurang %s %s (perlu %s, tersedia %s)' % (
                        product_name,
                        missing,
                        uom_name,
                        format(shortage['required'], '.2f'),
                        format(shortage['available'], '.2f'),
                    )
                )
        return '<ul>%s</ul>' % ''.join(lines) if html else '\n'.join(lines)

    def _check_document_only_outbound_stock(self):
        self.ensure_one()
        shortages = self._get_document_only_outbound_stock_shortages()
        if (
            shortages
            and self.env.context.get('_document_only_stock_override_token')
            is not _DOCUMENT_ONLY_STOCK_OVERRIDE_TOKEN
        ):
            raise UserError(_(
                'Stok Document Only tidak cukup untuk outbound %s:\n%s'
            ) % (
                self.name,
                self._format_document_only_shortages(shortages),
            ))
        return True

    def action_document_only_manual_validate(self):
        self.ensure_one()
        if not self._is_document_only_stock_flow():
            raise UserError(_('Tombol ini hanya untuk dokumen Document Only.'))
        if self.state in ('done', 'cancel'):
            raise UserError(_('Dokumen yang sudah selesai atau dibatalkan tidak dapat divalidasi ulang.'))
        if not self.move_ids:
            raise UserError(_('Dokumen %s tidak memiliki baris produk.') % self.name)

        shortages = self._get_document_only_outbound_stock_shortages()
        if not shortages:
            self.action_validate_document_only_import()
            self._adt_continue_document_only_internal_transfer()
            return {'type': 'ir.actions.client', 'tag': 'reload'}

        wizard = self.env['document.only.validation.wizard'].create({
            'picking_id': self.id,
            'shortages_html': self._format_document_only_shortages(shortages, html=True),
        })
        return {
            'type': 'ir.actions.act_window',
            'name': _('Validasi Document Only'),
            'res_model': 'document.only.validation.wizard',
            'res_id': wizard.id,
            'view_mode': 'form',
            'target': 'new',
        }

    def _adt_continue_document_only_internal_transfer(self):
        """Auto-validate the paired receipt for a manually validated 1-Step."""
        for picking in self:
            order = picking.internal_transfer_order_id
            if not (
                order
                and picking.adt_is_document_only
                and picking.internal_transfer_leg == 'delivery'
                and picking.state == 'done'
                and picking._adt_is_one_step_internal_transfer()
            ):
                continue
            pending_receipts = order._get_related_pickings().filtered(
                lambda receipt: (
                    receipt.internal_transfer_leg == 'receipt'
                    and receipt.state not in ('done', 'cancel')
                )
            )
            if not pending_receipts:
                # Another automatic path already completed (or cancelled)
                # this leg; do not run the 1-Step receipt a second time.
                continue
            order._auto_validate_pickings_by_leg(('receipt',))
        return True

    def _adt_is_one_step_internal_transfer(self):
        self.ensure_one()
        order = self.internal_transfer_order_id
        if not order:
            return False
        labels = [
            order.adt_transaction_type,
            order.adt_order_type,
            self.adt_type,
            *order.move_ids.mapped('adt_type'),
        ]
        normalized_labels = [
            (label or '').strip().lower().replace('_', ' ')
            for label in labels
        ]
        return any(
            label in ('1-step', '1 step', 'transfer one step')
            or 'transfer one step' in label
            for label in normalized_labels
        )


    wms_state = fields.Selection(
        selection=[
            ('draft', 'Draft'),
            ('waiting', 'Waiting Another Operation'),
            ('confirmed', 'Waiting'),
            ('assigned', 'Ready'),
            ('waiting_response', 'Waiting For Shipment'),
            ('return_shipment', 'Returned Shipment'),
            ('done', 'Done'),
            ('cancel', 'Cancelled'),
        ],
        string="WMS State",
        compute="_compute_wms_state",
        store=True,
        copy=False,
        tracking=True,
    )
    wms_state_over_receipt = fields.Selection(
        selection=[
            ('draft', 'Draft'),
            ('waiting', 'Waiting Another Operation'),
            ('confirmed', 'Waiting'),
            ('assigned', 'Ready'),
            ('waiting_response', 'Waiting For Approval'),
            ('return_shipment', 'Returned Shipment'),
            ('done', 'Done'),
            ('cancel', 'Cancelled'),
        ],
        string='Over-Receipt State',
        compute='_compute_wms_state_over_receipt',
    )

    shipment_information = fields.Selection([
        ('partial', 'Partial Shipment'),
        ('full_shipment', 'Full Shipment'),
    ], string='Informasi TMS', help='Status shipment yang akan dikirimkan dari TMS.')

    status_ba = fields.Selection([
        ('conform', 'Confirmed'),
        ('discrepancy', 'Discrepancy'),],
    string='Status BA',
    )

    transaction_type = fields.Selection([
        ('inbound', 'Inbound'),
        ('outbound', 'Outbound'),
        ('internal', 'Internal'),
    ], string='Type transaksi', readonly=True)

    def _get_putaway_base_move_lines(self):
        self.ensure_one()

        return self.move_line_ids.filtered(
                lambda line: (
                    line.quantity > 0
                    and (line.lot_id or line.lot_name)
                    and (
                        line.picking_type_name not in ('Receipts', 'Receipt Internal')
                        or line.picker_status == 'finished'
                    )
                )
            )

    def _get_putaway_moves(self):
        self.ensure_one()

        moves = self.move_ids_without_package.filtered(
            lambda move: move.state != 'cancel' and move.product_id
        )
        if self.putaway_product_id:
            moves = moves.filtered(
                lambda move: move.product_id == self.putaway_product_id
            )
        if self.putaway_lot_id or self.putaway_lot_code:
            lot_code = self.putaway_lot_code or self.putaway_lot_id.name
            moves = moves.filtered(
                lambda move: any(
                    (self.putaway_lot_id and line.lot_id == self.putaway_lot_id)
                    or (lot_code and line.lot_name == lot_code)
                    or (lot_code and line.lot_id.name == lot_code)
                    for line in move.move_line_ids
                )
            )
        return moves.sorted(
            key=lambda move: (move.putaway_sequence, move._origin.id or 0)
        )

    def _get_putaway_move_lines(self):
        self.ensure_one()

        move_lines = self._get_putaway_base_move_lines()
        if self.putaway_product_id:
            move_lines = move_lines.filtered(
                lambda line: line.product_id == self.putaway_product_id and line.quantity > 0
            )
        if self.putaway_lot_id or self.putaway_lot_code:
            lot_code = self.putaway_lot_code or self.putaway_lot_id.name
            move_lines = move_lines.filtered(
                lambda line: (
                    (self.putaway_lot_id and line.lot_id == self.putaway_lot_id)
                    or (lot_code and line.lot_name == lot_code)
                    or (lot_code and line.lot_id.name == lot_code)
                )
            )

        return move_lines.sorted(
            key=lambda line: (
                line.putaway_status != 'unfinished',
                line._origin.id or 0,
            )
        )

    def _get_putaway_move_lines_for_product(self, product):
        self.ensure_one()

        move_lines = self._get_putaway_base_move_lines()
        if product:
            move_lines = move_lines.filtered(
                lambda line: line.product_id == product and line.quantity > 0
            )
        return move_lines.sorted(
            key=lambda line: (
                line.putaway_status != 'unfinished',
                line._origin.id or 0,
            )
        )

    def _get_putaway_lots(self):
        self.ensure_one()

        move_lines = self._get_putaway_base_move_lines()
        if self.putaway_product_id:
            move_lines = move_lines.filtered(
                lambda line: line.product_id == self.putaway_product_id
            )
        return move_lines.lot_id

    def _get_picker_base_moves(self):
        self.ensure_one()

        return self.move_ids_without_package.filtered(
            lambda move: (
                move._origin.id
                and move.state != 'cancel'
                and move.product_id
            )
        )

    def _get_unpacked_base_moves(self):
        self.ensure_one()
        return self.move_ids_without_package

    @api.depends(
        'move_ids_without_package',
        'move_ids_without_package.product_id',
        'move_ids_without_package.state',
    )
    def _compute_allowed_unpacked_product_ids(self):
        for picking in self:
            picking.allowed_unpacked_product_ids = (
                picking._get_unpacked_base_moves().filtered('product_id').product_id
            )

    @api.depends(
        'move_ids_without_package',
        'move_ids_without_package.move_line_ids.lot_id',
    )
    def _compute_allowed_unpacked_lot_ids(self):
        for picking in self:
            picking.allowed_unpacked_lot_ids = (
                picking._get_unpacked_base_moves().mapped('move_line_ids.lot_id')
            )

    @api.depends(
        'unpacked_product_id',
        'unpacked_lot_id',
        'unpacked_lot_code',
        'move_ids_without_package',
        'move_ids_without_package.product_id',
        'move_ids_without_package.state',
        'move_ids_without_package.move_line_ids.lot_id',
        'move_ids_without_package.move_line_ids.lot_name',
    )
    def _compute_filtered_unpacked_move_ids(self):
        for picking in self:
            moves = picking._get_unpacked_base_moves()
            if picking.unpacked_product_id:
                moves = moves.filtered(lambda move: move.product_id == picking.unpacked_product_id)
            if picking.unpacked_lot_id or picking.unpacked_lot_code:
                lot_code = picking.unpacked_lot_code or picking.unpacked_lot_id.name
                moves = moves.filtered(lambda move: move.move_line_ids.filtered(
                    lambda line: (
                        (picking.unpacked_lot_id and line.lot_id == picking.unpacked_lot_id)
                        or (lot_code and line.lot_name == lot_code)
                    )
                ))
            picking.filtered_unpacked_move_ids = moves

    @api.onchange('unpacked_product_id')
    def _onchange_unpacked_product_id(self):
        for picking in self:
            if picking.unpacked_lot_id and picking.unpacked_lot_id.product_id != picking.unpacked_product_id:
                picking.unpacked_lot_id = False
                picking.unpacked_lot_code = False

    @api.onchange('unpacked_lot_id')
    def _onchange_unpacked_lot_id(self):
        for picking in self:
            if not picking.unpacked_lot_id:
                picking.unpacked_lot_code = False
                continue
            picking.unpacked_lot_code = picking.unpacked_lot_id.name
            lot_moves = picking._get_unpacked_base_moves().filtered(
                lambda move: picking.unpacked_lot_id in move.move_line_ids.lot_id
            )
            if lot_moves:
                picking.unpacked_product_id = lot_moves.product_id[:1]

    @api.onchange('unpacked_scan_code')
    def _onchange_unpacked_scan_code(self):
        scan_records = self.with_context(
            **self._get_operator_validation_workflow_context(),
        )
        for picking in scan_records:
            scanned_code = (picking.unpacked_scan_code or '').strip()
            if not scanned_code:
                continue

            base_moves = picking._get_unpacked_base_moves()
            document_products = base_moves.product_id | base_moves.move_line_ids.product_id
            product, _matched_by = picking._find_product_scan_match_on_records(
                scanned_code, document_products
            )
            if product:
                picking.unpacked_product_id = product
                product_lines = picking._get_unpacked_base_moves().filtered(
                    lambda move: move.product_id == product
                ).mapped('move_line_ids')
                document_lot = product_lines.mapped('lot_id')[:1]
                lot_codes = product_lines.mapped('lot_name')
                lot_code = document_lot.name if document_lot else False
                if not lot_code and lot_codes:
                    lot_code = lot_codes[0]
                picking.unpacked_lot_id = document_lot
                picking.unpacked_lot_code = lot_code
                picking.unpacked_scan_code = False
                continue

            matching_lines = picking._get_unpacked_base_moves().mapped('move_line_ids').filtered(
                lambda line: (
                    (line.lot_id and line.lot_id.name == scanned_code)
                    or line.lot_name == scanned_code
                )
            )
            if not matching_lines:
                raise ValidationError(
                    _("Kode %s tidak ditemukan sebagai Barcode, SKU, atau Lot.") % scanned_code
                )
            products = matching_lines.product_id
            if len(products) > 1:
                raise ValidationError(_("Lot hasil scan mengarah ke lebih dari satu product."))

            picking.unpacked_product_id = products[:1]
            picking.unpacked_lot_id = matching_lines.mapped('lot_id').filtered(
                lambda lot: lot.name == scanned_code
            )[:1]
            picking.unpacked_lot_code = scanned_code
            picking.unpacked_scan_code = False

    def _get_picker_moves(self):
        self.ensure_one()

        moves = self._get_picker_base_moves()
        if self.picker_product_id:
            moves = moves.filtered(
                lambda move: move.product_id == self.picker_product_id
            )

        return moves.sorted(
            key=lambda move: (
                move.pick_status_sequence,
                move._origin.id or 0,
            )
        )

    def _get_picker_lots(self):
        self.ensure_one()

        moves = self._get_picker_moves()
        lots = moves.lot_ids | moves.move_line_ids.lot_id

        lot_names = moves.move_line_ids.filtered(
            lambda line: line.lot_name and not line.lot_id
        ).mapped('lot_name')
        if lot_names:
            domain = [('name', 'in', lot_names)]
            products = moves.product_id
            if products:
                domain.append(('product_id', 'in', products.ids))
            lots |= self.env['stock.lot'].search(domain)

        return lots

    @api.depends(
        "state",
        "stock_lebih",
        "approval_request_id",
        "adt_type",
        "internal_transfer_order_id",
        "internal_transfer_order_id.transfer_type",
        "internal_transfer_leg",
        "picking_type_id",
        "picking_type_name",
        "approval_state",
        "shipment_information",
    )
    def _compute_wms_state(self):
        for picking in self:
            is_waiting_over_receipt = bool(
                picking.stock_lebih
                and picking.approval_request_id
                and picking.approval_state != 'rejected'
                and picking.state in ('confirmed', 'assigned')
            )
            is_ready_transfer_in_receipt = bool(
                picking.internal_transfer_order_id
                and picking.internal_transfer_leg == "receipt"
                and picking.state in ("confirmed", "assigned")
            )
            is_waiting_shipment = (
                picking.adt_type in ("Sales Order Shipment", "SO Shipment")
                or (
                    picking.internal_transfer_order_id
                    and picking.adt_type in (
                        "Shipment Consignment",
                        "Transfer Shipment",
                    )
                    and picking.internal_transfer_leg == "delivery"
                    and picking.picking_type_id.code == "internal"
                )
            )
            if is_waiting_over_receipt:
                picking.wms_state = 'waiting_response'
            elif is_ready_transfer_in_receipt:
                # A transfer-in receipt is ready to process after Check
                # Availability, even when its zero-qty working lines cannot
                # reserve transit stock like a vendor receipt. Do not prefill
                # the actual received quantity here.
                picking.wms_state = "assigned"
            elif not is_waiting_shipment or picking.picking_type_name not in ["Delivery Orders", "Internal Transfer"]:
                picking.wms_state = picking.state
            elif is_waiting_shipment and not picking.shipment_information:
                picking.wms_state = "assigned"
            else:
                picking.wms_state = picking.state

    @api.depends('wms_state')
    def _compute_wms_state_over_receipt(self):
        for picking in self:
            picking.wms_state_over_receipt = picking.wms_state

    @api.depends(
        'move_line_ids',
        'move_line_ids.product_id',
        'move_line_ids.lot_id',
        'move_line_ids.quantity',
        'move_line_ids.confirmation_quantity',
        'move_line_ids.picker_status',
    )
    def _compute_allowed_putaway_product_ids(self):
        for picking in self:
            picking.allowed_putaway_product_ids = picking._get_putaway_base_move_lines().product_id

    @api.depends(
        'putaway_product_id',
        'putaway_lot_id',
        'putaway_lot_code',
        'move_line_ids',
        'move_line_ids.product_id',
        'move_line_ids.lot_id',
        'move_line_ids.lot_name',
        'move_line_ids.quantity',
        'move_line_ids.confirmation_quantity',
        'move_line_ids.picker_status',
    )
    def _compute_allowed_putaway_lot_ids(self):
        for picking in self:
            picking.allowed_putaway_lot_ids = picking._get_putaway_lots()

    @api.depends(
        'move_ids_without_package',
        'move_ids_without_package.product_id',
        'move_ids_without_package.state',
    )
    def _compute_allowed_picker_product_ids(self):
        for picking in self:
            picking.allowed_picker_product_ids = picking._get_picker_base_moves().product_id

    @api.depends(
        'picker_product_id',
        'move_ids_without_package',
        'move_ids_without_package.product_id',
        'move_ids_without_package.state',
        'move_ids_without_package.lot_ids',
        'move_line_ids.lot_id',
        'move_line_ids.lot_name',
    )
    def _compute_allowed_picker_lot_ids(self):
        for picking in self:
            picking.allowed_picker_lot_ids = picking._get_picker_lots()

    @api.depends(
        'picker_product_id',
        'picker_lot_id',
        'move_ids_without_package',
        'move_ids_without_package.product_uom_qty',
        'move_ids_without_package.quantity',
        'move_ids_without_package.product_uom',
        'move_ids_without_package.state',
        'move_ids_without_package.move_line_ids.picker_status',
        'move_ids_without_package.move_line_ids.quantity',
        'move_ids_without_package.move_line_ids.state',
    )
    def _compute_picker_progress_status(self):
        for picking in self:
            moves = picking._get_picker_moves()
            demand_qty = sum(moves.mapped('product_uom_qty'))
            picked_qty = sum(moves.mapped('quantity'))
            rounding = moves[:1].product_uom.rounding if moves else 0.01
            move_lines = moves.mapped('move_line_ids').filtered(
                lambda line: line.state != 'cancel' and line.quantity > 0
            )
            all_lines_finished = bool(move_lines) and all(
                line.picker_status == 'finished'
                for line in move_lines
            )
            picking.picker_progress_status = (
                'finished'
                if moves
                and all_lines_finished
                and float_compare(picked_qty, demand_qty, precision_rounding=rounding) == 0
                else 'unfinished'
            )

    @api.depends(
        'picker_product_id',
        'picker_lot_id',
        'move_ids_without_package',
        'move_ids_without_package.product_id',
        'move_ids_without_package.quantity',
        'move_ids_without_package.state',
    )
    def _compute_picker_qty_finish(self):
        for picking in self:
            picking.picker_qty_finish = sum(
                picking._get_picker_moves().mapped('quantity')
            )

    @api.depends(
        'putaway_product_id',
        'putaway_lot_id',
        'move_line_ids',
        'move_line_ids.product_id',
        'move_line_ids.lot_id',
        'move_line_ids.putaway_status',
        'move_line_ids.picker_status',
    )
    def _compute_putaway_values(self):
        for picking in self:
            move_lines = picking._get_putaway_move_lines()
            picking.putaway_move_line_ids = move_lines

    @api.depends(
        'putaway_product_id',
        'putaway_lot_id',
        'putaway_lot_code',
        'move_ids_without_package',
        'move_ids_without_package.product_id',
        'move_ids_without_package.state',
        'move_line_ids',
        'move_line_ids.move_id',
        'move_line_ids.product_id',
        'move_line_ids.lot_id',
        'move_line_ids.lot_name',
        'move_line_ids.quantity',
        'move_line_ids.confirmation_quantity',
        'move_line_ids.picker_status',
        'move_line_ids.state',
    )
    def _compute_putaway_move_ids(self):
        for picking in self:
            picking.putaway_move_ids = picking._get_putaway_moves()

    @api.depends(
        'putaway_product_id',
        'putaway_lot_id',
        'putaway_lot_code',
        'move_line_ids',
        'move_line_ids.product_id',
        'move_line_ids.quantity',
        'move_line_ids.confirmation_quantity',
        'move_line_ids.putaway_status',
        'move_line_ids.picker_status',
        'move_line_ids.product_uom_id',
    )
    def _compute_putaway_progress_status(self):
        for picking in self:
            move_lines = picking._get_putaway_move_lines()
            picked_qty = sum(move_lines.mapped('quantity'))
            confirmation_qty = sum(move_lines.mapped('confirmation_quantity'))
            rounding = move_lines[:1].product_uom_id.rounding if move_lines else 0.01
            all_lines_finished = bool(move_lines) and all(
                line.putaway_status == 'finished'
                for line in move_lines
            )
            picking.putaway_progress_status = (
                'finished'
                if all_lines_finished
                and float_compare(confirmation_qty, picked_qty, precision_rounding=rounding) == 0
                else 'unfinished'
            )

    @api.depends(
        'putaway_product_id',
        'putaway_lot_id',
        'move_line_ids',
        'move_line_ids.product_id',
        'move_line_ids.lot_id',
        'move_line_ids.lot_name',
        'move_line_ids.quantity',
        'move_line_ids.confirmation_quantity',
        'move_line_ids.state',
    )
    def _compute_putaway_qty_finish(self):
        for picking in self:
            picking.putaway_qty_finish = sum(
                picking._get_putaway_move_lines().mapped('confirmation_quantity')
            )

    @api.depends(
        'picker_product_id',
        'picker_lot_id',
        'move_ids_without_package',
        'move_ids_without_package.product_id',
        'move_ids_without_package.state',
    )
    def _compute_picker_values(self):
        for picking in self:
            picking.picker_move_ids = picking._get_picker_moves()

    @api.depends(
        'picker_product_id',
        'move_ids_without_package',
        'move_ids_without_package.move_line_ids.pick_status',
    )
    def _compute_filtered_move_ids(self):
        for picking in self:
            picking.filtered_move_ids = picking._get_picker_moves()

    @api.depends(
        'picker_product_id',
        'move_ids_without_package',
        'move_ids_without_package.state',
        'move_ids_without_package.product_id',
        'move_ids_without_package.move_line_ids.pick_status',
    )
    def _compute_filtered_picker_move_ids(self):
        for picking in self:
            picking.filtered_picker_move_ids = picking._get_picker_moves()



    @api.onchange('putaway_product_id')
    def _onchange_putaway_product_id(self):
        for picking in self:
            move_lines = picking._get_putaway_move_lines_for_product(picking.putaway_product_id)
            picking.putaway_move_line_ids = move_lines
            lot = move_lines.mapped('lot_id')[:1] if picking.putaway_product_id else False
            lot_code = lot.name if lot else move_lines.filtered(
                lambda line: line.lot_name
            ).mapped('lot_name')[:1]
            picking.putaway_lot_id = lot
            picking.putaway_lot_code = lot_code or False

    @api.onchange('putaway_lot_id')
    def _onchange_putaway_lot_id(self):
        for picking in self:
            if not picking.putaway_lot_id:
                if picking.putaway_lot_code:
                    move_lines = picking._get_putaway_base_move_lines().filtered(
                        lambda line: line.lot_name == picking.putaway_lot_code
                    )
                    if move_lines:
                        picking.putaway_product_id = move_lines.product_id[:1]
                        picking.putaway_move_line_ids = picking._get_putaway_move_lines()
                        continue
                picking.putaway_product_id = False
                picking.putaway_lot_code = False
                picking.putaway_move_line_ids = picking._get_putaway_move_lines()
                continue
            picking.putaway_lot_code = picking.putaway_lot_id.name
            move_lines = picking._get_putaway_base_move_lines().filtered(
                lambda line: (
                    line.lot_id == picking.putaway_lot_id
                    or line.lot_name == picking.putaway_lot_id.name
                )
            )
            products = move_lines.product_id
            if products:
                picking.putaway_product_id = products[:1]
            picking.putaway_move_line_ids = picking._get_putaway_move_lines()

    @api.onchange('picker_product_id')
    def _onchange_picker_product_id(self):
        for picking in self:
            picking.picker_move_ids = picking._get_picker_moves()
            picking.picker_lot_id = picking._get_picker_lots()[:1] if picking.picker_product_id else False

    @api.onchange('picker_lot_id')
    def _onchange_picker_lot_id(self):
        for picking in self:
            if not picking.picker_lot_id:
                picking.picker_product_id = False
                picking.picker_move_ids = picking._get_picker_moves()
                continue
            moves = picking._get_picker_base_moves().filtered(
                lambda move: (
                    picking.picker_lot_id in move.lot_ids
                    or picking.picker_lot_id in move.move_line_ids.lot_id
                    or picking.picker_lot_id.name in move.move_line_ids.mapped('lot_name')
                )
            )
            products = moves.product_id
            if products:
                picking.picker_product_id = products[:1]
            picking.picker_move_ids = picking._get_picker_moves()

    def _set_document_only_done_quantities(self):
        MoveLine = self.env['stock.move.line'].sudo()
        for picking in self:
            for move in picking.move_ids.filtered(lambda line: line.state not in ('done', 'cancel')):
                quantity = move.product_uom_qty
                if not quantity:
                    continue

                move_lines = move.move_line_ids
                quantity_field = 'quantity' if 'quantity' in MoveLine._fields else 'qty_done'
                if move_lines:
                    done_lines = move_lines.filtered(lambda line: line[quantity_field] > 0)
                    if not done_lines:
                        done_lines = move_lines[-1]
                        done_lines.write({quantity_field: quantity})

                    for line in done_lines:
                        line_vals = {'picked': True}
                        if (
                            move.product_id.tracking != 'none'
                            and not line.lot_id
                            and not line.lot_name
                        ):
                            line_vals['lot_name'] = picking.origin or picking.name or 'DOCUMENT ONLY'
                        line.write(line_vals)
                else:
                    move_line_vals = {
                        'picking_id': picking.id,
                        'move_id': move.id,
                        'product_id': move.product_id.id,
                        'product_uom_id': move.product_uom.id,
                        'location_id': move.location_id.id,
                        'location_dest_id': move.location_dest_id.id,
                        quantity_field: quantity,
                        'picked': True,
                    }
                    if move.product_id.tracking != 'none':
                        move_line_vals['lot_name'] = picking.origin or picking.name or 'DOCUMENT ONLY'
                    MoveLine.create(move_line_vals)

                move.move_line_ids.flush_recordset([quantity_field, 'picked'])
                move.flush_recordset(['quantity', 'picked'])
                self.env.cr.execute(
                    "UPDATE stock_move_line SET picked = TRUE WHERE move_id = %s",
                    [move.id],
                )
                self.env.cr.execute(
                    "UPDATE stock_move SET picked = TRUE WHERE id = %s",
                    [move.id],
                )
                move.move_line_ids.invalidate_recordset(['picked'])
                move.invalidate_recordset(['picked'])

    def _process_document_only_validation_action(self, action):
        if not isinstance(action, dict):
            return

        model_name = action.get('res_model')
        context = action.get('context') or {}
        if model_name == 'stock.immediate.transfer':
            wizard = self.env[model_name].with_context(context).create({})
            wizard.process()
        elif model_name == 'stock.backorder.confirmation':
            wizard = self.env[model_name].with_context(context).create({})
            wizard.process_cancel_backorder()

    def action_validate_document_only_import(self, force=False):
        for picking in self:
            if force and not picking.adt_is_document_only:
                picking.sudo().write({'adt_is_document_only': True})
            if not picking._is_document_only_stock_flow() or picking.state in ('done', 'cancel'):
                continue
            if not picking.move_ids:
                raise UserError(_("Document only picking %s has no lines to validate.") % picking.display_name)

            shortages = picking._get_document_only_outbound_stock_shortages()
            if (
                shortages
                and picking.env.context.get('_document_only_stock_override_token')
                is not _DOCUMENT_ONLY_STOCK_OVERRIDE_TOKEN
            ):
                shortage_list = picking._format_document_only_shortages(shortages)
                warning_body = Markup(_(
                    '<strong>WARNING</strong>: Produk berikut tidak memiliki '
                    'quantity yang cukup di lokasi Document Only:<br/>%s'
                )) % Markup('<br/>').join(
                    escape(line) for line in shortage_list.splitlines()
                )
                picking.message_post(
                    body=warning_body,
                    subtype_xmlid='mail.mt_note',
                )
                # Keep automatically imported outbound documents in Draft so
                # a user can review the shortages and validate manually.
                continue

            picking._adt_preserve_document_only_destination()
            picking.action_confirm()
            picking.action_assign()
            action = picking.button_validate()
            picking._process_document_only_validation_action(action)
            picking._adt_preserve_document_only_destination()
        return True


    def _create_backorder_picking(self):
        """Mark the picking copy as part of Odoo's backorder workflow.

        Backorders are created by copying an existing picking during validation;
        they must pass the API/manual-document guard without opening general
        stock.picking creation to the acting user.
        """
        self.ensure_one()
        return super(StockPicking, self.with_context(
            _tijari_backorder_create_token=_BACKORDER_CREATE_TOKEN,
        ))._create_backorder_picking()


# Function to foward adt_type from parent picking
    @api.model_create_multi
    def create(self, vals_list):
        is_backorder_workflow_create = (
            self.env.context.get('_tijari_backorder_create_token')
            is _BACKORDER_CREATE_TOKEN
        )
        pass  # debug print removed for performance
        pass  # debug print removed for performance

        pass  # debug print removed for performance
        pass  # debug print removed for performance

        # Karena vals_list adalah sebuah LIST, kita harus melakukan looping
        pickings = super(
            StockPicking,
            self.with_context(mail_create_nolog=True)
        ).create(vals_list)
        for picking in pickings.filtered(
            lambda record: record.stock_lebih and record.picking_id
        ):
            source_origin = picking.picking_id.origin or False
            if picking.origin != source_origin:
                picking.write({'origin': source_origin})
        for picking, vals in zip(pickings, vals_list):
            description = picking.adt_type or ""
            if 'user_ids' not in vals:
                picking._sync_user_ids_from_user_id()

            if self._get_responsible_carry_over_fields_set() & set(vals):
                picking._propagate_responsible_to_next_transfers()

            # Avoid creating an empty "created" chatter message for generic
            # pickings. Imported documents still keep the useful ADT message.
            if description:
                picking.with_context(
                    mail_create_nosubscribe=True,
                    mail_post_autofollow=False,
                ).message_post(
                    body=f"{description} created",
                    message_type='notification',
                    subtype_xmlid='mail.mt_note',
                )

        pickings._set_acumatica_document_only_flag()
        pickings._set_document_only_picking_type()
        assignment_fields = self._get_assignment_notification_fields()
        empty_assignment_user_ids = {
            picking.id: {field_name: set() for field_name in assignment_fields}
            for picking in pickings
        }
        notifier = self.env['wms.assignment.notification.mixin']
        documents_by_user = notifier._group_new_responsible_users(
            pickings, assignment_fields, empty_assignment_user_ids,
        )
        notifier._send_assignment_chat_notifications(documents_by_user)
        pass  # debug print removed for performance
        return pickings


    def action_put_in_pack(self, move_lines_to_pack=False):
        self.ensure_one()

        if self.env.context.get('sml_specific_default'):
            self = self.with_context(
                clean_context(self.env.context)
            )

        if self.state in ('done', 'cancel'):
            return super().action_put_in_pack(
                move_lines_to_pack=move_lines_to_pack
            )

        if (
            self.picking_type_id.name in (
                'Receipts', 'Receipt Internal', 'Storage', 'Store Finished Product'
            )
            and not self.is_ito_internal_transfer
        ):
            self._check_putaway_status_requirements()

        move_line_ids = self._package_move_lines(
            move_lines_to_pack=move_lines_to_pack
        )

        if not move_line_ids:
            raise UserError((
                "There is nothing eligible to put in a pack."
            ))


        move_line_ids = move_line_ids.filtered(
            lambda line:
                line.quantity > 0
                and not line.result_package_id
        )

        if not move_line_ids:
            raise UserError(
                _("There is nothing eligible to put in a pack.")
            )

        # Group move line berdasarkan destination location.
        packages = self.env["stock.quant.package"]

        # Satu move line diproses satu per satu.
        for move_line in move_line_ids:
            package = self._put_in_pack(move_line)
            packages |= package

        return packages[-1] if packages else False

    def _put_in_pack(self, move_line_ids):
        """
        Create a package and package level for move lines that have
        the same destination location.

        Custom behavior:
        - Preserve the existing `location_dest_id`.
        - Do not recalculate putaway strategy during packing.
        """
        self.ensure_one()

        if not move_line_ids.location_dest_id:
            raise UserError(
                (
                    "Destination location is missing for product %s."
                ) % move_line_ids.product_id.display_name
            )

        package = self._get_put_in_pack_package()

        package_type = (
            move_line_ids.move_id
            .product_packaging_id
            .package_type_id
        )

        if package_type:
            package.package_type_id = package_type

        move_line_ids.write({
            "result_package_id": package.id,
        })
        # Buat package level untuk package tersebut.
        self.env["stock.package_level"].with_context(
            from_put_in_pack=True
        ).create({
            "package_id": package.id,
            "picking_id": self.id,
            "location_id": False,
            "location_dest_id": move_line_ids.location_dest_id.id,
            "move_line_ids": [
                (6, 0, move_line_ids.ids)
            ],
            "company_id": self.company_id.id,
        })

        return package

    def _get_put_in_pack_package(self):
        return self.env['stock.quant.package'].create({
            'package_cat': 'palet',
        })

    def _check_sync_state(self):
        for picking in self:
            if picking.sync_state == 'not_ready':
                raise UserError(
                    f'Picking {picking.name} tidak bisa diproses karena data tidak lengkap: {picking.sync_message}'
                )


    def action_confirm(self):
        _logger.debug(">>> action_confirm CALLED %s", self.ids)
        marked_as_todo = self.filtered(lambda picking: picking.state == 'draft')
        over_receipt_without_source = marked_as_todo.filtered(
            lambda picking: picking.stock_lebih and not picking.picking_id
        )
        if over_receipt_without_source:
            raise ValidationError(_(
                "Source Document wajib diisi sebelum Over-Receipt di-Mark as To Do."
            ))
        for picking in marked_as_todo.filtered(
            lambda item: item.stock_lebih and item.picking_id
        ):
            picking.origin = picking.picking_id.origin

        over_receipt_moves = marked_as_todo.filtered(
            lambda picking: picking.stock_lebih
        ).mapped('move_ids').filtered(lambda move: move.product_uom_qty <= 0)
        if over_receipt_moves:
            raise ValidationError(_(
                "Product quantity must be greater than zero before marking an Over Receipt as To Do."
            ))
        res = super().action_confirm()

        # Manufacturing component moves already carry the authoritative
        # mapped destination. Copy that exact value to the picking after the
        # moves have been assigned to it; do not derive it from picking type
        # defaults or from location_dest_id.
        for picking in self:
            component_locations = picking.move_ids.filtered(
                lambda move: move.raw_material_production_id
                and move.adt_dest_location_id
            ).mapped('adt_dest_location_id')
            if len(component_locations) == 1:
                picking.adt_dest_location_id = component_locations

        self._adt_apply_dest_location_to_move_lines()
        self.filtered(
            lambda picking: picking.picking_type_id.name in ('Receipts', 'Storage', 'Store Finished Product')
        )._remove_qty_move_line()

        # Transfer IN: ketika receipt di-Mark as Todo, otomatis
        # proses leg delivery yang menjadi pasangan transfer-nya.
        transfer_in_receipts = marked_as_todo.filtered(
            lambda picking: (
                picking.state in ('confirmed', 'waiting', 'assigned')
                and picking.internal_transfer_order_id
                and picking.internal_transfer_order_id.transfer_type == 'transfer_in'
                and picking.internal_transfer_leg == 'receipt'
            )
        )
        for receipt in transfer_in_receipts:
            receipt.internal_transfer_order_id.action_auto_validate_transfer_in_delivery()
            active_moves = receipt.move_ids.filtered(
                lambda move: move.state not in ('done', 'cancel')
            )
            active_moves._recompute_state()
            if active_moves:
                receipt.action_assign()

        lot_line_groups = defaultdict(lambda: self.env['stock.move.line'])
        for line in self.move_line_ids.filtered('lot_id'):
            source_location = line.lot_id.location_id or line.location_id
            values = (source_location.id, line.lot_id.id)
            if (
                line.source_location_id.id != values[0]
                or line.product_lot_id.id != values[1]
            ):
                lot_line_groups[values] |= line
        for (source_location_id, product_lot_id), lines in lot_line_groups.items():
            lines.write({
                'source_location_id': source_location_id,
                'product_lot_id': product_lot_id,
            })

        return res

    def _adt_apply_dest_location_to_move_lines(self):
        move_groups = defaultdict(lambda: self.env['stock.move'])
        line_groups = defaultdict(lambda: self.env['stock.move.line'])
        for picking in self:
            if not picking.adt_dest_location_id:
                continue

            for move in picking.move_ids_without_package:
                final_dest_location = move._adt_get_final_dest_location()
                if not final_dest_location:
                    continue

                if not move.adt_dest_location_id:
                    move_groups[picking.adt_dest_location_id.id] |= move

                if move.move_line_ids:
                    line_groups[final_dest_location.id] |= move.move_line_ids
        for destination_id, moves in move_groups.items():
            moves.write({
                'location_dest_id': destination_id,
                'adt_dest_location_id': destination_id,
            })
        for destination_id, lines in line_groups.items():
            lines.write({'location_dest_id': destination_id})

    def _remove_qty_move_line(self):
        if self.move_line_ids:
            self.move_line_ids.write({'quantity': 0})

    adt_dest_location_id = fields.Many2one(
        "stock.location",
        domain="[('usage', '=', 'internal')]",
        string="Mapped Location",
    )
    # Compatibility for database custom views that still reference the former
    # Internal Transfer Final Location field. It no longer drives locations.
    internal_transfer_adt_dest_location_id = fields.Many2one(
        "stock.location",
        string="Mapped Location (Legacy)",
        readonly=True,
        copy=False,
    )
    internal_transfer_destination_location_id = fields.Many2one(
        'stock.location',
        string='Lokasi Tujuan',
        related='internal_transfer_order_id.location_dest_id',
        readonly=True,
    )
    show_internal_transfer_destination_location = fields.Boolean(
        compute='_compute_show_internal_transfer_destination_location',
    )
    note_ba = fields.Text(string="Notes For Official Report")
    desc_note = fields.Char(string="Description")
    picking_type_name = fields.Char(string="Picking Type Name", related="picking_type_id.name", store=True)

    @api.depends(
        'internal_transfer_order_id',
        'internal_transfer_order_id.transfer_type',
        'internal_transfer_order_id.transaction_type',
        'internal_transfer_order_id.adt_transaction_type',
        'internal_transfer_order_id.location_id',
        'internal_transfer_order_id.location_dest_id',
        'internal_transfer_order_id.move_ids.adt_type',
        'internal_transfer_leg',
        'picking_type_id.code',
    )
    def _compute_show_internal_transfer_destination_location(self):
        for picking in self:
            order = picking.internal_transfer_order_id
            if not order:
                picking.show_internal_transfer_destination_location = False
                continue

            transaction_api = (
                (order.adt_transaction_type or '')
                .strip()
                .lower()
                .replace('_', ' ')
            )
            is_one_step_same_location = (
                order.transaction_type == 'intra_warehouse'
                and order.location_id == order.location_dest_id
                and (
                    transaction_api in ('1-step', '1 step', 'transfer one step')
                    or any(
                        'transfer one step' in (move.adt_type or '').strip().lower()
                        for move in order.move_ids
                    )
                )
            )
            auto_validated = (
                (order.transfer_type == 'transfer_in'
                 and picking.internal_transfer_leg == 'delivery')
                or (order.transfer_type == 'transfer_out'
                    and picking.internal_transfer_leg == 'receipt')
                or (
                    picking.internal_transfer_leg == 'receipt'
                    and order.adt_transaction_type in (
                        'Shipment Consignment', 'Transfer Shipment',
                    )
                    and picking.picking_type_id.code == 'internal'
                )
                or (
                    is_one_step_same_location
                    and picking.internal_transfer_leg in ('delivery', 'receipt')
                )
            )
            picking.show_internal_transfer_destination_location = not auto_validated

    def _allow_custom_push_destination(self):
        self.ensure_one()
        # Untuk picking type incomine, kalo dibutuhkan untuk internal, manufacturing, dan lain lain bisa ditambahkan "self.picking_type_id.code in ["incoming", "internal", "manufacturing"]" atau yang lain sesuai kebutuhan
        return self.picking_type_id.code == "incoming"

    def _notify_get_recipients(self, message, msg_vals, **kwargs):
        """Email explicitly selected BA recipients, regardless of inbox preference."""
        is_ba_email = any(
            self.env.context.get(flag)
            for flag in (
                'tijari_hasil_picking_email',
                'tijari_hasil_pick_email',
                'tijari_hasil_pack_email',
                'tijari_hasil_transfer_email',
            )
        )
        if not is_ba_email:
            return super()._notify_get_recipients(message, msg_vals, **kwargs)

        partner_ids = set(
            msg_vals.get('partner_ids', [])
            if msg_vals else message.sudo().partner_ids.ids
        )
        if self.env.user.partner_id.id in partner_ids:
            kwargs['notify_author'] = True
        recipients = super()._notify_get_recipients(message, msg_vals, **kwargs)
        return [
            dict(recipient, notif='email')
            if recipient['id'] in partner_ids else recipient
            for recipient in recipients
        ]

    def action_send_email_hasil_picking(self):
        self.ensure_one()


        # Generate PDF dari report Odoo, lebih baik daripada panggil controller langsung
        controller = WmsApiController()
        response = controller.PrintWarehouseReceipt(id=self.id)

        if response.status_code != 200:
            raise UserError(f"Gagal mendapatkan PDF. Kode status: {response.status_code}")

        pdf_content = response.data
        pdf_base64 = base64.b64encode(pdf_content)

        attachment_new = self.env['ir.attachment'].sudo().create({
            'name': f"{self.origin or self.name}.pdf",
            'datas': pdf_base64.decode('utf-8'),
            'res_model': 'stock.picking',
            'res_id': self.id,
            'type': 'binary',
            'mimetype': 'application/pdf',
        })

        template = self.env.ref(
            'tijari_wms_18.email_template_stock_picking_custom',
            raise_if_not_found=False
        )

        return {
            'name': 'Kirim Email Berita Acara',
            'type': 'ir.actions.act_window',
            'res_model': 'mail.compose.message',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_model': 'stock.picking',
                'default_res_ids': [self.id],
                'default_use_template': bool(template),
                'default_template_id': template.id if template else False,
                'default_composition_mode': 'comment',
                'default_attachment_ids': [(6, 0, [attachment_new.id])],
                'tijari_hasil_picking_email': True,
            },
        }

    def action_send_email_hasil_pick(self):
        self.ensure_one()

        response = WmsApiController().PrintWarehousePick(id=self.id)
        content_type = response.headers.get('Content-Type', '')
        if (
            response.status_code != 200
            or not response.data
            or 'application/pdf' not in content_type.lower()
        ):
            raise UserError(_('Gagal membuat PDF berita acara pick.'))

        attachment = self.env['ir.attachment'].sudo().create({
            'name': '%s_ba_pick.pdf' % (self.origin or self.name or 'pick'),
            'datas': base64.b64encode(response.data).decode('utf-8'),
            'res_model': self._name,
            'res_id': self.id,
            'type': 'binary',
            'mimetype': 'application/pdf',
        })
        template = self.env.ref(
            'tijari_wms_18.email_template_stock_picking_pick',
            raise_if_not_found=False,
        )

        return {
            'name': _('Kirim Email Berita Acara Pick'),
            'type': 'ir.actions.act_window',
            'res_model': 'mail.compose.message',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_model': self._name,
                'default_res_ids': [self.id],
                'default_use_template': bool(template),
                'default_template_id': template.id if template else False,
                'default_composition_mode': 'comment',
                'default_attachment_ids': [(6, 0, [attachment.id])],
                'force_email': True,
                'tijari_hasil_pick_email': True,
            },
        }

    def action_send_email_hasil_pack(self):
        self.ensure_one()

        response = WmsApiController().PrintWarehousePack(id=self.id)
        content_type = response.headers.get('Content-Type', '')
        if (
            response.status_code != 200
            or not response.data
            or 'application/pdf' not in content_type.lower()
        ):
            raise UserError(_('Gagal membuat PDF berita acara pack.'))

        attachment = self.env['ir.attachment'].sudo().create({
            'name': '%s_ba_pack.pdf' % (self.origin or self.name or 'pack'),
            'datas': base64.b64encode(response.data).decode('utf-8'),
            'res_model': self._name,
            'res_id': self.id,
            'type': 'binary',
            'mimetype': 'application/pdf',
        })
        template = self.env.ref(
            'tijari_wms_18.email_template_stock_picking_pack',
            raise_if_not_found=False,
        )

        return {
            'name': _('Kirim Email Berita Acara Pack'),
            'type': 'ir.actions.act_window',
            'res_model': 'mail.compose.message',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_model': self._name,
                'default_res_ids': [self.id],
                'default_use_template': bool(template),
                'default_template_id': template.id if template else False,
                'default_composition_mode': 'comment',
                'default_attachment_ids': [(6, 0, [attachment.id])],
                'force_email': True,
                'tijari_hasil_pack_email': True,
            },
        }

    def action_send_email_hasil_transfer(self):
        self.ensure_one()

        response = WmsApiController().PrintWarehouseTransfer(id=self.id)
        content_type = response.headers.get('Content-Type', '')
        if (
            response.status_code != 200
            or not response.data
            or 'application/pdf' not in content_type.lower()
        ):
            raise UserError(_('Gagal membuat PDF berita acara delivery.'))

        attachment = self.env['ir.attachment'].sudo().create({
            'name': '%s_ba_internal_transfer.pdf' % (self.origin or self.name or 'transfer'),
            'datas': base64.b64encode(response.data).decode('utf-8'),
            'res_model': self._name,
            'res_id': self.id,
            'type': 'binary',
            'mimetype': 'application/pdf',
        })
        template = self.env.ref(
            'tijari_wms_18.email_template_stock_picking_transfer',
            raise_if_not_found=False,
        )

        return {
            'name': _('Kirim Email Berita Acara Delivery'),
            'type': 'ir.actions.act_window',
            'res_model': 'mail.compose.message',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_model': self._name,
                'default_res_ids': [self.id],
                'default_use_template': bool(template),
                'default_template_id': template.id if template else False,
                'default_composition_mode': 'comment',
                'default_attachment_ids': [(6, 0, [attachment.id])],
                'force_email': True,
                'tijari_hasil_transfer_email': True,
            },
        }

    def action_print_warehouse_receipt(self):
        action = {}
        action['type'] = 'ir.actions.act_url'
        action['url'] = '/print/warehouse_receipt?id=' + str(self.id)
        action['target'] = 'new'
        return action

    def action_print_warehouse_pick(self):
        action = {}
        action['type'] = 'ir.actions.act_url'
        action['url'] = '/print/warehouse_pick?id=' + str(self.id)
        action['target'] = 'new'
        return action

    def action_print_warehouse_pack(self):
        action = {}
        action['type'] = 'ir.actions.act_url'
        action['url'] = '/print/warehouse_pack?id=' + str(self.id)
        action['target'] = 'new'
        return action

    def delivery_slip_pack(self):
        action = {}
        action['type'] = 'ir.actions.act_url'
        action['url'] = '/print/delivery_slip_pack_?id=' + str(self.id)
        action['target'] = 'new'
        return action

    def action_print_warehouse_transfer(self):
        action = {}
        action['type'] = 'ir.actions.act_url'
        action['url'] = '/print/delivery?id=' + str(self.id)
        action['target'] = 'new'
        return action

    def do_print_picking(self):
        action = {}
        action['type'] = 'ir.actions.act_url'
        action['url'] = '/print/warehouse_receipt?id=' + str(self.id)
        action['target'] = 'new'
        return action

    def action_open_stock_move_scan_wizard(self):
        self.ensure_one()

        wizard = self.env['stock.move.scan.wizard'].create({
            'picking_id': self.id,
        })

        return {
            'type': 'ir.actions.act_window',
            'name': ('Scan Product'),
            'res_model': 'stock.move.scan.wizard',
            'view_mode': 'form',
            'res_id': wizard.id,
            'target': 'new',
        }

    @api.depends('move_ids.picked')
    def _compute_all_moves_picked(self):
        for picking in self:
            moves = picking.move_ids
            picking.all_moves_picked = (
                bool(moves) and all(move.picked for move in moves)
            )

    def action_prepare_scan_product(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.client',
            'tag': 'adt_scan_qr_to_picking_product',
            'params': {
                'picking_id': self.id,
                'title': 'Scan Product QR Code',
            },
        }

    def action_prepare_scan_package(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.client',
            'tag': 'adt_scan_qr_to_picking_package',
            'params': {
                'picking_id': self.id,
                'title': 'Scan Package QR Code',
            },
        }

    @api.model
    def action_open_by_scanned_origin(self, scanned_code):
        origin = (scanned_code or '').strip()
        if not origin:
            raise ValidationError(_("Origin hasil scan kosong."))

        pickings = self.search([('origin', '=', origin)], order='id desc', limit=1)
        if not pickings:
            raise ValidationError(_("Tidak ditemukan Dokumen dengan Nomor: %s") % origin)

        action = {
            'type': 'ir.actions.act_window',
            'name': _('Stock Picking: %s') % origin,
            'res_model': 'stock.picking',
            'view_mode': 'list,form',
            'domain': [('id', 'in', pickings.ids)],
            'context': {
                'search_default_origin': origin,
            },
        }
        if len(pickings) == 1:
            action.update({
                'view_mode': 'form',
                'views': [(False, 'form')],
                'res_id': pickings.id,
            })
        return action

    def _find_product_by_scan_code(self, scan_code):
        product, _matched_by = self._find_product_scan_match(scan_code)
        return product

    def _find_product_scan_match(self, scan_code):
        Product = self.env['product.product']
        scan_code = (scan_code or '').strip()

        product = Product.search([('barcode', '=', scan_code)], limit=1)
        if product:
            return product, _('Barcode')

        product = Product.search([('default_code', '=', scan_code)], limit=1)
        if product:
            return product, _('SKU')

        return Product.browse(), False

    def _find_picker_product_scan_match(self, scan_code):
        """Match Picker barcodes/SKUs against the current operation's products."""
        self.ensure_one()
        if 'Pack' in (self.picking_type_name or ''):
            return self._find_product_scan_match(scan_code)

        scan_code = (scan_code or '').strip()
        Product = self.env['product.product']
        if not scan_code:
            return Product.browse(), False

        moves = self._get_picker_base_moves()
        products = moves.product_id | moves.move_line_ids.product_id

        for field_name, label in (('barcode', _('Barcode')), ('default_code', _('SKU'))):
            matches = products.filtered(
                lambda product: (getattr(product, field_name) or '').strip() == scan_code
            )
            if len(matches) > 1:
                raise ValidationError(
                    _("%(label)s %(code)s matches multiple products in this operation. "
                      "Please choose the product manually.")
                    % {'label': label, 'code': scan_code}
                )
            if matches:
                return matches, label

        return Product.browse(), False

    def _find_product_scan_match_on_records(self, scan_code, products):
        """Find a barcode or SKU only within the supplied document products."""
        scan_code = (scan_code or '').strip()
        if not scan_code:
            return self.env['product.product'].browse(), False

        for field_name, label in (('barcode', _('Barcode')), ('default_code', _('SKU'))):
            matches = products.filtered(
                lambda product: (getattr(product, field_name) or '').strip() == scan_code
            )
            if len(matches) > 1:
                raise ValidationError(
                    _("%(label)s %(code)s matches multiple products on this document. "
                      "Please choose the product manually.")
                    % {'label': label, 'code': scan_code}
                )
            if matches:
                return matches, label

        return self.env['product.product'].browse(), False

    def _find_putaway_product_by_lot_scan_code(self, scan_code):
        self.ensure_one()
        move_lines = self._get_putaway_base_move_lines().filtered(
            lambda line: (
                (line.lot_id and line.lot_id.name == scan_code)
                or (line.lot_name and line.lot_name == scan_code)
            )
        )

        if not move_lines:
            raise ValidationError(
                _("Kode %s tidak ditemukan sebagai Barcode, SKU, atau Lot.")
                % scan_code
            )

        products = move_lines.product_id
        if len(products) > 1:
            raise ValidationError(_("Lot hasil scan mengarah ke lebih dari satu product."))

        lots = move_lines.mapped('lot_id').filtered(lambda lot: lot.name == scan_code)
        return products[:1], move_lines, lots[:1]

    def _find_picker_product_by_lot_scan_code(self, scan_code):
        self.ensure_one()
        StockLot = self.env['stock.lot']

        lots = StockLot.search([('name', '=', scan_code)])
        moves = self._get_picker_base_moves().filtered(
            lambda move: (
                (lots and move.lot_ids and bool(move.lot_ids & lots))
                or move.move_line_ids.filtered(
                    lambda line: (
                        (lots and line.lot_id in lots)
                        or (line.lot_name and line.lot_name == scan_code)
                    )
                )
            )
        )

        if not moves:
            if lots:
                raise ValidationError(
                    _("Lot %s ditemukan, tetapi tidak ada di dokumen ini.")
                    % scan_code
                )
            raise ValidationError(
                _("Kode %s tidak ditemukan sebagai Barcode, SKU, atau Lot.")
                % scan_code
            )

        products = moves.product_id
        if len(products) > 1:
            raise ValidationError(_("Lot hasil scan mengarah ke lebih dari satu product."))

        return products[:1], moves, lots[:1]

    def action_apply_scanned_product(self, scanned_code):
        self.ensure_one()
        scanned_code = (scanned_code or '').strip()
        product, _matched_by = self._find_product_scan_match_on_records(
            scanned_code, self._get_putaway_base_move_lines().product_id
        )

        if not product:
            raise ValidationError("Product tidak ditemukan untuk kode scan: %s" % scanned_code)

        move_lines = self._get_putaway_move_lines_for_product(product)
        lot = move_lines.mapped('lot_id')[:1]
        lot_code = lot.name if lot else move_lines.filtered(
            lambda line: line.lot_name
        ).mapped('lot_name')[:1]
        self.write({
            'putaway_product_id': product.id,
            'putaway_lot_id': lot.id,
            'putaway_lot_code': lot_code or False,
        })

        return {
            'product_id': product.id,
            'display_name': product.display_name,
        }

    def action_apply_scanned_product_by_lot(self, scanned_code):
        self.ensure_one()
        scanned_code = (scanned_code or '').strip()
        product, move_lines, lot = self._find_putaway_product_by_lot_scan_code(scanned_code)

        self.write({
            'putaway_product_id': product.id,
            'putaway_lot_id': lot.id,
            'putaway_lot_code': scanned_code,
        })

        return {
            'product_id': product.id,
            'display_name': product.display_name,
            'lot_id': lot.id,
            'move_line_ids': move_lines.ids,
        }

    def _get_putaway_scan_values(self, scanned_code):
        self.ensure_one()
        scanned_code = (scanned_code or '').strip()
        if not scanned_code:
            raise ValidationError(_("Kode scan tidak boleh kosong."))

        move_lines = self._get_putaway_base_move_lines()
        product, matched_by = self._find_product_scan_match_on_records(
            scanned_code, move_lines.product_id
        )
        if product:
            matching_lines = move_lines.filtered(
                lambda line: line.product_id == product
            )
            if matching_lines:
                lot = matching_lines.mapped('lot_id')[:1]
                lot_code = lot.name if lot else matching_lines.filtered(
                    lambda line: line.lot_name
                ).mapped('lot_name')[:1]
                return {
                    'values': {
                        'putaway_product_id': product.id,
                        'putaway_lot_id': lot.id,
                        'putaway_lot_code': lot_code or False,
                    },
                    'result': {
                        'product_id': product.id,
                        'display_name': product.display_name,
                        'lot_id': lot.id,
                        'move_line_ids': matching_lines.ids,
                    },
                }
            raise ValidationError(
                _(
                    "%s %s dikenali sebagai Product %s, tetapi product tersebut "
                    "tidak ada di dokumen ini."
                ) % (matched_by, scanned_code, product.display_name)
            )

        product, matching_lines, lot = self._find_putaway_product_by_lot_scan_code(
            scanned_code
        )
        return {
            'values': {
                'putaway_product_id': product.id,
                'putaway_lot_id': lot.id,
                'putaway_lot_code': scanned_code,
            },
            'result': {
                'product_id': product.id,
                'display_name': product.display_name,
                'lot_id': lot.id,
                'move_line_ids': matching_lines.ids,
            },
        }

    def action_apply_scanned_putaway_code(self, scanned_code):
        self.ensure_one()
        values = self._get_putaway_scan_values(scanned_code)
        self.write(values['values'])
        return values['result']

    @api.onchange('putaway_scan_code')
    def _onchange_putaway_scan_code(self):
        scan_records = self.with_context(
            **self._get_operator_validation_workflow_context(),
        )
        for picking in scan_records:
            if not picking.putaway_scan_code:
                continue
            values = picking._get_putaway_scan_values(picking.putaway_scan_code)
            picking.update(values['values'])
            picking.putaway_scan_code = False

    def action_apply_scanned_picker_product_by_lot(self, scanned_code):
        self.ensure_one()
        scanned_code = (scanned_code or '').strip()
        product, picker_moves, lot = self._find_picker_product_by_lot_scan_code(scanned_code)

        self.write({
            'picker_product_id': product.id,
            'picker_lot_id': lot.id,
        })

        return {
            'product_id': product.id,
            'display_name': product.display_name,
            'move_ids': picker_moves.ids,
        }

    def action_apply_scanned_picker_product(self, scanned_code):
        self.ensure_one()
        scanned_code = (scanned_code or '').strip()
        product, _matched_by = self._find_picker_product_scan_match(scanned_code)

        if not product:
            raise ValidationError("Product tidak ditemukan untuk kode scan: %s" % scanned_code)

        picker_moves = self._get_picker_base_moves().filtered(
            lambda move: (
                move.product_id == product
                or product in move.move_line_ids.product_id
            )
        )
        if not picker_moves:
            raise ValidationError(_("Product hasil scan tidak ada di dokumen ini."))

        self.write({
            'picker_product_id': product.id,
            'picker_lot_id': picker_moves.lot_ids[:1].id or picker_moves.move_line_ids.lot_id[:1].id,
        })

        return {
            'product_id': product.id,
            'display_name': product.display_name,
            'move_ids': picker_moves.ids,
        }

    def action_apply_scanned_picker_code(self, scanned_code):
        """Apply a generic scanner input that may identify a product or a lot."""
        self.ensure_one()
        values = self._get_picker_scan_values(scanned_code)
        self.write(values['values'])
        return values['result']

    def _get_picker_scan_values(self, scanned_code):
        self.ensure_one()
        scanned_code = (scanned_code or '').strip()
        if not scanned_code:
            raise ValidationError(_("Kode scan tidak boleh kosong."))

        picker_moves = self._get_picker_base_moves()
        product, matched_by = self._find_picker_product_scan_match(scanned_code)
        if product:
            matching_moves = picker_moves.filtered(
                lambda move: (
                    move.product_id == product
                    or product in move.move_line_ids.product_id
                )
            )
            if matching_moves:
                lot = matching_moves.lot_ids[:1] or matching_moves.move_line_ids.lot_id[:1]
                return {
                    'values': {
                        'picker_product_id': product.id,
                        'picker_lot_id': lot.id,
                    },
                    'result': {
                        'product_id': product.id,
                        'display_name': product.display_name,
                        'lot_id': lot.id,
                        'move_ids': matching_moves.ids,
                        'matched_by': 'product',
                    },
                }
            raise ValidationError(
                _(
                    "%s %s dikenali sebagai Product %s, tetapi product tersebut "
                    "tidak ada di dokumen ini."
                ) % (matched_by, scanned_code, product.display_name)
            )

        product, matching_moves, lot = self._find_picker_product_by_lot_scan_code(
            scanned_code
        )
        return {
            'values': {
                'picker_product_id': product.id,
                'picker_lot_id': lot.id,
            },
            'result': {
                'product_id': product.id,
                'display_name': product.display_name,
                'lot_id': lot.id,
                'move_ids': matching_moves.ids,
                'matched_by': 'lot',
            },
        }

    @api.onchange('picker_scan_code')
    def _onchange_picker_scan_code(self):
        scan_records = self.with_context(
            **self._get_operator_validation_workflow_context(),
        )
        for picking in scan_records:
            if not picking.picker_scan_code:
                continue
            values = picking._get_picker_scan_values(picking.picker_scan_code)
            picking.update(values['values'])
            picking.picker_scan_code = False

    def action_apply_scanned_package(self, scanned_code):
        self.ensure_one()

        values = self._get_scanned_package_values(scanned_code)
        package = values['package']
        package_level = values['package_level']

        self.write(values['values'])

        wizard = False

        if package_level:
            wizard = self.env[
                "package.level.detail.wizard"
            ].create({
                "package_level_id": package_level.id,
                "status": (
                    "finished"
                    if package_level.status == "finished"
                    else "unfinished"
                ),
                "package_id": package_level.package_id.id,
                "move_line_ids": [
                    (6, 0, package_level.move_line_ids.ids)
                ],
            })

        return {
            "package_id": package.id,
            "package_level_id": package_level.id or False,
            "package_detail_wizard_id": wizard.id if wizard else False,
            "display_name": package.display_name,
        }

    def _get_scanned_package_values(self, scanned_code):
        self.ensure_one()
        scanned_code = (scanned_code or '').strip()

        package = self.available_package_ids.filtered(
            lambda available_package: available_package.name == scanned_code
        )[:1]

        if not package:
            raise ValidationError(
                "Package tidak ditemukan untuk kode scan: %s" % scanned_code
            )

        package_level = self.package_level_ids.filtered(
            lambda package_level: package_level.package_id == package
        )[:1]

        return {
            'values': {
                "scanned_package_id": package.id,
                "filtered_package_level_id": package_level.id or False,
            },
            'package': package,
            'package_level': package_level,
        }

    def action_mark_as_done(self):
        self.ensure_one()

        if self.wms_state != "return_shipment":
            raise UserError(
                _("Only documents in Returned Items state can be completed.")
            )

        return_picking = self.env["stock.picking"].search([
            ("return_id", "=", self.id)
        ], limit=1)

        if not return_picking:
            raise UserError(
                _("Return document has not been created yet.")
            )

        if return_picking.state != "done":
            raise UserError(
                _("Please validate the Return document first.")
            )

        self.wms_state = "done"

        return True




    def _format_datetime(self, dt):
        if not dt:
            return None

        if isinstance(dt, str):
            dt = Datetime.from_string(dt)

        return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    def action_post_loginext(self):
        res = self.button_validate()
        return res

    def action_assign(self):
        _logger.debug(">>> action_assign CALLED %s", self.ids)

        transfer_out_pickings = self.filtered(
            lambda picking: (
                picking.internal_transfer_order_id
                and picking.internal_transfer_order_id.transfer_type == 'transfer_out'
                and picking.internal_transfer_leg == 'delivery'
                and picking.picking_type_id.code == 'internal'
                and picking.state not in ('done', 'cancel')
            )
        )
        package_transfer_pickings = self.filtered(
            lambda picking: (
                picking.internal_transfer_order_id
                and picking.internal_transfer_leg == 'delivery'
                and picking.picking_type_id.code == 'internal'
                and picking.state not in ('done', 'cancel')
            )
        )
        transfer_in_receipt_pickings = self.filtered(
            lambda picking: (
                picking.internal_transfer_order_id
                and picking.internal_transfer_order_id.transfer_type == 'transfer_in'
                and picking.internal_transfer_leg == 'receipt'
                and picking.state not in ('done', 'cancel')
            )
        )
        for picking in transfer_out_pickings:
            picking.internal_transfer_order_id._prepare_transfer_out_delivery(picking)
        for picking in transfer_in_receipt_pickings:
            picking.internal_transfer_order_id._prepare_transfer_in_receipt(picking)

        bad_stock_pickings = self.filtered(
            lambda picking: picking._is_manual_bad_stock_pick()
        )
        pickings_to_assign = self - bad_stock_pickings
        res = (
            super(StockPicking, pickings_to_assign).action_assign()
            if pickings_to_assign
            else True
        )

        for picking in self:
            is_transfer_in_receipt = bool(
                picking.internal_transfer_order_id
                and picking.internal_transfer_order_id.transfer_type == 'transfer_in'
                and picking.internal_transfer_leg == 'receipt'
            )
            if picking.picking_type_id.name == 'Receipts' or is_transfer_in_receipt:
                if is_transfer_in_receipt:
                    move_lines_to_create = []
                    for move in picking.move_ids.filtered(
                        lambda item: item.state not in ('done', 'cancel')
                        and not item.move_line_ids.filtered(
                            lambda line: line.state not in ('done', 'cancel')
                        )
                    ):
                        move_lines_to_create.append({
                            'company_id': picking.company_id.id,
                            'picking_id': picking.id,
                            'move_id': move.id,
                            'product_id': move.product_id.id,
                            'product_uom_id': move.product_uom.id,
                            'location_id': move.location_id.id,
                            'location_dest_id': move.location_dest_id.id,
                            'source_location_id': move.location_id.id,
                            'quantity': 0.0,
                            'picked': False,
                        })
                    if move_lines_to_create:
                        self.env['stock.move.line'].create(move_lines_to_create)

                for move in picking.move_ids:
                    active_lines = move.move_line_ids.filtered(
                        lambda line: line.state not in ('done', 'cancel')
                    )
                    if len(active_lines) > 1:
                        # A Receipt uses one working line per stock move.
                        active_lines[1:].unlink()

                # Check Availability must not prefill the received quantity.
                # The actual receipt quantity is entered by the warehouse user.
                picking.move_line_ids.filtered(
                    lambda line: line.state not in ('done', 'cancel')
                ).write({'quantity': 0.0})

            for move in picking.move_ids:
                for line in move.move_line_ids:
                    pass  # debug print removed for performance
                    if line.lot_id:
                        pass  # debug print removed for performance
                        pass  # debug print removed for performance
                        line.write({
                            'source_location_id': line.lot_id.location_id.id or line.location_id.id,
                            'product_lot_id': line.lot_id.id,
                        })

        for picking in package_transfer_pickings:
            picking.internal_transfer_order_id._sync_transfer_package_levels(
                picking
            )

        # Match the PO Receipt operator flow: once Check Availability runs,
        # a transfer-in receipt is ready to process even though its actual
        # received quantity remains zero until entered by the operator.
        self.filtered(
            lambda picking: (
                picking.internal_transfer_order_id
                and picking.internal_transfer_leg == "receipt"
            )
        )._compute_wms_state()

        return res

    def action_mark_todo_and_check_availability(self):
        storage_receipts_without_putaway = self.filtered(
            lambda picking: (
                picking.internal_transfer_order_id
                and picking.internal_transfer_leg == 'receipt'
                and picking.picking_type_name in ('Storage', 'Store Finished Product')
                and not picking.putaway_responsible_ids
            )
        )
        for picking in storage_receipts_without_putaway:
            creator = picking.internal_transfer_order_id.create_uid
            if creator:
                picking.sudo().write({'putaway_responsible_ids': [(4, creator.id)]})

        to_confirm = self.filtered(lambda picking: picking.state == 'draft')
        if to_confirm:
            to_confirm.action_confirm()
            pickings_to_assign = to_confirm.filtered(
                lambda picking: not picking._is_manual_bad_stock_pick()
            )
            if pickings_to_assign:
                pickings_to_assign.action_assign()

        return True

    def _is_manual_bad_stock_pick(self):
        self.ensure_one()
        order = self.internal_transfer_order_id
        return bool(
            order
            and self.internal_transfer_leg == 'pick'
            and order._is_bad_stock_destination()
        )

    def action_confirm_shipment(self):
        self.ensure_one()

        is_transfer_shipment_ito_delivery = bool(
            self.internal_transfer_order_id
            and self.internal_transfer_order_id.adt_transaction_type == 'Transfer Shipment'
            and self.internal_transfer_leg == 'delivery'
            and self.picking_type_id.code == 'internal'
            and self.adt_type == 'Transfer Shipment'
        )
        has_transfer_shipment_quantity_difference = bool(
            is_transfer_shipment_ito_delivery
            and any(
                float_compare(
                    move.shipped_qty,
                    move.quantity,
                    precision_rounding=move.product_uom.rounding,
                ) != 0
                for move in self.move_ids
            )
        )
        from_transfer_shipment_staging = self.env.context.get(
            'transfer_shipment_completed_from_staging'
        )
        if (
            is_transfer_shipment_ito_delivery
            and not from_transfer_shipment_staging
            and (self.shipment_information == 'partial' or has_transfer_shipment_quantity_difference)
        ):
            raise UserError(_(
                'Periksa dokumen pada Shipment Transfer Completed dengan tombol Complete Shipment sebelum menyelesaikan quantity yang berbeda.'
            ))

        if not self.shipment_information:
            raise UserError(_("Shipment Information is required."))

        if self.shipment_information == "full_shipment":
            self.wms_state = "done"
            if (
                self.internal_transfer_order_id
                and self.internal_transfer_order_id.adt_transaction_type in ('Shipment Consignment', 'Transfer Shipment')
                and self.internal_transfer_leg == 'delivery'
                and self.picking_type_id.code == 'internal'
            ):
                self.internal_transfer_order_id.action_auto_validate_transfer_out_receipt(
                    shipment_picking=self,
                )
            return

        is_transfer_shipment_ito_delivery = bool(
            self.internal_transfer_order_id
            and self.internal_transfer_order_id.adt_transaction_type == 'Transfer Shipment'
            and self.internal_transfer_leg == 'delivery'
            and self.picking_type_id.code == 'internal'
        )
        if is_transfer_shipment_ito_delivery:
            # A shortage creates a draft return for the unshipped quantity,
            self._generate_return_from_actual_qty()
            self.wms_state = "return_shipment"
            self.internal_transfer_order_id.action_auto_validate_transfer_out_receipt(
                shipment_picking=self,
            )
            return

        self._generate_return_from_actual_qty()

        self.wms_state = "return_shipment"
        if (
            self.internal_transfer_order_id
            and self.internal_transfer_order_id.adt_transaction_type in ('Shipment Consignment', 'Transfer Shipment')
            and self.internal_transfer_leg == 'delivery'
            and self.picking_type_id.code == 'internal'
        ):
            self.internal_transfer_order_id.action_auto_validate_transfer_out_receipt(
                shipment_picking=self,
            )

    def _get_over_receipt_warehouse_partner(self):
        self.ensure_one()
        ref_no = (self.ref_sotr or '').strip()
        if not ref_no:
            return self.env['res.partner'].browse()

        transaction_type = self.over_receipt_transaction_type or 'receipt_sotr'
        if transaction_type == 'receipt_sotr':
            staging_model, reference_field = 'acumatica.transfer.line', 'receipt_nbr'
        elif transaction_type == 'inventory_receive':
            staging_model, reference_field = 'acumatica.inventory.recieved.line', 'reference_nbr'
        else:
            return self.env['res.partner'].browse()

        staging = self.env[staging_model].search(
            [(reference_field, '=', ref_no), ('stock_lebih', '=', True)],
            order='id desc',
            limit=1,
        )
        if not staging:
            return self.env['res.partner'].browse()

        # Supplier / Customer partner follows the source Warehouse, not
        # Warehouse Dest (which is the receipt destination warehouse).
        source_warehouse_code = (staging.warehouse_code or '').strip().upper()
        if not source_warehouse_code:
            return self.env['res.partner'].browse()
        warehouse_code = source_warehouse_code.split('-', 1)[0].strip()
        if not warehouse_code:
            return self.env['res.partner'].browse()

        LocationMapping = self.env['stock.location.acumatica']
        mapping = LocationMapping.search([
            ('code', '=', source_warehouse_code),
            ('is_active', '=', True),
            ('odoo_building_id', '!=', False),
        ], limit=1)
        warehouse = mapping.odoo_building_id
        if not warehouse:
            warehouse = self.env['stock.warehouse'].search([
                ('code', '=', warehouse_code),
                ('company_id', '=', self.company_id.id),
            ], limit=1)

        partner = warehouse.partner_id if warehouse else self.env['res.partner'].browse()
        if partner and partner.partner_type == 'warehouse':
            return partner
        return self.env['res.partner'].search([
            ('name', '=', warehouse_code),
            ('partner_type', '=', 'warehouse'),
            ('company_id', 'in', [self.company_id.id, False]),
        ], limit=1)

    def action_update_over_receipt(self):
        self.ensure_one()
        if not self.stock_lebih:
            raise UserError(_('Update Receipt hanya tersedia untuk dokumen Over-Receipt.'))
        if self.approval_state != 'approved':
            raise UserError(_('Dokumen harus disetujui sebelum Update Receipt.'))
        if not (self.ref_sotr or '').strip():
            raise UserError(_('Ref. No. Document wajib diisi sebelum Update Receipt.'))
        if self.wms_state != 'waiting_response':
            raise UserError(_('Dokumen tidak sedang menunggu approval/penerimaan.'))

        transaction_type = self.over_receipt_transaction_type or 'receipt_sotr'
        if transaction_type == 'receipt_sotr':
            staging_model = 'acumatica.transfer.line'
            reference_field = 'receipt_nbr'
            source_label = _('SOTR')
        elif transaction_type == 'inventory_receive':
            staging_model = 'acumatica.inventory.recieved.line'
            reference_field = 'reference_nbr'
            source_label = _('Inventory Receive')
        else:
            raise UserError(_('Pilih Tipe Transaksi Over-Receipt terlebih dahulu.'))

        Staging = self.env[staging_model]
        staging = Staging.search(
            [(reference_field, '=', self.ref_sotr.strip()), ('stock_lebih', '=', True)],
            order='id desc',
            limit=1,
        )
        if not staging:
            return self._over_receipt_quantity_warning(
                _('Data %s Over-Receipt %s belum ditemukan di staging.')
                % (source_label, self.ref_sotr)
            )

        api_quantities = {}
        for line in staging.product_line_ids:
            inventory_id = (line.inventory_id or '').strip()
            if inventory_id:
                api_quantities[inventory_id] = (
                    api_quantities.get(inventory_id, 0.0)
                    + staging._parse_float(line.product_uom_qty)
                )

        document_quantities = {}
        for move in self.move_ids:
            inventory_id = (move.product_id.default_code or '').strip()
            if inventory_id:
                document_quantities[inventory_id] = (
                    document_quantities.get(inventory_id, 0.0) + move.quantity
                )

        mismatches = []
        inventory_ids = set(api_quantities) | set(document_quantities)
        for inventory_id in sorted(inventory_ids):
            product_moves = self.move_ids.filtered(
                lambda move: (move.product_id.default_code or '').strip() == inventory_id
            )
            product_name = (
                product_moves[:1].product_id.default_code
                if product_moves else inventory_id
            )
            rounding = product_moves[:1].product_uom.rounding if product_moves else 0.01
            api_qty = api_quantities.get(inventory_id, 0.0)
            document_qty = document_quantities.get(inventory_id, 0.0)
            if float_compare(api_qty, document_qty, precision_rounding=rounding) != 0:
                mismatches.append(
                    _('Product: %(product)s\nQty di API: %(api_qty)s\nQty di Dokumen: %(document_qty)s')
                    % {
                        'product': product_name,
                        'api_qty': f'{api_qty:g}',
                        'document_qty': f'{document_qty:g}',
                    }
                )

        if mismatches:
            message = _(
                'Dokumen ini tidak bisa di-update karena ada perbedaan quantity:\n\n%s'
            ) % '\n\n'.join(mismatches)
            return self._over_receipt_quantity_warning(message)

        return self.with_context(over_receipt_update=True).button_validate()

    def action_approve(self):
        self.ensure_one()
        if self.stock_lebih and not (self.ref_sotr or '').strip():
            raise UserError(_('Ref. No. Document wajib diisi sebelum dokumen Over-Receipt dapat disetujui.'))
        return super().action_approve()

    def action_rollback_over_receipt_approval(self):
        self.ensure_one()
        if not self.stock_lebih:
            raise UserError(_('Rollback approval hanya tersedia untuk dokumen Over-Receipt.'))
        if not self.env.user.has_group('stock.group_stock_manager'):
            raise UserError(_('Hanya Stock Manager yang dapat melakukan rollback approval.'))
        if self.state in ('done', 'cancel'):
            raise UserError(_('Approval tidak dapat di-rollback setelah dokumen selesai atau dibatalkan.'))
        request = self.approval_request_id
        if not request or request.state != 'approved':
            raise UserError(_('Rollback hanya dapat dilakukan pada dokumen yang sudah disetujui.'))

        request.line_ids.write({'state': 'waiting', 'action_date': False})
        request.write({'state': 'waiting'})
        self.message_post(body=_('Approval di-rollback. Ref. No. Document dapat diperiksa dan diperbarui.'))
        return {'type': 'ir.actions.client', 'tag': 'reload'}

    @api.model
    def _over_receipt_quantity_warning(self, message):
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Update Receipt belum dapat diproses'),
                'message': message,
                'type': 'warning',
                'sticky': True,
            },
        }

    def _check_delivery_orders_pack_wave_splits(self):
        """Wait for unfinished Pick/Pack fragments created by wave splitting.

        Wave split siblings are tracked explicitly on ``stock.picking``. Using
        that relation avoids treating unrelated pickings with similar move
        links as fragments of the same wave split.
        """
        for delivery in self.filtered(
            lambda picking: (
                picking.picking_type_id.name == 'Delivery Orders'
                and picking.state not in ('done', 'cancel')
            )
        ):
            source_pack_moves = delivery.move_ids.move_orig_ids.filtered(
                lambda move: move.picking_id.picking_type_id.name == 'Pack'
            )
            source_pack_pickings = source_pack_moves.mapped('picking_id')
            wave_pack_pickings = self.env['stock.picking']
            for source_pack in source_pack_pickings:
                split_root = source_pack.wave_split_parent_id or source_pack
                if split_root.has_wave_splits:
                    wave_pack_pickings |= split_root | split_root.wave_split_ids
            wave_pack_moves = wave_pack_pickings.mapped('move_ids').filtered(
                lambda move: move.picking_id.picking_type_id.name == 'Pack'
            )

            # Traverse the direct Pack source even when it was not itself
            # split, so we can detect whether its originating Pick was split.
            source_pick_moves = (source_pack_moves | wave_pack_moves).mapped(
                'move_orig_ids'
            ).filtered(lambda move: move.picking_id.picking_type_id.name == 'Pick')
            wave_pick_pickings = self.env['stock.picking']
            source_pickings = source_pick_moves.mapped('picking_id')
            for source_pick in source_pickings:
                split_root = source_pick.wave_split_parent_id or source_pick
                if split_root.has_wave_splits:
                    wave_pick_pickings |= split_root | split_root.wave_split_ids
            wave_pick_moves = wave_pick_pickings.mapped('move_ids').filtered(
                lambda move: move.picking_id.picking_type_id.name == 'Pick'
            )
            wave_pack_moves |= wave_pick_moves.mapped(
                'move_dest_ids'
            ).filtered(lambda move: move.picking_id.picking_type_id.name == 'Pack')

            wave_pack_pickings |= wave_pack_moves.mapped('picking_id')
            wave_pickings = wave_pick_pickings

            wave_pickings_to_check = (wave_pickings | wave_pack_pickings).filtered(
                lambda picking: (
                    picking.picking_type_id.name in ('Pick', 'Pack')
                )
            )
            unfinished_pickings = wave_pickings_to_check.filtered(
                lambda picking: picking.state not in ('done', 'cancel')
            )

            if unfinished_pickings:
                transfer_names = '\n'.join(
                    f'- Origin: {picking.origin or "-"}, Seri Dokumen: {picking.name}'
                    for picking in unfinished_pickings.sorted('name')
                )
                raise UserError(_(
                    "Delivery Orders belum dapat divalidasi. Selesaikan semua "
                    "pecahan transfer Pick dan Pack terkait terlebih dahulu:\n%s"
                ) % transfer_names)

    def _prepare_validate_picking(self):
        """Run pre-validation checks grouped by the picking operation type."""
        self.ensure_one()
        if self.adt_is_document_only:
            return

        picking_type_name = self.picking_type_id.name or ''
        if 'Pick' in picking_type_name:
            # Pick and Pick Components share these checks before Odoo moves stock.
            self._check_validate_requirements()
            self._check_pick_quantity_vs_demand()
            self._check_pick_confirmation_quantity()
            self._apply_confirmation_qty_to_quantity_pick()
        if picking_type_name == 'Pack':
            self._check_pick_quantity_vs_demand()
        if picking_type_name in ('Delivery Orders', 'Internal Transfer'):
            self._check_validate_delivery_requirements()
            self._apply_confirmation_qty_to_quantity_delivery()

        self.update({
            'adt_actual_qty': sum(self.move_ids.mapped('quantity'))
        })

        if picking_type_name in ('Pick', 'Pick Components', 'Pack', 'Delivery Orders'):
            self._assign_status_ba()

        if picking_type_name in ('Storage', 'Store Finished Product'):
            # Storage validation depends on putaway, not picker status.
            self._check_putaway_status_requirements()
            self.move_line_ids._update_move_picked()
        elif (
            picking_type_name in ('Receipts', 'Receipt Internal')
            and not self.is_ito_internal_transfer
        ):
            self._check_putaway_status_requirements()
            self._check_picker_status_requirements()

        if picking_type_name not in (
            'Pick', 'Receipts', 'Receipt Internal', 'Storage', 'Store Finished Product'
        ):
            for move in self.move_ids:
                for line in move.move_line_ids:
                    line.write({
                        'confirmation_location_code': str(line.location_id.unique_code or '').strip(),
                        'confirmation_lot_code': str(line.lot_id.name or '').strip(),
                        'matching': 'match',
                    })

    def _post_validate_picking_by_type(self, existing_backorder_ids):
        """Apply downstream updates grouped by the validated document type."""
        self.ensure_one()
        if (
            "Pick Components" in (self.picking_type_name or "")
            and self.state == 'done'
            and (self.backorder_id or self.backorder_ids)
        ):
            # Odoo copies picking fields when creating a backorder. Clear
            # Qty Dipenuhi only on new Pick Components backorders.
            if existing_backorder_ids is not None:
                backorders = self.env['stock.picking'].search([
                    ('backorder_id', '=', self.id),
                ])
                new_backorders = backorders.filtered(
                    lambda backorder: backorder.id not in
                    existing_backorder_ids
                    and backorder.picking_type_id.name == 'Pick Components'
                )
                if new_backorders:
                    new_backorders.write({'adt_actual_qty': 0.0})

            # Raw material moves belong to the MO and may not have a
            # picking_id. Keep the related moves to recover lot data from
            # completed MO moves, but only add lines to active backorder
            # moves. A zero-quantity line on a done move would make Odoo
            related_component_moves = self.move_ids.move_dest_ids.filtered(
                lambda move: bool(move.raw_material_production_id)
            )
            component_moves = related_component_moves.filtered(
                lambda move: (
                    move.raw_material_production_id.state not in ('done', 'cancel')
                    and move.state not in ('done', 'cancel')
                )
            )
            for move in component_moves:
                finished_lines = move.move_line_ids.filtered(
                    lambda line: line.mo_status == 'finished'
                )
                related_finished_lines = finished_lines | related_component_moves.filtered(
                    lambda related_move: (
                        related_move != move
                        and related_move.product_id == move.product_id
                        and move.raw_material_production_id.procurement_group_id
                        and related_move.raw_material_production_id.procurement_group_id
                        == move.raw_material_production_id.procurement_group_id
                    )
                ).move_line_ids.filtered(
                    lambda line: line.mo_status == 'finished'
                )
                if not related_finished_lines:
                    continue

                working_lines = move.move_line_ids.filtered(
                    lambda line: (
                        line.state not in ('done', 'cancel')
                        and line.mo_status != 'finished'
                    )
                )

                source_moves = self.move_ids.filtered(
                    lambda source_move: move in source_move.move_dest_ids
                )
                lot_values = {}
                for source_line in source_moves.move_line_ids:
                    lot_id = source_line.lot_id.id or False
                    lot_name = source_line.lot_id.name or source_line.lot_name or False
                    if lot_id or lot_name:
                        lot_values[(lot_id, lot_name)] = True

                # If the transfer line has no lot, preserve it from a
                # finished line on this move or its related completed MO
                # move, keeping the new line traceable.
                if not lot_values:
                    for finished_line in related_finished_lines:
                        lot_id = finished_line.lot_id.id or False
                        lot_name = finished_line.lot_id.name or finished_line.lot_name or False
                        lot_values[(lot_id, lot_name)] = True

                if not lot_values:
                    lot_values[(False, False)] = True

                for lot_id, lot_name in lot_values:
                    matching_working_line = working_lines.filtered(
                        lambda line: (
                            line.lot_id.id == lot_id
                            and (line.lot_id.name or line.lot_name or False) == lot_name
                        )
                    )
                    if matching_working_line:
                        continue
                    line_vals = move._prepare_move_line_vals(quantity=0.0)
                    line_vals.update({
                        'quantity': 0.0,
                        'lot_id': lot_id,
                        'lot_name': lot_name,
                        'mo_status': 'unfinished',
                        'picked': False,
                    })
                    self.env['stock.move.line'].create(line_vals)

        elif "Pick" in (self.picking_type_name or "") and "Components" not in (self.picking_type_name or ""):
            next_pickings = self.move_ids.move_dest_ids.mapped("picking_id").filtered(
                lambda picking: picking.picking_type_name == "Pack"
            )
            next_pickings.write({
                'adt_actual_qty': 0.0,

            })

            # Several Pick moves can point to one Pack move after Odoo merges
            # the downstream moves. Aggregate their confirmed quantities
            # before writing, otherwise the last Pick move overwrites the
            # quantities contributed by the earlier moves.
            pack_demand_by_move = {}
            for move in self.move_ids:
                for dest_move in move.move_dest_ids.filtered(
                    lambda m: m.picking_id.picking_type_name == "Pack"
                ):
                    confirmation_qty = move.product_uom._compute_quantity(
                        move.confirmation_quantity,
                        dest_move.product_uom,
                        round=False,
                    )
                    pack_demand_by_move[dest_move.id] = (
                        dest_move,
                        pack_demand_by_move.get(dest_move.id, (dest_move, 0.0))[1]
                        + confirmation_qty,
                    )

            for dest_move, confirmation_qty in pack_demand_by_move.values():
                dest_move.write({'product_uom_qty': confirmation_qty})

        elif 'Pack' in (self.picking_type_name or ""):
            next_pickings = self.move_ids.move_dest_ids.mapped("picking_id").filtered(
                lambda picking: picking.picking_type_name == "Delivery Orders"
            )
            next_pickings.write({
                'adt_actual_qty': 0.0
            })

            for move in self.move_ids:
                for dest_move in move.move_dest_ids.filtered(
                    lambda m: m.picking_id.picking_type_name == "Delivery Orders"
                ):
                    packaged_qty = sum(
                        ml.quantity
                        for ml in dest_move.move_line_ids
                        if ml.package_id
                    )

                    dest_move.write({
                        "unpack_quantity": dest_move.quantity - packaged_qty
                    })

        elif 'Delivery Orders' in (self.picking_type_name or ""):
            for move in self.move_ids:
                move._compute_remaining_package_qty()

    def _post_validate_incoming_receipt(self, storage_pickings_by_origin):
        """Update the linked Storage transfer after an incoming receipt."""
        self.ensure_one()
        if self.picking_type_id.code != "incoming":
            return

        self._check_putaway_quantity_vs_demand()

        origin = self.origin or self.name
        if origin not in storage_pickings_by_origin:
            storage_pickings_by_origin[origin] = self.env["stock.picking"].search([
                ("origin", "ilike", origin),
                ("picking_type_id.code", "=", "internal"),
            ], limit=1)
        storage_pickings = storage_pickings_by_origin[origin]

        total_qty = sum(self.move_ids.mapped('product_uom_qty'))

        self.write({
            'adt_total_qty': total_qty
        })

        storage_pickings.write({
            "adt_dest_location_id": self.adt_dest_location_id,
            "adt_type": self.adt_type,
            "note" : self.note,
        })

        receipt_moves_by_product = {}
        for receipt_move in self.move_ids:
            receipt_moves_by_product.setdefault(
                receipt_move.product_id.id,
                receipt_move,
            )

        for storage in storage_pickings:
            for storage_move in storage.move_ids:
                receipt_move = receipt_moves_by_product.get(
                    storage_move.product_id.id
                )

                if receipt_move:
                    storage_move.write({
                        "product_note": receipt_move.product_note,
                    })

    def _post_validate_over_receipts(self):
        """Apply extra header updates for approved over-receipt validation."""
        if self.env.context.get('over_receipt_update'):
            completed_over_receipts = self.filtered(
                lambda picking: picking.stock_lebih and picking.state == 'done'
            )
            for picking in completed_over_receipts:
                ref_no = (picking.ref_sotr or '').strip()
                vals = {}
                if ref_no and picking.origin != ref_no:
                    vals['origin'] = ref_no
                if not picking.adt_type:
                    transaction_type_labels = {
                        'receipt_sotr': _('Receipt SOTR'),
                        'inventory_receive': _('Inventory Receive'),
                    }
                    transaction_type_label = transaction_type_labels.get(
                        picking.over_receipt_transaction_type
                    )
                    if transaction_type_label:
                        vals['adt_type'] = transaction_type_label
                if not picking.partner_id:
                    warehouse_partner = picking._get_over_receipt_warehouse_partner()
                    if warehouse_partner:
                        vals['partner_id'] = warehouse_partner.id
                if vals:
                    picking.sudo().write(vals)

    def button_validate(self):
        # Validation performs internal writes on the picking (for example,
        # updating adt_actual_qty and the picking state). Keep those writes
        # separate from direct Operator edits, which remain restricted to the
        # permitted notebook fields in write().
        self = self.with_context(
            _tijari_operator_validation_write_token=_OPERATOR_VALIDATION_WRITE_TOKEN,
        )
        self._check_delivery_orders_pack_wave_splits()
        if not self.env.context.get('over_receipt_update'):
            over_receipts = self.filtered('stock_lebih')
            for picking in over_receipts:
                if picking.state in ('done', 'cancel'):
                    continue
                if picking.approval_state == 'approved':
                    raise UserError(_(
                        'Gunakan tombol Update Receipt untuk menyelesaikan dokumen Over-Receipt.'
                    ))
                if picking.approval_request_id:
                    if picking.approval_state != 'rejected':
                        raise UserError(_(
                            'Dokumen Over-Receipt sudah dikirim untuk approval dan belum disetujui.'
                        ))
                    # Keep the rejected request as history, then let Validate
                    # create a fresh request for the corrected quantities.
                    picking.approval_request_id = False

                approval_type = picking.approval_type_id or self.env.ref(
                    'tijari_wms_18.approval_type_over_receipt', raise_if_not_found=False,
                )
                if not approval_type:
                    raise UserError(_('Approval Type Discrepancy Quantity belum dikonfigurasi.'))
                if not picking.approval_type_id:
                    picking.approval_type_id = approval_type
                if not approval_type._get_approval_lines(0.0):
                    raise UserError(_(
                        'Tambahkan approver pada Approval Type %s terlebih dahulu.'
                    ) % approval_type.display_name)
                picking.action_submit_approval()

            if over_receipts:
                return {'type': 'ir.actions.client', 'tag': 'reload'}

        document_only_pickings = self.filtered(
            lambda picking: picking._is_document_only_stock_flow()
        )
        for picking in document_only_pickings.filtered(lambda item: item.state not in ('done', 'cancel')):
            picking._adt_preserve_document_only_destination()
            picking._check_document_only_outbound_stock()
            if picking.state == 'draft':
                picking.action_confirm()
            if picking.state in ('confirmed', 'waiting', 'assigned'):
                picking.action_assign()
            picking._adt_preserve_document_only_destination()
            picking._set_document_only_done_quantities()

        for picking in self:
            picking._prepare_validate_picking()

        for picking in self.filtered(
            lambda item: (
                not item.adt_is_document_only
                and item.state not in ('done', 'cancel')
                and item.picking_type_id.name == 'Receipts'
            )
        ):
            move_lines_to_pack = picking._package_move_lines()
            if move_lines_to_pack:
                picking.action_put_in_pack(
                    move_lines_to_pack=move_lines_to_pack
                )

        pick_components = self.filtered(
            lambda picking: picking.picking_type_id.name == 'Pick Components'
        )
        existing_pick_components_backorders = {
            picking.id: set(picking.backorder_ids.ids)
            for picking in pick_components
        }

        if document_only_pickings:
            res = super(StockPicking, self.with_context(skip_sanity_check=True)).button_validate()
        else:
            res = super().button_validate()

        document_only_pickings._adt_preserve_document_only_destination()

        storage_pickings_by_origin = {}
        for rec in self:

            is_document_only = rec.adt_is_document_only
            if is_document_only:
                continue
            is_receipt_putaway = (
                rec.picking_type_id.name in ('Receipts', 'Receipt Internal', 'Storage', 'Store Finished Product')
                and not rec.is_ito_internal_transfer
            )
            for line in rec.move_line_ids:
                if not is_receipt_putaway:
                    line.lot_name = line.lot_id.name if line.lot_id else line.lot_name
                if not is_receipt_putaway and not line.lot_name:
                    raise UserError(_("Validation blocked.\n Lot not Found Please generate lot for all lines before validating the picking."))

            if is_receipt_putaway:
                rec._check_putaway_status_requirements()
                if rec.picking_type_id.name not in ('Storage', 'Store Finished Product'):
                    rec._check_picker_status_requirements()
            else:
                rec._check_validate_requirements()
            operation_category = rec.picking_type_id.operation_category

            # Hanya enforce untuk PUT dan DELIVERY
            if not is_receipt_putaway and operation_category in ['put', 'delivery']:
                for line in rec.move_line_ids:
                    # Jika belum dicek (invisible), tidak dianggap ok
                    if line.matching != 'match':
                        raise UserError(_(
                            "Validation blocked.\n\n"
                            "Line:\n"
                            f"- Product: {line.product_id.display_name}\n"
                            f"- Qty: {line.quantity or line.product_uom_qty}\n\n"
                            "Status: ❌ NOT MATCH\n\n"
                            "Silakan pastikan scan location dan/atau lot sudah benar."
                        ))

            rec._post_validate_picking_by_type(
                existing_pick_components_backorders.get(rec.id)
            )

            # Only a DO that is actually done waits for the shipment data.
            # When super() returns the backorder wizard, the DO is not done
            # yet; the wizard calls button_validate again once it is.
            if (
                rec.picking_type_name in ['Delivery Orders']
                and rec.adt_type in ['Sales Order Shipment', 'SO Shipment']
                and rec.state == 'done'
            ):
                rec.wms_state = 'waiting_response'

            if (
                rec.internal_transfer_order_id
                and rec.internal_transfer_leg == 'delivery'
                and rec.adt_type in ('Shipment Consignment', 'Transfer Shipment')
                and rec.picking_type_id.code == 'internal'
                and rec.state == 'done'
            ):
                rec.wms_state = 'waiting_response'

            if (
                rec.state == "done"
                and rec.return_id
                and rec.return_id.wms_state == "return_shipment"
            ):

                rec.return_id.wms_state = "done"

            rec._post_validate_incoming_receipt(storage_pickings_by_origin)

        self._post_validate_over_receipts()

        return res

    def _apply_confirmation_qty_to_quantity_pick(self):
        for move in self.move_ids:
            for line in move.move_line_ids:
                confirmation_qty = line.confirmation_quantity

                line.quantity_shadow = line.quantity
                line.quantity = confirmation_qty

    def _apply_confirmation_qty_to_quantity_delivery(self):
        for move in self.move_ids:
            for line in move.move_line_ids:
                confirmation_qty = line.so_confirmation_quantity

                line.quantity_shadow = line.quantity
                line.quantity = confirmation_qty

    def _check_pick_quantity_vs_demand(self):
        for picking in self:
            for move in picking.move_ids.filtered(lambda item: item.state != 'cancel'):
                diff_qty = move.difference_quantity
                demand_qty = move.product_uom_qty
                picked_qty = move.quantity
                rounding = move.product_uom.rounding if move.product_uom else 0.01
                comparison = float_compare(
                    picked_qty,
                    demand_qty,
                    precision_rounding=rounding,
                )
                if comparison > 0:
                    raise UserError(
                        _(
                            "Product: %s\n"
                            "Lot: %s\n"
                            "Stored Qty: %s\n"
                            "Demand: %s\n\n"
                            "Quantity exceeds demand."
                        ) % (
                            move.product_id.display_name,
                            move.lot_ids.name or "-",
                            picked_qty,
                            demand_qty,
                        )
                    )

    def _check_pick_confirmation_quantity(self):
        for picking in self:

            for line in picking.move_line_ids:
                if (
                    picking.picking_type_id.name in ('Pick', 'Pick Components')
                    and line.pick_status == 'unfinished'
                    and line.confirmation_quantity == 0
                ):
                    continue

                if line.confirmation_quantity <= 0:
                    raise UserError(_(
                        "Qty Diambil tidak boleh 0.\n\n"
                        "Product: %s"
                    ) % line.product_id.display_name)

                if line.confirmation_quantity > line.quantity:
                    raise UserError(_(
                        "Qty Diambil tidak boleh lebih besar "
                        "dari Qty Diterima.\n\n"
                        "Product: %s\n"
                        "Qty Diterima: %s\n"
                        "Qty Diambil: %s"
                    ) % (
                        line.product_id.display_name,
                        line.quantity,
                        line.confirmation_quantity,
                    ))

    def _check_delivery_quantity_vs_demand(self):
        for picking in self:
            has_discrepancy = False
            for move in picking.move_ids.filtered(lambda item: item.state != 'cancel'):
                diff_qty = move.product_uom_qty - move.so_confirmation_quantity
                demand_qty = move.product_uom_qty
                delivered_qty = move.so_confirmation_quantity
                rounding = move.product_uom.rounding if move.product_uom else 0.01
                comparison = float_compare(
                    delivered_qty,
                    demand_qty,
                    precision_rounding=rounding,
                )
                if comparison > 0:
                    raise UserError(
                        _(
                            "Product: %s\n"
                            "Lot: %s\n"
                            "Qty Dikirim: %s\n"
                            "Qty Total: %s\n\n"
                            "Qty Dikirim melebihi Qty Total."
                        ) % (
                            move.product_id.display_name,
                            move.lot_ids.name or "-",
                            delivered_qty,
                            demand_qty,
                        )
                    )

                if not float_is_zero(
                    diff_qty,
                    precision_rounding=rounding,
                ):
                    has_discrepancy = True

            picking.status_ba = 'discrepancy' if has_discrepancy else 'conform'

    def _assign_status_ba(self):
        for picking in self:
            demand_qty = picking.adt_total_qty
            picked_qty = picking.adt_actual_qty
            rounding = 0.01
            diff_qty = demand_qty - picked_qty

            if not float_is_zero(
                diff_qty,
                precision_rounding=rounding,
            ):
                picking.status_ba = 'discrepancy'
            else:
                picking.status_ba = 'conform'    

    def _check_putaway_quantity_vs_demand(self):
        for picking in self:
            if picking.picking_type_id.name not in ('Receipts', 'Receipt Internal', 'Storage', 'Store Finished Product'):
                continue

            has_discrepancy = False
            for move in picking.move_ids.filtered(lambda item: item.state != 'cancel'):
                demand_qty = move.product_uom_qty
                putaway_qty = move.confirmation_quantity
                rounding = move.product_uom.rounding if move.product_uom else 0.01
                comparison = float_compare(
                    putaway_qty,
                    demand_qty,
                    precision_rounding=rounding,
                )
                if comparison > 0:
                    raise UserError(
                        _(
                            "Product: %s\n"
                            "Lot: %s\n"
                            "Stored Qty: %s\n"
                            "Demand: %s\n\n"
                            "Quantity exceeds demand."
                        ) % (
                            move.product_id.display_name,
                            move.lot_ids.name or "-",
                            putaway_qty,
                            demand_qty,
                        )
                    )
                if comparison < 0:
                    has_discrepancy = True

            picking.status_ba = 'discrepancy' if has_discrepancy else 'conform'

    def _check_validate_requirements(self):
        self.ensure_one()
        _logger.info("Check Validate on = %s", self.id)
        # The ITO delivery leg replaces the old Delivery Order. It is an
        # internal stock move, not a receiving/putaway operation, regardless
        # of whether the configured operation type still has a legacy name.
        if self.is_ito_internal_transfer:
            return
        if self.picking_type_id.name in ('Storage', 'Store Finished Product'):
            return self._check_putaway_status_requirements()
        if self.picking_type_id.name in ('Receipts', 'Receipt Internal', 'Internal Transfers'):
            return self._check_putaway_status_requirements() and self._check_picker_status_requirements()

        if self.picking_type_name not in ['Pick', 'Pick Internal', 'Pick Components']:
            return

        active_moves = self.move_ids.filtered(
            lambda move: move.state != "cancel"
        )

        is_pick_operation = self.picking_type_id.name in ('Pick', 'Pick Components')
        is_pick_components = self.picking_type_id.name == 'Pick Components'

        def is_zero_qty_unfinished_line(line):
            return (
                is_pick_operation
                and line.pick_status == 'unfinished'
                and line.confirmation_quantity == 0
            )

        unpicked_moves = active_moves.filtered(
            lambda move: (
                not is_pick_components
                and not move.picked
                and not (
                    is_pick_operation
                    and move.move_line_ids
                    and all(is_zero_qty_unfinished_line(line) for line in move.move_line_ids)
                )
            )
        )

        unmatched_move_lines = active_moves.move_line_ids.filtered(
            lambda line: (
                not is_pick_components
                and line.matching != "match"
                and not is_zero_qty_unfinished_line(line)
            )
        )

        unfinished_move_lines = active_moves.move_line_ids.filtered(
            lambda line: line.pick_status != "finished"
            and (
                not is_pick_operation
                or line.confirmation_quantity > 0
            )
        )

        error_messages = []

        if unpicked_moves:
            products = "\n".join(
                f"- {move.product_id.display_name}"
                for move in unpicked_moves
            )

            error_messages.append(
                (
                    "Semua product harus dalam kondisi picked.\n"
                    "Produk yang belum Terambil:\n%s"
                )
                % products
            )

        if unmatched_move_lines:
            lines = "\n".join(
                "- %s | Lot/Serial: %s | Matching: %s"
                % (
                    line.product_id.display_name,
                    line.lot_id.name or line.lot_name or "-",
                    dict(line._fields["matching"].selection).get(
                        line.matching,
                        line.matching or "-"
                    ),
                )
                for line in unmatched_move_lines
            )

            error_messages.append(
                (
                    "Semua product harus memiliki status matching "
                    "'Match'.\n"
                    "Detail produk yang belum match:\n%s"
                )
                % lines
            )

        if unfinished_move_lines:
            lines = "\n".join(
                "- %s | Lot/Serial: %s | Status: %s"
                % (
                    line.product_id.display_name,
                    line.lot_id.name or line.lot_name or "-",
                    dict(line._fields["pick_status"].selection).get(
                        line.pick_status,
                        line.pick_status or "-"
                    ),
                )
                for line in unfinished_move_lines
            )

            error_messages.append(
                (
                    "Pastikan semua status barang Finished "
                    "\n"
                    "Detail produk yang belum Finished:\n%s"
                )
                % lines
            )


        if error_messages:
            raise UserError("\n\n".join(error_messages))

    def _check_validate_delivery_requirements(self):
        self.ensure_one()

        active_moves = self.move_ids.filtered(
            lambda move: move.state != "cancel"
        )

        unfinished_unpacked_items = active_moves.filtered(
            lambda move: move.remaining_package_qty != 0 and move.status_check != "finished"
        )

        unfinished_packed_items = self.package_level_ids.filtered(
            lambda line:  line.status != "finished"
        )

        error_messages = []

        if unfinished_unpacked_items:
            packages = "\n".join(
                f"- {line.product_id.name}"
                for line in unfinished_unpacked_items
            )

            error_messages.append(
                (
                    "Pastikan semua status unpack item sudah 'Finished'.\n"
                    "Unpack item belum divalidasi:\n%s"
                )
                % packages
            )
        
        if unfinished_packed_items:
            packages = "\n".join(
                f"- {line.package_id.name}"
                for line in unfinished_packed_items
            )

            error_messages.append(
                (
                    "Pastikan semua status package sudah 'Finished'.\n"
                    "Package belum divalidasi:\n%s"
                )
                % packages
            )

        if error_messages:
            raise UserError("\n\n".join(error_messages))


    def _get_acumatica_config(self):

        config = self.env["ir.config_parameter"].sudo()

        return {
            "auth_url": config.get_param("tijari.acumatica_auth_url"),
            "api_url": config.get_param("tijari.acumatica_api_url"),
            "login_endpoint": config.get_param("tijari.acumatica_endpoint_login"),
            "shipment_endpoint": config.get_param("tijari.acumatica_endpoint_shipment"),
            "username": config.get_param("tijari.acumatica_username"),
            "password": config.get_param("tijari.acumatica_password"),
            "company": config.get_param("tijari.acumatica_company"),
        }

    def action_login_acumatica(self):
        """Authenticate to Acumatica and return authenticated session."""

        config = self._get_acumatica_config()

        required = (
            "auth_url",
            "login_endpoint",
            "username",
            "password",
            "company",
        )

        for key in required:
            if not config.get(key):
                raise UserError(
                    _("Acumatica configuration '%s' is missing.") % key
                )

        login_url = (
            config["auth_url"]
            + config["login_endpoint"]
        )

        payload = {
            "name": config["username"],
            "password": config["password"],
            "company": config["company"],
        }

        session = requests.Session()

        _logger.info("=" * 80)
        _logger.info("ACUMATICA LOGIN")
        _logger.info("POST %s", login_url)

        try:

            response = session.post(
                login_url,
                json=payload,
                timeout=60,
            )

            _logger.info("Status Code : %s", response.status_code)
            _logger.info("Response    : %s", response.text)
            _logger.info("=" * 80)

            response.raise_for_status()

            return session

        except requests.exceptions.RequestException as exc:

            error_message = ""

            try:
                error_message = response.text
            except Exception:
                pass

            raise UserError(_(
                "Failed to login to Acumatica.\n\n%s"
            ) % (error_message or str(exc)))

    def action_get_shipment_completed_staging(self):
        self.ensure_one()

        ShipmentCompleted = self.env['acumatica.shipment.completed.staging']
        shipment_nbr = self.origin

        staging_data = ShipmentCompleted.search([('shipment_nbr','=',shipment_nbr)], limit=1)
        staging_data_line = staging_data.line_ids

        all_match = True
        for move in self.move_ids:
            staging_lines_for_product = staging_data_line.filtered(
                lambda line:
                    line.line_inventory_id == move.product_id.default_code
            )

            if not staging_lines_for_product:
                staging_qty = 0.0
                all_match = False

            staging_qty = sum(
                staging_lines_for_product.mapped('line_quantity')
            )

            if not staging_qty:
                staging_qty = 0.0
                all_match = False

            if staging_qty < move.quantity:
                all_match = False

            elif staging_qty > move.quantity:
                return {
                    'type': 'ir.actions.client',
                    'tag': 'display_notification',
                    'params': {
                        'title': 'Gagal Melakukan Update',
                        'message': f'Quantity {move.product_id.display_name} yang diupdate tidak boleh melebihi quatity barang yang dikirim',
                        'type': 'warning',
                        'sticky': False,
                    }
                }

            move.shipped_qty = staging_qty

        self.shipment_information = (
            "full_shipment"
            if all_match
            else "partial"
        )

        self.action_confirm_shipment()   
    def action_get_transfer_shipment_completed_staging(self):
        self.ensure_one()
        if not (
            self.internal_transfer_order_id
            and self.internal_transfer_leg == 'delivery'
            and self.picking_type_id.code == 'internal'
            and self.adt_type == 'Transfer Shipment'
            and self.wms_state == 'waiting_response'
        ):
            raise UserError(_('Shipment completion is only available for a Transfer Shipment ITO delivery waiting for shipment.'))

        staging_data = self.env['acumatica.shipment.transfer.completed.staging'].search(
            [('shipment_nbr', '=', self.origin)], limit=1,
        )
        if not staging_data:
            raise UserError(_(
                'Dokumen %(document)s tidak ditemukan di staging Shipment Transfer Completed.'
            ) % {'document': self.origin})

        staging_quantities = {}
        # Acumatica can return multiple detail rows for a product. Aggregate
        # by InventoryID before distributing the reported quantity to moves.
        for line in staging_data.line_ids:
            inventory_id = (line.line_inventory_id or '').strip()
            if inventory_id:
                staging_quantities[inventory_id] = (
                    staging_quantities.get(inventory_id, 0.0)
                    + line.line_quantity
                )

        move_quantities = {}
        for move in self.move_ids:
            inventory_id = (move.product_id.default_code or '').strip()
            move_quantities[inventory_id] = (
                move_quantities.get(inventory_id, 0.0) + move.quantity
            )

        # Match the normal Shipment Completed behavior: compare every
        # document product, while ignoring staging-only extra product rows.
        staging_matches_document = True
        for inventory_id, move_qty in move_quantities.items():
            staging_qty = staging_quantities.get(inventory_id, 0.0)
            product_moves = self.move_ids.filtered(
                lambda move: (move.product_id.default_code or '').strip() == inventory_id
            )
            rounding = product_moves[:1].product_uom.rounding
            if float_compare(
                staging_qty,
                move_qty,
                precision_rounding=rounding,
            ) != 0:
                staging_matches_document = False
            if float_compare(
                staging_qty,
                move_qty,
                precision_rounding=rounding,
            ) > 0:
                return {
                    'type': 'ir.actions.client',
                    'tag': 'display_notification',
                    'params': {
                        'title': _('Gagal Melakukan Update'),
                        'message': _(
                            'Quantity %(product)s yang diupdate tidak boleh melebihi quantity barang yang dikirim.'
                        ) % {'product': product_moves[:1].product_id.display_name},
                        'type': 'warning',
                        'sticky': False,
                    },
                }

        # Persist the actual shipped quantity from staging, including zero for
        # products missing from the response.
        for move in self.move_ids:
            inventory_id = (move.product_id.default_code or '').strip()
            product_moves = self.move_ids.filtered(
                lambda candidate: (candidate.product_id.default_code or '').strip() == inventory_id
            )
            total_move_qty = sum(product_moves.mapped('quantity'))
            total_staging_qty = staging_quantities.get(inventory_id, 0.0)
            move.shipped_qty = (
                move.quantity * total_staging_qty / total_move_qty
                if total_move_qty
                else 0.0
            )

        self.shipment_information = 'full_shipment' if staging_matches_document else 'partial'
        return self.with_context(
            transfer_shipment_completed_from_staging=True,
        ).action_confirm_shipment()

    # Keep existing RPC entrypoints compatible while sharing one completion flow.
    def action_complete_transfer_shipment(self):
        return self.action_get_transfer_shipment_completed_staging()

    def action_confirm_shipment_manually(self):
        return self.action_complete_transfer_shipment()

    def action_fetch_actual_qty(self):
        self.ensure_one()

        data = self._get_actual_qty_data()

        self._apply_actual_qty(data)

    def action_fetch_partial_shipment(self):
        self.ensure_one()

        data = self._get_actual_qty_data(is_match=False)

        self._apply_actual_qty(data)


    def _get_actual_qty_data(self, is_match=True):
        """
        Temporary mock implementation.
        Replace with Acumatica API once available.
        """

        import random

        result = []

        for move in self.move_ids:

            planned_qty = move.product_uom_qty


            if is_match:
                actual_qty = planned_qty
            else:
                actual_qty = planned_qty - 1

            result.append({
                "inventory_id": move.product_id.default_code,
                "actual_qty": actual_qty,
            })

        return result

    def _apply_actual_qty(self, data):

        mapping = {
            item["inventory_id"]: item
            for item in data
        }

        all_match = True

        for move in self.move_ids:

            api = mapping.get(move.product_id.default_code)

            if not api:
                continue

            actual_qty = api["actual_qty"]

            move.shipped_qty = actual_qty

            if actual_qty != move.product_uom_qty:
                all_match = False

        self.shipment_information = "full_shipment" if all_match else "partial"

    def _generate_return_from_actual_qty(self):
        ReturnWizard = self.env["stock.return.picking"]

        wizard = ReturnWizard.with_context(
            active_id=self.id,
            active_ids=self.ids,
            active_model="stock.picking",
        ).create({})

        for line in wizard.product_return_moves:
            move = line.move_id
            actual = move.shipped_qty
            planned = move.quantity
            line.quantity = max(planned - actual, 0)

        result = wizard.with_context(
            return_from_actual_qty=True
        ).sudo().action_create_returns()

        return result

    def _create_return(self):
        for return_move in self.product_return_moves.move_id:
            return_move.move_dest_ids.filtered(
                lambda m: m.state not in ('done', 'cancel')
            )._do_unreserve()

        new_picking = self.picking_id.copy(
            self._prepare_picking_default_values()
        )

        new_picking.user_id = False

        new_picking.message_post_with_source(
            'mail.message_origin_link',
            render_values={
                'self': new_picking,
                'origin': self.picking_id,
            },
            subtype_xmlid='mail.mt_note',
        )

        returned_lines = False

        for return_line in self.product_return_moves:
            if return_line._process_line(new_picking):
                returned_lines = True

        if not returned_lines:
            raise UserError(
                _("Tidak boleh ada quantity nol.")
            )

        # Hanya return dari _generate_return_from_actual_qty
        # yang langsung tetap draft.
        if not self.env.context.get('return_from_actual_qty'):
            new_picking.action_confirm()
            new_picking.action_assign()

        new_picking.origin = f"Return of {self.picking_id.origin if self.picking_id.origin else self.picking_id.name}"

        return new_picking

    def _check_putaway_status_requirements(self):
        self.ensure_one()
        move_lines = self.move_line_ids.filtered(
            lambda line: line.state != "cancel" and line.quantity > 0
        )
        unfinished_lines = move_lines.filtered(
            lambda line: line.putaway_status != "finished"
        )

        if not unfinished_lines:
            return

        lines = "\n".join(
            "- %s | Qty: %s | Status: %s"
            % (
                line.product_id.display_name,
                line.quantity,
                dict(line._fields["putaway_status"].selection).get(
                    line.putaway_status,
                    line.putaway_status or "-"
                ),
            )
            for line in unfinished_lines
        )
        raise UserError(_(
            "Validation blocked.\n\n"
            "Semua move line putaway harus memiliki status 'Finished'.\n"
            "Move line yang belum finish:\n%s"
        ) % lines)

    def _check_storage_pick_completed(self):
        self.ensure_one()
        order = self.internal_transfer_order_id
        if not (
            order
            and order.transaction_type == 'intra_warehouse'
            and self.internal_transfer_leg == 'receipt'
        ):
            return

        pickings = order._get_related_pickings().filtered(
            lambda picking: picking.internal_transfer_leg == 'pick'
        )
        if not pickings or any(picking.state != 'done' for picking in pickings):
            raise UserError(_(
                "Storage belum bisa diproses sebelum Pick selesai."
            ))

    def _check_picker_status_requirements(self):
        self.ensure_one()
        move_lines = self.move_line_ids.filtered(
            lambda line: line.state != "cancel" and line.quantity > 0
        )
        unfinished_lines = move_lines.filtered(
            lambda line: line.picker_status != "finished"
        )

        if not unfinished_lines:
            return

        lines = "\n".join(
            "- %s | Qty: %s | Status: %s"
            % (
                line.product_id.display_name,
                line.quantity,
                dict(line._fields["picker_status"].selection).get(
                    line.picker_status,
                    line.picker_status or "-"
                ),
            )
            for line in unfinished_lines
        )
        raise UserError(_(
            "Validation blocked.\n\n"
            "Semua move line picker harus memiliki status 'Finished'.\n"
            "Move line yang belum finish:\n%s"
        ) % lines)


    # ================================================================================================
# Temp Storage function create move line qr code        
# ================================================================================================

    def action_print_lot_number_line(self):
        self.ensure_one()

        if not self.lot_ids:
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': 'Peringatan',
                    'message': 'Lot Number belum tersedia.',
                    'type': 'warning',
                    'sticky': False,
                }
            }

        lot_names = list({
            lot.name for lot in self.lot_ids if lot.name
        })

        if not lot_names:
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': 'Peringatan',
                    'message': 'Lot Number belum tersedia.',
                    'type': 'warning',
                    'sticky': False,
                }
            }

        self.create_qrcode_name()

        return {
            'type': 'ir.actions.act_url',
            'url': '/print/lot_number_move_line?ids=%s' % self.id,
            'target': 'new',
        }

    def create_qrcode_name(self):
        for rec in self:
            lot_names = list(set(
                rec.lot_ids.mapped('name')
            ))

            text = ', '.join(filter(None, lot_names))

            if text:
                rec.qr_code_image = rec.create_qrcode(text)

    def create_qrcode(self, text):
        qr = qrcode.QRCode(
            error_correction=qrcode.constants.ERROR_CORRECT_H
        )

        qr.add_data(text)
        qr.make(fit=True)

        img = qr.make_image(fill_color="black", back_color="white").convert('RGB')
        img = img.resize((300, 300))

        buffer = io.BytesIO()
        img.save(buffer, format="PNG")

        return base64.b64encode(buffer.getvalue()).decode()

class DocumentOnlyValidationWizard(models.TransientModel):
    _name = 'document.only.validation.wizard'
    _description = 'Document Only Outbound Validation Confirmation'

    picking_id = fields.Many2one(
        'stock.picking',
        string='Document',
        required=True,
        readonly=True,
    )
    shortages_html = fields.Html(
        string='Barang yang tidak memenuhi',
        readonly=True,
        sanitize=True,
    )

    def action_confirm_validation(self):
        self.ensure_one()
        picking = self.picking_id.exists()
        if not picking:
            raise UserError(_('Dokumen tidak ditemukan.'))
        if picking.state in ('done', 'cancel'):
            raise UserError(_('Dokumen yang sudah selesai atau dibatalkan tidak dapat divalidasi ulang.'))

        shortages = picking._get_document_only_outbound_stock_shortages()
        if shortages:
            picking.with_context(
                _document_only_stock_override_token=_DOCUMENT_ONLY_STOCK_OVERRIDE_TOKEN,
            ).action_validate_document_only_import()
            shortage_list = picking._format_document_only_shortages(shortages)
            body = Markup(_(
                'User <strong>%s</strong> menyetujui untuk dokumen '
                '<strong>%s</strong>.<br/><br/>'
                'Barang yang tidak memenuhi:<br/>%s'
            )) % (
                escape(self.env.user.name),
                escape(picking.origin or ''),
                Markup('<br/>').join(escape(line) for line in shortage_list.splitlines()),
            )
            picking.message_post(body=body, subtype_xmlid='mail.mt_note')
        else:
            picking.action_validate_document_only_import()

        picking._adt_continue_document_only_internal_transfer()
        return {'type': 'ir.actions.client', 'tag': 'reload'}


class StockReturnPicking(models.TransientModel):
    _inherit = 'stock.return.picking'

    def _prepare_picking_default_values(self):
        vals = super()._prepare_picking_default_values()
        source_origin = self.picking_id.origin or ''
        vals['origin'] = _("Return of %(origin)s", origin=source_origin)
        return vals


class StockRule(models.Model):
    _inherit = "stock.rule"

    # Override method _push_prepare_move_copy_values untuk mengubah lokasi tujuan push berdasarkan adt_dest_location_id di stock.picking jika picking type incoming dan adt_dest_location_id terisi, sehingga bisa push ke lokasi selain location_dest_id yang sudah ditentukan di stock.rule
    def _push_prepare_move_copy_values(self, move_to_copy, new_date,):
        vals = super(StockRule, self)._push_prepare_move_copy_values(move_to_copy, new_date)
        pass  # debug print removed for performance
        pass  # debug print removed for performance
        pass  # debug print removed for performance

        picking = move_to_copy.picking_id

        pass  # debug print removed for performance
        if picking:
            # for field_name, field_object in picking._fields.items():
            #     # Mengambil nilai field


            adt_type = picking.adt_type


            if adt_type:
                vals.update({
                    "adt_type": picking.adt_type if picking.adt_type else picking.name,
                    "transaction_type": picking.transaction_type,
                })

        if (picking and picking.adt_dest_location_id and picking._allow_custom_push_destination()):
            vals.update({
                "location_dest_id": picking.adt_dest_location_id.id,
                "adt_dest_location_id": picking.adt_dest_location_id.id,
                "origin": picking.origin if picking.origin else picking.name
            })

        if move_to_copy.production_id and not move_to_copy.raw_material_production_id:
            mapped_destination = self.env["stock.location"].browse(
                vals.get("location_dest_id") or self.location_dest_id.id
            )
            if mapped_destination:
                vals["adt_dest_location_id"] = mapped_destination.id

        pass  # debug print removed for performance

        return vals


class StockPickingAcumaticaError(models.Model):
    _name = 'stock.picking.acumatica.error'
    _description = 'Error log untuk data picking yang diimport dari Acumatica'

    partner = fields.Char(string='Contact')
    operation_type = fields.Selection([
        ('receipt', 'Receipt'),
        ('delivery', 'Delivery'),
        ('internal', 'Internal'),
        ('manufacturing', 'Manufacturing'),
        ('inventory', 'Inventory'),
    ], string='Operation Type')

    location = fields.Char(string='Source Location')
    location_dest = fields.Char(string='Destination Location')
    scheduled_date = fields.Datetime(string='Scheduled Date')
    origin = fields.Char(string='Source Document')
    adt_total_qty = fields.Float(string='Qty Total (Acumatica)')
    adt_actual_qty = fields.Float(string='Actual Qty (Acumatica)')
    state = fields.Selection([
        ('new', 'New'),
        ('resolved', 'Resolved')
    ], default='new')

    api_acumatica = fields.Selection([
        ('po_receipt', 'PO Receipt'),
        ('so_transfer', 'SOTR Receipt'),
        ('receipt_change_item', 'Receipt Type Change Item'),
        ('inventory_received', 'Inventory Receive'),
        ('shipment_so', 'Shipment SO Return'),
        ('so_shipment', 'Sales Order Shipment'),
        ('transfer_shipment', 'Transfer Shipment'),
        ('issue_change_item', 'Issue Type Change Item'),
        ('inventory_issue', 'Inventory Issue'),
        ('issue_po_return', 'Issue Type PO Return'),
        ('transfer_one_step', 'Transfer Pinjaman (1 Step)'),
        ('transfer_two_step', 'Transfer Pinjaman (2 Step)'),
        ('direct_transfer', 'Direct Transfer'),
        ('vendor_return', 'Vendor Return'),
        ('credit_memo_consignment', 'Credit Memo Consignment'),
        ('invoice_consignment', 'Invoice Consignment'),
        ('toko_pegang_do', 'Toko Pegang DO'),
        ('inventory_receipt_transfer_wh_in', 'Inventory Receipt Transfer WH In'),
        ('kit_assembly', 'Kit Assembly'),
        ('inventory_stock', 'Inventory Stock'),
    ], string='API Acumatica', required=True)

    error_message = fields.Text(string='Error Message')
    line_ids = fields.One2many('stock.picking.acumatica.error.line', 'error_id', string='Error Lines')
    payload = fields.Json()

class StockPickingAcumaticaErrorLine(models.Model):
    _name = "stock.picking.acumatica.error.line"

    error_id = fields.Many2one(
        "stock.picking.acumatica.error",
        ondelete="cascade"
    )
    inventory_id = fields.Char(string="Product")
    product_name = fields.Char()
    qty = fields.Float(string="Demand")
    uom = fields.Char()
    payload = fields.Json()


class ApprovalRequest(models.Model):
    _inherit = 'approval.request'

    def action_approve(self):
        self.ensure_one()
        if self.source_model == 'stock.picking':
            picking = self.env['stock.picking'].browse(self.source_id).exists()
            if picking and picking.stock_lebih and not (picking.ref_sotr or '').strip():
                raise UserError(
                    _('Ref. No. Document wajib diisi sebelum dokumen Over-Receipt dapat disetujui.')
                )
        return super().action_approve()
