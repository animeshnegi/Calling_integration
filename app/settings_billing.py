""" Invoices, activity, notifications and customer requests. """
from __future__ import annotations

from calendar import monthrange
from datetime import date, timedelta


class SettingsBillingMixin:
    def ensure_monthly_invoices(self):
        today = date.today()
        created = []
        with self._connect() as db:
            numbers = db.execute("SELECT number,owner_user_id,monthly_price_cents,billing_start,billing_cycle_day FROM phone_numbers WHERE owner_user_id IS NOT NULL AND active=1 AND (discontinue_at='' OR date(discontinue_at)>date('now'))").fetchall()
            for item in numbers:
                cycle_day = min(28, max(1, int(item["billing_cycle_day"] or 1)))
                year, month = today.year, today.month
                if today.day < cycle_day:
                    month -= 1
                    if month == 0:
                        year, month = year - 1, 12
                start = date(year, month, min(cycle_day, monthrange(year, month)[1]))
                next_month = month + 1
                next_year = year
                if next_month == 13:
                    next_year, next_month = year + 1, 1
                end = date(next_year, next_month, min(cycle_day, monthrange(next_year, next_month)[1])) - timedelta(days=1)
                configured_start = item["billing_start"]
                if configured_start and configured_start > today.isoformat():
                    continue
                exists = db.execute("SELECT 1 FROM billing_invoices WHERE number=? AND period_start=?", (item["number"], start.isoformat())).fetchone()
                if not exists:
                    due_at = (start + timedelta(days=7)).isoformat()
                    db.execute("INSERT INTO billing_invoices(user_id,number,period_start,period_end,amount_cents,due_at) VALUES(?,?,?,?,?,?)", (item["owner_user_id"], item["number"], start.isoformat(), end.isoformat(), item["monthly_price_cents"], due_at))
                    created.append((int(item["owner_user_id"]), item["number"], due_at, int(item["monthly_price_cents"])))
        for user_id, number, due_at, amount_cents in created:
            self.add_notification(user_id, "payment", "Payment reminder", f"Your ${amount_cents / 100:.2f} invoice for {number} is due {due_at}. Payment is handled externally.")

    def request_number_discontinuation(self, number: str, user_id: int) -> str:
        today = date.today()
        with self._connect() as db:
            row = db.execute("SELECT billing_cycle_day FROM phone_numbers WHERE number=? AND owner_user_id=? AND active=1", (str(number), int(user_id))).fetchone()
            if not row:
                raise ValueError("Active phone number not found")
            cycle_day = min(28, max(1, int(row["billing_cycle_day"] or 1)))
            year, month = today.year, today.month
            candidate = date(year, month, min(cycle_day, monthrange(year, month)[1]))
            if candidate <= today:
                month += 1
                if month == 13:
                    year, month = year + 1, 1
                candidate = date(year, month, min(cycle_day, monthrange(year, month)[1]))
            db.execute("UPDATE phone_numbers SET discontinue_at=?,updated_at=CURRENT_TIMESTAMP WHERE number=? AND owner_user_id=?", (candidate.isoformat(), str(number), int(user_id)))
            return candidate.isoformat()

    def list_invoices(self, user_id: int | None = None):
        self.ensure_monthly_invoices()
        with self._connect() as db:
            where = " WHERE user_id=?" if user_id is not None else ""
            rows = db.execute(
                f"SELECT id,user_id,number,period_start,period_end,amount_cents,status,due_at,paid_at,created_at FROM billing_invoices{where} ORDER BY created_at DESC",
                (int(user_id),) if user_id is not None else (),
            ).fetchall()
        return [dict(row) for row in rows]

    def set_invoice_status(self, invoice_id: int, status: str):
        if status not in {"open", "paid", "void"}:
            raise ValueError("Invoice status must be open, paid, or void")
        with self._connect() as db:
            result = db.execute("UPDATE billing_invoices SET status=?,paid_at=CASE WHEN ?='paid' THEN CURRENT_TIMESTAMP ELSE NULL END WHERE id=?", (status, status, int(invoice_id)))
            if result.rowcount == 0:
                raise ValueError("Invoice not found")

    def create_invoice(self, user_id: int, number: str, period_start: str, period_end: str, amount_cents: int, due_at: str):
        with self._connect() as db:
            if not db.execute("SELECT 1 FROM phone_numbers WHERE number=? AND owner_user_id=?", (number, int(user_id))).fetchone():
                raise ValueError("Number is not assigned to this customer")
            return db.execute(
                "INSERT INTO billing_invoices(user_id,number,period_start,period_end,amount_cents,due_at) VALUES(?,?,?,?,?,?)",
                (int(user_id), number, period_start, period_end, int(amount_cents), due_at),
            ).lastrowid

    def add_activity(self, owner_user_id, actor_user_id, action, resource_type, resource_id, description):
        with self._connect() as db:
            db.execute("INSERT INTO activity_history(owner_user_id,actor_user_id,action,resource_type,resource_id,description) VALUES(?,?,?,?,?,?)",
                       (owner_user_id, actor_user_id, str(action)[:80], str(resource_type)[:40], str(resource_id or "")[:128], str(description)[:500]))

    def list_activity(self, owner_user_id: int | None = None, limit: int = 100):
        with self._connect() as db:
            where = " WHERE owner_user_id=?" if owner_user_id is not None else ""
            rows = db.execute(f"SELECT id,owner_user_id,actor_user_id,action,resource_type,resource_id,description,created_at FROM activity_history{where} ORDER BY created_at DESC,id DESC LIMIT ?", ((int(owner_user_id), limit) if owner_user_id is not None else (limit,))).fetchall()
        return [dict(row) for row in rows]

    def add_notification(self, user_id: int, kind: str, title: str, message: str):
        with self._connect() as db:
            return db.execute("INSERT INTO notifications(user_id,kind,title,message) VALUES(?,?,?,?)",
                              (int(user_id), str(kind)[:40], str(title)[:160], str(message)[:1000])).lastrowid

    def list_notifications(self, user_id: int):
        with self._connect() as db:
            rows = db.execute("SELECT id,kind,title,message,read_at,created_at FROM notifications WHERE user_id=? ORDER BY created_at DESC,id DESC LIMIT 100", (int(user_id),)).fetchall()
        return [dict(row) for row in rows]

    def mark_notification_read(self, notification_id: int, user_id: int):
        with self._connect() as db:
            result = db.execute("UPDATE notifications SET read_at=CURRENT_TIMESTAMP WHERE id=? AND user_id=?", (int(notification_id), int(user_id)))
            if not result.rowcount:
                raise ValueError("Notification not found")

    def mark_all_notifications_read(self, user_id: int):
        with self._connect() as db:
            db.execute("UPDATE notifications SET read_at=CURRENT_TIMESTAMP WHERE user_id=? AND read_at IS NULL", (int(user_id),))

    def create_request(self, user_id: int, request_type: str, details: str):
        if request_type not in {"number", "access", "routing", "billing"}:
            raise ValueError("Unsupported request type")
        details = str(details).strip()
        if not details or len(details) > 2000:
            raise ValueError("Request details are required and must be under 2000 characters")
        with self._connect() as db:
            pending = db.execute("SELECT id FROM customer_requests WHERE user_id=? AND request_type=? AND status='pending'", (int(user_id), request_type)).fetchone()
            if pending:
                raise ValueError(f"A pending {request_type} request already exists")
            request_id = db.execute("INSERT INTO customer_requests(user_id,request_type,details) VALUES(?,?,?)", (int(user_id), request_type, details)).lastrowid
        self.add_activity(user_id, user_id, "request.created", "request", request_id, f"{request_type.title()} request submitted")
        return request_id

    def list_requests(self, user_id: int | None = None):
        with self._connect() as db:
            where = " WHERE r.user_id=?" if user_id is not None else ""
            rows = db.execute(f"SELECT r.id,r.user_id,r.request_type,r.details,r.status,r.admin_note,r.resolved_at,r.created_at,r.updated_at,u.username,u.company_name FROM customer_requests r JOIN admin_users u ON u.id=r.user_id{where} ORDER BY CASE WHEN r.status='pending' THEN 0 ELSE 1 END,r.created_at DESC", (int(user_id),) if user_id is not None else ()).fetchall()
        return [dict(row) for row in rows]

    def resolve_request(self, request_id: int, status: str, admin_note: str, actor_user_id: int):
        if status not in {"approved", "rejected", "fulfilled"}:
            raise ValueError("Request status must be approved, rejected, or fulfilled")
        with self._connect() as db:
            row = db.execute("SELECT user_id,request_type FROM customer_requests WHERE id=?", (int(request_id),)).fetchone()
            if not row:
                raise ValueError("Request not found")
            db.execute("UPDATE customer_requests SET status=?,admin_note=?,resolved_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE id=?", (status, str(admin_note)[:2000], int(request_id)))
        self.add_notification(row["user_id"], "request", f"{row['request_type'].title()} request {status}", admin_note or f"Your request was {status}.")
        self.add_activity(row["user_id"], actor_user_id, f"request.{status}", "request", request_id, f"Request {status}")
