import hmac
import os
import secrets
from datetime import datetime, timezone
from decimal import Decimal
from functools import wraps

import psycopg2
import psycopg2.extras
from flask import Flask, abort, jsonify, render_template_string, request

app = Flask(__name__)

DATABASE_URL = os.environ.get("DATABASE_URL", "")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
TRACK_BASE = "https://track.theperfecthollow.com/t/"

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


@app.post("/api/bookings")
@require_admin
def create_booking():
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
                          (code, name, email, phone, address, town,
                           pickup_label, return_label, pairs, skate_type,
                           hollow, total, stage)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1)
                        RETURNING *
                        """,
                        (
                            code,
                            data.get("name"),
                            data.get("email"),
                            data.get("phone"),
                            data.get("address"),
                            data.get("town"),
                            data.get("pickup_label"),
                            data.get("return_label"),
                            data.get("pairs"),
                            data.get("skate_type"),
                            data.get("hollow"),
                            data.get("total"),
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
    conn = get_db()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM ph_bookings ORDER BY created_at DESC, id DESC")
            rows = [serialize(r) for r in cur.fetchall()]
    finally:
        conn.close()
    return jsonify(rows)


@app.post("/api/bookings/<code>/stage")
@require_admin
def set_stage(code):
    data = request.get_json(force=True, silent=True) or {}
    stage = data.get("stage")
    if not isinstance(stage, int) or stage < 1 or stage > 5:
        return jsonify({"error": "stage must be an integer 1..5"}), 400
    conn = get_db()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "UPDATE ph_bookings SET stage = %s, updated_at = now() WHERE code = %s RETURNING *",
                (stage, code),
            )
            row = cur.fetchone()
            conn.commit()
    finally:
        conn.close()
    if row is None:
        return jsonify({"error": "booking not found"}), 404
    return jsonify(serialize(row))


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
  .title { font-family:'Oswald',sans-serif; font-size:25px; font-weight:600; color:#fff; text-transform:uppercase; letter-spacing:1px; margin-top:4px; line-height:1.2; }
  .sub { color:#bcd6f2; font-size:14px; margin-top:4px; }
  .rink { position:relative; margin-top:28px; height:54px; background:#eef6fd; border-radius:27px; }
  .fill { position:absolute; left:0; top:0; height:54px; background:#79BDE8; border-radius:27px 0 0 27px; }
  .fill.full { border-radius:27px; }
  .line { position:absolute; top:0; height:54px; width:5px; }
  .blueline { background:#1c6fb8; opacity:.55; }
  .redline { background:#d33f49; opacity:.8; width:6px; }
  .puck { position:absolute; top:50%; transform:translate(-50%,-50%); width:44px; height:44px; border-radius:50%; background:#0b1c2c; border:3px solid #ffffff; color:#79BDE8; font-family:'Oswald',sans-serif; font-size:13px; font-weight:700; text-align:center; line-height:40px; box-shadow:0 3px 8px rgba(0,0,0,.35); }
  .stages { display:table; width:100%; margin-top:16px; table-layout:fixed; }
  .stage { display:table-cell; text-align:center; font-size:12px; color:#8aa3bb; font-weight:600; padding:0 2px; vertical-align:top; }
  .stage .dot { display:block; width:9px; height:9px; border-radius:50%; background:#3d5a76; margin:0 auto 6px; }
  .stage.done { color:#bcd6f2; }
  .stage.done .dot { background:#79BDE8; }
  .stage.now { color:#ffffff; }
  .stage.now .dot { background:#ffffff; border:2px solid #79BDE8; width:11px; height:11px; }
  .status { margin-top:18px; background:rgba(121,189,232,.14); border:1px solid rgba(121,189,232,.45); border-radius:10px; padding:10px 14px; color:#dff0fd; font-size:15px; }
  .windows { margin-top:16px; color:#bcd6f2; font-size:14px; line-height:1.55; }
  .windows b { color:#fff; font-weight:600; }
  .foot { max-width:640px; margin:14px auto 0; text-align:center; color:#5f7c99; font-size:12px; }
</style>
</head>
<body>
<div class="card">
  <div class="kicker">The Perfect Hollow &middot; Order Tracker</div>
  <div class="title">{{ title }}</div>
  <div class="sub">{{ subline }}</div>
  <div class="rink">
    <div class="fill{% if stage == 5 %} full{% endif %}" style="width:{{ pct }}%"></div>
    <div class="line blueline" style="left:25%"></div>
    <div class="line redline" style="left:50%"></div>
    <div class="line blueline" style="left:75%"></div>
    <div class="puck" style="left:{{ pct }}%">PH</div>
  </div>
  <div class="stages">
    {% for s in stages %}
    <div class="stage {% if s.num < stage %}done{% elif s.num == stage %}{% if stage == 5 %}done{% else %}now{% endif %}{% endif %}"><span class="dot"></span>{{ s.label }}</div>
    {% endfor %}
  </div>
  <div class="status">{{ status_line }}</div>
  {% if pickup_label or return_label %}
  <div class="windows">
    {% if pickup_label %}<div><b>Pickup:</b> {{ pickup_label }}</div>{% endif %}
    {% if return_label %}<div><b>Back to you:</b> {{ return_label }}</div>{% endif %}
  </div>
  {% endif %}
</div>
<div class="foot">This page refreshes on its own &mdash; no need to reload.</div>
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
    stages = [{"num": i + 1, "label": label} for i, label in enumerate(STAGES)]
    return render_template_string(
        TRACKER_PAGE,
        title=TITLES[stage],
        subline=" \u00b7 ".join(bits),
        pct=pct,
        stage=stage,
        stages=stages,
        status_line=STATUS_LINES[stage],
        pickup_label=booking.get("pickup_label"),
        return_label=booking.get("return_label"),
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
