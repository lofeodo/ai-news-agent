# agents/gmail_send.py
#
# Sends one HTML email through Gmail's SMTP server with an app password (MAIL_BACKEND=gmail).
# Used for the owner-only newsletter: no SendGrid account, and nothing in the mail is loaded from the
# website. The logo is attached to the message instead of linked.

import os
import smtplib
from email.message import EmailMessage
from email.utils import formataddr

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465
TIMEOUT_SECONDS = 30

LOGO_URL  = "https://newsletter.lofeodo.com/images/logo-email.png"
LOGO_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "public", "newsletter", "images", "logo-email.png")
LOGO_CID  = "logo@latentspacemail"


def build_message(sender: str, to_email: str, html_body: str, subject: str, sender_name: str) -> EmailMessage:
    logo = None
    if LOGO_URL in html_body:
        try:
            with open(LOGO_PATH, "rb") as f:
                logo = f.read()
            html_body = html_body.replace(LOGO_URL, f"cid:{LOGO_CID}")
        except OSError as e:
            print(f"[gmail]  logo not attached: {e}", flush=True)   # cosmetic, never blocks the mail

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"]    = formataddr((sender_name, sender))
    msg["To"]      = to_email
    msg.set_content(html_body, subtype="html")
    if logo:
        msg.add_related(logo, maintype="image", subtype="png", cid=f"<{LOGO_CID}>",
                        filename="logo.png", disposition="inline")
    return msg


def send(user: str, app_password: str, to_email: str, html_body: str, subject: str, sender_name: str) -> None:
    """Send one email from the Gmail account `user`. Raises on any SMTP error."""
    if not user:
        raise RuntimeError("GMAIL_USER is not set")
    msg = build_message(user, to_email, html_body, subject, sender_name)
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=TIMEOUT_SECONDS) as smtp:
        smtp.login(user, app_password)
        smtp.send_message(msg)
    print("[gmail]  sent", flush=True)
