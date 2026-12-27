import smtplib
import os
import sys
import psycopg2
from email.message import EmailMessage
from dotenv import load_dotenv
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.database import mark_jobs_as_sent

dotenv_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.env')
load_dotenv(dotenv_path=dotenv_path)

GMAIL_ATTEMPTS = [
    ("SSL on port 465", 465, False),
    ("STARTTLS on port 587", 587, True),
]

def send_via_gmail(msg, sender_email, app_password):
    """Sends msg through Gmail and reports EXACTLY which step failed.
    Tries port 465 first, then port 587 as a fallback. Returns True/False."""
    for label, port, use_starttls in GMAIL_ATTEMPTS:
        step = "connect"
        try:
            print(f"    -> Trying {label}...")
            if use_starttls:
                smtp = smtplib.SMTP("smtp.gmail.com", port, timeout=30)
            else:
                smtp = smtplib.SMTP_SSL("smtp.gmail.com", port, timeout=30)
            with smtp:
                if use_starttls:
                    step = "starttls"
                    smtp.starttls()
                step = "login"
                smtp.login(sender_email, app_password)
                step = "send"
                smtp.send_message(msg)
            print(f"    -> Sent successfully using {label}.")
            return True
        except smtplib.SMTPAuthenticationError as e:
            # Gmail answered and said no: retrying on another port will not help.
            print(f"    [-] {label}: Gmail REJECTED the login (code {e.smtp_code}). "
                  f"The app password is wrong, revoked, or the account blocked the sign-in.")
            return False
        except Exception as e:
            print(f"    [-] {label}: failed at step '{step}' -> {type(e).__name__}: {e}")
    return False


def send_daily_digest():
    """Generates a native HTML email directly from Supabase and sends it."""
    print("[*] Initializing HTML Email Engine...")

    sender_email = os.getenv("SENDER_EMAIL")
    app_password = os.getenv("EMAIL_PASSWORD")
    receiver_email = os.getenv("RECEIVER_EMAIL")
    database_url = os.getenv("SUPABASE_DB_URL")

    if not all([sender_email, app_password, receiver_email]):
        print("[-] Error: Missing email credentials in .env file.")
        return False

    if not database_url:
        print("[-] Error: SUPABASE_DB_URL not found in .env file.")
        return False

    today_str = datetime.now().strftime('%Y-%m-%d')

    try:
        conn = psycopg2.connect(database_url)
        cursor = conn.cursor()

        cursor.execute("""
            SELECT title, company, ai_score, ai_reasoning, url, date_discovered
            FROM evaluated_jobs
            WHERE ai_score >= 40
            AND email_sent = FALSE
            ORDER BY ai_score DESC
        """)

        jobs = cursor.fetchall()
        cursor.close()
        # ← DO NOT close conn here anymore, needed later for mark_jobs_as_sent

    except psycopg2.Error as e:
        print(f"[-] Database Error: {e}")
        return False

    if not jobs:
        print(f"[*] No unsent high-scoring jobs found. Skipping email.")
        conn.close()
        return True

    html_content = f"""
    <html>
      <body style="font-family: Arial, sans-serif; color: #333; line-height: 1.6;">
        <h2 style="color: #2c3e50;">🚀 AI Job Aggregator: Daily Matches</h2>
        <p>Found <b>{len(jobs)}</b> new high-scoring jobs for <b>{today_str}</b>.</p>
        <table style="width: 100%; border-collapse: collapse; margin-top: 15px;">
          <thead>
            <tr style="background-color: #f8f9fa; border-bottom: 2px solid #dee2e6; text-align: left;">
              <th style="padding: 12px; width: 80px;">Score</th>
              <th style="padding: 12px; width: 250px;">Role & Company</th>
              <th style="padding: 12px;">AI Verdict</th>
            </tr>
          </thead>
          <tbody>
    """

    for title, company, score, reasoning, url, date_discovered in jobs:
        color = "#28a745" if score >= 90 else "#d4a017"

        # PostgreSQL returns date_discovered as a real datetime object
        # No need to parse it — just convert timezone directly
        try:
            if hasattr(date_discovered, 'astimezone'):
                # Already a datetime object from PostgreSQL
                if date_discovered.tzinfo is None:
                    date_discovered = date_discovered.replace(tzinfo=timezone.utc)
                local_dt = date_discovered.astimezone(ZoneInfo("Europe/Berlin"))
            else:
                # Fallback: parse as string
                utc_dt = datetime.strptime(str(date_discovered), "%Y-%m-%d %H:%M:%S")
                utc_dt = utc_dt.replace(tzinfo=timezone.utc)
                local_dt = utc_dt.astimezone(ZoneInfo("Europe/Berlin"))

            display_time = local_dt.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            display_time = str(date_discovered)

        html_content += f"""
            <tr style="border-bottom: 1px solid #eee;">
              <td style="padding: 12px; font-weight: bold; color: {color};">{score}/100</td>
              <td style="padding: 12px;">
                <a href="{url}" style="color: #0056b3; text-decoration: none; font-weight: bold;">{title}</a><br>
                <span style="font-size: 0.9em; color: #6c757d;">@ {company}</span><br>
                <span style="font-size: 0.8em; color: #999;">Found: {display_time}</span>
              </td>
              <td style="padding: 12px; font-size: 0.9em; color: #495057;">{reasoning}</td>
            </tr>
        """

    html_content += """
          </tbody>
        </table>
        <p style="font-size: 0.8em; color: #999; margin-top: 20px;">Automated by Shahbaz's MLOps Pipeline.</p>
      </body>
    </html>
    """

    msg = EmailMessage()
    msg['Subject'] = f'🚀 {len(jobs)} High-Scoring AI Job Matches'
    msg['From'] = sender_email
    msg['To'] = receiver_email
    msg.set_content("Please enable HTML to view this email.")
    msg.add_alternative(html_content, subtype='html')

    print(f"[*] Connecting to SMTP server to email {receiver_email}...")
    try:
        if not send_via_gmail(msg, sender_email, app_password):
            # DO NOT mark as sent: the jobs stay 'unsent' and the next run tries again
            print("[-] Digest NOT delivered. Jobs stay marked as unsent, so the next run will retry.")
            return False

        # Only mark as sent AFTER email confirmed delivered
        sent_urls = [job[4] for job in jobs]  # url is index 4
        mark_jobs_as_sent(conn, sent_urls)
        print(f"    -> Marked {len(sent_urls)} jobs as sent in database.")

        print("[+] SUCCESS: HTML Daily digest delivered to your inbox!")
        return True

    except Exception as e:
        print(f"[-] Email was sent, but updating the database failed: {e}")
        return False

    finally:
        conn.close()  # ← always close connection at the very end


def send_error_alert(failed_step, error_traceback):
    """Sends a high-priority plain-text alert if the pipeline crashes."""
    print(f"[*] Dispatching critical error alert for: {failed_step}...")

    sender_email = os.getenv("SENDER_EMAIL")
    app_password = os.getenv("EMAIL_PASSWORD")
    receiver_email = os.getenv("RECEIVER_EMAIL")

    if not all([sender_email, app_password, receiver_email]):
        print("[-] Error: Missing email credentials. Cannot send alert.")
        return False

    msg = EmailMessage()
    msg['Subject'] = f'⚠️ PIPELINE CRASH: {failed_step}'
    msg['From'] = sender_email
    msg['To'] = receiver_email
    msg.set_content(f"""
The AI Job Aggregator pipeline encountered a fatal error and halted.

FAILED STEP: {failed_step}

ERROR TRACEBACK:
{error_traceback}

Please check the server logs.
    """)

    if send_via_gmail(msg, sender_email, app_password):
        print("[+] SUCCESS: Error alert delivered to your inbox.")
        return True
    print("[-] Failed to send error alert.")
    return False


if __name__ == "__main__":
    ok = send_daily_digest()
    sys.exit(0 if ok else 1)   # non-zero exit => the pipeline (and GitHub) show a red failure
