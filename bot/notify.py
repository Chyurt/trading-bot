"""Alerts by email and/or Telegram, whichever you set up."""
import os
import smtplib
from email.message import EmailMessage

import requests


def channels():
    out = []
    if all(os.environ.get(k) for k in ("EMAIL_USER", "EMAIL_PASS", "EMAIL_TO")):
        out.append("email")
    if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
        out.append("telegram")
    return out


def send(subject, body):
    """Never raises. Returns the list of channels that accepted the message."""
    print(f"[ALERT] {subject}\n{body}")
    try:
        from .ledger import log_alert
        log_alert(subject, body)
    except Exception as e:
        print("could not save alert to activity log:", e)
    ok = []
    if "email" in channels():
        try:
            m = EmailMessage()
            m["Subject"], m["From"], m["To"] = f"[Trading bot] {subject}", os.environ["EMAIL_USER"], os.environ["EMAIL_TO"]
            m.set_content(body)
            with smtplib.SMTP(os.environ.get("EMAIL_SMTP", "smtp.gmail.com"), 587, timeout=20) as s:
                s.starttls()
                s.login(os.environ["EMAIL_USER"], os.environ["EMAIL_PASS"])
                s.send_message(m)
            ok.append("email")
        except Exception as e:
            print("email failed:", e)
    if "telegram" in channels():
        try:
            r = requests.post(f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/sendMessage",
                              json={"chat_id": os.environ["TELEGRAM_CHAT_ID"],
                                    "text": f"{subject}\n\n{body}"[:4000]}, timeout=20)
            if r.ok:
                ok.append("telegram")
            else:
                print("telegram failed:", r.status_code, r.text[:200])
        except Exception as e:
            print("telegram failed:", e)
    return ok
