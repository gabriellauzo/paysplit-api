import os
import smtplib
from email.mime.text import MIMEText
from dotenv import load_dotenv

load_dotenv()

SMTP_HOST = os.environ.get("MAILTRAP_SMTP_HOST", "sandbox.smtp.mailtrap.io")
SMTP_PORT = int(os.environ.get("MAILTRAP_SMTP_PORT", 2525))
SMTP_USER = os.environ.get("MAILTRAP_SMTP_USER")
SMTP_PASSWORD = os.environ.get("MAILTRAP_SMTP_PASSWORD")
SENDER_EMAIL = os.environ.get("MAILTRAP_SENDER_EMAIL", "paysplit@example.com")
SENDER_NAME = "PaySplit"


def send_email(to_email: str, subject: str, text: str) -> bool:
    if not SMTP_USER or not SMTP_PASSWORD:
        print("Mailtrap SMTP credentials not set. Email skipped.")
        return False

    msg = MIMEText(text)
    msg['Subject'] = subject
    msg['From'] = f"{SENDER_NAME} <{SENDER_EMAIL}>"
    msg['To'] = to_email

    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=10) as server:
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.sendmail(SENDER_EMAIL, [to_email], msg.as_string())
        return True
    except Exception as exc:
        print(f"Email to {to_email} failed: {exc}")
        return False