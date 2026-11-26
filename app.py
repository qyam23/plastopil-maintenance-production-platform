import hmac
import io
import math
import os
import secrets
import time
from collections import defaultdict, deque
from functools import wraps
from pathlib import Path
from flask import Flask, abort, flash, jsonify, redirect, render_template, request, send_file, send_from_directory, session, url_for
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.urls import urlsplit
from src.auth import authenticate, get_user, seed_initial_users
from src.qrcodes import create_qrcode, get_qrcode, list_qrcodes, make_qr_png
from src.push_notifications import has_subscription, notify_device, notify_reporter, push_enabled, save_subscription, vapid_public_key
from dotenv import load_dotenv
from src.db import init_db, connection
from datetime import datetime, timedelta, timezone
import json
import qrcode
from src.location_resolver import normalize_location_code, resolve_location
from src.google_drive_storage import download_file as download_drive_file, drive_enabled, upload_file as upload_drive_file
from src.reporter_devices import get_device, save_device
from src.reports import add_file, add_message, create_report, get_messages, get_report, get_report_file, list_reports, update_report_workflow
from src.maintenance import add_action, add_discussion, add_event, archive_report, dashboard_snapshot, get_case_history, list_journal, mark_receipt, receipt_state, restore_report, search_knowledge
from src.maintenance import manager_activity
from src.storage import delete_stored, save_upload, validate_upload
from src.telegram_service import notify

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
app = Flask(__name__)
secret_key = os.getenv("SECRET_KEY")
if not secret_key:
    raise RuntimeError("SECRET_KEY must be set in .env before starting the server")
app.config["SECRET_KEY"] = secret_key
app.config.update(PERMANENT_SESSION_LIFETIME=timedelta(days=90), SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=bool(os.getenv("RENDER")))
app.config["MAX_CONTENT_LENGTH"] = int(os.getenv("MAX_CONTENT_LENGTH", 52428800))
init_db()
seed_initial_users()

REPORT_TYPES = {"safety_near_miss", "maintenance_request", "process_quality"}
ACTIVE_REPORT_TYPES = {"safety_near_miss", "maintenance_request"}
WORKFLOW_STATUSES = {"new", "reviewed", "assigned", "in_progress", "resolved"}
RATE_BUCKETS = defaultdict(deque)


def rate_limit(limit, seconds=60):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            key = f"{view.__name__}:{request.remote_addr or 'unknown'}"; now = time.monotonic(); bucket = RATE_BUCKETS[key]
            while bucket and bucket[0] <= now - seconds: bucket.popleft()
            if len(bucket) >= limit:
                return jsonify({"error": "יותר מדי בקשות. נסו שוב בעוד דקה."}), 429
            bucket.append(now)
            return view(*args, **kwargs)
        return wrapped
    return decorator


def staff_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = get_user(session.get("user_id"))
        if not user:
            return redirect(url_for("login", next=request.full_path))
        session["display_name"], session["role"] = user["display_name"], user["role"]
        return view(*args, **kwargs)
    return wrapped


def manager_required(view):
    @wraps(view)
    @staff_required
    def wrapped(*args, **kwargs):
        if session.get("role") != "manager": abort(403)
        return view(*args, **kwargs)
    return wrapped


def binding_token():
    session.permanent = True
    if "device_binding" not in session:
        session["device_binding"] = secrets.token_urlsafe(24)
    return session["device_binding"]


def report_authorized(report):
    # Staff viewing a report in the management area may access its attachments
    # without receiving the reporter's public token.
    user = get_user(session.get("user_id"))
    if user and report:
        if user["role"] == "manager" or report["assigned_to"] == user["display_name"]:
            return True
    supplied = request.args.get("token", "")
    return bool(supplied and report and hmac.compare_digest(supplied, report["public_token"]))


@app.get("/")
def welcome(): return render_template("welcome.html")

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user = authenticate(request.form.get("username", "").strip(), request.form.get("password", ""))
        if user:
            session.clear(); session["user_id"] = user["id"]; session["display_name"] = user["display_name"]; session["role"] = user["role"]
            destination = request.form.get("next", "")
            if destination.startswith("/") and not destination.startswith("//"):
                return redirect(destination)
            return redirect(url_for("manage_dashboard"))
        flash("שם משתמש או סיסמה אינם נכונים", "error")
    return render_template("login.html", next=request.args.get("next", ""))


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("welcome"))

@app.get("/start")
def start(): return render_template("start.html")

@app.get("/report/sensor-pilot")
def report_sensor_pilot():
    with connection() as conn:
        device = conn.execute("SELECT device_id FROM reporter_devices WHERE binding_token=? AND active=1 AND verified=1",
                              (binding_token(),)).fetchone()
    ticket = sensor_pilot_signer().dumps({"device": device["device_id"]}) if device else None
    report_ticket = request.args.get("ticket", "")[:512]
    return render_template("sensor_pilot.html", impact_ticket=ticket, report_ticket=report_ticket), 200, {
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"
    }

def sensor_pilot_signer():
    return URLSafeTimedSerializer(app.secret_key, salt="sensor-pilot-report-v1")


@app.get("/report/sensor-pilot/qr.png")
def sensor_pilot_qr():
    png = io.BytesIO()
    qrcode.make("https://plastopil-maintenance-production-platform.onrender.com/report/sensor-pilot").save(png, format="PNG")
    png.seek(0)
    return send_file(png, mimetype="image/png", download_name="plastopil-sensor-pilot-qr.png")


@app.post("/api/sensor-pilot/status")
@rate_limit(120)
def record_sensor_pilot_status():
    auth = request.authorization
    if not auth or auth.type != "bearer" or not auth.token or len(auth.token) > 512:
        abort(401)
    try:
        report_id = sensor_pilot_signer().loads(auth.token, max_age=3600)
    except BadData:
        abort(401)
    if type(report_id) is not int:
        abort(401)
    report, _ = get_report(report_id)
    if not report or report["archived_at"] or report["status"] == "resolved":
        abort(404)
    data = request.get_json(silent=True)
    state = data.get("state") if isinstance(data, dict) else None
    if state not in ("active", "stopped", "check_pending", "no_response", "impact", "help"):
        abort(400)
    fields = ("location_permission", "activity_permission", "notification_permission",
              "location_fix", "pressure", "altitude", "steps", "temperature", "accelerometer")
    if any(type(data.get(field)) is not bool for field in fields):
        abort(400)
    payload = {"state": state, **{field: data[field] for field in fields}}
    for field in ("speed", "heading"):
        if field in data and type(data[field]) is not bool:
            abort(400)
        payload[field] = data.get(field, False)
    with connection() as conn:
        stamp = datetime.now(timezone.utc)
        conn.execute("""INSERT INTO sensor_pilot_status (report_id, updated_at, payload) VALUES (?, ?, ?)
            ON CONFLICT(report_id) DO UPDATE SET updated_at=excluded.updated_at, payload=excluded.payload""",
            (report_id, stamp.isoformat(), json.dumps(payload)))
        sample = data.get("sample")
        if sample is not None:
            if not isinstance(sample, dict):
                abort(400)
            limits = {"latitude": (-90, 90), "longitude": (-180, 180), "accuracy": (0, 25000),
                      "height": (-12000, 100000), "height_accuracy": (0, 25000), "speed_kmh": (0, 1500),
                      "heading_deg": (0, 360), "acceleration_g": (0, 128), "temperature_c": (-50, 100)}
            clean = {}
            for key, (low, high) in limits.items():
                value = sample.get(key)
                if value is not None:
                    if type(value) not in (int, float) or not low <= value <= high or not math.isfinite(value):
                        abort(400)
                    clean[key] = value
            place = sample.get("place", "")
            if not isinstance(place, str) or len(place) > 80:
                abort(400)
            if place.strip():
                clean["place"] = place.strip()
            if clean:
                conn.execute("""INSERT INTO sensor_pilot_samples (report_id, sample_at, payload)
                    VALUES (?, ?, ?)""", (report_id, stamp.isoformat(), json.dumps(clean)))
    return jsonify(ok=True)


@app.post("/api/sensor-pilot/impact")
@rate_limit(120)
def record_sensor_pilot_impact():
    auth = request.authorization
    if not auth or auth.type != "bearer" or not auth.token or len(auth.token) > 512:
        abort(401)
    try:
        ticket = sensor_pilot_signer().loads(auth.token, max_age=30 * 24 * 3600)
    except BadData:
        abort(401)
    if not isinstance(ticket, dict) or not isinstance(ticket.get("device"), str):
        abort(401)
    data = request.get_json(silent=True)
    event_id = data.get("event_id") if isinstance(data, dict) else None
    if not isinstance(event_id, str) or len(event_id) != 36:
        abort(400)
    event_kind = data.get("event_kind", "impact")
    event_titles = {"impact": "חבטה אפשרית", "help": "בקשת עזרה", "no_response": "בדיקת גג ללא מענה",
                    "simulated_fall": "הדמיית נפילה"}
    if not isinstance(event_kind, str) or event_kind not in event_titles:
        abort(400)
    title = event_titles[event_kind]
    report_ticket = data.get("report_ticket")
    report_id = None
    if isinstance(report_ticket, str) and len(report_ticket) <= 512:
        try:
            candidate = sensor_pilot_signer().loads(report_ticket, max_age=12 * 3600)
            if type(candidate) is int:
                report_id = candidate
        except BadData:
            pass
    with connection() as conn:
        device_id = ticket["device"]
        device = conn.execute("""SELECT reporter_name FROM reporter_devices
            WHERE device_id=? AND active=1 AND verified=1""", (device_id,)).fetchone()
        if not device:
            abort(403)
        if report_id is not None and not conn.execute("""SELECT id FROM reports
            WHERE id=? AND reporter_id=? AND archived_at IS NULL AND status <> 'resolved'""",
            (report_id, device_id)).fetchone():
            report_id = None
        if report_id is None:
            cutoff = datetime.now(timezone.utc) - timedelta(hours=8)
            if conn.dialect == "sqlite":
                cutoff = cutoff.strftime("%Y-%m-%d %H:%M:%S")
            candidates = conn.execute("""SELECT id FROM reports WHERE reporter_id=?
                AND archived_at IS NULL AND status <> 'resolved' AND created_at >= ?
                ORDER BY created_at DESC LIMIT 2""", (device_id, cutoff)).fetchall()
            if len(candidates) == 1:
                report_id = candidates[0]["id"]
        if report_id is None and event_kind != "impact":
            abort(400)
        inserted = conn.execute("""INSERT INTO sensor_pilot_impacts (event_id, device_id, report_id, created_at, event_kind)
            VALUES (?, ?, ?, ?, ?) ON CONFLICT(event_id) DO NOTHING""",
            (event_id, device_id, report_id, datetime.now(timezone.utc).isoformat(), event_kind)).rowcount
        deliveries = {}
        if inserted:
            context = f"קריאה #{report_id}" if report_id else "ללא קריאה משויכת"
            deliveries[device_id] = (f"זוהתה חבטה אפשרית במכשיר שלך. נא לבדוק שהכול בסדר. {context}."
                                     if event_kind == "impact" else f"{title} · {context}.")
            recipient_setting = conn.execute("SELECT phone FROM sensor_pilot_recipient WHERE id=1").fetchone()
            manager_phone = (recipient_setting["phone"] if recipient_setting else
                             normalize_pilot_phone(os.getenv("SENSOR_PILOT_MANAGER_PHONE", "")))
            if manager_phone:
                devices = conn.execute("""SELECT device_id, phone FROM reporter_devices
                    WHERE active=1 AND verified=1 AND phone IS NOT NULL""").fetchall()
                for manager_device in devices:
                    if normalize_pilot_phone(manager_device["phone"]) == manager_phone:
                        deliveries[manager_device["device_id"]] = (
                            f"{title} · {device['reporter_name']}. {context}. נא לבדוק את מצב העובד.")
            stamp = datetime.now(timezone.utc).isoformat()
            for recipient, message in deliveries.items():
                conn.execute("""INSERT INTO employee_inbox (message_id, device_id, author_name, body, created_at)
                    VALUES (?, ?, ?, ?, ?)""", (secrets.token_urlsafe(18), recipient, "פיילוט פלסטופיל", message, stamp))
    if event_kind != "simulated_fall":
        for recipient, message in deliveries.items():
            notify_device(recipient, f"{title} · פלסטופיל", message, url_for("employee_inbox"), f"pilot-{event_id}")
    return jsonify(ok=True)


def normalize_pilot_phone(value):
    digits = "".join(character for character in value if character in "0123456789")
    if digits.startswith("00972"):
        digits = "0" + digits[5:]
    elif digits.startswith("972"):
        digits = "0" + digits[3:]
    return digits if 9 <= len(digits) <= 15 else ""


@app.post("/manage/sensor-pilot/recipient")
@manager_required
def save_sensor_pilot_recipient():
    if not hmac.compare_digest(request.form.get("csrf", ""), session.get("pilot_recipient_csrf", "missing")):
        abort(403)
    raw = request.form.get("phone", "").strip()
    phone = normalize_pilot_phone(raw)
    with connection() as conn:
        verified = conn.execute("SELECT phone FROM reporter_devices WHERE active=1 AND verified=1 AND phone IS NOT NULL").fetchall()
        if raw and (not phone or not any(normalize_pilot_phone(row["phone"]) == phone for row in verified)):
            flash("המספר צריך להיות רשום במכשיר פעיל ומאושר.", "error")
        else:
            conn.execute("""INSERT INTO sensor_pilot_recipient (id, phone) VALUES (1, ?)
                ON CONFLICT(id) DO UPDATE SET phone=excluded.phone""", (phone,))
            flash("יעד התראות הפיילוט נשמר.")
    return redirect(url_for("manage_dashboard"))


@app.get("/api/manage/sensor-pilot/impacts")
@manager_required
def manage_sensor_pilot_impacts():
    with connection() as conn:
        rows = conn.execute("""SELECT i.event_id, i.report_id, i.created_at, i.event_kind, d.reporter_name, d.device_label
            FROM sensor_pilot_impacts i JOIN reporter_devices d ON d.device_id=i.device_id
            ORDER BY i.created_at DESC LIMIT 30""").fetchall()
    return jsonify([dict(row) for row in rows]), 200, {"Cache-Control": "no-store"}


@app.get("/api/manage/sensor-pilot")
@manager_required
def manage_sensor_pilot_status():
    with connection() as conn:
        rows = conn.execute("""SELECT r.id AS report_id, p.updated_at, p.payload, r.reporter_name,
            r.reporter_device_label, r.created_at FROM reports r LEFT JOIN sensor_pilot_status p ON r.id=p.report_id
            WHERE r.archived_at IS NULL AND r.status <> 'resolved'
            ORDER BY r.id DESC LIMIT 100""").fetchall()
    now = datetime.now(timezone.utc)
    result = {row["report_id"]: {**(json.loads(row["payload"]) if row["payload"] else {"state": "waiting"}),
        "updated_at": row["updated_at"], "device_label": row["reporter_device_label"],
        "reporter_name": row["reporter_name"], "report_url": url_for("manage_report", report_id=row["report_id"]),
        "samples_url": url_for("manage_sensor_pilot_samples", report_id=row["report_id"]),
        "stale": bool(row["updated_at"] and (now - datetime.fromisoformat(row["updated_at"])).total_seconds() > 30)}
        for row in rows}
    return jsonify(result), 200, {"Cache-Control": "no-store"}


@app.get("/api/manage/sensor-pilot/<int:report_id>/samples")
@manager_required
def manage_sensor_pilot_samples(report_id):
    with connection() as conn:
        rows = conn.execute("""SELECT sample_at, payload FROM sensor_pilot_samples
            WHERE report_id=? ORDER BY sample_at DESC LIMIT 180""", (report_id,)).fetchall()
    return jsonify([{"time": row["sample_at"], **json.loads(row["payload"])} for row in rows]), 200, {
        "Cache-Control": "no-store"
    }

@app.get("/scan")
def scan(): return render_template("scan.html")

@app.get("/service-worker.js")
def service_worker():
    response = send_from_directory(BASE_DIR / "static", "service-worker.js", mimetype="application/javascript")
    response.headers["Cache-Control"] = "no-cache"
    return response

@app.get("/report/new")
def report_new():
    code = normalize_location_code(request.args.get("location", ""))
    return render_template("report_form.html", location_code=code, location=resolve_location(code) if code else None)


@app.post("/api/reporter-devices")
@rate_limit(12)
def reporter_device_save():
    payload = request.get_json(silent=True) or {}
    device_id = str(payload.get("device_id", "")).strip(); reporter_name = str(payload.get("reporter_name", "")).strip(); device_label = str(payload.get("device_label", "")).strip(); contact_detail = str(payload.get("contact_detail", "")).strip()
    if not (8 <= len(device_id) <= 80 and 2 <= len(reporter_name) <= 80 and len(device_label) <= 80 and len(contact_detail) <= 120):
        return jsonify({"error": "פרטי המדווח אינם תקינים"}), 400
    profile = {key: str(payload.get(key, "")).strip()[:120] for key in ("first_name", "last_name", "phone", "employee_department", "email")}
    if any(profile.values()):
        if not all(profile[key] for key in ("first_name", "last_name", "phone", "employee_department")) or not 8 <= len(''.join(c for c in profile['phone'] if c.isdigit())) <= 15:
            return jsonify({"error": "יש למלא שם פרטי, משפחה, טלפון ומחלקה"}), 400
        reporter_name = (profile['first_name'] + ' ' + profile['last_name'])[:80]
        contact_detail = profile['phone']
    try: save_device(device_id, reporter_name, device_label, contact_detail, binding_token(), profile if any(profile.values()) else None)
    except PermissionError: return jsonify({"error": "המכשיר משויך להפעלה אחרת. הזינו זיהוי חדש."}), 403
    return jsonify({"device_id": device_id, "reporter_name": reporter_name, "device_label": device_label, "contact_detail": contact_detail, **profile})


@app.get("/api/push/config")
def push_config():
    if not push_enabled():
        return jsonify({"error": "Push is not configured"}), 503
    return jsonify({"public_key": vapid_public_key()})


@app.post("/api/push-subscriptions")
@rate_limit(12)
def push_subscription_save():
    if not push_enabled():
        return jsonify({"error": "Push is not configured"}), 503
    payload = request.get_json(silent=True) or {}
    device_id = str(payload.get("device_id", "")).strip()
    if not get_device(device_id, binding_token()):
        return jsonify({"error": "Unknown reporter device"}), 403
    try:
        save_subscription(device_id, payload.get("subscription") or {})
    except ValueError:
        return jsonify({"error": "Invalid subscription"}), 400
    return jsonify({"ok": True})


@app.get("/api/push-subscriptions/status")
def push_subscription_status():
    """Let a reporting device verify that its Push target reached the server."""
    device_id = request.args.get("device_id", "").strip()
    if not get_device(device_id, binding_token()):
        return jsonify({"error": "Unknown reporter device"}), 403
    return jsonify({"configured": push_enabled(), "subscribed": has_subscription(device_id)})


@app.post("/report/new")
@rate_limit(20)
def report_create():
    report_type = request.form.get("report_type", "")
    code = normalize_location_code(request.form.get("location_code", "")); text_body = request.form.get("text_body", "").strip()
    uploads = [upload for upload in request.files.getlist("attachments") if upload and upload.filename]
    if report_type not in ACTIVE_REPORT_TYPES:
        flash("יש לבחור סוג דיווח לפני השליחה", "error"); return redirect(url_for("report_new", location=code))
    if len(text_body) < 5:
        flash("חובה לספר בקצרה על האירוע, לפחות 5 תווים", "error"); return redirect(url_for("report_new", location=code))
    try:
        for upload in uploads: validate_upload(upload)
    except ValueError as error:
        flash(str(error), "error"); return redirect(url_for("report_new", location=code))
    reporter = get_device(request.form.get("device_id", "").strip(), binding_token())
    if not reporter:
        flash("יש לשמור את פרטי המדווח לפני שליחת דיווח", "error"); return redirect(url_for("report_new", location=code))
    if not reporter["contact_detail"] and not (push_enabled() and has_subscription(reporter["device_id"])):
        flash("יש לאפשר התראות או לשמור מספר נייד / כינוי קשר לפני השליחה", "error"); return redirect(url_for("report_new", location=code))
    report_id = create_report(report_type, text_body, code or None, resolve_location(code), dict(reporter))
    try:
        for upload in uploads:
            stored = save_upload(upload)
            try:
                drive_file_id = upload_drive_file(stored[5], stored[2], stored[3]) if drive_enabled() else None
                add_file(report_id, stored, drive_file_id=drive_file_id, persist_content=not drive_file_id)
            except Exception:
                delete_stored(stored[1]); raise
    except Exception:
        flash("לא הצלחנו לשמור את הקבצים. הדיווח נשמר ללא הקבצים שלא הושלמו.", "error")
    report, _ = get_report(report_id); notify(report)
    return redirect(url_for("report_success", report_id=report_id, token=report["public_token"]))


@app.get("/report/success/<int:report_id>")
def report_success(report_id):
    report, _ = get_report(report_id)
    if not report or not report_authorized(report): abort(404)
    pilot_token = sensor_pilot_signer().dumps(report_id)
    return render_template("report_success.html", report_id=report_id, token=report["public_token"], pilot_token=pilot_token), 200, {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


@app.get("/report/<int:report_id>")
def report_detail(report_id):
    report, files = get_report(report_id)
    if not report or not report_authorized(report): abort(404)
    return render_template("report_detail.html", report=report, files=files, messages=get_messages(report_id), token=report["public_token"])


@app.get("/api/report/<int:report_id>/updates")
def report_updates(report_id):
    """A small authenticated heartbeat used by the reporter's open call page."""
    report, _ = get_report(report_id)
    if not report or not report_authorized(report): abort(404)
    return jsonify({"updated_at": str(report["updated_at"])})


@app.post("/report/<int:report_id>/messages")
def reporter_message(report_id):
    report, _ = get_report(report_id)
    if not report or not report_authorized(report): abort(404)
    body = request.form.get("body", "").strip()
    if 1 <= len(body) <= 1000:
        add_message(report_id, report["reporter_name"] or "מדווח", "reporter", body)
    return redirect(url_for("report_detail", report_id=report_id, token=report["public_token"]))


@app.route("/manage/employees", methods=["GET", "POST"])
@manager_required
def manage_employees():
    if request.method == "POST":
        if not hmac.compare_digest(request.form.get('csrf',''), session.get('employee_csrf','missing')): abort(403)
        device = request.form.get("device_id", "")
        action = request.form.get("action", "")
        with connection() as conn:
            if action in {"verify", "revoke", "restore"}:
                if action == "verify": conn.execute("UPDATE reporter_devices SET verified=1 WHERE device_id=? AND active=1", (device,))
                else: conn.execute("UPDATE reporter_devices SET active=? WHERE device_id=?", (int(action == "restore"), device))
            elif action == "message":
                body = request.form.get("body", "").strip()
                department = request.form.get("department", "").strip()
                if not 1 <= len(body) <= 1000: abort(400)
                if department:
                    targets = conn.execute("SELECT device_id FROM reporter_devices WHERE active=1 AND verified=1 AND employee_department=?", (department,)).fetchall()
                else:
                    targets = conn.execute("SELECT device_id FROM reporter_devices WHERE active=1 AND verified=1 AND device_id=?", (device,)).fetchall()
                for target in targets:
                    conn.execute("INSERT INTO employee_inbox (message_id,device_id,author_name,body,created_at) VALUES (?,?,?,?,?)", (secrets.token_urlsafe(18),target['device_id'], session['display_name'],body, datetime.now(timezone.utc).isoformat()))
            else: abort(400)
        return redirect(url_for('manage_employees'))
    with connection() as conn:
        employees = conn.execute("SELECT device_id,reporter_name,phone,employee_department,email,verified,active FROM reporter_devices ORDER BY reporter_name").fetchall()
        deliveries = conn.execute("SELECT i.*,d.reporter_name FROM employee_inbox i JOIN reporter_devices d ON d.device_id=i.device_id ORDER BY i.created_at DESC LIMIT 100").fetchall()
    session.setdefault('employee_csrf', secrets.token_urlsafe(24))
    return render_template('employees.html', employees=employees, deliveries=deliveries)


@app.post('/manage/backup')
@manager_required
def backup_reports():
    if not hmac.compare_digest(request.form.get('csrf',''), session.get('employee_csrf','missing')): abort(403)
    if not drive_enabled(): abort(503)
    tables = ('reports','report_messages','maintenance_actions','maintenance_discussion','maintenance_events','case_receipts','employee_inbox')
    with connection() as conn:
        snapshot = {table: [dict(row) for row in conn.execute(f'SELECT * FROM {table}').fetchall()] for table in tables}
        for report in snapshot['reports']: report.pop('public_token', None)
        snapshot['report_files'] = [dict(row) for row in conn.execute('SELECT id,report_id,original_filename,mime_type,file_size,drive_file_id FROM report_files').fetchall()]
    upload_drive_file(json.dumps(snapshot, ensure_ascii=False, default=str).encode('utf-8'), 'plastopil-backup-'+datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')+'.json', 'application/json')
    flash('גיבוי המידע נשמר ב-Google Drive')
    return redirect(url_for('manage_employees'))


@app.get('/employee/inbox')
def employee_inbox():
    session.setdefault('employee_csrf', secrets.token_urlsafe(24))
    with connection() as conn:
        device = conn.execute("SELECT device_id FROM reporter_devices WHERE binding_token=? AND active=1 AND verified=1", (binding_token(),)).fetchone()
        if not device: abort(403)
        messages = conn.execute("SELECT * FROM employee_inbox WHERE device_id=? ORDER BY created_at DESC", (device['device_id'],)).fetchall()
    return render_template('employee_inbox.html', messages=messages)


@app.post('/employee/inbox/read')
def employee_inbox_read():
    if not hmac.compare_digest(request.form.get('csrf',''), session.get('employee_csrf','missing')): abort(403)
    with connection() as conn:
        conn.execute("UPDATE employee_inbox SET read_at=COALESCE(read_at,?) WHERE message_id=? AND device_id IN (SELECT device_id FROM reporter_devices WHERE binding_token=? AND active=1 AND verified=1)", (datetime.now(timezone.utc).isoformat(),request.form.get('message_id',''),binding_token()))
    return redirect(url_for('employee_inbox'))


@app.get("/manage")
@staff_required
def manage_dashboard():
    reports = list_reports(request.args.get("status", "all"))
    reports = [report for report in reports if not report["archived_at"]]
    if session.get("role") == "technician":
        reports = [report for report in reports if report["assigned_to"] == session.get("display_name")]
    pilot_phone = ""
    if session.get("role") == "manager":
        session.setdefault("pilot_recipient_csrf", secrets.token_urlsafe(24))
        with connection() as conn:
            recipient = conn.execute("SELECT phone FROM sensor_pilot_recipient WHERE id=1").fetchone()
        pilot_phone = recipient["phone"] if recipient else normalize_pilot_phone(os.getenv("SENSOR_PILOT_MANAGER_PHONE", ""))
    activity = manager_activity() if session.get("role") == "manager" else None
    return render_template("manage.html", reports=reports, active_status=request.args.get("status", "all"),
                           pilot_phone=pilot_phone, activity=activity)


@app.get("/manage/journal")
@staff_required
def manage_journal():
    user = get_user(session["user_id"])
    status = request.args.get("status", "all")
    if status not in {"all", "open", "closed"}: abort(400)
    return render_template("maintenance_journal.html", reports=list_journal(user, status), active_status=status)


@app.get("/manage/maintenance-dashboard")
@manager_required
def maintenance_dashboard():
    return render_template("maintenance_dashboard.html", stats=dashboard_snapshot(), reports=list_journal(status="open")[:12])


@app.get("/manage/knowledge")
@staff_required
def maintenance_knowledge():
    return render_template("maintenance_knowledge.html", records=search_knowledge(request.args.get("q", "")), query=request.args.get("q", "")[:120])


def staff_case(report_id):
    report, files = get_report(report_id)
    if not report: abort(404)
    if session.get("role") == "technician" and report["assigned_to"] != session.get("display_name"): abort(403)
    return report, files


@app.route("/manage/qr", methods=["GET", "POST"])
@manager_required
def manage_qrcodes():
    if request.method == "POST":
        name = request.form.get("name", "").strip()[:120]
        description = request.form.get("description", "").strip()[:500]
        location_code = request.form.get("location_code", "").strip().upper()[:120]
        if not name or not location_code:
            flash("יש להזין שם וקוד מיקום", "error")
        else:
            try:
                create_qrcode(name, description, location_code)
                flash("קוד QR נוצר ומוכן להדפסה", "success")
                return redirect(url_for("manage_qrcodes"))
            except Exception:
                flash("קוד המיקום כבר קיים. בחרו קוד שונה", "error")
    return render_template("manage_qr.html", codes=list_qrcodes())


@app.get("/manage/qr/<int:qr_id>/image.png")
@staff_required
def qrcode_image(qr_id):
    record = get_qrcode(qr_id)
    if not record: abort(404)
    target = url_for("report_from_qr", qr_id=record["id"], _external=True)
    return send_file(make_qr_png(target), mimetype="image/png", download_name=f"{record['location_code']}.png")


@app.get("/q/<int:qr_id>")
def report_from_qr(qr_id):
    """Compact destination encoded in printable QR labels."""
    record = get_qrcode(qr_id)
    if not record: abort(404)
    return redirect(url_for("report_new", location=record["location_code"]))


@app.get("/manage/qr/<int:qr_id>/print")
@manager_required
def qrcode_print(qr_id):
    record = get_qrcode(qr_id)
    if not record: abort(404)
    return render_template("print_qr.html", record=record)


@app.get("/manage/report/<int:report_id>")
@staff_required
def manage_report(report_id):
    report, files = staff_case(report_id)
    actions, discussion, events = get_case_history(report_id)
    return render_template("manage_report.html", report=report, files=files, messages=get_messages(report_id),
                           actions=actions, discussion=discussion, events=events)


@app.get("/manage/report/<int:report_id>/case")
@staff_required
def digital_case(report_id):
    report, files = staff_case(report_id)
    actions, discussion, events = get_case_history(report_id)
    return render_template("digital_case.html", report=report, files=files, messages=get_messages(report_id),
                           actions=actions, discussion=discussion, events=events,
                           receipt=receipt_state(report_id, session["user_id"]))


@app.post("/manage/report/<int:report_id>/case/receipt")
@staff_required
def digital_case_receipt(report_id):
    staff_case(report_id)
    state = mark_receipt(report_id, get_user(session["user_id"]), request.form.get("action") == "acknowledge")
    return jsonify({"viewed_at": str(state["viewed_at"]), "acknowledged_at": str(state["acknowledged_at"] or "")})


@app.post("/manage/report/<int:report_id>/actions")
@staff_required
def maintenance_action_create(report_id):
    report, _ = staff_case(report_id)
    if report["archived_at"]: abort(409)
    user = get_user(session["user_id"])
    outcome = request.form.get("outcome", "")
    work_done = request.form.get("work_done", "").strip()[:3000]
    parts = request.form.get("parts", "").strip()[:500]
    knowledge_note = request.form.get("knowledge_note", "").strip()[:1500]
    root_cause = request.form.get("root_cause", "").strip()[:500]
    uploads = [upload for upload in request.files.getlist("work_attachments") if upload and upload.filename]
    try:
        for upload in uploads: validate_upload(upload)
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("manage_report", report_id=report_id) + "#work-log")
    if len(work_done) < 5:
        flash("יש לתאר מה בוצע בחמש אותיות לפחות", "error")
    else:
        try:
            action_id = add_action(report_id, user, outcome, work_done, parts, knowledge_note, root_cause)
            for upload in uploads:
                stored = save_upload(upload)
                try:
                    drive_file_id = upload_drive_file(stored[5], stored[2], stored[3]) if drive_enabled() else None
                    add_file(report_id, stored, drive_file_id=drive_file_id, persist_content=not drive_file_id, action_id=action_id)
                except Exception:
                    delete_stored(stored[1]); raise
            flash("העבודה נשמרה ביומן ובבסיס הידע", "success")
        except ValueError as error:
            flash(str(error), "error")
        except Exception:
            flash("העבודה נשמרה, אך לא כל הקבצים המצורפים הועלו. בדקו את התיק.", "error")
    return redirect(url_for("manage_report", report_id=report_id) + "#work-log")


@app.post("/manage/report/<int:report_id>/discussion")
@staff_required
def maintenance_discussion_create(report_id):
    report, _ = staff_case(report_id)
    if report["archived_at"]: abort(409)
    body = request.form.get("body", "").strip()[:2000]
    if len(body) >= 2:
        add_discussion(report_id, get_user(session["user_id"]), body)
    else:
        flash("כתבו הודעה מקצועית לפני השליחה", "error")
    return redirect(url_for("manage_report", report_id=report_id) + "#internal-discussion")


@app.post("/manage/report/<int:report_id>/archive")
@manager_required
def maintenance_archive(report_id):
    report, _ = staff_case(report_id)
    if report["status"] != "resolved":
        flash("אפשר להעביר לארכיון רק קריאה שנסגרה", "error")
        return redirect(url_for("manage_report", report_id=report_id))
    archive_report(report_id, get_user(session["user_id"]))
    return redirect(url_for("manage_journal"))


@app.post("/manage/report/<int:report_id>/restore")
@manager_required
def maintenance_restore(report_id):
    staff_case(report_id)
    restore_report(report_id, get_user(session["user_id"]))
    return redirect(url_for("manage_report", report_id=report_id))


@app.post("/manage/report/<int:report_id>/workflow")
@manager_required
def manage_workflow(report_id):
    prior, _ = staff_case(report_id)
    if prior["archived_at"]: abort(409)
    status = request.form.get("status", "new")
    if status not in WORKFLOW_STATUSES: abort(400)
    assigned_to = request.form.get("assigned_to", "").strip()[:80]
    review_note = request.form.get("review_note", "").strip()[:1000]
    update_report_workflow(report_id, status, assigned_to, review_note)
    if status != prior["status"] or assigned_to != (prior["assigned_to"] or "") or review_note != (prior["review_note"] or ""):
        add_event(report_id, get_user(session["user_id"]), "workflow", f"{prior['status']} → {status}; מטפל: {assigned_to or 'לא הוקצה'}; {review_note}")
    report, _ = get_report(report_id)
    status_labels = {"new":"התקבלה", "reviewed":"נבדקה", "assigned":"הועברה לטיפול", "in_progress":"בטיפול", "resolved":"נסגרה"}
    notify_reporter(report, "PLASTOPIL — עדכון לקריאה", f"קריאה #{report_id}: {status_labels[status]}.")
    return redirect(url_for("manage_report", report_id=report_id))


@app.post("/manage/report/<int:report_id>/messages")
@staff_required
def manager_message(report_id):
    report, _ = staff_case(report_id)
    if report["archived_at"]: abort(409)
    body = request.form.get("body", "").strip(); author = session.get("display_name", "מוקד אחזקה")
    if 1 <= len(body) <= 1000:
        add_message(report_id, author or "מוקד אחזקה", session.get("role", "manager"), body)
    return redirect(url_for("manage_report", report_id=report_id))


@app.get("/report/<int:report_id>/files/<int:file_id>")
def report_file(report_id, file_id):
    report, _ = get_report(report_id)
    file = get_report_file(report_id, file_id)
    if not report or not file or not report_authorized(report): abort(404)
    # Drive is the primary cloud store. Database content and local paths remain
    # as backwards-compatible fallbacks for older reports and desktop mode.
    if file["drive_file_id"]:
        return send_file(io.BytesIO(download_drive_file(file["drive_file_id"])), mimetype=file["mime_type"], download_name=file["original_filename"])
    if file["content"]:
        return send_file(io.BytesIO(bytes(file["content"])), mimetype=file["mime_type"], download_name=file["original_filename"])
    path = Path(file["local_path"])
    return send_from_directory(BASE_DIR / "uploads", str(path.relative_to("uploads")).replace("\\", "/"), mimetype=file["mime_type"])


@app.errorhandler(413)
def too_large(error):
    flash("הקבצים גדולים מדי לשליחה", "error")
    return redirect(request.referrer or url_for("report_new"))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8010")), debug=False)
