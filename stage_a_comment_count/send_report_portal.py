#!/usr/bin/env python3
"""Event-driven TikTok comment report.
Emails ONLY campaigns whose comment_count changed between the last two
successful scrapes. Format:

  Comment count change detected on YYYY-MM-DD (SAST):

  1.) [portal_id] | name | keywords | (url): ##[ old -> new (+N) ] at TS SAST
  2.) ...

No email when nothing changed. No summary. No per-portal blocks.
"""
import os, sys, sqlite3, argparse, smtplib
from dotenv import load_dotenv
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

load_dotenv("/home/pi/.config/hubspot_tiktok/email.env")

BASE_DIR = "/home/pi/hubspot_tiktok/stage_a_comment_count"
DB_FILE  = os.path.join(BASE_DIR, "tiktok_metrics.db")
SAST     = ZoneInfo("Africa/Johannesburg")

SENDER_EMAIL    = os.environ.get("SENDER_EMAIL", "mandiyandiyakhonyana@gmail.com")
SENDER_PASSWORD = os.environ.get("SENDER_PASSWORD", "")
RECIPIENT_EMAIL = os.environ.get("RECIPIENT_EMAIL", "bidizola@gmail.com")

def send_email(subject, body):
    if not SENDER_PASSWORD:
        raise RuntimeError("Email delivery is not configured; set SENDER_PASSWORD.")
    msg = MIMEMultipart()
    msg["From"] = SENDER_EMAIL
    msg["To"]   = RECIPIENT_EMAIL
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=15) as s:
        s.starttls()
        s.login(SENDER_EMAIL, SENDER_PASSWORD)
        s.send_message(msg)

def get_changed(conn):
    """For every active campaign, compare latest ok row to the one before it.
    Return rows whose comment_count changed."""
    camps = conn.execute("""
        SELECT cs.campaign_id, cs.portal_id, cs.name, cs.keywords, cs.url
          FROM campaigns_sync cs
         WHERE cs.removed_at IS NULL
    """).fetchall()

    changes = []
    for c in camps:
        last_two = conn.execute("""
            SELECT ts, comment_count FROM metrics_v2
             WHERE campaign_id = ? AND status = 'ok' AND comment_count IS NOT NULL
             ORDER BY id DESC LIMIT 2
        """, (c["campaign_id"],)).fetchall()
        if len(last_two) < 2:
            continue
        latest, prev = last_two[0], last_two[1]
        if latest["comment_count"] == prev["comment_count"]:
            continue
        delta = latest["comment_count"] - prev["comment_count"]
        changes.append({
            "portal_id":   c["portal_id"],
            "name":        c["name"] or "(unnamed)",
            "keywords":    c["keywords"] or "(none)",
            "url":         c["url"],
            "prev":        prev["comment_count"],
            "new":         latest["comment_count"],
            "delta":       delta,
            "ts":          latest["ts"],
        })
    # sort by portal, then name, so email is easy to scan
    changes.sort(key=lambda x: (str(x["portal_id"]), str(x["name"])))
    return changes

def render(changes, day):
    lines = [f"Comment count change detected on {day} (SAST):", ""]
    for i, c in enumerate(changes, 1):
        sign = "+" if c["delta"] > 0 else ""
        lines.append(
            f"{i}.) [{c['portal_id']}] | {c['name']} | {c['keywords']} | "
            f"({c['url']}): ##[ {c['prev']} -> {c['new']} "
            f"({sign}{c['delta']}) ] at {c['ts']}"
        )
    return "\n".join(lines)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not os.path.exists(DB_FILE):
        sys.exit(f"FATAL: {DB_FILE} missing")

    conn = sqlite3.connect(DB_FILE); conn.row_factory = sqlite3.Row
    changes = get_changed(conn); conn.close()

    now = datetime.now(SAST)
    day = now.strftime("%Y-%m-%d")

    if not changes:
        print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] no comment changes; skipping email")
        return

    body = render(changes, day)
    print(body)

    if args.email and not args.dry_run:
        subject = f"{day}: New Tiktok comment Alerts"
        send_email(subject, body)
        print(f"\n[email] sent to {RECIPIENT_EMAIL} for {len(changes)} campaign(s)")

if __name__ == "__main__":
    main()
