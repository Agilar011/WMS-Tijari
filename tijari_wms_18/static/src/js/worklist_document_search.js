/** @odoo-module **/

import { Dialog } from "@web/core/dialog/dialog";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { Component, onMounted, useRef } from "@odoo/owl";
import { KanbanController } from "@web/views/kanban/kanban_controller";
import { kanbanView } from "@web/views/kanban/kanban_view";
import { ListController } from "@web/views/list/list_controller";
import { listView } from "@web/views/list/list_view";

async function openPickingByOrigin({ orm, action, notification, origin }) {
    try {
        const result = await orm.call(
            "stock.picking",
            "action_open_by_scanned_origin",
            [origin]
        );
        await action.doAction(result);
        return true;
    } catch (error) {
        const message =
            error.data?.message ||
            error.data?.arguments?.[0] ||
            error.message ||
            "Dokumen tidak ditemukan.";
        notification.add(message, {
            title: "Search Document",
            type: "danger",
        });
        return false;
    }
}

async function submitFromToolbar(controller, ev) {
    if (ev.key !== "Enter") {
        return;
    }
    ev.preventDefault();
    ev.stopPropagation();

    const input = ev.currentTarget;
    const origin = input.value.trim();
    if (!origin || controller.documentSearchBusy) {
        return;
    }

    controller.documentSearchBusy = true;
    input.disabled = true;
    const opened = await openPickingByOrigin({
        orm: controller.documentSearchOrm,
        action: controller.actionService,
        notification: controller.documentSearchNotification,
        origin,
    });
    if (opened) {
        input.value = "";
    }
    input.disabled = false;
    controller.documentSearchBusy = false;
    input.focus();
}

class WorklistKanbanController extends KanbanController {
    static template = "tijari.WorklistKanbanView";

    setup() {
        super.setup(...arguments);
        this.documentSearchOrm = useService("orm");
        this.documentSearchNotification = useService("notification");
        this.documentSearchBusy = false;
    }

    onWorklistDocumentKeydown(ev) {
        return submitFromToolbar(this, ev);
    }
}

class WorklistListController extends ListController {
    static template = "tijari.WorklistListView";

    setup() {
        super.setup(...arguments);
        this.documentSearchOrm = useService("orm");
        this.documentSearchNotification = useService("notification");
        this.documentSearchBusy = false;
    }

    onWorklistDocumentKeydown(ev) {
        return submitFromToolbar(this, ev);
    }
}

registry.category("views").add("tijari_my_worklist_kanban", {
    ...kanbanView,
    Controller: WorklistKanbanController,
});

registry.category("views").add("tijari_my_worklist_list", {
    ...listView,
    Controller: WorklistListController,
});

export class DocumentSearchDialog extends Component {
    static template = "tijari.DocumentSearchDialog";
    static components = { Dialog };
    static props = { close: Function, title: { type: String, optional: true } };

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.notification = useService("notification");
        this.inputRef = useRef("documentInput");
        this.busy = false;
        onMounted(() => this.inputRef.el?.focus());
    }

    async onKeydown(ev) {
        if (ev.key !== "Enter") {
            return;
        }
        ev.preventDefault();
        const origin = ev.currentTarget.value.trim();
        if (!origin || this.busy) {
            return;
        }

        this.busy = true;
        ev.currentTarget.disabled = true;
        const opened = await openPickingByOrigin({
            orm: this.orm,
            action: this.action,
            notification: this.notification,
            origin,
        });
        if (opened) {
            this.props.close();
        } else {
            ev.currentTarget.disabled = false;
            ev.currentTarget.focus();
            this.busy = false;
        }
    }
}
