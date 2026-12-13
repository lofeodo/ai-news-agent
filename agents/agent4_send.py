# agents/agent4_send.py
#
# Reads the composed newsletter HTML from Firestore (cloud) or local file (local),
# then sends it via SendGrid, or via Gmail when MAIL_BACKEND=gmail.
#
# Personal mode (PERSONAL_SEND_TO): the newsletter goes to that one address and the
# subscriber list is never queried. Links to the website are removed from the email.
#
# Cloud mode: queries the `subscribers` collection for active subscribers and
# sends a personalized copy to each one (per-subscriber unsubscribe + preferences
# links substituted into the footer placeholders embedded by agent3).
#
# Local mode: reads data/newsletter.html and sends a single copy to
# TEST_RECIPIENT_EMAIL (if set). Local mode does NOT query Firestore.
#
# Triggered by a Cloud Scheduler job at 7:00 AM every Monday — separate from the
# pipeline orchestrator, which drafts the newsletter the day before (Sunday 12:00).

import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import gmail_send
import run_kind
import topics
from config import (
    CLICK_TRACKING,
    DATA_DIR,
    GCP_PROJECT_ID,
    USE_FIRESTORE,
    FIRESTORE_COLLECTION,
    SUBSCRIBERS_COLLECTION,
    parse_started_at,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

NEWSLETTER_NAME      = "Latent SpaceMail"
SENDER_EMAIL         = "newsletter@lofeodo.com"
SENDER_NAME          = "Latent SpaceMail"
SENDGRID_SECRET_NAME = "sendgrid-api-key"
SENDGRID_TIMEOUT_SECONDS = 30

# "sendgrid" (default) or "gmail" (GMAIL_USER + app password, agents/gmail_send.py). The health check sends
# through the same backend.
MAIL_BACKEND             = os.environ.get("MAIL_BACKEND", "sendgrid").strip().lower()
GMAIL_USER               = os.environ.get("GMAIL_USER", "").strip()
GMAIL_SECRET_NAME        = "gmail-app-password"
USE_SECRET_MANAGER   = os.environ.get("USE_SECRET_MANAGER", "false").lower() == "true"

# Public base URL of the agent-subscriptions service — used to build each
# subscriber's one-click unsubscribe link. Must match the value set on the
# agent-subscriptions service.
SERVICE_BASE_URL  = os.environ.get("SERVICE_BASE_URL", "").rstrip("/")

# Base URL of the Firebase Hosting frontend — used for the preferences magic
# link. Unset until the frontend exists (Phase 11); until then the prefs link
# is malformed, but we still substitute the placeholder so the raw
# "{{PREFERENCES_URL}}" string never ships in an email.
FRONTEND_BASE_URL = os.environ.get("FRONTEND_BASE_URL", "").rstrip("/")

# Local-mode only: send a single copy here. No effect in cloud mode.
TEST_RECIPIENT_EMAIL = os.environ.get("TEST_RECIPIENT_EMAIL", "")

# Cloud-mode test override: if set, skip the Firestore subscriber list and
# send only to this address. Used for test-send jobs that must not reach
# real subscribers.
TEST_SEND_TO = os.environ.get("TEST_SEND_TO", "")

# Cloud-mode personal newsletter: if set, the weekly release issue goes to this address only.
# Unlike TEST_SEND_TO it never picks a debug run, and a re-run does not mail the same issue twice.
PERSONAL_SEND_TO = os.environ.get("PERSONAL_SEND_TO", "").strip()

# How old the newsletter agent4 found is allowed to be before agent4 refuses
# to send it. _load_latest_newsletter() queries for the most recent
# newsletter_composed==True doc with no check that it's from *this week's*
# run — if the current week's pipeline stalls before agent3 (any cause: a
# crash, a hang, an API failure), that query silently falls back to an older
# successful run and ships it as if current. 24h safely covers a normal
# run (drafted Sunday ~12:00, composed within ~1h, sent Monday 07:00 = ~19h
# after the start) while clearly rejecting anything from a prior week (>= 144h old).
MAX_NEWSLETTER_AGE_HOURS = 24


class StaleNewsletterError(RuntimeError):
    """Raised when the only available composed newsletter is too old to send.

    Carries the stale run's own run_id so the caller can record the failure
    against *that* pipeline_runs doc (what the health check inspects) rather
    than agent4's own invocation run_id.
    """

    def __init__(self, run_id: str, age_hours: float):
        self.run_id = run_id
        self.age_hours = age_hours
        super().__init__(
            f"Latest composed newsletter (run_id={run_id}) is {age_hours:.1f}h old — "
            f"exceeds MAX_NEWSLETTER_AGE_HOURS ({MAX_NEWSLETTER_AGE_HOURS}h). "
            f"Refusing to send stale content instead of silently shipping an old run."
        )

# Keep in sync with DEFAULT_SECTIONS in agents/agent_subscriptions.py
_DEFAULT_SECTIONS = [
    "Model & Product Releases",
    "Policy, Law & Regulation",
    "Open Source & Tools",
    "Safety & Alignment",
    "Industry & Business",
    "Society & Culture",
    "Research Spotlights",
]
_DEFAULT_SECTIONS_SET = set(_DEFAULT_SECTIONS)

# Regex to extract <!-- SECTION:Name -->...<!-- /SECTION:Name --> blocks
_SECTION_RE = re.compile(
    r'<!-- SECTION:(.+?) -->(.*?)<!-- /SECTION:\1 -->',
    re.DOTALL,
)

# The one-line share strip agent3 puts between sections (outside SECTION markers)
_SHARE_RE = re.compile(r'<!-- SHARE -->.*?<!-- /SHARE -->\n?', re.DOTALL)

# Matches the section-number span in section strips: <span style="...font-size:28px...letter-spacing:-1px...">01</span>
_SECTION_NUM_RE = re.compile(
    r'(<span\s+style="[^"]*?font-size:28px[^"]*?letter-spacing:-1px[^"]*?">\s*)\d{1,2}(\s*</span>)',
)

# Matches the <!-- TOC -->...<!-- /TOC --> wrapper around the inner TOC table
_TOC_RE = re.compile(r'<!-- TOC -->(.*?)<!-- /TOC -->', re.DOTALL)

_TOC_F     = "'Menlo','Cascadia Mono','Consolas','Courier New',monospace"
_TOC_AMBER = "#c8b89a"
_TOC_GRAY  = "#585858"


# ---------------------------------------------------------------------------
# SendGrid
# ---------------------------------------------------------------------------

def _get_sendgrid_api_key() -> str:
    """Load SendGrid API key from Secret Manager (cloud) or env var (local)."""
    if USE_SECRET_MANAGER:
        from google.cloud import secretmanager
        client   = secretmanager.SecretManagerServiceClient()
        name     = f"projects/{GCP_PROJECT_ID}/secrets/{SENDGRID_SECRET_NAME}/versions/latest"
        response = client.access_secret_version(request={"name": name})
        return response.payload.data.decode("utf-8").strip()
    else:
        key = os.environ.get("SENDGRID_API_KEY", "")
        if not key:
            raise RuntimeError("SENDGRID_API_KEY env var not set for local mode")
        return key


def _get_gmail_app_password() -> str:
    """Load the Gmail app password from Secret Manager (cloud) or env var (local). Google shows it in groups
    of four separated by spaces, which are not part of it."""
    if USE_SECRET_MANAGER:
        from google.cloud import secretmanager
        client   = secretmanager.SecretManagerServiceClient()
        name     = f"projects/{GCP_PROJECT_ID}/secrets/{GMAIL_SECRET_NAME}/versions/latest"
        password = client.access_secret_version(request={"name": name}).payload.data.decode("utf-8")
    else:
        password = os.environ.get("GMAIL_APP_PASSWORD", "")
    password = "".join(password.split())
    if not password:
        raise RuntimeError("the Gmail app password is empty")
    return password


def get_mail_credential() -> str:
    """The credential send_email() needs for the configured MAIL_BACKEND."""
    if MAIL_BACKEND == "gmail":
        return _get_gmail_app_password()
    if MAIL_BACKEND == "sendgrid":
        return _get_sendgrid_api_key()
    raise RuntimeError(f"unknown MAIL_BACKEND {MAIL_BACKEND!r}; expected 'sendgrid' or 'gmail'")


def build_payload(to_email: str, html_body: str, subject: str, click_run_id: str | None = None,
                  sender_name: str = SENDER_NAME) -> dict:
    """The SendGrid v3 mail/send body. With `click_run_id` it also turns on SendGrid click tracking for this
    message and tags it with the pipeline run id, so the Event Webhook can count clicks per run. The tag is
    the run, never a subscriber. Without it the payload is exactly what it was before click tracking existed.
    `sender_name` is the From name readers see (the newsletter's own name for topics other than AI).
    """
    personalization = {"to": [{"email": to_email}]}
    payload = {
        "personalizations": [personalization],
        "from":    {"email": SENDER_EMAIL, "name": sender_name},
        "subject": subject,
        "content": [{"type": "text/html", "value": html_body}],
    }
    if click_run_id:
        personalization["custom_args"] = {"run_id": click_run_id}
        payload["tracking_settings"] = {"click_tracking": {"enable": True, "enable_text": False}}
    return payload


def send_email(api_key: str, to_email: str, html_body: str, subject: str, click_run_id: str | None = None,
               sender_name: str = SENDER_NAME) -> None:
    """Send one email. Raises on non-2xx (urllib raises on 4xx/5xx) or any SMTP error."""
    if MAIL_BACKEND == "gmail":
        gmail_send.send(GMAIL_USER, api_key, to_email, html_body, subject, sender_name)
        return
    import urllib.request
    payload = json.dumps(build_payload(to_email, html_body, subject, click_run_id, sender_name)).encode("utf-8")

    req = urllib.request.Request(
        "https://api.sendgrid.com/v3/mail/send",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type":  "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=SENDGRID_TIMEOUT_SECONDS) as resp:
        print(f"[sendgrid]  sent — status {resp.status}", flush=True)


# ---------------------------------------------------------------------------
# Personalization
# ---------------------------------------------------------------------------

def _personalize(html: str, token: str, topic: str = topics.DEFAULT_TOPIC) -> str:
    """Substitute the per-subscriber footer placeholders embedded by agent3.

    Both placeholders must be replaced (option-A contract). The preferences
    link depends on FRONTEND_BASE_URL — malformed until the frontend exists,
    but we still substitute so the raw placeholder never ships. A newsletter
    other than AI adds `&n=<id>` so the link acts on that newsletter only; the
    AI links have no `n` (contract C1), exactly as before.
    """
    query = f"token={token}" if topic == topics.DEFAULT_TOPIC else f"token={token}&n={topic}"
    unsub_link = f"{SERVICE_BASE_URL}/unsubscribe?{query}"
    prefs_link = f"{FRONTEND_BASE_URL}/preferences.html?{query}"
    html = html.replace("{{UNSUBSCRIBE_URL}}", unsub_link)
    html = html.replace("{{PREFERENCES_URL}}", prefs_link)
    return html


# The footer line holding the two links, and nothing else.
_FOOTER_LINKS_RE = re.compile(r'<p [^>]*>\s*<a href="\{\{UNSUBSCRIBE_URL\}\}".*?\{\{PREFERENCES_URL\}\}.*?</p>', re.DOTALL)


def _strip_site_links(html: str) -> str:
    """Remove everything that points at the website (share strip, unsubscribe and preferences links)."""
    return _FOOTER_LINKS_RE.sub("", _SHARE_RE.sub("", html))


# ---------------------------------------------------------------------------
# Newsletter lookup
# ---------------------------------------------------------------------------

def _variant_key(prefs: dict) -> str:
    """Map a subscriber prefs dict to its newsletter variant key."""
    fr = "1" if prefs.get("include_french", False) else "0"
    ca = "1" if prefs.get("include_canada", False) else "0"
    return f"{fr}_{ca}"


def _normalize_image_urls(html: str) -> str:
    """Fix stale image base URLs from old pipeline runs that used FRONTEND_BASE_URL as the image root."""
    html = html.replace(
        "https://latentspacemail.web.app/newsletter/images/",
        "https://newsletter.lofeodo.com/images/",
    )
    html = html.replace(
        "https://newsletter.lofeodo.com/newsletter/images/",
        "https://newsletter.lofeodo.com/images/",
    )
    return html


# ---------------------------------------------------------------------------
# Per-subscriber section customization
# ---------------------------------------------------------------------------

def _renumber_section(section_html: str, new_num: str) -> str:
    """Replace the 2-digit section number in a section strip (font-size:28px span)."""
    return _SECTION_NUM_RE.sub(rf'\g<1>{new_num}\2', section_html)


def _short_label(name: str) -> str:
    """Mirror agent3's TOC abbreviation logic: split on ' &' or ',' and uppercase."""
    if name == "Research Spotlights":
        return "RESEARCH"
    return name.split(" &")[0].split(",")[0].upper()


def _toc_cell(num: str, short: str) -> str:
    return (
        f'<td class="mob-toc-cell" style="width:25%;padding:0 0 6px 0;">'
        f'<span style="font-family:{_TOC_F};font-size:11px;color:{_TOC_AMBER};font-weight:700;">{num}</span>'
        f'<span style="font-family:{_TOC_F};font-size:11px;color:{_TOC_GRAY};">&thinsp;{short}</span>'
        f'</td>'
    )


def _build_toc_html(entries: list) -> str:
    """Build the inner TOC table rows from a list of (display_num, section_name) pairs."""
    cells = [(_toc_cell(num, _short_label(name))) for num, name in entries]
    # Pad to a multiple of 4 with empty cells
    while len(cells) % 4 != 0:
        cells.append(_toc_cell("", ""))
    row1 = "".join(cells[:4])
    row2 = "".join(cells[4:])
    return f'<tr>{row1}</tr>\n<tr>{row2}</tr>'


def _load_user_section_configs(db, subscribers: list) -> dict:
    """Batch-load section_config from users/{uid} for all subscribers with a uid.

    Returns uid -> section_config dict. Subscribers without a uid are excluded
    and will receive the default full newsletter for their variant.
    """
    uids = [s["uid"] for s in subscribers if s.get("uid")]
    if not uids:
        return {}
    refs = [db.collection("users").document(uid) for uid in uids]
    result = {}
    for snap in db.get_all(refs):
        if snap.exists:
            cfg = snap.to_dict().get("section_config")
            if cfg:
                result[snap.id] = cfg
    return result


def _apply_section_config(html: str, section_config: dict | None) -> str:
    """Filter and reorder newsletter sections based on a premium subscriber's section_config.

    Returns unchanged html when:
    - section_config is None/empty
    - enabled_sections is null (meaning all-on in default order)
    - html has no section markers (old newsletter, backward-compatible fallback)
    """
    if not section_config:
        return html

    enabled = section_config.get("enabled_sections")
    if enabled is None:
        return html  # null = all sections in default order, nothing to do

    # Validate and filter to known DEFAULT_SECTIONS only
    desired = list(dict.fromkeys(s for s in enabled if s in _DEFAULT_SECTIONS_SET))

    # Graceful fallback for newsletters generated before section markers were added
    if not _SECTION_RE.search(html):
        return html

    # Extract all section blocks from HTML
    sections = {m.group(1): m.group(0) for m in _SECTION_RE.finditer(html)}

    # Build reordered/filtered section HTML
    parts       = []
    toc_entries = []
    counter     = 1

    # Research Spotlights: pinned first (right under the editor's note) if the user has it enabled
    if "Research Spotlights" in desired and "Research Spotlights" in sections:
        parts.append(sections["Research Spotlights"])
        toc_entries.append(("RES", "Research Spotlights"))

    # The reorder below rewrites everything between the first and last SECTION marker, which would swallow
    # the share strip, so lift it out and put it back after the first news section.
    share_m     = _SHARE_RE.search(html)
    share_html  = share_m.group(0) if share_m else ""
    share_placed = False

    def _place_share():
        nonlocal share_placed
        if share_html and not share_placed and counter - 1 == 1:
            parts.append(share_html)
            share_placed = True

    for name in desired:
        if name == "Research Spotlights":
            continue  # pinned first above
        if name not in sections:
            continue
        new_num = f"{counter:02d}"
        parts.append(_renumber_section(sections[name], new_num))
        toc_entries.append((new_num, name))
        counter += 1
        _place_share()

    # Canada & Montreal passes through unchanged — it is controlled by the
    # include_canada pref, not section_config. Append after enabled news sections.
    canada = sections.get("Canada & Montreal")
    if canada:
        canada_num = f"{counter:02d}"
        parts.append(_renumber_section(canada, canada_num))
        toc_entries.append((canada_num, "Canada & Montreal"))
        counter += 1
        _place_share()

    if share_html and not share_placed:
        parts.append(share_html)  # no news sections placed: keep the strip at the end

    # Replace the entire section zone (first marker to last marker)
    all_matches = list(_SECTION_RE.finditer(html))
    zone_start  = all_matches[0].start()
    zone_end    = all_matches[-1].end()
    html = html[:zone_start] + "\n".join(parts) + html[zone_end:]

    # Rebuild TOC to keep section numbers consistent with the reordered body
    new_toc_rows = _build_toc_html(toc_entries)
    toc_replacement = (
        f'<!-- TOC -->\n'
        f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0">\n'
        f'{new_toc_rows}\n'
        f'</table>\n'
        f'<!-- /TOC -->'
    )
    html = _TOC_RE.sub(toc_replacement, html, count=1)

    return html


# ---------------------------------------------------------------------------
# Per-run sent markers
# ---------------------------------------------------------------------------
# pipeline_runs/{run_id}/sent/{sha256(email)}: written after each successful send so a re-run of
# the same issue (after a crash or a partial failure) only mails the recipients not yet reached.
# The id is a hash, so no address is stored in a document id. `expires_at` is for a Firestore TTL rule.

SENT_MARKER_TTL_DAYS = 30


def _recipient_id(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()


def _failure_ref(email) -> str:
    """Short stable reference for a recipient in logs and the run doc, so no address is stored there."""
    return _recipient_id(email)[:12] if email else "<missing>"


def _already_sent_ids(db, run_id: str) -> set:
    return {snap.id for snap in db.collection(FIRESTORE_COLLECTION).document(run_id).collection("sent").stream()}


def _mark_sent(db, run_id: str, email: str) -> None:
    """Best effort: a failed marker write only means a re-run could mail this recipient a second time."""
    try:
        now = datetime.now(timezone.utc)
        db.collection(FIRESTORE_COLLECTION).document(run_id).collection("sent").document(_recipient_id(email)).set(
            {"sent_at": now.isoformat(), "expires_at": now + timedelta(days=SENT_MARKER_TTL_DAYS)}
        )
    except Exception as e:
        print(f"  [warn]  could not record a sent marker: {type(e).__name__}", flush=True)


class LoadedNewsletter(NamedTuple):
    variants: dict
    subject: str
    run_id: str
    doc: dict  # the run doc, used to build the click link map
    topic: str = topics.DEFAULT_TOPIC


def _prepare_click_tracking(db, run_id: str, doc: dict) -> str | None:
    """Store this run's click link map and return the run id to tag emails with, or None.

    Never raises: tracking is optional, so any failure here means the newsletter is sent exactly as it
    would be without tracking.
    """
    try:
        import click_counts
        import click_links
        link_map = click_links.build_link_map(doc)
        if not link_map:
            print("[agent4]  click tracking skipped: no shipped articles found in the run doc", flush=True)
            return None
        click_counts.save_link_doc(db, run_id, link_map, int(time.time()))
        print(f"[agent4]  click tracking on: {len(link_map)} links mapped for run {run_id}", flush=True)
        return run_id
    except Exception as e:
        print(f"[agent4]  click tracking skipped ({type(e).__name__}: {e}); sending without it", flush=True)
        return None


def _load_latest_newsletter(db, topic: str = topics.DEFAULT_TOPIC) -> LoadedNewsletter:
    """Return the most recent run of `topic` (the AI newsletter by default) with newsletter_html set: its
    variants, subject, run id and doc.

    variants is a dict keyed by "0_0" / "1_0" / "0_1" / "1_1" (topics other than AI have "0_0" only).
    Falls back to {"0_0": newsletter_html} for old runs that predate variants.
    """
    # Most recent run doc of this newsletter where agent3 finished saving all variants. Debug runs are skipped,
    # so one made between the Sunday draft and the Monday send can never be mailed; the test-send service
    # (TEST_SEND_TO, which only mails its owner) may still pick one up to preview it.
    # Agent4 is triggered by Scheduler independently — it doesn't receive a run_id.
    doc = run_kind.latest_run(db, FIRESTORE_COLLECTION, release_only=not TEST_SEND_TO, topic=topic)
    docs = [doc] if doc is not None else []
    if not docs:
        raise RuntimeError("[agent4]  No Firestore document found with newsletter_html set")
    data = docs[0].to_dict()

    started_at_raw = data.get("started_at")
    if started_at_raw:
        age_hours = (datetime.now(timezone.utc) - parse_started_at(started_at_raw)).total_seconds() / 3600
        if age_hours > MAX_NEWSLETTER_AGE_HOURS:
            raise StaleNewsletterError(run_id=data.get("run_id"), age_hours=age_hours)

    variants = data.get("newsletter_variants")
    if not variants:
        variants = {"0_0": data.get("newsletter_html", "")}
    variants = {k: _normalize_image_urls(v) for k, v in variants.items()}
    name     = _sender_name(topic)
    subject  = data.get("newsletter_subject") or f"{name} — {datetime.now().strftime('%B %d, %Y')}"
    run_id = docs[0].id  # the pipeline_runs doc id, which is what the healthcheck and click_counts key on
    print(f"[agent4]  Loaded newsletter variants from Firestore "
          f"(run_id={data.get('run_id')}, topic={topic}, keys={list(variants.keys())})", flush=True)
    return LoadedNewsletter(variants, subject, run_id, data, topic)


def _sender_name(topic: str) -> str:
    return SENDER_NAME if topic == topics.DEFAULT_TOPIC else topics.get_topic(topic).name


def _active_subscribers(db, topic: str = topics.DEFAULT_TOPIC) -> list[dict]:
    """Return a list of active subscriber dicts (must include email + token) for one newsletter.

    The AI newsletter keeps its original query on the legacy `active` flag; every other newsletter is a
    single-field array_contains query on `newsletters` (contract C1, no extra index).
    """
    if topic == topics.DEFAULT_TOPIC:
        docs = (
            db.collection(SUBSCRIBERS_COLLECTION)
            .where("active", "==", True)
            .stream()
        )
        subs = [d.to_dict() for d in docs]
        return subs
    import subscriptions_model
    docs = db.collection(SUBSCRIBERS_COLLECTION).where("newsletters", "array_contains", topic).stream()
    return [d for d in (s.to_dict() for s in docs) if subscriptions_model.is_subscribed(d, topic)]


def _personal_recipient(db) -> list[dict]:
    """The one recipient of personal mode, with the language and section preferences saved for that address
    (if any). Reads only that address's own record, whether or not it is still subscribed."""
    recipient = {"email": PERSONAL_SEND_TO, "token": "PERSONAL"}
    try:
        for snap in db.collection(SUBSCRIBERS_COLLECTION).where("email", "==", PERSONAL_SEND_TO.lower()).stream():
            saved = snap.to_dict() or {}
            recipient.update({k: saved[k] for k in ("prefs", "uid") if saved.get(k)})
            break
    except Exception as e:
        print(f"  [warn]  could not read saved preferences: {type(e).__name__}; using defaults", flush=True)
    return [recipient]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _record_failure(run_id: str, agent_name: str, error: Exception) -> None:
    """Best-effort write of a top-level run failure to Firestore, for health checks."""
    if not USE_FIRESTORE:
        return
    try:
        from google.cloud import firestore
        firestore.Client(project=GCP_PROJECT_ID).collection("pipeline_runs").document(run_id).set(
            {
                f"{agent_name}_error": str(error),
                f"{agent_name}_failed_at": datetime.now(timezone.utc).isoformat(),
            },
            merge=True
        )
        print(f"[{agent_name}]  Recorded failure to Firestore (run_id={run_id})", flush=True)
    except Exception as record_error:
        print(f"[{agent_name}]  Failed to record failure to Firestore: {record_error}", flush=True)


def _send_all(db, loaded: LoadedNewsletter, subscribers: list, start_time) -> None:
    """The cloud-mode send loop and its summary. Errors propagate to run(), which records them."""
    variants, subject = loaded.variants, loaded.subject
    is_ai = loaded.topic == topics.DEFAULT_TOPIC
    # Other newsletters: links carry n=<topic> and the From name is the newsletter's own. The AI call is unchanged.
    send_kw = {} if is_ai else {"sender_name": _sender_name(loaded.topic)}

    # Batch-load section configs for premium subscribers (those with a uid).
    # Legacy/token-only subscribers have uid=None and skip this step.
    # The premium section reorder exists for the AI newsletter only.
    uid_section_configs: dict = {}
    if not TEST_SEND_TO and is_ai:
        try:
            uid_section_configs = _load_user_section_configs(db, subscribers)
            print(f"[agent4]  Section configs loaded for {len(uid_section_configs)} user(s)", flush=True)
        except Exception as e:
            print(f"  [warn]  failed to load section configs: {e} — using defaults", flush=True)

    api_key = get_mail_credential()
    # Click tracking is a SendGrid feature.
    track_clicks = CLICK_TRACKING and MAIL_BACKEND == "sendgrid"
    click_run_id = _prepare_click_tracking(db, loaded.run_id, loaded.doc) if track_clicks else None

    # Test sends (TEST_SEND_TO) never read or write markers, so one cannot mark a real subscriber's address.
    use_markers  = not TEST_SEND_TO
    already_sent = _already_sent_ids(db, loaded.run_id) if use_markers else set()
    if already_sent:
        print(f"[agent4]  resuming: {len(already_sent)} recipient(s) already sent for this run", flush=True)

    sent         = 0
    skipped      = 0  # reached by an earlier attempt of this run
    failed       = 0
    failures     = []  # list of {subscriber (short hash), error}

    for sub in subscribers:
        email = sub.get("email")
        token = sub.get("token")
        if not email or not token:
            # Defensive: a malformed doc shouldn't exist, but never let it
            # abort the loop. Skip and record.
            failed += 1
            failures.append({"subscriber": _failure_ref(email), "error": "missing email or token"})
            print("  [warn]  skipping a subscriber doc with no email or token", flush=True)
            continue

        if use_markers and _recipient_id(email) in already_sent:
            skipped += 1
            continue

        prefs = sub.get("prefs") or {}
        key   = _variant_key(prefs)
        html  = variants.get(key) or variants.get("0_0", "")
        if not html:
            failed += 1
            failures.append({"subscriber": _failure_ref(email), "error": f"no HTML for variant {key}"})
            print(f"  [warn]  no HTML for variant {key}, skipping a subscriber", flush=True)
            continue

        # Apply per-subscriber section customization for premium accounts
        uid = sub.get("uid")
        if uid and uid in uid_section_configs:
            try:
                html = _apply_section_config(html, uid_section_configs[uid])
            except Exception as e:
                print(f"  [warn]  section config failed for {email}: {e} — using default", flush=True)

        if PERSONAL_SEND_TO:
            html = _strip_site_links(html)
        personalized = _personalize(html, token, loaded.topic)
        try:
            send_email(api_key, email, personalized, subject, click_run_id=click_run_id, **send_kw)
            sent += 1
            if use_markers:
                _mark_sent(db, loaded.run_id, email)
        except Exception as e:
            failed += 1
            failures.append({"subscriber": _failure_ref(email), "error": str(e)[:200]})
            print(f"  [error]  send failed: {e}", flush=True)
            # Continue — one bad send must not abort the rest.

    elapsed = (datetime.now() - start_time).total_seconds()

    if click_run_id:
        try:
            import click_counts
            click_counts.mark_send_complete(db, loaded.run_id, int(time.time()))
        except Exception as e:
            print(f"  [warn]  could not record the send end time: {type(e).__name__}", flush=True)

    # Structured summary line — Cloud Logging parses stdout JSON into
    # jsonPayload, making send history queryable:
    #   gcloud logging read 'jsonPayload.event="send_summary"' ...
    summary = {
        "event":     "send_summary",
        "service":   "agent4",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "total":     len(subscribers),
        "sent":      sent + skipped,  # skipped ones were sent by an earlier attempt of this run
        "already_sent": skipped,
        "failed":    failed,
        "failures":  failures,
        "subject":   subject,
        "elapsed_s": round(elapsed, 1),
    }
    print(json.dumps(summary), flush=True)

    # Human-readable tail for the live log view.
    print(f"\n--- agent4 done in {elapsed:.1f}s — sent {sent} (+{skipped} earlier), failed {failed} ---", flush=True)
    # Always exit 0 (no raise): a nonzero exit would just create Scheduler
    # noise with no useful retry behavior. Failures are logged loudly above.

    # Record completion to Firestore — the stdout summary above is only
    # visible in Cloud Logging, but a health check needs a queryable signal
    # that the send actually ran (not just that composition succeeded).
    try:
        # Keyed on the composed run's doc (what the health check reads), not agent4's
        # own invocation run_id, which belongs to no pipeline run.
        fields = {
            "agent4_send_summary": summary,
            "agent4_completed_at": datetime.now(timezone.utc).isoformat(),
        }
        if loaded.doc.get("agent4_error"):
            # An earlier attempt of this run failed and this one finished: drop the stale error so the
            # send check does not flag a recovered run (same as agent2b's retry).
            from google.cloud import firestore as _fs
            fields["agent4_error"] = _fs.DELETE_FIELD
            fields["agent4_failed_at"] = _fs.DELETE_FIELD
        db.collection("pipeline_runs").document(loaded.run_id).set(fields, merge=True)
        print(f"[agent4]  Recorded send_summary to Firestore (run_id={loaded.run_id})", flush=True)
    except Exception as e:
        print(f"[agent4]  Failed to record send_summary to Firestore: {e}", flush=True)


def run(run_id: str, topic: str | None = None):
    """Read newsletter HTML and send it.

    Cloud mode: per-subscriber send loop over the active subscribers of `topic` (main.py passes ?topic=<id>;
    none means the AI newsletter, the original send).
    Local mode: single send to TEST_RECIPIENT_EMAIL (no Firestore).
    Always exits without raising on per-send failures; logs a structured
    send_summary line for Cloud Logging.
    """
    start_time = datetime.now()
    topic = topics.get_topic(topic).id   # raises on an unknown topic; main.py already refused one
    # The AI send calls the helpers exactly as before; other newsletters name their topic.
    topic_kw = {} if topic == topics.DEFAULT_TOPIC else {"topic": topic}

    # -------------------------------------------------------------------
    # LOCAL MODE — single send to TEST_RECIPIENT_EMAIL, no Firestore.
    # -------------------------------------------------------------------
    if not USE_FIRESTORE:
        variant_path = os.path.join(DATA_DIR, "newsletter_0_0.html")
        legacy_path  = os.path.join(DATA_DIR, "newsletter.html")
        html_path    = variant_path if os.path.exists(variant_path) else legacy_path
        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()
        subject = f"{_sender_name(topic)} — {datetime.now().strftime('%B %d, %Y')}"
        print(f"[agent4]  Loaded newsletter HTML from {html_path}", flush=True)

        if not TEST_RECIPIENT_EMAIL:
            print("  [warn]  TEST_RECIPIENT_EMAIL not set — skipping send (local mode)", flush=True)
            return

        # In local mode there is no subscriber token; substitute empty-ish
        # links so the placeholders don't ship raw. (Local test only.)
        api_key = get_mail_credential()
        local_html = _personalize(html, token="LOCAL-TEST")
        try:
            send_email(api_key, TEST_RECIPIENT_EMAIL, local_html, subject)
            print("[agent4]  local test send OK", flush=True)
        except Exception as e:
            print(f"[agent4]  local test send FAILED: {e}", flush=True)
        return

    # -------------------------------------------------------------------
    # CLOUD MODE — per-subscriber send loop.
    # -------------------------------------------------------------------
    from google.cloud import firestore as _fs
    db = _fs.Client(project=GCP_PROJECT_ID)

    try:
        loaded = _load_latest_newsletter(db, **topic_kw)

        if TEST_SEND_TO:
            print(f"[agent4]  TEST_SEND_TO override — sending only to {TEST_SEND_TO}", flush=True)
            subscribers = [{"email": TEST_SEND_TO, "token": "TEST-SEND"}]
        elif PERSONAL_SEND_TO:
            print("[agent4]  personal mode: sending to one address, subscriber list not used", flush=True)
            subscribers = _personal_recipient(db)
        elif MAIL_BACKEND == "gmail":
            # The Gmail account is for the owner's own copy. Never mail the subscriber list from it because
            # a setting went missing in a redeploy.
            raise RuntimeError("MAIL_BACKEND=gmail needs PERSONAL_SEND_TO (or TEST_SEND_TO); refusing to mail subscribers")
        else:
            subscribers = _active_subscribers(db, **topic_kw)
        print(f"[agent4]  {len(subscribers)} active subscriber(s)", flush=True)
    except StaleNewsletterError as e:
        # Record against the stale run's own doc (what the health check
        # inspects), not agent4's invocation run_id — see StaleNewsletterError.
        print(f"[agent4]  {e}", flush=True)
        _record_failure(e.run_id, "agent4", e)
        raise
    except Exception as e:
        _record_failure(run_id, "agent4", e)
        raise

    try:
        _send_all(db, loaded, subscribers, start_time)
    except Exception as e:
        # On the composed run's doc, which is the one the health check reads.
        _record_failure(loaded.run_id, "agent4", e)
        raise


if __name__ == "__main__":
    run(run_id="local-debug")