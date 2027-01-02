"""MobiVita status emails to the family via Resend.

The email contains only order number, status, driver and tracking link.
It never contains patient name, diagnosis, insurance number or reason.
"""

import base64
import json
import logging
import os
import threading
import urllib.error
import urllib.request
from datetime import datetime
from html import escape

from flask import request, url_for

log = logging.getLogger("gunicorn.error")

# Status -> (subject, sentence). Other status changes send no email,
# so that the family is informed but not flooded.
FAMILY_MESSAGES = {
    "ACCEPTED": (
        "Transport angenommen",
        "Der Patiententransport wurde von einem Fahrer angenommen.",
    ),
    "TO_PICKUP": (
        "Fahrer ist unterwegs",
        "Der Fahrer ist auf dem Weg zum Abholort.",
    ),
    "PICKED_UP": (
        "Patient abgeholt",
        "Der Patient wurde abgeholt. Der Transport zum Ziel beginnt.",
    ),
    "ARRIVED": (
        "Am Ziel angekommen",
        "Der Transport ist am Ziel angekommen.",
    ),
}


def _db():
    # Imported lazily: app.py imports this module.
    from app import db
    return db()


def public_url(endpoint, **values):
    path = url_for(endpoint, **values)
    base = (
        os.getenv("PUBLIC_BASE_URL", "").strip()
        or os.getenv("RENDER_EXTERNAL_URL", "").strip()
        or request.host_url
    )
    return base.rstrip("/") + path


def _html(headline, sentence, order_no, driver_name, url):
    return f"""<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f4f7f8;font-family:Arial,sans-serif;color:#17324d">
<div style="max-width:620px;margin:30px auto;background:#fff;border-radius:12px;padding:30px;box-sizing:border-box">
<p style="margin:0 0 6px;font-size:13px;font-weight:bold;color:#2e9a8b">MobiVita</p>
<h2 style="margin:0 0 12px">{escape(headline)}</h2>
<p>{escape(sentence)}</p>
<div style="background:#eef7f4;border-radius:8px;padding:16px;margin:20px 0">
<p style="margin:5px 0"><strong>Auftrag:</strong> {escape(order_no)}</p>
<p style="margin:5px 0"><strong>Fahrer:</strong> {escape(driver_name or "zugewiesener Fahrer")}</p>
</div>
<p style="margin:25px 0"><a href="{escape(url, quote=True)}" style="display:inline-block;padding:13px 20px;background:#1f7f72;color:#fff;text-decoration:none;border-radius:8px;font-weight:bold">Transport verfolgen</a></p>
<p style="font-size:12px;color:#667781">Der Link zeigt den aktuellen Stand des Transports.</p>
</div></body></html>"""


def _send(recipient, subject, html, attachments=None):
    """Returns (ok, error). Never raises."""
    api_key = os.getenv("RESEND_API_KEY", "").strip()
    from_email = os.getenv("RESEND_FROM_EMAIL", "").strip()
    from_name = os.getenv("RESEND_FROM_NAME", "MobiVita").strip()

    if not api_key:
        return False, "RESEND_API_KEY fehlt in Render."
    if not from_email:
        return False, "RESEND_FROM_EMAIL fehlt in Render."

    # RESEND_FROM_EMAIL may already be "Name <address>".
    sender = from_email if "<" in from_email else f"{from_name} <{from_email}>"

    mail = {"from": sender, "to": [recipient], "subject": subject, "html": html}
    if attachments:
        mail["attachments"] = attachments

    req = urllib.request.Request(
        os.getenv("RESEND_API_URL", "https://api.resend.com/emails"),
        data=json.dumps(mail).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            # Resend rejects requests without their own User-Agent (403).
            "User-Agent": "MobiVita/1.0",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=15):
            return True, ""
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:500]
        try:
            body = json.loads(body).get("message") or body
        except (ValueError, AttributeError):
            pass
        return False, f"Resend {exc.code}: {body}"
    except Exception as exc:
        return False, f"Verbindung zu Resend fehlgeschlagen: {exc}"


def _deliver(order_id, order_no, status, recipient, subject, html):
    ok, error = _send(recipient, subject, html)

    # No email address in the log.
    if ok:
        log.info("FAMILY EMAIL sent: order %s status %s", order_no, status)
    else:
        log.error("FAMILY EMAIL failed: order %s status %s: %s", order_no, status, error)

    now = datetime.utcnow().isoformat()

    try:
        c = _db()
        try:
            c.execute(
                """
                INSERT INTO email_log(
                    order_id,recipient,subject,body,created_at,sent,status,error
                )
                VALUES(?,?,?,?,?,?,?,?)
                """,
                (order_id, recipient, subject, "", now, 1 if ok else 0, status, error),
            )
            if ok:
                c.execute(
                    "UPDATE orders SET family_tracking_sent_at=? WHERE id=?",
                    (now, order_id),
                )
            c.commit()
        finally:
            c.close()
    except Exception:
        log.exception("FAMILY EMAIL could not be logged: order %s", order_no)


def notify_family(order, driver_name="", force=False, taxi=False):
    """
    Inform the family about the current status of the order.

    Runs in the background, so the driver never waits for the email and an
    email problem never blocks a status change. Each status is sent once;
    force=True repeats it.
    """
    status = order["status"]
    recipient = (order["family_email"] or "").strip()

    if not recipient or status not in FAMILY_MESSAGES:
        return False

    if not force:
        c = _db()
        try:
            if c.execute(
                "SELECT id FROM email_log WHERE order_id=? AND status=? AND sent=1",
                (order["id"], status),
            ).fetchone():
                return False
        finally:
            c.close()

    headline, sentence = FAMILY_MESSAGES[status]

    if taxi and status == "ACCEPTED":
        headline = "Taxi hat die Fahrt übernommen"
        sentence = "Ein Taxi übernimmt den Transport."

    threading.Thread(
        target=_deliver,
        args=(
            order["id"],
            order["order_no"],
            status,
            recipient,
            f"MobiVita – {headline} ({order['order_no']})",
            _html(
                headline,
                sentence,
                order["order_no"] or "",
                driver_name,
                public_url("track", token=order["tracking_token"]),
            ),
        ),
        daemon=True,
    ).start()

    return True


def send_taxi_request(order, recipient, url, minutes, on_error):
    """
    Ask a taxi company by email. No patient name: the company sees it on
    the page behind the link once it has accepted.
    """
    def row(label, value):
        return (
            f'<p style="margin:5px 0"><strong>{label}:</strong> '
            f"{escape(str(value or '—'))}</p>"
        )

    try:
        day = datetime.strptime(order["date"], "%Y-%m-%d").strftime("%d.%m.%Y")
    except (TypeError, ValueError):
        day = order["date"]

    html = f"""<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f4f7f8;font-family:Arial,sans-serif;color:#17324d">
<div style="max-width:620px;margin:30px auto;background:#fff;border-radius:12px;padding:30px;box-sizing:border-box">
<p style="margin:0 0 6px;font-size:13px;font-weight:bold;color:#2e9a8b">MobiVita</p>
<h2 style="margin:0 0 12px">Neue Fahrt: {escape(str(day))}, {escape(str(order["pickup_time"]))} Uhr</h2>
<p>Können Sie diese Fahrt übernehmen? Der Fahrgast sitzt und steigt ohne Hilfe ein und aus.</p>
<div style="background:#eef7f4;border-radius:8px;padding:16px;margin:20px 0">
{row("Auftrag", order["order_no"])}{row("Abholung", order["pickup"])}{row("Ziel", order["destination"])}{row("Bezahlung", "Fahrgast zahlt selbst" if order["pay_type"] == "privat" else "Krankenkasse")}
</div>
<p style="margin:25px 0"><a href="{escape(url, quote=True)}" style="display:inline-block;padding:15px 24px;background:#1f7f72;color:#fff;text-decoration:none;border-radius:8px;font-weight:bold">Fahrt ansehen und annehmen</a></p>
<p style="font-size:13px;color:#4c6070">Bitte antworten Sie innerhalb von {minutes} Minuten. Danach fragen wir gegebenenfalls ein anderes Unternehmen.</p>
</div></body></html>"""

    subject = (
        f"Neue Fahrt {day}, {order['pickup_time']} Uhr ({order['order_no']})"
    )

    def work():
        ok, error = _send(recipient, subject, html)
        if ok:
            log.info("TAXI EMAIL sent: order %s", order["order_no"])
            return
        log.error("TAXI EMAIL failed: order %s: %s", order["order_no"], error)
        try:
            on_error(error)
        except Exception:
            log.exception("TAXI EMAIL failure not stored: %s", order["order_no"])

    threading.Thread(target=work, daemon=True).start()


def send_invoice(order, inv, recipient, company):
    """Send a private invoice as PDF to the person who pays."""
    with open(inv["pdf_path"], "rb") as f:
        content = base64.b64encode(f.read()).decode("ascii")

    amount = f"{inv['amount_cents'] / 100:.2f}".replace(".", ",") + " €"
    number = inv["invoice_no"]
    paid = (
        "Sie haben bereits im Fahrzeug bezahlt. Es ist nichts mehr zu tun."
        if order["pay_method"] == "vor_ort" else
        "Wie Sie bezahlen können, steht in der Rechnung."
    )
    html = f"""<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f4f7f8;font-family:Arial,sans-serif;color:#17324d">
<div style="max-width:620px;margin:30px auto;background:#fff;border-radius:12px;padding:30px;box-sizing:border-box">
<p style="margin:0 0 6px;font-size:13px;font-weight:bold;color:#2e9a8b">MobiVita</p>
<h2 style="margin:0 0 12px">Ihre Rechnung über {amount}</h2>
<p>Im Anhang finden Sie die Rechnung {escape(number)} für Ihre Fahrt mit {escape(company)}.</p>
<p>{paid}</p>
</div></body></html>"""

    order_id, order_no = order["id"], order["order_no"]
    files = [{"filename": f"{number}.pdf", "content": content}]
    subject = f"Ihre Rechnung {number}"

    def work():
        ok, error = _send(recipient, subject, html, files)
        if ok:
            log.info("INVOICE EMAIL sent: order %s", order_no)
        else:
            log.error("INVOICE EMAIL failed: order %s: %s", order_no, error)
        try:
            c = _db()
            try:
                c.execute(
                    """
                    INSERT INTO email_log(
                        order_id,recipient,subject,body,created_at,sent,status,error
                    )
                    VALUES(?,?,?,?,?,?,?,?)
                    """,
                    (
                        order_id, recipient, subject, "",
                        datetime.utcnow().isoformat(), 1 if ok else 0,
                        "INVOICE", error,
                    ),
                )
                c.commit()
            finally:
                c.close()
        except Exception:
            log.exception("INVOICE EMAIL could not be logged: order %s", order_no)

    threading.Thread(target=work, daemon=True).start()
