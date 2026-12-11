#!/usr/bin/env python3
"""ISOLATED: send one email per (campaign_id, sync-run) listing every
field change detected in the unemailed campaign_changes rows.
Body includes Portal ID, Campaign Name, Keywords, Expire Date."""
import os, sys, sqlite3, argparse, smtplib
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

load_dotenv()
BASE_DIR = "/home/pi/hubspot_tiktok/stage_a_comment_count"
DB_FILE  = os.path.join(BASE_DIR, "tiktok_metrics.db")
SAST     = ZoneInfo("Africa/Johannesburg")

def human_field(f):
    return {"name":"Campaign Name","keywords":"Keywords",
            "url":"Campaign URL","expire_date":"Expire Date",
            "created":"CREATED","removed":"REMOVED",
            "portal_id":"Portal ID",
            "video_lost":"VIDEO LOST (TikTok unavailable)",
            "video_recovered":"VIDEO RECOVERED"}.get(f, f)

def fetch_unemailed(conn):
    return conn.execute("""
        SELECT id, campaign_id, portal_id, field, old_value, new_value, detected_at
          FROM campaign_changes
         WHERE emailed_at IS NULL
         ORDER BY campaign_id, id
    """).fetchall()

def current_snapshot(conn, campaign_id):
    r = conn.execute("""
        SELECT portal_id, name, keywords, expire_date, url, removed_at
          FROM campaigns_sync WHERE campaign_id=?
    """, (campaign_id,)).fetchone()
    return dict(r) if r else {}

def build_email_batches(conn, rows):
    """Group by campaign_id; one batch per campaign.
    Within a batch, collapse multiple changes to the same field into first→last."""
    batches = {}
    for r in rows:
        batches.setdefault(r["campaign_id"], []).append(dict(r))
    return batches

def render_batch(conn, campaign_id, changes):
    snap = current_snapshot(conn, campaign_id)
    portal = snap.get("portal_id") or (changes[0]["portal_id"] if changes else "?")
    name   = snap.get("name") or "?"
    kw     = snap.get("keywords") or ""
    exp    = snap.get("expire_date") or "(none)"
    url    = snap.get("url") or ""

    # collapse repeated fields: keep first old, last new
    per_field = {}
    for c in changes:
        f = c["field"]
        if f not in per_field:
            per_field[f] = {"old": c["old_value"], "new": c["new_value"]}
        else:
            per_field[f]["new"] = c["new_value"]

    lines = [f"Portal {portal} — Campaign {name!r} has updates:", ""]
    for f, ch in per_field.items():
        lines.append(f"  · {human_field(f)}:")
        lines.append(f"      old: {ch['old']!r}")
        lines.append(f"      new: {ch['new']!r}")
    lines += ["", f"  Keywords:   {kw}",
                  f"  Expire:     {exp}",
                  f"  URL:        {url}"]
    detected = sorted(set(c["detected_at"] for c in changes))
    lines.append(f"  Detected:   {detected[0]}")
    return "\n".join(lines)

def send_email(subject, body):
    sender = os.environ.get("SENDER_EMAIL", "")
    password = os.environ.get("SENDER_PASSWORD", "")
    recipient = os.environ.get("RECIPIENT_EMAIL", "")
    missing = [
        name for name, value in (
            ("SENDER_EMAIL", sender),
            ("SENDER_PASSWORD", password),
            ("RECIPIENT_EMAIL", recipient),
        ) if not value
    ]
    if missing:
        raise RuntimeError(
            "Email delivery is not configured; missing environment variables: "
            + ", ".join(missing)
        )
    msg = MIMEMultipart()
    msg["From"] = sender; msg["To"] = recipient; msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))
    with smtplib.SMTP("smtp.gmail.com", 587) as s:
        s.starttls(); s.login(sender, password); s.send_message(msg)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(DB_FILE); conn.row_factory = sqlite3.Row
    rows = fetch_unemailed(conn)
    if not rows:
        print("no unemailed changes"); return

    batches = build_email_batches(conn, rows)
    blocks = []
    for cid, changes in batches.items():
        blocks.append(render_batch(conn, cid, changes))

    body = ("TikTok Campaign Changes — "
            + datetime.now(SAST).strftime("%Y-%m-%d %H:%M SAST")
            + "\n" + "="*60 + "\n\n" + "\n\n".join(blocks))
    print(body)

    if args.email and not args.dry_run:
        for cid, changes in batches.items():
            portal = (current_snapshot(conn, cid).get("portal_id")
                      or (changes[0]["portal_id"] if changes else "?"))
            fields = sorted({human_field(c["field"]) for c in changes})
            subj = f"[{portal}] - Updates: {', '.join(fields)}"
            block = render_batch(conn, cid, changes)

            # Only mark this campaign's changes after its email succeeds.
            send_email(subj, block)
            print(f"[email] sent: {subj}")

            now = datetime.now(timezone.utc).isoformat()
            conn.executemany(
                "UPDATE campaign_changes SET emailed_at=? WHERE id=?",
                [(now, c["id"]) for c in changes]
            )
            conn.commit()
            print(f"[email] marked {len(changes)} change rows as emailed")

        print(f"\\n[email] notification batches completed: {len(batches)}")

    conn.close()

if __name__ == "__main__":
    main()
