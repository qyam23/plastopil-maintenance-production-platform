from .db import connection


def save_device(device_id, reporter_name, device_label, contact_detail, binding_token, profile=None):
    with connection() as conn:
        existing = conn.execute("SELECT * FROM reporter_devices WHERE device_id = ?", (device_id,)).fetchone()
        if existing and not existing["active"]:
            raise PermissionError("גישה בוטלה")
        if existing and existing["binding_token"] and existing["binding_token"] != binding_token:
            raise PermissionError("המכשיר משויך להפעלה אחרת")
        conn.execute(
            """INSERT INTO reporter_devices (device_id, reporter_name, device_label, contact_detail, binding_token)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(device_id) DO UPDATE SET reporter_name=excluded.reporter_name,
               device_label=excluded.device_label, contact_detail=excluded.contact_detail,
               updated_at=CURRENT_TIMESTAMP""",
            (device_id, reporter_name, device_label or None, contact_detail or None, binding_token),
        )
        if profile:
            values = tuple(profile.get(key, "") for key in ("first_name", "last_name", "phone", "employee_department", "email"))
            changed = not existing or any((existing[key] or "") != value for key, value in zip(("first_name", "last_name", "phone", "employee_department", "email"), values))
            conn.execute("UPDATE reporter_devices SET first_name=?, last_name=?, phone=?, employee_department=?, email=?, verified=CASE WHEN ?=1 THEN 0 ELSE verified END WHERE device_id=?", (*values, int(changed), device_id))


def get_device(device_id, binding_token):
    if not device_id or not binding_token:
        return None
    with connection() as conn:
        return conn.execute("SELECT * FROM reporter_devices WHERE device_id = ? AND binding_token = ? AND active=1", (device_id, binding_token)).fetchone()
