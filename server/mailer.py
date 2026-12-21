"""Server-side Perfect Hollow booking emails.

Rendering is a direct port of ~/workspace/the-perfect-hollow-tools/
send_booking_email.py: the templates in email_templates/ still carry the
original sample values, and every render swaps them for the booking's real
values via the same anchor strings. Confirmed bookings additionally get the
tracker button pointed at the booking's real track_url and the Venmo QR as
a CID attachment (data-URI images do not render in Gmail).

Sending goes straight to the Resend API with urllib. A browser-like
User-Agent is required: Cloudflare refuses the default Python UA with
error 1010.
"""

import base64
import html
import json
import os
import re
import urllib.error
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIRMED_TPL = os.path.join(BASE_DIR, "email_templates", "email-confirmed.html")
FOLLOWUP_TPL = os.path.join(BASE_DIR, "email_templates", "email-follow-up.html")
DELIVERED_TPL = os.path.join(BASE_DIR, "email_templates", "email-delivered.html")
PAYMENT_TPL = os.path.join(BASE_DIR, "email_templates", "email-payment.html")
REMINDER_TPL = os.path.join(BASE_DIR, "email_templates", "email-reminder.html")
QR_B64 = os.path.join(BASE_DIR, "assets", "venmo-qr-card.b64")

FROM = "The Perfect Hollow <hello@theperfecthollow.com>"
RESEND_URL = "https://api.resend.com/emails"
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
SAMPLE_TRACK_URL = "https://track.theperfecthollow.com/t/SAMPLECODE"

# Sample values baked into the templates; every one must be replaced.
SAMPLE_NAME = "Brian Test"
SAMPLE_ADDRESS = "375 Tremont Street, Duxbury, MA 02331"
SAMPLE_PICKUP = "Monday, Dec 21 &middot; 6:00&ndash;8:00 PM"
SAMPLE_RETURN = "Tuesday, Dec 22 &middot; 8:00&ndash;10:00 AM"
SAMPLE_ASKED = "Pickup Fri, Dec 18 &middot; 8:00&ndash;10:00 AM &middot; back 6:00&ndash;8:00 PM"
SAMPLE_SKATES = "1 pair &middot; Hockey &middot; 1/2&Prime; hollow"
SAMPLE_TOTAL = "<b>Total due before pickup: $12</b>"
SAMPLE_TOTAL_PAYMENT = "<b>Total due before delivery: $12</b>"
SAMPLE_TOTAL_REMINDER = "<b>Total due now: $12</b>"
SAMPLE_AMOUNT = "amount=12&amp;"

_cache = {}


def _load(path):
    if path not in _cache:
        with open(path, encoding="utf-8") as fh:
            _cache[path] = fh.read()
    return _cache[path]


def qr_png_bytes():
    if "qr" not in _cache:
        with open(QR_B64, encoding="ascii") as fh:
            _cache["qr"] = base64.b64decode(fh.read())
    return _cache["qr"]


class RenderError(Exception):
    pass


def esc(text):
    """HTML-escape a value, then use the templates' typographic entities."""
    out = html.escape(str(text), quote=False)
    return (
        out.replace("·", "&middot;")
        .replace("–", "&ndash;")
        .replace("—", "&mdash;")
        .replace("″", "&Prime;")
    )


def norm_pairs(pairs):
    if isinstance(pairs, (int, float)):
        n = int(pairs)
    else:
        m = re.search(r"\d+", str(pairs))
        if not m:
            raise RenderError(f"cannot parse pairs from {pairs!r}")
        n = int(m.group())
    return n, ("1 pair" if n == 1 else f"{n} pairs")


def norm_hollow(hollow):
    h = str(hollow).strip()
    h = re.sub(r"\s*inch(es)?\.?$", "", h, flags=re.I)
    h = h.rstrip('"').strip()
    # Only fractions take the inch mark; free text like
    # "Not sure — recommend one" passes through untouched.
    if re.fullmatch(r"\d+/\d+", h):
        return h + "″"
    return h


def money(total):
    t = float(total)
    return f"${t:,.0f}" if t == int(t) else f"${t:,.2f}"


def amount_str(total):
    t = float(total)
    return f"{t:g}"


def swap(rendered, old, new, label):
    if old not in rendered:
        raise RenderError(f"template anchor missing for {label}: {old[:60]!r}")
    return rendered.replace(old, new, 1)


def render(booking, track_url):
    """booking keys: name, email, address, town, pickup_label, return_label,
    pairs, skate_type, hollow, total, needs_confirmation.
    Returns (subject, html_body)."""
    needs_conf = bool(booking.get("needs_confirmation"))
    first = str(booking["name"]).strip().split()[0]
    name = esc(booking["name"])
    address = str(booking["address"]).strip()
    town = str(booking.get("town", "") or "").strip()
    if town and town.lower() not in address.lower():
        address = f"{address}, {town}"
    address = esc(address)
    pickup = esc(booking["pickup_label"])
    ret = esc(booking["return_label"])
    _, pairs_str = norm_pairs(booking["pairs"])
    skates = esc(f"{pairs_str} · {booking['skate_type']} · {norm_hollow(booking['hollow'])} hollow")
    total = booking["total"]

    out = _load(FOLLOWUP_TPL if needs_conf else CONFIRMED_TPL)

    out = swap(out, f">{SAMPLE_NAME}<", f">{name}<", "name")
    out = swap(out, f">{SAMPLE_ADDRESS}<", f">{address}<", "address")
    out = swap(out, f">{SAMPLE_SKATES}<", f">{skates}<", "skates")

    if needs_conf:
        out = swap(out, "Thanks for reaching out, Brian.",
                   f"Thanks for reaching out, {esc(first)}.", "greeting")
        return_time = str(booking["return_label"]).split("·")[-1].strip()
        asked = esc(f"Pickup {booking['pickup_label']} · back {return_time}")
        out = swap(out, f">{SAMPLE_ASKED}<", f">{asked}<", "asked-for")
        subject = "Request received — The Perfect Hollow"
    else:
        out = swap(out, "You&rsquo;re in, Brian.",
                   f"You&rsquo;re in, {esc(first)}.", "greeting")
        out = swap(out, f">{SAMPLE_PICKUP}<", f">{pickup}<", "pickup")
        out = swap(out, f">{SAMPLE_RETURN}<", f">{ret}<", "return")
        out = swap(out, SAMPLE_TOTAL,
                   f"<b>Total due before pickup: {money(total)}</b>", "total")
        out = swap(out, SAMPLE_AMOUNT, f"amount={amount_str(total)}&amp;", "venmo amount")
        out = swap(out, SAMPLE_TRACK_URL, track_url, "tracker url")
        if not re.search(r'src="data:image[^"]+"', out):
            raise RenderError("QR data-URI img not found in confirmed template")
        out = re.sub(r'src="data:image[^"]+"', 'src="cid:venmoqr"', out, count=1)
        subject = "You're booked in — The Perfect Hollow"

    for sample, actual in ((SAMPLE_NAME, booking["name"]),
                           (SAMPLE_ADDRESS, booking["address"])):
        if actual != sample and sample in out:
            raise RenderError(f"sample value still present after render: {sample!r}")
    return subject, out


def send_via_resend(api_key, to_email, subject, html_body, with_qr):
    """POST one email to Resend. Returns (ok, message_id_or_error)."""
    payload = {
        "from": FROM,
        "to": [to_email],
        "subject": subject,
        "html": html_body,
    }
    if with_qr:
        payload["attachments"] = [{
            "filename": "venmo-qr-card.png",
            "content": base64.b64encode(qr_png_bytes()).decode(),
            "content_id": "venmoqr",
        }]
    req = urllib.request.Request(
        RESEND_URL,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": BROWSER_UA,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        msg_id = data.get("id")
        if not msg_id:
            return False, f"resend returned no id: {data}"
        return True, msg_id
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8")[:300]
        except Exception:
            detail = ""
        return False, f"resend HTTP {e.code}: {detail}"
    except Exception as e:  # network, timeout, DNS — never raise into intake
        return False, f"resend error: {e}"


def send_booking_email(api_key, booking, track_url):
    """Render + send the right template for a booking.
    Returns (status, email_id): status is 'sent' or 'failed'."""
    try:
        subject, html_body = render(booking, track_url)
    except RenderError as e:
        return "failed", f"render error: {e}"
    ok, result = send_via_resend(
        api_key, booking["email"], subject, html_body,
        with_qr=not booking.get("needs_confirmation"),
    )
    return ("sent", result) if ok else ("failed", result)


def render_delivered(booking):
    """Delivered-confirmation + tip email. booking keys: name, email,
    address, town, return_label, pairs, skate_type, hollow, code.
    Returns (subject, html_body)."""
    first = str(booking["name"]).strip().split()[0]
    name = esc(booking["name"])
    address = str(booking["address"]).strip()
    town = str(booking.get("town", "") or "").strip()
    if town and town.lower() not in address.lower():
        address = f"{address}, {town}"
    address = esc(address)
    ret = esc(booking["return_label"])
    _, pairs_str = norm_pairs(booking["pairs"])
    skates = esc(f"{pairs_str} · {booking['skate_type']} · {norm_hollow(booking['hollow'])} hollow")

    out = _load(DELIVERED_TPL)
    out = swap(out, "Your skates are back, Brian.",
               f"Your skates are back, {esc(first)}.", "greeting")
    out = swap(out, f">{SAMPLE_NAME}<", f">{name}<", "name")
    out = swap(out, f">{SAMPLE_ADDRESS}<", f">{address}<", "address")
    out = swap(out, f">{SAMPLE_RETURN}<", f">{ret}<", "delivered window")
    out = swap(out, f">{SAMPLE_SKATES}<", f">{skates}<", "skates")
    out = out.replace("SAMPLECODE", str(booking["code"]))
    if "SAMPLECODE" in out:
        raise RenderError("sample code still present after delivered render")
    for sample, actual in ((SAMPLE_NAME, booking["name"]),
                           (SAMPLE_ADDRESS, booking["address"])):
        if actual != sample and sample in out:
            raise RenderError(f"sample value still present after render: {sample!r}")
    return "Your skates have been delivered — The Perfect Hollow", out


def send_followup_email(api_key, booking):
    """Render + send the delivered/tip email.
    Returns (status, email_id): status is 'sent' or 'failed'."""
    try:
        subject, html_body = render_delivered(booking)
    except RenderError as e:
        return "failed", f"render error: {e}"
    ok, result = send_via_resend(
        api_key, booking["email"], subject, html_body, with_qr=False,
    )
    return ("sent", result) if ok else ("failed", result)


def render_payment(booking, track_url):
    """Payment-due email sent when skates move from sharpening to out for
    delivery: pay by Venmo before the drop. booking keys: name, email,
    address, town, pickup_label, return_label, pairs, skate_type, hollow,
    total. Returns (subject, html_body)."""
    first = str(booking["name"]).strip().split()[0]
    name = esc(booking["name"])
    address = str(booking["address"]).strip()
    town = str(booking.get("town", "") or "").strip()
    if town and town.lower() not in address.lower():
        address = f"{address}, {town}"
    address = esc(address)
    pickup = esc(booking["pickup_label"])
    ret = esc(booking["return_label"])
    _, pairs_str = norm_pairs(booking["pairs"])
    skates = esc(f"{pairs_str} · {booking['skate_type']} · {norm_hollow(booking['hollow'])} hollow")
    total = booking["total"]

    out = _load(PAYMENT_TPL)
    out = swap(out, "Sharp and ready, Brian.",
               f"Sharp and ready, {esc(first)}.", "greeting")
    out = swap(out, f">{SAMPLE_NAME}<", f">{name}<", "name")
    out = swap(out, f">{SAMPLE_ADDRESS}<", f">{address}<", "address")
    out = swap(out, f">{SAMPLE_PICKUP}<", f">{pickup}<", "pickup")
    out = swap(out, f">{SAMPLE_RETURN}<", f">{ret}<", "return")
    out = swap(out, f">{SAMPLE_SKATES}<", f">{skates}<", "skates")
    out = swap(out, SAMPLE_TOTAL_PAYMENT,
               f"<b>Total due before delivery: {money(total)}</b>", "total")
    out = swap(out, SAMPLE_AMOUNT, f"amount={amount_str(total)}&amp;", "venmo amount")
    out = swap(out, SAMPLE_TRACK_URL, track_url, "tracker url")
    if not re.search(r'src="data:image[^"]+"', out):
        raise RenderError("QR data-URI img not found in payment template")
    out = re.sub(r'src="data:image[^"]+"', 'src="cid:venmoqr"', out, count=1)
    for sample, actual in ((SAMPLE_NAME, booking["name"]),
                           (SAMPLE_ADDRESS, booking["address"])):
        if actual != sample and sample in out:
            raise RenderError(f"sample value still present after render: {sample!r}")
    return "Your skates are sharpened — payment due before delivery", out


def send_payment_email(api_key, booking, track_url):
    """Render + send the payment-due email (with the Venmo QR attached).
    Returns (status, email_id): status is 'sent' or 'failed'."""
    try:
        subject, html_body = render_payment(booking, track_url)
    except RenderError as e:
        return "failed", f"render error: {e}"
    ok, result = send_via_resend(
        api_key, booking["email"], subject, html_body, with_qr=True,
    )
    return ("sent", result) if ok else ("failed", result)


def render_reminder(booking, track_url):
    """"Almost there" payment reminder, sent when the driver is close to a
    delivery stop and the booking is not marked paid. Same booking keys as
    render_payment. Returns (subject, html_body)."""
    first = str(booking["name"]).strip().split()[0]
    name = esc(booking["name"])
    address = str(booking["address"]).strip()
    town = str(booking.get("town", "") or "").strip()
    if town and town.lower() not in address.lower():
        address = f"{address}, {town}"
    address = esc(address)
    pickup = esc(booking["pickup_label"])
    ret = esc(booking["return_label"])
    _, pairs_str = norm_pairs(booking["pairs"])
    skates = esc(f"{pairs_str} · {booking['skate_type']} · {norm_hollow(booking['hollow'])} hollow")
    total = booking["total"]

    out = _load(REMINDER_TPL)
    out = swap(out, "Almost there, Brian.",
               f"Almost there, {esc(first)}.", "greeting")
    out = swap(out, f">{SAMPLE_NAME}<", f">{name}<", "name")
    out = swap(out, f">{SAMPLE_ADDRESS}<", f">{address}<", "address")
    out = swap(out, f">{SAMPLE_PICKUP}<", f">{pickup}<", "pickup")
    out = swap(out, f">{SAMPLE_RETURN}<", f">{ret}<", "return")
    out = swap(out, f">{SAMPLE_SKATES}<", f">{skates}<", "skates")
    out = swap(out, SAMPLE_TOTAL_REMINDER,
               f"<b>Total due now: {money(total)}</b>", "total")
    out = swap(out, SAMPLE_AMOUNT, f"amount={amount_str(total)}&amp;", "venmo amount")
    out = swap(out, SAMPLE_TRACK_URL, track_url, "tracker url")
    if not re.search(r'src="data:image[^"]+"', out):
        raise RenderError("QR data-URI img not found in reminder template")
    out = re.sub(r'src="data:image[^"]+"', 'src="cid:venmoqr"', out, count=1)
    for sample, actual in ((SAMPLE_NAME, booking["name"]),
                           (SAMPLE_ADDRESS, booking["address"])):
        if actual != sample and sample in out:
            raise RenderError(f"sample value still present after render: {sample!r}")
    return "Almost there — please pay before we arrive", out


def send_reminder_email(api_key, booking, track_url):
    """Render + send the almost-there payment reminder (with Venmo QR).
    Returns (status, email_id): status is 'sent' or 'failed'."""
    try:
        subject, html_body = render_reminder(booking, track_url)
    except RenderError as e:
        return "failed", f"render error: {e}"
    ok, result = send_via_resend(
        api_key, booking["email"], subject, html_body, with_qr=True,
    )
    return ("sent", result) if ok else ("failed", result)
