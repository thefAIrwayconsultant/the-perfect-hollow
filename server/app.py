import hmac
import os
import re
import secrets
from datetime import datetime, timezone
from decimal import Decimal
from functools import wraps

import psycopg2
import psycopg2.extras
from flask import Flask, abort, jsonify, render_template_string, request

import mailer

app = Flask(__name__)

DATABASE_URL = os.environ.get("DATABASE_URL", "")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
TRACK_BASE = "https://track.theperfecthollow.com/t/"

SERVICE_TOWNS = [
    "Kingston", "Duxbury", "Marshfield", "Pembroke", "Norwell",
    "Scituate", "Plymouth", "Rockland", "Hanover",
]

ALLOWED_ORIGINS = {
    "https://theperfecthollow.com",
    "https://www.theperfecthollow.com",
    "https://the-perfect-hollow.onrender.com",
}


@app.after_request
def cors_headers(resp):
    origin = request.headers.get("Origin", "")
    if origin in ALLOWED_ORIGINS:
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
        resp.headers["Access-Control-Max-Age"] = "86400"
    return resp


_columns_ready = False


def ensure_columns():
    """Idempotently add the intake/email columns (they also exist from the
    Dec 2026 migration; this keeps a fresh database correct)."""
    global _columns_ready
    if _columns_ready:
        return
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE ph_bookings ADD COLUMN IF NOT EXISTS venmo text")
            cur.execute("ALTER TABLE ph_bookings ADD COLUMN IF NOT EXISTS needs_confirmation boolean DEFAULT false")
            cur.execute("ALTER TABLE ph_bookings ADD COLUMN IF NOT EXISTS test boolean NOT NULL DEFAULT false")
            cur.execute("ALTER TABLE ph_bookings ADD COLUMN IF NOT EXISTS email_status text")
            cur.execute("ALTER TABLE ph_bookings ADD COLUMN IF NOT EXISTS email_id text")
            cur.execute("ALTER TABLE ph_bookings ADD COLUMN IF NOT EXISTS archived boolean NOT NULL DEFAULT false")
            cur.execute("ALTER TABLE ph_bookings ADD COLUMN IF NOT EXISTS followup_status text")
            cur.execute("ALTER TABLE ph_bookings ADD COLUMN IF NOT EXISTS followup_id text")
            cur.execute("ALTER TABLE ph_bookings ADD COLUMN IF NOT EXISTS followup_at timestamptz")
            cur.execute("ALTER TABLE ph_bookings ADD COLUMN IF NOT EXISTS payment_status text")
            cur.execute("ALTER TABLE ph_bookings ADD COLUMN IF NOT EXISTS payment_id text")
            cur.execute("ALTER TABLE ph_bookings ADD COLUMN IF NOT EXISTS payment_at timestamptz")
            cur.execute("ALTER TABLE ph_bookings ADD COLUMN IF NOT EXISTS paid boolean NOT NULL DEFAULT false")
            cur.execute("ALTER TABLE ph_bookings ADD COLUMN IF NOT EXISTS reminder_status text")
            cur.execute("ALTER TABLE ph_bookings ADD COLUMN IF NOT EXISTS reminder_id text")
            cur.execute("ALTER TABLE ph_bookings ADD COLUMN IF NOT EXISTS reminder_at timestamptz")
            cur.execute("UPDATE ph_bookings SET email_status = 'none' WHERE email_status IS NULL AND created_at < now() - interval '1 minute'")
            cur.execute("ALTER TABLE ph_bookings ALTER COLUMN email_status SET DEFAULT 'pending'")
            cur.execute("ALTER TABLE ph_bookings ALTER COLUMN email_status SET NOT NULL")
            for n in range(1, 6):
                cur.execute(f"ALTER TABLE ph_bookings ADD COLUMN IF NOT EXISTS stage{n}_at timestamptz")
        conn.commit()
        _columns_ready = True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O/1/l/I

STAGES = [
    "Order received",
    "En route to pick up",
    "Being sharpened",
    "Out for delivery",
    "Delivered",
]

STATUS_LINES = {
    1: "We've got your request",
    2: "We're on our way to grab your skates",
    3: "On the bench now \u2014 getting them dialed in",
    4: "Sharp and headed back to you",
    5: "Delivered \u2014 see you out there",
}

TITLES = {
    1: "We've got your request",
    2: "We're on our way",
    3: "Your skates are being sharpened",
    4: "On the way back to you",
    5: "Delivered",
}

try:
    from zoneinfo import ZoneInfo

    ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - tzdata missing
    ET = timezone.utc

ELAPSED_PREFIX = {
    1: "Request in",
    2: "On the road",
    3: "On the bench",
    4: "On its way back",
}


def fmt_time(dt):
    if dt is None:
        return None
    return dt.astimezone(ET).strftime("%I:%M %p").lstrip("0")


def elapsed_line_for(stage, stamp):
    """Real elapsed time in the current stage, from its actual stamp.
    Returns None when there is nothing honest to show."""
    if stage not in ELAPSED_PREFIX or stamp is None:
        return None
    secs = (datetime.now(timezone.utc) - stamp).total_seconds()
    if secs < 60:
        return f"{ELAPSED_PREFIX[stage]} \u2014 just now"
    minutes = int(secs // 60)
    if minutes < 60:
        dur = f"{minutes} min"
    else:
        hours, rem = divmod(minutes, 60)
        dur = f"{hours} hr {rem} min" if rem else f"{hours} hr"
    return f"{ELAPSED_PREFIX[stage]} for {dur}"


def get_db():
    return psycopg2.connect(DATABASE_URL)


def require_admin(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not ADMIN_TOKEN:
            return jsonify({"error": "admin auth not configured"}), 503
        supplied = request.headers.get("X-Admin-Token", "")
        if not hmac.compare_digest(supplied, ADMIN_TOKEN):
            return jsonify({"error": "unauthorized"}), 401
        return fn(*args, **kwargs)

    return wrapper


def serialize(row):
    out = dict(row)
    for key, value in list(out.items()):
        if isinstance(value, Decimal):
            out[key] = float(value)
        elif isinstance(value, datetime):
            out[key] = value.astimezone(timezone.utc).isoformat()
    return out


def fetch_booking(code):
    conn = get_db()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM ph_bookings WHERE code = %s", (code,))
            row = cur.fetchone()
            return dict(row) if row else None
    finally:
        conn.close()


def new_code():
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(10))


@app.get("/healthz")
def healthz():
    return "ok", 200, {"Content-Type": "text/plain"}


_LOGO_PNG = None


@app.get("/logo.png")
def logo_png():
    """The PH roundel logo (256px), served for email headers."""
    global _LOGO_PNG
    if _LOGO_PNG is None:
        import base64

        with open(os.path.join(os.path.dirname(__file__), "assets", "logo-roundel.b64")) as fh:
            _LOGO_PNG = base64.b64decode(fh.read())
    return _LOGO_PNG, 200, {"Content-Type": "image/png", "Cache-Control": "public, max-age=86400"}


@app.post("/api/bookings")
@require_admin
def create_booking():
    ensure_columns()
    data = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            for _ in range(5):
                code = new_code()
                try:
                    cur.execute(
                        """
                        INSERT INTO ph_bookings
                          (code, name, email, phone, venmo, address, town,
                           pickup_label, return_label, pairs, skate_type,
                           hollow, total, stage, needs_confirmation, stage1_at,
                           email_status, test)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s,now(),%s,%s)
                        RETURNING *
                        """,
                        (
                            code,
                            data.get("name"),
                            data.get("email"),
                            data.get("phone"),
                            data.get("venmo"),
                            data.get("address"),
                            data.get("town"),
                            data.get("pickup_label"),
                            data.get("return_label"),
                            data.get("pairs"),
                            data.get("skate_type"),
                            data.get("hollow"),
                            data.get("total"),
                            bool(data.get("needs_confirmation")),
                            "pending" if data.get("email_status") == "pending" else "none",
                            bool(data.get("test")),
                        ),
                    )
                    row = cur.fetchone()
                    conn.commit()
                    break
                except psycopg2.errors.UniqueViolation:
                    conn.rollback()
                    row = None
            if row is None:
                return jsonify({"error": "could not allocate a tracking code"}), 500
    finally:
        conn.close()
    booking = serialize(row)
    return jsonify({"code": booking["code"], "track_url": TRACK_BASE + booking["code"], "booking": booking}), 201


@app.get("/api/bookings")
@require_admin
def list_bookings():
    ensure_columns()
    email_status = request.args.get("email_status")
    conn = get_db()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            if email_status:
                cur.execute(
                    "SELECT * FROM ph_bookings WHERE email_status = %s ORDER BY created_at DESC, id DESC",
                    (email_status,),
                )
            else:
                cur.execute("SELECT * FROM ph_bookings ORDER BY created_at DESC, id DESC")
            rows = [serialize(r) for r in cur.fetchall()]
    finally:
        conn.close()
    return jsonify(rows)


@app.post("/api/bookings/<code>/email-sent")
@require_admin
def mark_email_sent(code):
    ensure_columns()
    data = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "UPDATE ph_bookings SET email_status = 'sent', email_id = %s, updated_at = now() WHERE code = %s RETURNING *",
                (data.get("email_id"), code),
            )
            row = cur.fetchone()
            conn.commit()
    finally:
        conn.close()
    if row is None:
        return jsonify({"error": "booking not found"}), 404
    return jsonify(serialize(row))


def _coerce_int(value, default=None):
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return int(value)
    if value is None:
        return default
    m = re.search(r"\d+", str(value))
    return int(m.group()) if m else default


def _coerce_total(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if value is None:
        return None
    m = re.search(r"\d+(?:\.\d+)?", str(value).replace(",", ""))
    return float(m.group()) if m else None


def _coerce_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("true", "1", "yes", "on")


def _canon_town(name):
    if not name:
        return None
    target = str(name).strip().lower()
    for town in SERVICE_TOWNS:
        if town.lower() == target:
            return town
    return None


@app.route("/intake", methods=["POST", "OPTIONS"])
def intake():
    """Public booking intake from the website form. Creates the booking row
    and, when a Resend key is configured, sends the customer email right
    away. The confirmation page never waits on this: the form fires it
    keepalive-style and ignores the result."""
    if request.method == "OPTIONS":
        return "", 204
    ensure_columns()
    data = request.get_json(silent=True)
    if data is None:
        data = request.form.to_dict()
    if str(data.get("company") or "").strip():
        return jsonify({"error": "rejected"}), 400
    name = str(data.get("name") or "").strip()
    email = str(data.get("email") or "").strip()
    address = str(data.get("address") or "").strip()
    town = _canon_town(data.get("town"))
    if not name or not email or "@" not in email or not address or town is None:
        return jsonify({"error": "missing or invalid fields"}), 400

    booking = {
        "name": name,
        "email": email,
        "phone": str(data.get("phone") or "").strip() or None,
        "venmo": str(data.get("venmo") or "").strip() or None,
        "address": address,
        "town": town,
        "pickup_label": str(data.get("pickup_label") or "").strip() or None,
        "return_label": str(data.get("return_label") or "").strip() or None,
        "pairs": _coerce_int(data.get("pairs"), 1),
        "skate_type": str(data.get("skate_type") or "").strip() or None,
        "hollow": str(data.get("hollow") or "").strip() or None,
        "total": _coerce_total(data.get("total")),
        "needs_confirmation": _coerce_bool(data.get("needs_confirmation")),
    }
    is_test = "pip test" in name.lower()
    email_status = "skipped" if is_test else "pending"

    conn = get_db()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            row = None
            for _ in range(5):
                code = new_code()
                try:
                    cur.execute(
                        """
                        INSERT INTO ph_bookings
                          (code, name, email, phone, venmo, address, town,
                           pickup_label, return_label, pairs, skate_type,
                           hollow, total, stage, needs_confirmation, test,
                           email_status, stage1_at)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s,%s,%s,now())
                        RETURNING *
                        """,
                        (
                            code,
                            booking["name"], booking["email"], booking["phone"],
                            booking["venmo"], booking["address"], booking["town"],
                            booking["pickup_label"], booking["return_label"],
                            booking["pairs"], booking["skate_type"],
                            booking["hollow"], booking["total"],
                            booking["needs_confirmation"], is_test, email_status,
                        ),
                    )
                    row = cur.fetchone()
                    conn.commit()
                    break
                except psycopg2.errors.UniqueViolation:
                    conn.rollback()
                    row = None
            if row is None:
                return jsonify({"error": "could not allocate a tracking code"}), 500
    finally:
        conn.close()

    code = row["code"]
    track_url = TRACK_BASE + code

    # Send immediately when a key is configured. Any failure is recorded on
    # the row and never fails the intake.
    if not is_test and RESEND_API_KEY:
        status, result = mailer.send_booking_email(RESEND_API_KEY, booking, track_url)
        conn = get_db()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE ph_bookings SET email_status = %s, email_id = %s, updated_at = now() WHERE code = %s",
                    (status, result if status == "sent" else None, code),
                )
            conn.commit()
        finally:
            conn.close()

    return jsonify({"code": code, "track_url": track_url}), 201


@app.post("/api/bookings/<code>/stage")
@require_admin
def set_stage(code):
    data = request.get_json(force=True, silent=True) or {}
    stage = data.get("stage")
    if not isinstance(stage, int) or stage < 1 or stage > 5:
        return jsonify({"error": "stage must be an integer 1..5"}), 400
    ensure_columns()
    conn = get_db()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT stage FROM ph_bookings WHERE code = %s", (code,)
            )
            prev = cur.fetchone()
            prev_stage = prev["stage"] if prev else None
            cur.execute(
                f"UPDATE ph_bookings SET stage = %s, stage{stage}_at = now(), updated_at = now() WHERE code = %s RETURNING *",
                (stage, code),
            )
            row = cur.fetchone()
            conn.commit()
    finally:
        conn.close()
    if row is None:
        return jsonify({"error": "booking not found"}), 404
    # Moving from sharpening (3) to out for delivery (4): email the customer
    # that payment is due by Venmo before the drop. Once only per booking;
    # a failed send is recorded so the /payment-email endpoint can retry.
    if (
        stage == 4
        and prev_stage != 4
        and not row.get("test")
        and row.get("payment_status") != "sent"
        and RESEND_API_KEY
    ):
        try:
            booking = serialize(row)
            status, result = mailer.send_payment_email(
                RESEND_API_KEY, booking, TRACK_BASE + code
            )
            conn = get_db()
            try:
                with conn.cursor() as cur:
                    if status == "sent":
                        cur.execute(
                            "UPDATE ph_bookings SET payment_status = 'sent', "
                            "payment_id = %s, payment_at = now(), "
                            "updated_at = now() WHERE code = %s",
                            (result, code),
                        )
                    else:
                        cur.execute(
                            "UPDATE ph_bookings SET payment_status = 'failed', "
                            "updated_at = now() WHERE code = %s",
                            (code,),
                        )
                conn.commit()
            finally:
                conn.close()
        except Exception:
            pass  # an email problem must never break a stage update
    return jsonify(serialize(row))


@app.post("/api/bookings/delete-tests")
@require_admin
def delete_tests():
    ensure_columns()
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM ph_bookings WHERE test = true "
                "OR name ILIKE 'Pip Test%' OR name ILIKE 'Stress Test%' "
                "RETURNING code"
            )
            codes = [r[0] for r in cur.fetchall()]
            conn.commit()
    finally:
        conn.close()
    return jsonify({"deleted": len(codes), "codes": codes})


@app.delete("/api/bookings/<code>")
@require_admin
def delete_booking(code):
    ensure_columns()
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM ph_bookings WHERE code = %s", (code,))
            deleted = cur.rowcount
            conn.commit()
    finally:
        conn.close()
    if not deleted:
        return jsonify({"error": "booking not found"}), 404
    return jsonify({"deleted": code})


@app.post("/api/bookings/<code>/archive")
@require_admin
def set_archived(code):
    data = request.get_json(force=True, silent=True) or {}
    archived = data.get("archived", True)
    if not isinstance(archived, bool):
        return jsonify({"error": "archived must be a boolean"}), 400
    ensure_columns()
    conn = get_db()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "UPDATE ph_bookings SET archived = %s, updated_at = now() WHERE code = %s RETURNING *",
                (archived, code),
            )
            row = cur.fetchone()
            conn.commit()
    finally:
        conn.close()
    if row is None:
        return jsonify({"error": "booking not found"}), 404
    return jsonify(serialize(row))


@app.post("/api/bookings/<code>/followup-email")
@require_admin
def send_followup(code):
    """Send the delivered + tip email for a booking. Only for bookings at
    stage 5 (delivered), and only once — a booking whose follow-up already
    went out returns already_sent instead of emailing twice."""
    ensure_columns()
    booking = fetch_booking(code)
    if booking is None:
        return jsonify({"error": "booking not found"}), 404
    if booking.get("stage") != 5:
        return jsonify({"error": "booking is not delivered yet"}), 400
    if booking.get("followup_status") == "sent":
        return jsonify({"status": "already_sent",
                        "followup_id": booking.get("followup_id")})
    if not RESEND_API_KEY:
        return jsonify({"error": "email is not configured on the server"}), 503
    status, result = mailer.send_followup_email(RESEND_API_KEY, booking)
    conn = get_db()
    try:
        with conn.cursor() as cur:
            if status == "sent":
                cur.execute(
                    "UPDATE ph_bookings SET followup_status = 'sent', "
                    "followup_id = %s, followup_at = now(), updated_at = now() "
                    "WHERE code = %s",
                    (result, code),
                )
            else:
                cur.execute(
                    "UPDATE ph_bookings SET followup_status = 'failed', "
                    "updated_at = now() WHERE code = %s",
                    (code,),
                )
        conn.commit()
    finally:
        conn.close()
    if status != "sent":
        return jsonify({"status": "failed", "error": result}), 502
    return jsonify({"status": "sent", "followup_id": result})


@app.post("/api/bookings/<code>/payment-email")
@require_admin
def send_payment(code):
    """Send (or retry) the payment-due email for a booking that is out for
    delivery or delivered. Only once — a booking whose payment email already
    went out returns already_sent instead of emailing twice."""
    ensure_columns()
    booking = fetch_booking(code)
    if booking is None:
        return jsonify({"error": "booking not found"}), 404
    if (booking.get("stage") or 0) < 4:
        return jsonify({"error": "booking is not out for delivery yet"}), 400
    if booking.get("payment_status") == "sent":
        return jsonify({"status": "already_sent",
                        "payment_id": booking.get("payment_id")})
    if not RESEND_API_KEY:
        return jsonify({"error": "email is not configured on the server"}), 503
    status, result = mailer.send_payment_email(
        RESEND_API_KEY, serialize(booking), TRACK_BASE + code
    )
    conn = get_db()
    try:
        with conn.cursor() as cur:
            if status == "sent":
                cur.execute(
                    "UPDATE ph_bookings SET payment_status = 'sent', "
                    "payment_id = %s, payment_at = now(), updated_at = now() "
                    "WHERE code = %s",
                    (result, code),
                )
            else:
                cur.execute(
                    "UPDATE ph_bookings SET payment_status = 'failed', "
                    "updated_at = now() WHERE code = %s",
                    (code,),
                )
        conn.commit()
    finally:
        conn.close()
    if status != "sent":
        return jsonify({"status": "failed", "error": result}), 502
    return jsonify({"status": "sent", "payment_id": result})


@app.post("/api/bookings/<code>/paid")
@require_admin
def set_paid(code):
    """Mark a booking paid (or unmark it). The portal flips this when the
    Venmo payment lands; the near-stop reminder only fires for bookings
    that are not marked paid."""
    data = request.get_json(force=True, silent=True) or {}
    paid = data.get("paid", True)
    if not isinstance(paid, bool):
        return jsonify({"error": "paid must be a boolean"}), 400
    ensure_columns()
    conn = get_db()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "UPDATE ph_bookings SET paid = %s, updated_at = now() "
                "WHERE code = %s RETURNING *",
                (paid, code),
            )
            row = cur.fetchone()
            conn.commit()
    finally:
        conn.close()
    if row is None:
        return jsonify({"error": "booking not found"}), 404
    return jsonify(serialize(row))


@app.post("/api/bookings/<code>/payment-reminder")
@require_admin
def send_payment_reminder(code):
    """"Almost there — please pay before we arrive" reminder. The Ops Portal
    calls this during Run Mode when the driver comes within a mile of a
    delivery stop. Guards: booking out for delivery (stage 4), not a test,
    not marked paid, and never sent twice."""
    ensure_columns()
    booking = fetch_booking(code)
    if booking is None:
        return jsonify({"error": "booking not found"}), 404
    if booking.get("test"):
        return jsonify({"status": "skipped_test"}), 200
    if booking.get("stage") != 4:
        return jsonify({"error": "booking is not out for delivery"}), 400
    if booking.get("paid"):
        return jsonify({"status": "already_paid"}), 200
    if booking.get("reminder_status") == "sent":
        return jsonify({"status": "already_sent",
                        "reminder_id": booking.get("reminder_id")})
    if not RESEND_API_KEY:
        return jsonify({"error": "email is not configured on the server"}), 503
    status, result = mailer.send_reminder_email(
        RESEND_API_KEY, serialize(booking), TRACK_BASE + code
    )
    conn = get_db()
    try:
        with conn.cursor() as cur:
            if status == "sent":
                cur.execute(
                    "UPDATE ph_bookings SET reminder_status = 'sent', "
                    "reminder_id = %s, reminder_at = now(), "
                    "updated_at = now() WHERE code = %s",
                    (result, code),
                )
            else:
                cur.execute(
                    "UPDATE ph_bookings SET reminder_status = 'failed', "
                    "updated_at = now() WHERE code = %s",
                    (code,),
                )
        conn.commit()
    finally:
        conn.close()
    if status != "sent":
        return jsonify({"status": "failed", "error": result}), 502
    return jsonify({"status": "sent", "reminder_id": result})


TRACKER_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="30">
<title>Track your skates \u2014 The Perfect Hollow</title>
<link href="https://fonts.googleapis.com/css2?family=Barlow:wght@400;500;600;700&family=Oswald:wght@500;600;700&display=swap" rel="stylesheet">
<style>
  * { box-sizing: border-box; }
  body { margin:0; font-family:'Barlow',Arial,sans-serif; background:#04182e; padding:18px 12px 30px; }
  .card { max-width:640px; margin:0 auto; background:#082E58; border-radius:18px; padding:26px 30px 28px; box-shadow:0 10px 30px rgba(0,0,0,.35); }
  .kicker { font-family:'Oswald',sans-serif; font-size:11px; letter-spacing:4px; color:#79BDE8; text-transform:uppercase; }
  .live { display:inline-block; margin-left:10px; color:#a8d8f8; letter-spacing:2px; }
  .livedot { display:inline-block; width:8px; height:8px; border-radius:50%; background:#79BDE8; margin-right:5px; vertical-align:1px; animation:livepulse 1.6s ease-in-out infinite; }
  @keyframes livepulse { 0%,100% { box-shadow:0 0 0 0 rgba(121,189,232,.55); opacity:1; } 50% { box-shadow:0 0 0 6px rgba(121,189,232,0); opacity:.65; } }
  .title { font-family:'Oswald',sans-serif; font-size:25px; font-weight:600; color:#fff; text-transform:uppercase; letter-spacing:1px; margin-top:4px; line-height:1.2; }
  .sub { color:#bcd6f2; font-size:14px; margin-top:4px; }
  .stagecount { color:#79BDE8; font-size:12px; font-weight:600; letter-spacing:1.5px; text-transform:uppercase; margin-top:6px; }
  .rink { position:relative; margin-top:28px; height:54px; background:#eef6fd; border-radius:27px; }
  .fill { position:absolute; left:0; top:0; height:54px; background:linear-gradient(100deg,#79BDE8 0%,#bfe2f8 50%,#79BDE8 100%); background-size:200% 100%; animation:shimmer 3.5s linear infinite; border-radius:27px 0 0 27px; }
  .fill.full { border-radius:27px; }
  @keyframes shimmer { 0% { background-position:120% 0; } 100% { background-position:-80% 0; } }
  .line { position:absolute; top:0; height:54px; width:5px; }
  .blueline { background:#1c6fb8; opacity:.55; }
  .redline { background:#d33f49; opacity:.8; width:6px; }
  .puck { position:absolute; top:50%; transform:translate(-50%,-50%); width:44px; height:44px; border-radius:50%; background:#0b1c2c; border:3px solid #ffffff; color:#79BDE8; font-family:'Oswald',sans-serif; font-size:13px; font-weight:700; text-align:center; line-height:40px; box-shadow:0 3px 8px rgba(0,0,0,.35); animation:puckpulse 2.2s ease-in-out infinite; }
  @keyframes puckpulse { 0%,100% { box-shadow:0 3px 8px rgba(0,0,0,.35), 0 0 0 0 rgba(121,189,232,.45); } 50% { box-shadow:0 3px 8px rgba(0,0,0,.35), 0 0 0 10px rgba(121,189,232,0); } }
  .stages { display:table; width:100%; margin-top:16px; table-layout:fixed; }
  .stage { display:table-cell; text-align:center; font-size:12px; color:#8aa3bb; font-weight:600; padding:0 2px; vertical-align:top; }
  .stage .dot { display:block; width:9px; height:9px; border-radius:50%; background:#3d5a76; margin:0 auto 6px; }
  .stage .stime { display:block; margin-top:4px; font-size:11px; font-weight:500; color:#7fa8c9; letter-spacing:.3px; }
  .stage.done { color:#bcd6f2; }
  .stage.done .dot { background:#79BDE8; }
  .stage.now { color:#ffffff; }
  .stage.now .dot { background:#ffffff; border:2px solid #79BDE8; width:11px; height:11px; }
  .status { margin-top:18px; background:rgba(121,189,232,.14); border:1px solid rgba(121,189,232,.45); border-radius:10px; padding:10px 14px; color:#dff0fd; font-size:15px; }
  .elapsed { margin-top:5px; font-size:13px; color:#a8d8f8; }
  .windows { margin-top:16px; color:#bcd6f2; font-size:14px; line-height:1.55; }
  .windows b { color:#fff; font-weight:600; }
  .foot { max-width:640px; margin:14px auto 0; text-align:center; color:#5f7c99; font-size:12px; }
</style>
</head>
<body>
<div class="card">
  <div class="kicker">The Perfect Hollow &middot; Order Tracker <span class="live"><span class="livedot"></span>LIVE</span></div>
  <div class="title">{{ title }}</div>
  <div class="sub">{{ subline }}</div>
  <div class="stagecount">Stage {{ stage }} of 5</div>
  <div class="rink">
    <div class="fill{% if stage == 5 %} full{% endif %}" style="width:{{ pct }}%"></div>
    <div class="line blueline" style="left:25%"></div>
    <div class="line redline" style="left:50%"></div>
    <div class="line blueline" style="left:75%"></div>
    <div class="puck" style="left:{{ pct }}%">PH</div>
  </div>
  <div class="stages">
    {% for s in stages %}
    <div class="stage {% if s.num < stage %}done{% elif s.num == stage %}{% if stage == 5 %}done{% else %}now{% endif %}{% endif %}"><span class="dot"></span>{{ s.label }}{% if s.time %}<span class="stime">{{ s.time }}</span>{% endif %}</div>
    {% endfor %}
  </div>
  <div class="status">{{ status_line }}{% if elapsed_line %}<div class="elapsed">{{ elapsed_line }}</div>{% endif %}</div>
  {% if pickup_label or return_label %}
  <div class="windows">
    {% if pickup_label %}<div><b>Pickup:</b> {{ pickup_label }}</div>{% endif %}
    {% if return_label %}<div><b>Back to you:</b> {{ return_label }}</div>{% endif %}
  </div>
  {% endif %}
</div>
<div class="foot">Updated just now &middot; refreshes automatically <span id="cd">&middot; 0:30</span></div>
<script>
  (function () {
    var left = 30, el = document.getElementById("cd");
    setInterval(function () {
      left = left > 0 ? left - 1 : 0;
      if (el) el.textContent = "\u00b7 0:" + (left < 10 ? "0" : "") + left;
    }, 1000);
  })();
</script>
</body>
</html>
"""

NOT_FOUND_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tracking link not found \u2014 The Perfect Hollow</title>
<link href="https://fonts.googleapis.com/css2?family=Barlow:wght@400;500;600;700&family=Oswald:wght@500;600;700&display=swap" rel="stylesheet">
<style>
  body { margin:0; font-family:'Barlow',Arial,sans-serif; background:#04182e; padding:24px 12px; }
  .card { max-width:520px; margin:0 auto; background:#082E58; border-radius:18px; padding:30px; text-align:center; box-shadow:0 10px 30px rgba(0,0,0,.35); }
  .kicker { font-family:'Oswald',sans-serif; font-size:11px; letter-spacing:4px; color:#79BDE8; text-transform:uppercase; }
  h1 { font-family:'Oswald',sans-serif; color:#fff; font-size:23px; text-transform:uppercase; letter-spacing:1px; margin:8px 0 6px; }
  p { color:#bcd6f2; font-size:15px; line-height:1.55; margin:0; }
</style>
</head>
<body>
<div class="card">
  <div class="kicker">The Perfect Hollow &middot; Order Tracker</div>
  <h1>We can&rsquo;t find that link</h1>
  <p>That tracking link doesn&rsquo;t match any order on our bench. Double-check the link in your confirmation email &mdash; or just reply to that email and we&rsquo;ll sort it out.</p>
</div>
</body>
</html>
"""


@app.get("/t/<code>")
def tracker_page(code):
    booking = fetch_booking(code)
    if booking is None:
        return NOT_FOUND_PAGE, 404
    stage = booking.get("stage") or 1
    pct = 10 + (stage - 1) * 20  # stage 1..5 -> 10,30,50,70,90
    first_name = (booking.get("name") or "").strip().split(" ")[0]
    bits = []
    if first_name:
        bits.append(first_name)
    if booking.get("pairs"):
        bits.append(f"{booking['pairs']} pair" + ("s" if booking["pairs"] != 1 else ""))
    if booking.get("skate_type"):
        bits.append(booking["skate_type"])
    if booking.get("hollow"):
        bits.append(f"{booking['hollow']} hollow")
    stages = [
        {
            "num": i + 1,
            "label": label,
            "time": fmt_time(booking.get(f"stage{i + 1}_at")),
        }
        for i, label in enumerate(STAGES)
    ]
    return render_template_string(
        TRACKER_PAGE,
        title=TITLES[stage],
        subline=" \u00b7 ".join(bits),
        pct=pct,
        stage=stage,
        stages=stages,
        status_line=STATUS_LINES[stage],
        elapsed_line=elapsed_line_for(stage, booking.get(f"stage{stage}_at")),
        pickup_label=booking.get("pickup_label"),
        return_label=booking.get("return_label"),
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
