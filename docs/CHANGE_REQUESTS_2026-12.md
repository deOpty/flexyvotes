# Change requests, December 2026

This document answers the nine change requests: what was wrong, what changed, where to find each
feature, and who can use it. It also lists the decisions made with the product owner, the
deployment steps and the tests.

| # | Request | Status | Where |
|---|---|---|---|
| 1 | Email *or* phone when paying for votes | Done | Vote payment form (`/e/<event>/pay/<contestant>/`) |
| 2 | Scanner must not check people in automatically; public ticket check page | Done | Public: **Tickets → Check a ticket** (`/verify-ticket/`). Console: election → **Tickets → Scan & check in** |
| 3 | Buying N tickets gives N separate tickets | Done | After payment, ticket email, `/e-ticket/<code>/` |
| 4 | Contestant export and flyers (PNG, ZIP grouped by category) | Done | Election → **Flyers & export** tab |
| 5 | Admins assign elections to existing organizers | Done | Election → **Team** tab; **Platform → Organizer approvals** |
| 6 | Admins set and edit fraud settings | Done | **Platform → Fraud settings** (`/console/fraud/settings/`) |
| 7 | Bulk-added contestants could not be edited | Fixed | Election → **Categories & contestants → Edit** |
| 8 | Nominee codes must not change once voting starts | Fixed | Contestant edit form, and enforced on save |
| 9 | Ticket sales and ticket revenue screens | Done | Election → **Tickets → Sales & revenue**; **Money → Ticket sales**; dashboard tiles |

---

## 1. Paying for votes with an email or a phone number

**What was wrong.** The payment form showed the email and phone fields side by side and accepted
either one. Paystack requires an email address on every transaction. When only a phone number
was entered, the system sent Paystack a made-up address ending in `.invalid` (for example
`fv-ab12@payments.flexyvotes.invalid`). `.invalid` is a reserved domain that can never receive
mail, so Paystack refused the payment. Payments with an email address worked because the real
address was sent instead.

The two flows differed only in that address: with the test gateway, phone-only payments
completed end to end. Live Paystack was not called during testing.

**What changed.**

- The form now has two tabs, **Email** and **Phone**, under "Where should we send your
  receipt?". The voter fills in only the tab they chose. Only that field is required and
  validated, and anything left in the other field is ignored. Errors say which tab to use, for
  example "Enter your phone number, or choose the Email tab."
- When a voter pays with a phone number, Paystack receives an address on your own domain built
  from the phone digits, for example `233241234567@flexyvotes.com`. The domain comes from
  `SITE_URL` (without `www.`). If `SITE_URL` is an IP address or `localhost`, `flexyvotes.com` is
  used. To pick a different domain, set `PAYSTACK_PLACEHOLDER_EMAIL_DOMAIN` in `.env`. This
  address is only sent to Paystack and is never stored as the voter's email.
- Phone-only voters get their payment confirmation by SMS, if SMS is configured.
- USSD vote and ticket payments use the same kind of address.

---

## 2. Ticket checks no longer check people in

**What was wrong.** The organizer's scanner checked a person in the moment their QR code was
read. Any scan, even by mistake, used up the ticket. Ticket holders had no page where they could
check their own ticket without using it.

**What changed.**

- **Public ticket check page** (`/verify-ticket/`). It is linked from the Tickets page and from
  every ticket. Anyone can scan a ticket's QR code with the camera or type the code. The page
  shows whether the ticket is genuine and paid, the event, the attendee's name, the ticket type
  (for example "ticket 2 of 4") and whether it has already been used. It never checks anyone in.
  Each ticket's QR code holds the address of this page, so an ordinary phone camera opens it too.
- **Staff scanner** (election → **Tickets → Scan & check in**). Scanning, or typing a ticket code
  or order reference, only shows the ticket. Staff then press **Check in [name]**:
  - A ticket that has already been used shows **"Already checked in. Do not admit again."**, with
    the time and the staff member who checked it in.
  - An order reference (including the QR on tickets sold before this change) lists every ticket
    in the order. Each has its own **Check in** button, and there is a **Check in all N
    remaining** button.
  - Tickets for another event, and unpaid tickets, are refused with a red **Do not admit**
    message.
- **Guest list** (election → **Tickets**). It now has one row per ticket, with a **Check in**
  button on each row and a search box (name, email, code or order). Ticket managers can
  **Undo check-in** if someone was checked in by mistake.
- Check-ins and undos are written to the audit log, with who did it and when.
- The JSON scan endpoint (`/event/<id>/process-scan/`) now only looks a ticket up. It returns
  `valid` or `used` and never checks anyone in. Check-in is always a separate action.

**Who can do what.** Decided with the product owner: organizers can scan and check in for their
own events, and ticket types and prices stay with administrators.

| Role | Scan & check in | Undo check-in | Ticket types & prices | Sales & revenue | Guest list CSV |
|---|---|---|---|---|---|
| Platform admin, Organization admin, Election administrator | ✓ | ✓ | ✓ | ✓ | ✓ |
| Organizer (own events, or events assigned to them) | ✓ | | | ✓ | ✓ |
| Election officer | ✓ | | | | |
| Election auditor, Finance officer | | | | ✓ | ✓ |

Two new permissions provide this: `ticket.checkin` ("Scan tickets and check attendees in") and
`ticket.sales` ("View ticket sales and ticket revenue"). `ticket.manage` now covers ticket types,
prices and undoing check-ins.

---

## 3. N tickets bought, N separate tickets

**What was wrong.** A purchase of 4 tickets produced one ticket and one QR code marked
"Quantity: 4". The whole group used that one code, so the tickets could not be sent to four
different people, and the first scan admitted everyone.

**What changed.**

- Each paid purchase now issues **one ticket per person**. Each ticket has its own code (for
  example `TK-7KQ2M9XH4PRA`), its own QR code, and its own check-in and tie-breaker vote.
  Buying 4 tickets gives 4 tickets, numbered "Ticket 1 of 4" to "Ticket 4 of 4".
- **Attendee names.** At checkout the buyer can type a name for each ticket (one field per
  ticket). A name left blank uses the buyer's name. USSD purchases use the name entered on the
  USSD menu for every ticket.
- **Sending tickets to people:**
  - After payment, the buyer is emailed **all** their tickets, each attached as a PNG image.
    USSD buyers have no email address, so they open their tickets from **Tickets → Retrieve**
    with their phone number.
  - The payment success page shows one card per ticket, each with its QR code and buttons for
    **Download PNG**, **Open ticket page**, **Copy link**, and **Email this ticket to…** (one
    ticket to one recipient).
  - Each ticket has its own page (`/e-ticket/<code>/`), the link a buyer forwards. The holder can
    download the PNG there, check that it is valid, or email it on.
  - To prevent abuse, a ticket can be emailed at most 5 times an hour, and at most 10 ticket
    emails can be sent per minute from one IP address.
- **Retrieve** accepts an order reference (shows every ticket in the order), a single ticket
  code (opens just that ticket), or, for USSD buyers, the phone number used to pay.
- **Tie-breaker votes.** Each ticket code gives one free vote. Entering the order reference
  casts the votes of all tickets in the order that have not voted yet, which is the same total
  as before.
- The PNG ticket (1080 × 1500) uses the event's theme colours and logo. It shows the event name
  and date, the attendee, the ticket type, "Ticket x of n", the price, the QR code, the code and
  the order reference.

**Tickets sold before this change.** Database migration `0040` splits every paid order into one
ticket per seat and gives each its own code. A group that was already checked in, or had already
voted, stays checked in or voted on every seat, so nobody can get in or vote twice. The old QR
code (order reference) still works at the door: the scanner lists the order's tickets.

---

## 4. Contestant export and flyers

A new **Flyers & export** tab is shown on every election to anyone who can view it.

**Contestant export (CSV and Excel).** It has these columns: Category, Name, Nominee code,
Status, Affiliation, and Voting link (the contestant's own voting page).

- Two more columns, **Votes** and **Tie-breaker votes**, appear only on paid events and only for
  users allowed to see votes, as agreed with the product owner. Failed and reversed payments are
  not counted.
- Institutional (secret-ballot) elections never show vote counts in this export.
- Cells are protected against spreadsheet formula injection, and Excel cells are stored as text.

**Flyers (PNG, 1080 × 1350, social-media portrait).** Each flyer has:

- the event's theme colours (primary and accent), its background image (tinted) and its logo;
- the contestant's photo, or their initials when there is no photo;
- the contestant's name, category and nominee code;
- a **How to vote** panel:
  - a QR code and the link to the contestant's voting page;
  - the price per vote;
  - the voting dates;
  - when a USSD dial code is set, "Dial *920*123#, choose 1 (Vote) and enter CODE";
- a **Sponsored by** band with up to 6 sponsor logos.

On institutional elections the flyer leaves out the nominee code and price and says "Sign in at
… with your voter credentials", with a QR code to the ballot sign-in.

**Downloads:**

- One contestant: **PNG**, or **Preview** in the browser.
- Everyone: **Download all flyers (ZIP)**. The ZIP has one folder per category (contestants
  without a category go in `Uncategorized/`). Files are named `Name-CODE.png`.
- One category: the **ZIP** button next to that category.
- Withdrawn and disqualified contestants are left out of flyers but kept in the export. One ZIP
  holds at most 400 flyers; download larger events one category at a time.

**Branding** (needs permission to edit the election; changes are audited):

- **Event logo** (upload or remove).
- **USSD dial code** for this event. When blank, the platform code from `USSD_DIAL_CODE` in
  `.env` is used. When both are blank, flyers show only the web link (option agreed with the
  product owner).
- **Sponsors:** name and logo, up to 6, which can be removed.
- Colours and background image still come from the event theme on the **Details** tab.

---

## 5. Assigning elections to existing organizers

**What changed.** Platform admins can now assign any **approved organizer** to help run a
specific election. They do this from either of two places:

- election → **Team** tab (shown to platform admins only). It lists the main organizer and
  everyone assigned, with **Remove** buttons and an **Assign** form;
- **Platform → Organizer approvals**. Under each approved organizer it lists their assigned
  elections, with an **Assign to an election** form.

The admin picks the **role** for each assignment (decision agreed with the product owner). The
choices are Organizer, Election Administrator, Election Officer, Election Reviewer, Election
Auditor, Candidate Manager, Finance Officer, Support Agent, Fraud Analyst and Results Officer.
Super admin, organization admin and voter cannot be assigned this way.

- An assignment applies to **that one election only** and gives exactly that role's permissions
  there.
- It can be removed at any time, which revokes access immediately.
- Assigning and removing are audited (`EVENT_ASSIGNMENT_GRANTED` and `EVENT_ASSIGNMENT_REVOKED`).
  The organizer is notified in the app and by email.
- Unapproved accounts, duplicate assignments and unknown roles are refused with a message. Only
  platform admins can assign.

---

## 6. Fraud settings in the admin console

**What changed.** A new **Platform → Fraud settings** page (`/console/fraud/settings/`), also
linked from **Fraud monitoring**. Only platform admins can open it. Admins can set:

- **Decision thresholds** (risk score 1–100, each higher than the one before):
  - **Monitor:** recorded for fraud analysts.
  - **Challenge:** extra verification (CAPTCHA, or a one-time code) before continuing. Staff
    sign-in uses the same Challenge threshold.
  - **Hold:** the money is accepted, but the votes are not credited until a person reviews it.
- **Flag proxies and VPNs** (on or off).
- **Signal weights.** There are 21 signals, such as IP velocity, blocklisted email or reused
  card. Each weight is 0–100 and **0 switches that signal off**.
- **Velocity limits.** There are 14, such as payments per IP per hour, failed payments per card,
  accounts per device, the "high amount" level and anomaly-scan levels.

The saved values apply to new payments within seconds. **Reset to defaults** returns to the
values in `.env` (`FRAUD_MONITOR_THRESHOLD`, `FRAUD_CHALLENGE_THRESHOLD`, `FRAUD_HOLD_THRESHOLD`,
`FRAUD_FLAG_PROXIES`) and the built-in weights and limits, which are the values used before this
change.

- Every save and reset is audited (`FRAUD_SETTINGS_UPDATED` with what changed, and
  `FRAUD_SETTINGS_RESET`).
- Invalid input is refused with a message and nothing is saved.
- The Fraud monitoring page shows the live thresholds.
- The Django admin view of these settings is read-only, so all changes go through the audited
  page.

---

## 7. Bulk-added contestants could not be edited

**Root cause.** Saving a contestant writes an audit record of its old and new values. That code
read the photo's web address (`.url`). Django raises an error when an empty image field's
address is read. Contestants added in bulk never have a photo, so saving any of them failed with
a server error.

The same bug hit any contestant without a photo, events without an image, and candidate portal
profile edits.

**Fix.** The audit snapshot now records an image field by its stored file name, or as empty,
without reading its address (`core/audit.py`). Admins, organizers and institutional staff can
edit bulk-added contestants. Tests cover each of them, plus events without images.

---

## 8. Nominee codes are locked once voting starts

**What was wrong.** A contestant's nominee code could be changed at any time, even during
voting. Voters (including on USSD) vote by typing that code, so votes using the old code failed
or went nowhere. Also, saving the edit form with the code field empty created a new code.

**What changed.**

- Before voting starts, the code can still be edited. The form says "Can be changed until voting
  starts; locked after that."
- **Once voting has started the code is locked.** Voting counts as started when any of these is
  true:
  - the election has ever been opened;
  - its status is Open, Paused, Closed, Tallying, Certified, Published or Archived;
  - it is Scheduled and the start time has passed.
- While locked, the field is read-only with the note "Locked: voting has started and voters are
  already using this code."
- The lock also holds after voting closes and when voting is restarted.
- It is enforced in three places: the edit form, the server-side form handling, and the database
  model itself (`Candidate.save`). No other code path can change a locked code.
- Leaving the field empty keeps the existing code instead of generating a new one.
- Contestants added during voting still receive a new code.

---

## 9. Ticket sales and ticket revenue

**What changed.**

- **Per election:** election → **Tickets → Sales & revenue**.
  - Totals: tickets sold, paid orders, gross revenue, platform fee (the event's fee percentage),
    organizer payout, and tickets checked in.
  - Tables by ticket type (price, sold, remaining, awaiting payment, checked in, revenue), by day,
    and by channel (Web or USSD).
  - The latest paid orders, a date filter, and the number of failed or abandoned orders, which
    are not counted.
- **All events:** **Money → Ticket sales** (`/console/tickets/`).
  - The same totals across every event the user can see, and one row per event (orders, tickets
    sold, checked in, gross, fee, payout) linking to its detail page.
  - Filters by event and date range.
  - Events in different currencies are totalled per event only.
- **Dashboard:** **Tickets sold (30 days)** and **Ticket revenue (30 days)** tiles, linking to
  the sales page.
- Who sees these screens is shown in the table in section 2. Organizers see only their own and
  assigned events.

**How revenue is counted.** Each order now stores the amount actually paid when it was bought,
so changing a ticket's price later does not change past revenue. Orders from before this change
had no stored amount; migration `0040` fills it in as *current price × quantity*. If a ticket's
price was changed after some of those older sales, their revenue reflects the new price. The
platform fee uses the event's **platform fee percentage** (20% by default), and payout is gross
minus fee.

---

## Deploying

1. **Migrations:** run `python manage.py migrate`.
   - `voting 0039`: per-seat tickets, stored order amount and attendee names.
   - `voting 0040`: splits existing paid orders into per-seat tickets and fills in amounts. It is
     safe to run twice.
   - `voting 0041`: event logo, USSD code, sponsors.
   - `fraud 0004`: fraud settings.

   The new permissions are added to the roles automatically after migrating.
2. **New `.env` settings** (both optional, both listed in `.env.example`):
   - `PAYSTACK_PLACEHOLDER_EMAIL_DOMAIN` is the domain for phone-only payers' Paystack email.
     Blank uses the `SITE_URL` domain.
   - `USSD_DIAL_CODE` is the platform USSD code printed on flyers, for example `*920*123#`. Blank
     shows the web link only, unless an event sets its own code.
3. **Background worker:** ticket emails are sent by the Celery task
   `voting.tasks.deliver_tickets` (default queue, retried up to 3 times). Without a broker,
   Celery runs tasks in place, as it does for the other tasks.
4. **Fonts (optional):** tickets and flyers render with Pillow's built-in font on the current
   Docker image, and the output was checked. Adding `fonts-dejavu-core` to the image's
   `apt-get install` line gives slightly crisper bold text. Nothing else is required.

## Tests

All tests pass: **401 tests, 6 skipped** (the skipped tests need PostgreSQL). Run them with
`python manage.py test` (SQLite). There are 112 new tests:

| Module | Tests | Item |
|---|---|---|
| `payments/tests/test_contact_tabs.py` | 14 | 1 |
| `voting/test_tickets.py` | 42 | 2, 3, 9 |
| `voting/test_flyers.py` | 16 | 4 |
| `core/tests/test_event_assignment.py` | 12 | 5 |
| `fraud/tests/test_settings.py` | 15 | 6 |
| `voting/test_candidates.py` | 13 | 7, 8 |

Existing tests updated for the new behaviour:

- The scanner test now expects a scan to be read-only and check-in to be a separate, one-time
  action.
- Organizer access tests now allow the guest list, but still refuse ticket types.

Two tests that already failed before this work now pass. They had depended on the developer's
own `.env` (support contact details and `VOTER_LOGIN_PER_IP_PER_MIN`); the values they check are
now pinned inside the tests. See [TESTING.md](TESTING.md) for what each module covers.
