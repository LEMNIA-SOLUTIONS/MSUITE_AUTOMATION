### MSuite Automation

MSuite Automation for the MSuite platform: event triggers, filters, multi-step actions, and visual workflow execution.

#### Desk Workspace (Backend-only installs)
- Ships the `MSuite Automation` Desk Workspace (`msuite_automation/workspace/msuite_automation/msuite_automation.json`) so backend-only installs without `msuite_frontend` can navigate directly in Frappe Desk.
- Links `Messaging Automation` and `Messaging Automation Run` (`Automation Event Outbox` remains Admin-only per `msuite_core.services.permissions.roles`).
- Visible to `System Manager`, `MSuite Admin`, `WhatsApp Manager`, and `WhatsApp User`. No custom reports are shipped.

#### Features & Permissions
- **Automation Condition Edit Permissions**: `get_condition_edit_access` validates role write access, document ownership (for specific automations), and permlevel 1 permissions before allowing condition modifications.
- **Target & Account Row-Level Access (H20, H21)**: `save_automation` and `MessagingAutomation.validate` verify `read` permission on every trigger's `reference_doctype` (and `reference_name` if set) and authorize configured `sms_account` values (including step overrides, or the default `SMS Account` for unnamed `Send SMS` steps) via `authorize_account`. At runtime, `executor._load_doc` checks `frappe.has_permission(doctype, "read", doc=doc, user=automation.owner)` and marks denied runs `Skipped` with reason `owner_cannot_read_target`; `notify.render_notify`, `channels.render_sms`, and `channels.render_email` omit fields whose `permlevel` the owner cannot read; `channels.send_sms` resolves and authorizes the named or default SMS Account for `automation.owner` before rendering or sending.
- **Instagram Mention Consent & Templates**:
  - `get_ig_step_meta`: Returns step configuration limits, expiry windows, and `templates_enabled` flag.
  - `send_ig_consent_template`: Skips execution with `RESULT_SKIPPED_TEMPLATES_DISABLED` when site-level messenger templates flag is disabled.
  - The mention nodes are always listed in the builder but the automation cannot be saved unless every trigger is a Social Mention trigger.
- **Plan Limits & Gating (`msuite_plan_gates`)**:
  - `Messaging Automation`: Channel feature checks (`notifications`, `lead_automation`, `order_automation`) combined with `automation_active` (product `AUTOMATION`, `period="total"`, filters `disabled=0`). Allows saving disabled automations and editing already-active automations without consuming extra capacity.
  - `Messaging Automation Run`: Execution log gated by `automation_runs_per_month` (product `AUTOMATION`, `period="month"`), limiting execution runs created per calendar month.
  - Proactive 80% soft warning before hitting limits; transitional bypass when keys are missing from plan payload.


#### Validation & Run Behaviour (UAT fixes)
- **Date Based triggers**: `offset_days` must be a whole number from `OFFSET_DAYS_MIN` (1) to `OFFSET_DAYS_MAX` (10); defined in `constants.py` and enforced in `Messaging Automation._validate_triggers`. Wait steps must be a whole number greater than 0 (no upper cap).
- **Variable mapping**: a chosen WhatsApp template with an unmapped variable (neither a source field nor a fallback value) blocks every save, drafts included ("Automation is not valid"). Bulk campaign steps are skipped.
- **Activation checks (`engine/graph.py`)**: turning an automation on is blocked by empty If/Else branches and by unconnected (orphan) steps; saving a draft only warns. Field Change triggers also fire when a record is created with the matching value (no separate "also on create" option).
- **Send-to field types**: WhatsApp, SMS and Add to List need a Phone field, Send Email needs an Email field; a blank Update Field value is rejected when the target field is mandatory.
- **Send Email**: the step fails if its Email Template is missing, `Draft`, `Archived` or disabled. Missing or empty fields render as blank text. Templates run in the same restricted Jinja as Notify, so `frappe.db` and similar calls fail. The inbox shows the sender as `Automation: <title>` with the automation and the run. Deploy together with `msuite_email`, which takes these sender arguments.
- **Send Notification (Notify) step**:
  - **Step type**: `Send Notification` (shown as **Notify** in the builder and `get_automations` `channels` chip).
  - **Fields** (`Automation Step`): `notify_push` (Check, default 1), `notify_in_app` (Check, default 1), `notify_email` (Check, default 0), `notify_mode` (Select, default `Role`), `notify_role` (Link `Role`), `notify_users` (Code JSON list of user IDs), `notify_field` (Data), `notify_title` (Data, Jinja, truncated to 140 chars), `notify_body` (Small Text, Jinja), `notify_category` (Select), `notify_priority` (`high` / `normal`), `notify_route` (Data, Jinja, sanitized via `msuite_core.services.notifications.sanitize_route`, defaults to `/`).
  - **Email channel (`notify_email`)**: When enabled, queues one email per enabled `User` recipient (using `User.email`, skipping disabled users, users without an email address, and duplicates) via `frappe.sendmail(..., now=False)` with the HTML-escaped title, body, and link to the sanitized route. Email, push, and in-app delivery are isolated so a failure in one channel does not stop the others. When no outgoing `Email Account` is configured, email delivery is skipped with a warning log and no run failure (`email unavailable` for email-only steps).
  - **Handover email example**: Trigger on `Field Change` for `CRM Lead.bot_paused` → `1`, with a `Send Notification` step in `Record Owner` mode and `notify_email=1` (keeping `notify_in_app=0` if handover already creates the bell row) to email the human agent on handover.
  - **Template & route safety**: Notification Jinja templates render with `get_jenv(restrict_globals=True)` and an allowlist: only Jinja built-ins, the translation helpers, and these `frappe` helpers are available: `bold`, `date_format`, `format`, `format_date`, `format_value`, `lang`, `number_format`, `sanitize_html`, `time_format`. There is no `frappe.db`, `frappe.get_doc`, `frappe.get_all`, `frappe.utils` (it can read other users and site files), `frappe.sendmail` or `frappe.make_post_request`, no extra Frappe or app globals, and no `.__` attribute access. `doc` is a plain snapshot of the record (`doc.as_dict()`), so templates cannot call document methods that re-read the database. Blocked templates fail the step with a readable error. Use `doc.creation.strftime(...)` or `frappe.format_date(...)` for dates. Rendered routes are sanitized so non-relative URLs, `//...`, `javascript:`, backslashes, and control characters fall back to `/`.
  - **Recipient modes** (the five modes):
    - `Role`: enabled users holding `notify_role` (`Has Role`).
    - `Specific Users`: enabled users listed in `notify_users` (JSON list).
    - `Record Owner`: `doc.owner` (if enabled user).
    - `Assignee`: users with `Open` `ToDo` assignments on the record (if enabled users).
    - `Field on Record`: comma/semicolon-separated values from `notify_field` (checked on every reaching DocType). Disabled `User` accounts (`enabled=0`) are dropped, while non-User email identifiers are kept for push-only delivery; in-app bell rows still require enabled `User` accounts. Blank values and `Guest` are dropped in all modes.
  - **Categories**: `General` (default), `Academic`, `Billing`, `Marketing`, `System`.
  - **Recipient safety cap**: After de-duplication, each execution serves only the first `NOTIFY_MAX_RECIPIENTS` (500) recipients. Any recipients left out are recorded in `over_cap` on the run log entry and logged as a warning (not an error).
  - **Idempotency & error handling**:
    - Push idempotency keys include the run name (`<dedupe_base>:<run>:<recipient>`), so separate saves/runs of the same record do not collide inside `msuite_notification`'s claim window.
    - **Retry rule**: `Send Notification` steps that already recorded `sent` in the failed run are skipped on retry (`skipped: already sent`); a `Send Notification` step that errored runs again on retry.
    - Step errors (`step_error`, i.e. `outcome_status == "error"`, such as empty rendered title, invalid/blocked Jinja, no channel selected, or push failing with no delivery on any channel) mark the `Messaging Automation Run` as `Failed` with the error text recorded on the log entry and surfaced in `get_runs`.
    - `no recipient`: no recipient resolved after filtering.
    - `push unavailable`: push-only step only when `msuite_notification` is not installed, `Push Notification Config` is disabled/suppressed, or `enqueue_push` returns `[]` without raising.
    - `duplicate`: deduplication lock already held for this run/step/record.
    - Needs `msuite_notification` installed for push; without it, in-app bell notifications still send and push-only steps skip with `push unavailable` (never fails the run). Per-recipient push enqueue errors are logged to Error Log without blocking remaining recipients: if any channel delivers (e.g. an in-app bell row is created, or at least one push succeeds), the step is `sent`; if push raised and nothing was delivered on any channel, the step errors with `push failed: <reason>`, marks the run `Failed`, and releases the lock so it can be retried.
  - **Admin how-to**: Configure provider keys in **Push Notification Config** → create or edit a Messaging Automation and add a **Notify** step → test recipients, rendered text, and route with **Test** (dry run) before activating.
- **Dry run (`engine/preview.py`)**: the result carries a `trigger` check (Field Change current value, Date Based date window, Document Event by the record's docstatus, Schedule by the trigger filters; delete events show "fires when the record is deleted" with no verdict). Steps are still previewed when the trigger would not match. Skipped steps show their reason on the canvas node. Also previews `Send Notification` steps with `channels`, `to`, `title`, `body`, and `route` (or `skipped: no recipient`) without sending or writing logs.
- **Run log**: failed runs expose the error in `get_runs` / `last_run`; WhatsApp steps record the `Channel Message` name and `get_runs` joins its live `status` / `status_error` / `failure_reason` (sent → delivered → read, or failed + reason).
- **Failed sends are recorded and shown (AUT-123)**: a WhatsApp send the channel rejects keeps its failed `Channel Message` name in the run log (`SendFailed` / `SendRetry` carry `channel_message`), so the reason shows in the run. A run is stored as `Failed` when any send errored (retry skips sends already made). If WhatsApp reports a message as failed after it was sent, `get_runs` shows that run as `Failed` with the linked `Channel Message` failure reason and `delivery_failed: true` (display only; the stored status is unchanged and Retry is hidden).
- **All-skipped runs and Deal primary contact mobile (AUT-124, D7, D8, Follow-ups)**:
  - **Structured step outcome key (`outcome_status`) and delivery collision fix**: step execution outcomes write to `outcome_status` rather than `status`, resolving the collision with Channel Message delivery status. Stored log backward compatibility is maintained across all versions. A message's delivery status ('delivered', 'read') does not alter step outcome logic.
  - **Partial skip with successful actions (MED-2)**: `executor._persist` marks a run `Skipped` only when all send steps were recipient-skipped AND no other action step (`Update Field` or `Add to List`) succeeded; a run that performed successful field updates or list additions stays `Completed`.
  - **Run errors and skip reasons (CRIT-1, MED-3)**: In `get_runs`, run `error` is computed after merging Channel Message records, ensuring asynchronous Meta delivery failure reasons reach `r['error']` for `Failed` runs. In `get_automations`, `last_run.error` for `Skipped` runs carries the skip reason (consistent with `get_runs`).
  - **Structured skip outcome (D7)**: step execution returns a structured `StepOutcome` (subclassing `str`) carrying `.outcome_status` and `.reason` while keeping the display string intact. `executor._persist` determines `Skipped` from structured statuses and reasons rather than regex matching, while legacy stored logs with `'skipped: ...'` strings continue to map to `Skipped`. Only recipient-reason skips (`no recipient`, `opted out`, `no consent`, `no consent record` in `RECIPIENT_SKIP_REASONS`) mark an all-send run as `Skipped`. Idempotency skips (`duplicate`, `already sent`) keep run status `Completed`.
  - **Virtual-field resolver table (D8)**: module-level table `VIRTUAL_FIELD_RESOLVERS` keyed by `(doctype, field)` registers virtual fields for `(CRM Deal, primary_contact_mobile)` and `(Delivery Note, sales_order.*)`. `field_value`, `channels.resolve_phone`, and `api.get_doctype_fields` read from this table, eliminating hardcoded DocType branches from `resolve_phone`. For `CRM Deal` with multiple `is_primary` child rows, the row with the lowest `idx` is selected; if no primary contact row exists, `None` is returned without fallbacks.
- **`retry_run(run_name)`** (whitelisted, needs write access): creates a new run from a `Failed` run's stored context, skipping the trigger checks. The old run stays as history; the retry does not count toward the monthly run limit. `Send Notification` steps that already recorded `sent` in the failed run are skipped on retry (`skipped: already sent`), while `Send Notification` steps that errored run again; other step types can still resend if not locked. A retry is refused with a clear message when the automation is paused, or when the record is deleted and the run did not save a copy of it.
- **Update Field step**: saves the record with a normal `save()`, so its own rules apply as for a manual edit (mandatory fields, permissions, other apps' rules such as the Lead pipeline). If a rule rejects the value, the step fails, the run shows the rule's message and the record keeps its old value. A rejected Update Field value marks the run Failed (even if a send in the same run succeeded). The save never starts other automations (`AUTOMATION_WRITE_FLAG`). A run started by the scheduler or a date-based trigger runs as Administrator, and some rules skip Administrator (the Lead pipeline does). So when the session user is Administrator, the save runs as the automation's owner and is restored afterwards, also on error. If the owner is empty, missing or disabled, the step fails, with no fallback to Administrator. The save also needs the owner's write permission on the record; an owner without it fails the step with a permission error naming the owner. Other permission errors keep their own message. Exception: an Administrator-owned automation keeps the bypass.
- **Pause and duplicate**: pausing an automation and duplicating one skip the unmapped-variable check (`SKIP_MAPPING_CHECK_FLAG`), so a template that gained variables in Meta cannot block them. Normal saves and activation still run it.
- **Opt-out**: a recipient who opted out (Contact flag, Audience Member, or Channel Handle `opted_out`) is skipped for MARKETING templates only; utility templates and free-form text are still sent.
- **SMS Opt-out (H18)**: `channels.is_opted_out("SMS", address)` delegates to `msuite_sms.sms.services.consent.is_sms_opted_out` when `msuite_sms` is installed (checking `Audience Member`, `Recipient Contact`, `Contact`, and `Contact Phone` across candidate phone formats), falling back to the local `Audience Member` / `Recipient Contact` / `Contact` check when `msuite_sms` is not installed.
- **Opt-in (AUT-119)**: MARKETING templates also need a recorded WhatsApp opt-in, or the step result is `skipped: no consent` (the dry run shows `no consent`). Opt-in means a Channel Handle with `opted_in` = 1 (set when the customer opts in through WhatsApp). Contact `consent_updated_at` does not count: SMS and Email events set it too. An opt-out always wins and keeps `skipped: opted out`. Utility, authentication and free-form sends are not affected. Turn the check off with `require_marketing_opt_in` in WhatsApp Settings (on by default; a site that has not run `bench migrate` yet behaves as on, and migrate and a fresh install write 1). Deploy `msuite_automation` and `msuite_whatsapp` together: Automation calls `has_marketing_consent`, which only the new WhatsApp version has. The check is `has_marketing_consent` in `msuite_whatsapp`, called through the WhatsApp channel app.

### External API (token auth)

An external system (for example Flavorz) manages automations with the endpoints in `msuite_automation.msuite_automation.api.automations`. Send `Authorization: token <api_key>:<api_secret>`. Automations are `Messaging Automation` documents.

These endpoints return the value directly. They do not use the `{ok, data, error}` envelope of the social post API. An error returns a real HTTP status (403 no permission, 404 not found, 417 validation).

**Roles.** `WhatsApp Manager`, `MSuite Admin` and `System Manager` can read, write and delete `Messaging Automation`. `Social Manager` cannot manage automations. A plan limit on active automations and on runs per month can also refuse a call.

| Endpoint | Method | Arguments | Returns |
|---|---|---|---|
| `get_automations` | GET | `search`, `trigger_type`, `enabled` (`1` or `0`), `reference_doctype`, `start`, `page_length` | `{"items": [...], "total_count": n}`. Each item: `name`, `title`, `disabled`, `trigger_type`, `reference_doctype`, `trigger_types`, `doctypes`, `when_summary`, `channels`, `last_run`, `modified`. |
| `get_automation` | GET | `name` | The document with all child tables. |
| `save_automation` | POST | `doc` (JSON). Include `name` to update. | `{"name": ...}` (plus `"webhook_secrets": {<trigger_id>: <secret>}` when new `Webhook` secrets are created) |
| `toggle_automation` | POST | `name`, `enabled` (`1` or `0`) | `{"name": ..., "disabled": 0 or 1}` |
| `duplicate_automation` | POST | `name` | `{"name": <copy>}` (plus `"webhook_secrets": {trigger_id: secret}` when Webhook triggers are provisioned with fresh hook IDs and secrets). The copy is off and titled "<title> (copy)". |
| `delete_automation` | POST | `name` | `{"name": ...}` |
| `bulk_delete_automations` | POST | `names` (list) | `{"deleted": [...], "failed": [{"name", "error"}]}` |
| `get_runs` | GET | `name`, `limit` (default `RUN_LIST_DEFAULT_LIMIT` = 10, at most `RUN_LIST_MAX_LIMIT` = 50) | Runs, newest first: `name`, `status`, `trigger_id`, `reference_doctype`, `reference_name`, `creation`, `resume_at`, `sent_count`, `log`, `error`, `delivery_failed`. |
| `retry_run` | POST | `run_name` | `{"name": <new run>}`. Only a `Failed` run, and the automation must be on. |
| `test_automation` | GET | `doc`, `docname`, `trigger_id` | A dry run on one record. Sends nothing and writes nothing. |
| `get_stats` | GET | none | `{"total", "active", "dispatched", "by_trigger", "doctypes"}` |
| `get_reference_doctypes` | GET | none | DocType names the user can read. |
| `get_doctype_fields` | GET | `doctype` | Field metadata for pickers: `fieldname`, `label`, `fieldtype`, `options`, `reqd`. |
| `get_ig_step_meta` | GET | none | Instagram step limits and `templates_enabled`. |
| `get_webhook_step_meta` | GET | none | `methods`, `body_modes`, `timeout` (`default`, `min`, `max`), `max_headers`, `secret_mask`. |
| `send_test_webhook` | POST | `doc`, `step_id`, `docname` (optional), `body_override` (optional) | `request`, `response`, `verdict`, `error`, `variables`. Rate limited to 10 calls per minute per user. |
| `rotate_webhook_secret` | POST | `name`, `trigger_id` | `{"secret": <new secret>}`. Invalidates the old secret at once. |
| `get_inbound_webhook_info` | GET | `name`, `trigger_id` | `url`, `auth`, `recent_events` (up to 20), `curl`. |
| `simulate_inbound` | POST | `name`, `trigger_id`, `payload` (JSON string) | Dry-run preview of the inbound payload. Creates no event or run. |
| `get_condition_edit_access` | GET | `name` (optional) | `true` when the user may edit trigger conditions. |
| `msuite_automation.msuite_automation.engine.webhook_vars.get_available_variables` | GET | `name` (optional), `doc` (optional), `node_id` | Sorted list of `$var.` variable names set upstream of `node_id`. |

**`doc` for `save_automation`.**

- Fields: `title` (required), `description`, `disabled`, `send_frequency` (`Every time`, `Once per day`, `Once per document`), `filter_logic`, `phone_field`, `email_field`, `whatsapp_account`, `sms_account`, `skip_return_documents`.
- Child tables: `triggers`, `filters`, `steps`, `edges`, `variable_mappings`, `recipients`, `notes`.
- Trigger types: `Document Event`, `Field Change`, `Date Based`, `Schedule`, `Webhook`.
- Step types: `Send WhatsApp`, `Send Email`, `Send SMS`, `Wait`, `Wait for Event`, `If/Else`, `Switch`, `Update Field`, `Add to Recipient List`, `Send IG Public Reply`, `Send IG Consent Template`, `Send Notification`, `Send Webhook`.
- A user without permission level 1 write access cannot change a trigger `condition`. MSuite keeps the saved condition and ignores the one sent.

**Mention automation.** Use a `Document Event` trigger on `Social Mention` with `doc_event` `After Insert`, and a `Send IG Public Reply` step with `ig_reply_text`. The Instagram steps need every trigger to be a `Social Mention` trigger. Turning the automation on makes MSuite reply publicly to every new mention on accounts with a live token.

```json
{
  "title": "Mention reply",
  "disabled": 1,
  "triggers": [{"trigger_id": "t1", "trigger_type": "Document Event", "reference_doctype": "Social Mention", "doc_event": "After Insert"}],
  "steps": [{"step_id": "s1", "step_type": "Send IG Public Reply", "ig_reply_text": "Thanks for the mention!"}],
  "edges": [{"source_id": "t1", "source_handle": "", "target_id": "s1"}]
}
```

The full field reference, with every trigger and step field, is in section 22.5 of `docs/MSUITE_SYSTEM_GUIDE.md` in the workspace root.

#### Webhooks

Webhooks work in both directions. An outbound `Send Webhook` step sends an HTTP request to an external URL when an automation runs. An inbound `Webhook` trigger receives an HTTP POST from an external system and starts an automation run.

**Outbound `Send Webhook` step fields (`Automation Step`):**

| Field | Type | Default / Limits | Notes |
|---|---|---|---|
| `webhook_method` | Select | `POST` | Allowed: `GET`, `POST`, `PUT`, `PATCH`, `DELETE`. |
| `webhook_url` | Small Text | required | Must use `https://`. Jinja allowed. |
| `webhook_headers` | Table (`Automation Webhook Header`) | max `20` rows | `header_name` (Data), `header_value` (Password, Jinja allowed). |
| `webhook_query` | Code (JSON) | `{}` | JSON object. String values render Jinja. |
| `webhook_body_mode` | Select | `Record snapshot` | `Record snapshot`, `Custom JSON`, or `None`. `GET` requires `None`. |
| `webhook_body` | Code (JSON) | required for `Custom JSON` | Must parse as a JSON object. String values render Jinja. |
| `webhook_signing_secret` | Password | empty (unsigned) | Signs the request with HMAC-SHA256. |
| `webhook_timeout` | Int | `10` s (`1` to `30`) | `0` or blank uses `10` s. Values above `30` clamp to `30` s. |
| `webhook_retry_ambiguous` | Check | `0` | When `1`, retries ambiguous failures (at-least-once). |
| `webhook_mappings` | Table (`Automation Webhook Mapping`) | optional | Maps 2xx JSON response paths into `$var.<name>`. |

**Body modes and default envelope:**
- `Record snapshot` builds a JSON envelope with the readable fields of the record (`_readable_doc_snapshot`). Fields in `WEBHOOK_SNAPSHOT_EXCLUDED_FIELDS` (`raw_payload`) are removed. Record text is inserted as data and is never rendered as Jinja.
- `Custom JSON` parses a JSON object and renders Jinja in its string values.
- `None` sends no body.
- Maximum request body size is `1048576` bytes (`WEBHOOK_MAX_REQUEST_BYTES`). Larger bodies fail the step with `request too large` and send nothing.
- Maximum response body size is `262144` bytes (`WEBHOOK_MAX_RESPONSE_BYTES`). The run log keeps at most `2000` characters (`WEBHOOK_LOG_RESPONSE_CHARS`).

Example `Record snapshot` body for a `Social Mention`:

```json
{
  "event": "Social Mention.after_insert",
  "automation": "MA-2026-0001",
  "run": "RUN-0042",
  "step": "s1",
  "occurred_at": "2026-12-09T10:00:00Z",
  "record": {
    "doctype": "Social Mention",
    "name": "instagram:comment_mention:1789",
    "fields": {
      "platform": "Instagram",
      "interaction_type": "comment_mention",
      "username": "anna",
      "text": "Love this product"
    }
  }
}
```

**Headers added by MSuite:**
- `User-Agent: MSuite-Webhook/1.0`
- `Content-Type: application/json` (when a body is present)
- `X-MSuite-Idempotency-Key`: 40-character SHA-1 hex delivery key, identical across every attempt of the same event
- `X-MSuite-Timestamp`: epoch milliseconds string (when `webhook_signing_secret` is set)
- `X-MSuite-Signature`: 64-character hex HMAC-SHA256 signature (when `webhook_signing_secret` is set)
- `X-MSuite-Test: true` (on `send_test_webhook` calls only)

User headers cannot use `Host`, `Content-Length`, `Transfer-Encoding`, `Connection`, `Upgrade`, `TE`, `Trailer`, or any `X-MSuite-*` header. Header values are stored as `Password` fields and never appear in the run log, Error Log, `get_automation`, `test_automation`, or `send_test_webhook`.

**Signature scheme:**
MSuite computes `hex(HMAC-SHA256(secret, timestamp + "." + raw_body))`. The signed string contains no method and no URL, so reverse proxies do not break verification.

Verified Python receiver check:

```python
import hashlib, hmac

def verify_signature(secret: str, timestamp: str, raw_body: bytes, signature: str) -> bool:
    source = f"{timestamp}.".encode("utf-8") + raw_body
    digest = hmac.new(secret.encode("utf-8"), source, hashlib.sha256).hexdigest()
    return hmac.compare_digest(digest.encode("utf-8"), signature.encode("utf-8"))
```

Verified Node.js receiver check:

```javascript
const crypto = require("crypto");

function verifySignature(secret, timestamp, rawBody, signature) {
  const digest = crypto
    .createHmac("sha256", secret)
    .update(Buffer.concat([Buffer.from(`${timestamp}.`, "utf8"), rawBody]))
    .digest("hex");
  const expected = Buffer.from(digest, "utf8");
  const received = Buffer.from(String(signature), "utf8");
  // timingSafeEqual throws when the lengths differ, so check the length first.
  return expected.length === received.length && crypto.timingSafeEqual(expected, received);
}
```

**Retry rules:**

| Outcome | Condition | Ledger state | Step behavior |
|---|---|---|---|
| Sent | HTTP `2xx` | `Sent` | Step succeeds (`step_sent`). |
| Safe retry | Connect, DNS, or TLS error before send, HTTP `429`, HTTP `503` | `Failed` | Raises `SendRetry` with delays `60`, `300`, `1800` seconds. |
| Ambiguous | Read timeout or reset after send, HTTP `>= 500` (other than `503`), response over `262144` bytes | `Unknown` (or `Failed` if `webhook_retry_ambiguous` is `1`) | Fails with `delivery unknown: <reason>` and never resends automatically unless `webhook_retry_ambiguous` is `1`. |
| Definitive failure | Other `4xx`, `3xx`, invalid URL, or invalid input | `Failed` | Fails (`step_error`) and never retries. |

**No-duplicate guarantee (delivery ledger):**
Each step execution builds a `delivery_key` from `sha1(automation | step_id | reference_doctype | reference_name | event_version | discriminator | value)` separated by `\x1f`. Before sending, `webhook_ledger.claim` inserts an `Automation Webhook Delivery` row in state `Sending` and commits.
- `Sent`: returns `skipped: duplicate` without calling the URL.
- `Sending` newer than `300` seconds (`WEBHOOK_SENDING_STALE_SECONDS`): returns `skipped: in flight`.
- `Sending` older than `300` seconds: flips to `Unknown` and returns `skipped: delivery unknown`.
- `Unknown`: returns `skipped: delivery unknown` automatically. Calling `retry_run` re-claims an `Unknown` row once.
- `Failed`: re-claims atomically and increments `attempts`.
- `retry_run` never resends a `Sent` delivery.

**Security and SSRF protection:**
Outbound requests allow public `https://` URLs on port `443` only. `localhost`, loopback, link-local, cloud metadata hosts (`169.254.169.254`, `metadata.google.internal`, `fd00:ec2::254`), private IPv4/IPv6 ranges, and DNS results pointing to them are blocked. Redirects are never followed.

**Test request and dry run:**
- `send_test_webhook(doc, step_id, docname=None, body_override=None)` sends one live request with `X-MSuite-Test: true` using the same SSRF guard and signer. It writes no ledger row, creates no run, and ignores the monthly run gate. Masked secrets (`********`) resolve from the saved automation.
- `test_automation(doc, docname, trigger_id)` previews the rendered `method`, `url`, `header_names`, `query`, `body`, and URL safety verdict without sending HTTP or writing logs.

**Response and payload variables (v2):**
`Automation Webhook Mapping` rows on a `Webhook` trigger or a `Send Webhook` step extract values from JSON using dotted paths (`json_path`, for example `data.risk_score` or `items.0.id`) into `variable_name` (`^[A-Za-z_][A-Za-z0-9_]{0,63}$`). Missing paths use `fallback_value` or `""`. Lists and objects serialize as JSON. Values truncate to `1000` characters (`WEBHOOK_MAX_VAR_CHARS`).
- Use `$var.<name>` in `If/Else` rules, `Switch` fields, and whole-value `Update Field` mappings.
- Use `{{ vars.<name> }}` in step templates.
- Limitations: outbound mappings run only on `2xx` responses with a JSON `Content-Type`. A `Send Webhook` step skipped as `duplicate`, `in flight`, or `delivery unknown` makes no request and sets no variables. Variable values are treated as data, never as templates.

**Inbound `Webhook` trigger:**
- URL format: `POST https://<site>/api/method/msuite_automation.msuite_automation.api.webhooks.receive?hook=<webhook_hook_id>`. The `hook` parameter must be in the URL query string.
- Auth modes (`webhook_auth`): `MSuite signature` (default, `X-MSuite-Timestamp` within `300000` ms skew and `X-MSuite-Signature`) or `Bearer token` (`Authorization: Bearer <secret>`).
- Secret handling: `save_automation` returns `webhook_secrets` once when a new secret is generated. `get_automation` returns `********`. `rotate_webhook_secret` generates a new secret and invalidates the old one at once.
- Signed `curl` example with `openssl`:

```bash
TS=$(date +%s000)
BODY='{"event":"invoice.paid","id":"INV-1"}'
SIG=$(printf '%s.%s' "$TS" "$BODY" | openssl dgst -sha256 -hmac '<SECRET>' | awk '{print $NF}')
curl -X POST 'https://<site>/api/method/msuite_automation.msuite_automation.api.webhooks.receive?hook=<HOOK_ID>' \
  -H 'Content-Type: application/json' \
  -H "X-MSuite-Timestamp: $TS" \
  -H "X-MSuite-Signature: $SIG" \
  -d "$BODY"
```

- Success response: HTTP `202` with body `{"message": {"events": ["AWE-..."]}}`.
- Error status codes: `400` (invalid UTF-8, invalid JSON, `[]`, `null`, scalar, non-object array item, or over `100` items), `401` (missing or invalid auth), `404` (missing, unknown, or disabled hook), `413` (body over `1048576` bytes), `429` (rate limit exceeded), `503` (hash-dedupe lock timeout). Operators should also cap request size at the reverse proxy (for example nginx `client_max_body_size`) because Frappe reads the full request body before the receiver runs.
- Deduplication: single-object requests check `X-MSuite-Delivery-Id`, then `webhook_dedupe_path` (arrays skip the header and check `webhook_dedupe_path`), truncated to `140` characters and unique per `(hook_id, delivery_id)`. Requests without an explicit ID deduplicate by SHA-256 of the serialized item within `600` seconds (`WEBHOOK_INBOUND_DEDUPE_WINDOW_SECONDS`).
- Rate limits (configurable in `site_config.json`): `msuite_webhook_inbound_rate_per_ip` (default `120` per minute) and `msuite_webhook_inbound_rate_per_hook` (default `600` per minute).
- Helpers: `get_inbound_webhook_info(name, trigger_id)` returns the URL, auth mode, last `20` events, and a `curl` command. `simulate_inbound(name, trigger_id, payload)` runs a dry run without creating an event or run.

**Backend-only install:**
Every webhook feature works through Frappe Desk or `save_automation` without `msuite_frontend`. None of the webhook backend modules import `msuite_frontend`.

Example `Social Mention` automation JSON for `save_automation`:

```json
{
  "title": "Forward Social Mentions",
  "disabled": 0,
  "send_frequency": "Every time",
  "triggers": [
    {
      "trigger_id": "t1",
      "trigger_type": "Document Event",
      "reference_doctype": "Social Mention",
      "doc_event": "After Insert"
    }
  ],
  "steps": [
    {
      "step_id": "s1",
      "step_type": "Send Webhook",
      "webhook_method": "POST",
      "webhook_url": "https://hooks.example.com/mentions",
      "webhook_body_mode": "Record snapshot",
      "webhook_timeout": 10,
      "webhook_signing_secret": "replace-with-secret"
    }
  ],
  "edges": [
    {"source_id": "t1", "source_handle": "", "target_id": "s1"}
  ]
}
```

#### Forward messages, status and notices to a URL

A client sends messages, delivery status and notices to a URL of their own with a `Send Webhook` step. There is no site-wide callback setting: every automation has its own URL and signing secret. This replaces the former `Unified Send Settings` callbacks.

| What to forward | Trigger | Notes |
|---|---|---|
| Every incoming message | `Document Event`, `Channel Message`, `After Insert` | Fires for `Inbound` rows only. WhatsApp, SMS, Email and social rows all match; add an *Only if* rule on `channel_type` or `inbox` to narrow it. |
| Every delivery status change | `Field Change`, `Channel Message`, field `status`, empty `to_value` | Fires once per new status value (`sent`, `delivered`, `read`, `failed`). Add an *Only if* rule `reference_doctype = Outbound Send Request` to follow only messages sent through the unified send API. A late `delivered` after `read` does not change the stored status, so it starts nothing. |
| A customer's WhatsApp ID changed | `Document Event`, `Channel Notice`, `After Insert` | One row per notice, with `kind`, `inbox`, `previous_whatsapp_id`, `whatsapp_id`, `phone`, `notice_timestamp`. |

Example for the status feed. `webhook_body` uses the same field names the old callback sent:

```json
{
  "title": "Forward message status",
  "disabled": 0,
  "send_frequency": "Every time",
  "triggers": [
    {"trigger_id": "t1", "trigger_type": "Field Change", "reference_doctype": "Channel Message", "field": "status"}
  ],
  "steps": [
    {
      "step_id": "s1",
      "step_type": "Send Webhook",
      "webhook_method": "POST",
      "webhook_url": "https://hooks.example.com/message-status",
      "webhook_body_mode": "Custom JSON",
      "webhook_body": "{\"event\": \"status\", \"message\": \"{{ doc.name }}\", \"wamid\": \"{{ doc.platform_message_id }}\", \"status\": \"{{ doc.status }}\", \"error\": \"{{ doc.status_error }}\"}",
      "webhook_signing_secret": "replace-with-secret"
    }
  ],
  "edges": [{"source_id": "t1", "source_handle": "", "target_id": "s1"}]
}
```

For an incoming message use trigger `{"trigger_type": "Document Event", "reference_doctype": "Channel Message", "doc_event": "After Insert"}` and a body with `doc.name`, `doc.channel_type`, `doc.inbox`, `doc.text_content`, `doc.sender_phone`, `doc.sender_name` and `doc.platform_message_id`. With `Record snapshot` the whole row is sent, except `platform_payload` and `bot_meta`, which hold raw provider data and are never in the default snapshot. `Custom JSON` can read any field the automation owner may read.

**Rules the backend enforces (also without the frontend):**
- Rows imported by a history sync (`suppress_side_effects`) never start an automation.
- Our own sends never start an *After Insert* automation: outbound rows are ignored on insert. Status updates of outbound rows are allowed.
- An automation with a `Channel Message` status trigger (a `Field Change` trigger, or a `Document Event` other than `After Insert`) may not contain a send step (`Send WhatsApp`, `Send SMS`, `Send Email`, IG reply or consent card). `save_automation` and the DocType both refuse it, because a send would create more statuses and loop. An incoming-message automation may send, for example an auto-reply.
- One delivery per message and per status value: a redelivered Meta webhook does not send again (`Automation Webhook Delivery` ledger).
- The automation owner must be able to read `Channel Message` or `Channel Notice`; otherwise the run is `Skipped` (`owner_cannot_read_target`).

**Differences from the former callbacks (breaking):**

| Former callback | Automation webhook |
|---|---|
| One global URL and secret | One URL and secret per automation |
| `X-Frappe-Webhook-Signature`, base64 HMAC of the body | `X-MSuite-Signature`, hex HMAC of `<X-MSuite-Timestamp>.<body>` |
| Fixed payload | `Record snapshot` or `Custom JSON` |
| Any non-2xx retried up to 8 times | Retries only for connect errors, `429` and `503` (60 s, 300 s, 1800 s). Other `5xx` and timeouts are *ambiguous* and are not resent unless `webhook_retry_ambiguous` is on |
| Needed only `msuite_inbox` | Needs `msuite_automation` (which requires `msuite_inbox`). Without it, Frappe's own `Webhook` DocType on `Channel Message` still works |

### Broadcast Integration

`msuite_automation` integrates with unified Broadcasts and Recipient Lists for workflow step execution.

#### Configuration Flag

- Key: `msuite_broadcast_enabled` in `site_config.json`. The default is off.
- The flag affects only the WhatsApp lead-status automation in `msuite_automation/engine/channels.py`.
  - Flag off: the automation uses the legacy `WhatsApp Recipient List` and `Bulk WhatsApp Message` code. Nothing changes.
  - Flag on: the automation uses `Recipient List`, `Recipient Contact` and `Broadcast`.

#### Flagged Lead-Status Automation Path

When the flag is on, the automation for a lead depends on the schedule type of the bulk step:

- **Immediate**: The automation skips the lead if the number is invalid or opted out of WhatsApp. Otherwise it creates a `Broadcast` with `recipient_source` set to `Individual` and one WhatsApp `Broadcast Channel` row (`is_lead_automation_broadcast` set). It launches the `Broadcast` with `msuite_campaigns.broadcast.hub.launch`, which sends the message to that one lead.
- **Scheduled Time** and **Delay Buffer**: The automation adds the number (E.164 format) to the `Recipient List` of the rule. It does not add the same number twice. It finds the open `Broadcast` of the rule (status `Draft` or `Scheduled`) or creates one, and updates the recipient count. The `Broadcast` is sent later by the central broadcast scheduler.
- **Target broadcast**: If the rule names a `target_broadcast` that is no longer open, the automation skips the lead and returns `{"status": "skipped", "reason": "target_broadcast_not_open"}`.

There is no Email or SMS path in this automation.

#### Automation Step Link Repointing

`Automation Step` records link `target_bulk_message` to `Broadcast` and `recipient_list` to `Recipient List`.

The patch `msuite_automation.patches.repoint_automation_step_links`:
- Repoints `target_bulk_message` legacy links (e.g. `Bulk WhatsApp Message`) to unified `Broadcast` records via `msuite_campaigns.broadcast.legacy.resolve`.
- Repoints `recipient_list` legacy links (e.g. `WhatsApp Recipient List`) to unified `Recipient List` records via `msuite_campaigns.broadcast.legacy.resolve`.
- Unresolved legacy names are safely recorded in `unresolved` without blanking existing fields.
- **Manual Cutover Execution**: Not auto-registered in `patches.txt` so `bench migrate` will not repoint live data before frontend cutover while the legacy flag-off automation path still needs old names. Run manually in the cutover runbook with dry run as default (`dry_run=True`):
  ```bash
  bench --site <site> execute msuite_automation.patches.repoint_automation_step_links.execute --kwargs "{'dry_run': False}"
  ```

#### Tests

```bash
bench --site lemnia.localhost run-tests --app msuite_automation --module msuite_automation.msuite_automation.tests.test_broadcast_path
```

### Installation

You can install this app using the [bench](https://github.com/frappe/bench) CLI:

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app $URL_OF_THIS_REPO --branch dev
bench install-app msuite_automation
```

### Contributing

This app uses `pre-commit` for code formatting and linting. Please [install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
cd apps/msuite_automation
pre-commit install
```

Pre-commit is configured to use the following tools for checking and formatting your code:

- ruff
- eslint
- prettier
- pyupgrade

### License

mit


## Correctness & Data Integrity Updates (Phase 3 Round 1)

- **Outbox claim & idempotent run creation (M8):** `Automation Event Outbox` now tracks `status` (`Pending` / `Processing`) and `claimed_at`, and `Messaging Automation Run` stores `idempotency_key` (the outbox name). Outbox rows are deleted only after run execution; `redeliver_outbox` re-queues `Processing` rows whose `claimed_at` exceeds `msuite_outbox_claim_timeout_minutes` (default `10`).
- **Scheduled trigger filter pushdown (M43):** Non-script `Schedule` triggers convert supported trigger filters into `base_filters` during candidate selection so non-matching prefixes do not exhaust `SCHEDULE_CEILING`.
- **Manual retry step skipping & cap (M44):** `retry_run` skips every step whose prior outcome was `sent` and enforces a per-run retry cap via `msuite_automation_max_manual_retries` (default `3`), throwing a validation error once reached.

## Bounds & Throttles (Phase 3 Round 2)

- **Bounded `get_automations` listing & rate limit (M45):** `get_automations` defaults `page_length` to `50` (invalid/non-positive values fall back to `50`, values above `api_list_max_page_length` default `200` are clamped), computes `total_count` via `count_rows`, and is rate-limited per user via `api_list_rate_limit_per_minute` (default `60`).
