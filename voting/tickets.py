"""Event tickets: one IssuedTicket per admission.

* issue_tickets(purchase)  - called once a purchase is paid (idempotent).
* lookup(text, event=None) - resolves a scanned QR / typed code to tickets.
* check_in / undo_check_in - staff only, always an explicit action.
* render_png(ticket)       - the downloadable / emailed ticket image.
* sales_summary(...)       - numbers for the ticket sales screens.
"""
import logging
import re
import secrets
from dataclasses import dataclass, field
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Sum
from django.db.models.functions import Coalesce
from django.db.models.functions import TruncDate
from django.urls import reverse
from django.utils import timezone

from core import audit

from . import imaging
from .models import IssuedTicket, TicketPurchase

logger = logging.getLogger(__name__)

CODE_ALPHABET = ''.join(c for c in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ23456789' if c not in 'OIL')
CODE_LENGTH = 12
PAID = 'Success'
MAX_ATTENDEE_NAME = 150
# Order references are TK- + 10 characters, ticket codes TK- + 12.
CODE_RE = re.compile(r'TK-[A-Z0-9]{6,20}')


def new_code():
    return 'TK-' + ''.join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def clean_attendee_names(values, quantity):
    """Up to ``quantity`` trimmed names, blanks kept so index = seat - 1."""
    names = [' '.join(str(v or '').split())[:MAX_ATTENDEE_NAME] for v in (values or [])][:quantity]
    while names and not names[-1]:
        names.pop()
    return names


def attendee_for(purchase, seat):
    names = purchase.attendee_names or []
    name = names[seat - 1] if 0 < seat <= len(names) else ''
    return (name or purchase.buyer_name or '').strip()[:MAX_ATTENDEE_NAME]


def issue_tickets(purchase):
    """Create the missing IssuedTicket rows for a paid purchase. Safe to call
    again (webhook + callback, retries): existing seats are kept."""
    if purchase is None or purchase.status != PAID:
        return []
    with transaction.atomic():
        locked = TicketPurchase.objects.select_for_update().get(pk=purchase.pk)
        have = set(IssuedTicket.objects.filter(purchase=locked).values_list('seat', flat=True))
        for seat in range(1, locked.quantity + 1):
            if seat in have:
                continue
            for _attempt in range(5):
                try:
                    with transaction.atomic():
                        IssuedTicket.objects.create(
                            purchase=locked, ticket_id=locked.ticket_id, event_id=locked.event_id, seat=seat,
                            code=new_code(), attendee_name=attendee_for(locked, seat),
                            # A legacy purchase already used at the door stays used.
                            is_checked_in=locked.is_checked_in, checked_in_at=locked.checked_in_at,
                            has_voted=locked.has_voted)
                    break
                except IntegrityError:  # code collision (astronomically rare) - draw again
                    continue
    return list(IssuedTicket.objects.filter(purchase=purchase).select_related('ticket', 'event'))


def tickets_for(purchase):
    """Issued tickets of a purchase, issuing them first if a paid purchase
    predates per-seat tickets."""
    if purchase.status != PAID:
        return []
    tickets = list(purchase.issued.select_related('ticket', 'event').order_by('seat'))
    if len(tickets) < purchase.quantity:
        tickets = issue_tickets(purchase)
    return tickets


# ---------------------------------------------------------------------------
# Lookup
# ---------------------------------------------------------------------------
def extract_code(text):
    """The code inside whatever was scanned or typed: a verify URL
    (?code=TK-...), the legacy QR text (REF: TK-...), or the code itself."""
    text = str(text or '')[:2000].strip()
    if not text:
        return ''
    if text.lower().startswith(('http://', 'https://')):
        query = parse_qs(urlparse(text).query)
        candidate = (query.get('code') or query.get('reference') or [''])[0]
        if candidate:
            return candidate.strip().upper()[:40]
        path_match = CODE_RE.search(urlparse(text).path.upper())
        return path_match.group(0) if path_match else ''
    for line in text.splitlines():
        if line.strip().upper().startswith('REF:'):
            return line.split(':', 1)[1].strip().upper()[:40]
    match = CODE_RE.search(text.upper())
    return match.group(0) if match else text.upper()[:40]


@dataclass
class Lookup:
    code: str = ''
    ticket: IssuedTicket | None = None       # a single admission was scanned
    purchase: TicketPurchase | None = None   # the order (single ticket's order, or an order reference)
    tickets: list = field(default_factory=list)
    error: str = ''

    @property
    def found(self):
        return self.purchase is not None and not self.error

    @property
    def is_order(self):
        return self.ticket is None and self.purchase is not None

    @property
    def remaining(self):
        return [t for t in self.tickets if not t.is_checked_in]


def lookup(text, event=None):
    """Resolve a scan. Never changes anything except issuing missing seats
    for a paid legacy order."""
    code = extract_code(text)
    result = Lookup(code=code)
    if not code:
        result.error = 'No ticket code found. Scan the QR code on the ticket or type the code printed under it.'
        return result
    issued = IssuedTicket.objects.select_related('purchase', 'ticket', 'event').filter(code=code).first()
    if issued is not None:
        result.ticket, result.purchase = issued, issued.purchase
        result.tickets = [issued]
    else:
        purchase = TicketPurchase.objects.select_related('ticket', 'event').filter(paystack_reference=code).first()
        if purchase is None:
            result.error = 'No ticket matches that code.'
            return result
        result.purchase = purchase
        result.tickets = tickets_for(purchase)
    if event is not None and result.purchase.event_id != event.pk:
        result.error = f'This ticket is for a different event ({result.purchase.event.title}).'
        return result
    if result.purchase.status != PAID:
        result.error = 'This ticket has not been paid for (payment pending or failed). Do not admit.'
    return result


# ---------------------------------------------------------------------------
# Check-in (staff action, never automatic)
# ---------------------------------------------------------------------------
class CheckInError(Exception):
    pass


def sync_purchase_flags(purchase_id):
    issued = IssuedTicket.objects.filter(purchase_id=purchase_id)
    total = issued.count()
    checked = issued.filter(is_checked_in=True)
    all_in = total > 0 and checked.count() == total
    last = checked.order_by('-checked_in_at').values_list('checked_in_at', flat=True).first()
    TicketPurchase.objects.filter(pk=purchase_id).update(is_checked_in=all_in, checked_in_at=last if all_in else None,
                                                         has_voted=total > 0 and not issued.filter(has_voted=False).exists())


def check_in(event, codes, user, request=None):
    """Check in the given ticket codes for ``event``. Returns the tickets
    checked in now. Raises CheckInError if none could be checked in."""
    codes = [c for c in dict.fromkeys(str(c).strip().upper() for c in codes) if c][:60]
    if not codes:
        raise CheckInError('No ticket selected.')
    now = timezone.now()
    done, already = [], []
    with transaction.atomic():
        rows = list(IssuedTicket.objects.select_for_update().select_related('purchase', 'ticket')
                    .filter(code__in=codes, event=event))
        if not rows:
            raise CheckInError('Ticket not found for this event.')
        for issued in rows:
            if issued.purchase.status != PAID:
                raise CheckInError(f'Ticket {issued.code} is not paid. Do not admit.')
        for issued in rows:
            if issued.is_checked_in:
                already.append(issued)
                continue
            issued.is_checked_in, issued.checked_in_at, issued.checked_in_by = True, now, user
            issued.save(update_fields=['is_checked_in', 'checked_in_at', 'checked_in_by'])
            done.append(issued)
        for purchase_id in {t.purchase_id for t in rows}:
            sync_purchase_flags(purchase_id)
    if not done:
        first = already[0]
        when = timezone.localtime(first.checked_in_at).strftime('%d %b %Y, %I:%M %p') if first.checked_in_at else 'earlier'
        raise CheckInError(f'Already checked in ({when}). Do not admit again.')
    for issued in done:
        audit.record('TICKET_CHECKED_IN', request=request, event=event, target=issued,
                     summary=f'Ticket {issued.code} ({issued.ticket.name}, {issued.seat}/{issued.purchase.quantity}) checked in')
    return done


def undo_check_in(event, code, user, request=None):
    with transaction.atomic():
        issued = IssuedTicket.objects.select_for_update().filter(code=str(code).strip().upper(), event=event).first()
        if issued is None:
            raise CheckInError('Ticket not found for this event.')
        if not issued.is_checked_in:
            raise CheckInError('This ticket is not checked in.')
        issued.is_checked_in, issued.checked_in_at, issued.checked_in_by = False, None, None
        issued.save(update_fields=['is_checked_in', 'checked_in_at', 'checked_in_by'])
        sync_purchase_flags(issued.purchase_id)
    audit.record('TICKET_CHECK_IN_UNDONE', request=request, event=event, target=issued,
                 summary=f'Check-in of ticket {issued.code} undone')
    return issued


# ---------------------------------------------------------------------------
# Links and images
# ---------------------------------------------------------------------------
def base_url(request=None):
    from core.utils import public_base_url

    return public_base_url(request).rstrip('/')


def verify_url(code, request=None):
    return f"{base_url(request)}{reverse('verify_ticket')}?code={code}"


def ticket_url(code, request=None):
    return f"{base_url(request)}{reverse('e_ticket', args=[code])}"


def _money(event, amount):
    return f'{event.currency} {Decimal(amount or 0):,.2f}'


def render_png(issued, request=None):
    """A 1080x1500 ticket: event theme colours, event details, attendee,
    ticket type, seat x of n, a QR of the public verify link, and the code."""
    event, purchase = issued.event, issued.purchase
    primary = imaging.hex_rgb(event.primary_color)
    accent = imaging.hex_rgb(event.accent_color, default=(255, 215, 0))
    on_primary = imaging.readable_on(primary)
    width, height, pad = 1080, 1500, 70
    canvas = imaging.gradient(width, height, imaging.shade(primary, 1.0), imaging.shade(primary, 0.55))
    draw = imaging.ImageDraw.Draw(canvas)

    # Header: logo (if any) + event title
    y = 70
    logo = imaging.open_upload(getattr(event, 'logo', None))
    if logo is not None:
        logo = imaging.contain(logo, 360, 130)
        imaging.paste(canvas, logo, ((width - logo.width) // 2, y))
        y += logo.height + 30
    imaging.draw_text(draw, (width // 2, y), 'E-TICKET', 30, accent, bold=True, anchor='ma')
    y += 52
    size = imaging.fit_size(draw, event.title, width - 2 * pad, 64, 34, bold=True)
    lines = imaging.wrap(draw, event.title, width - 2 * pad, size, bold=True, max_lines=2)
    y = imaging.draw_lines(draw, width // 2, y, lines, size, on_primary, bold=True)
    start = timezone.localtime(event.start_date)
    when = start.strftime('%A, %d %B %Y · %I:%M %p').replace(' 0', ' ')
    y += 10
    imaging.draw_text(draw, (width // 2, y), when, 30, on_primary, anchor='ma')
    y += 60

    # White card with the details and the QR
    card_top, card_bottom = y, height - 120
    draw.rounded_rectangle((pad, card_top, width - pad, card_bottom), radius=36, fill=(255, 255, 255))
    draw.rectangle((pad, card_top, width - pad, card_top + 14), fill=accent)
    inner = pad + 50
    ink, muted = (24, 24, 32), (105, 105, 120)
    y = card_top + 50
    imaging.draw_text(draw, (inner, y), 'ADMIT ONE', 26, muted, bold=True)
    seat_text = f'Ticket {issued.seat} of {purchase.quantity}'
    imaging.draw_text(draw, (width - inner, y), seat_text, 26, muted, bold=True, anchor='ra')
    y += 46
    name = issued.attendee_name or purchase.buyer_name or 'Guest'
    size = imaging.fit_size(draw, name, width - 2 * inner, 56, 28, bold=True)
    imaging.draw_text(draw, (inner, y), name, size, ink, bold=True)
    y += size + 26
    imaging.draw_text(draw, (inner, y), issued.ticket.name, 36, primary, bold=True)
    imaging.draw_text(draw, (width - inner, y), _money(event, issued.ticket.price) if issued.ticket.price else 'Free',
                      30, muted, anchor='ra')
    y += 70

    qr_size = 520
    qr_image = imaging.qr(verify_url(issued.code, request), qr_size, dark=(16, 16, 24))
    canvas.paste(qr_image, ((width - qr_size) // 2, y))
    y += qr_size + 24
    imaging.draw_text(draw, (width // 2, y), issued.code, 46, ink, bold=True, anchor='ma')
    y += 66
    imaging.draw_text(draw, (width // 2, y), 'Show this QR code at the entrance. Valid for one person, one entry.',
                      24, muted, anchor='ma')
    y += 36
    imaging.draw_text(draw, (width // 2, y), f'Order {purchase.paystack_reference}', 22, muted, anchor='ma')

    footer = f'Check this ticket: {base_url(request)}{reverse("verify_ticket")}'
    size = imaging.fit_size(draw, footer, width - 2 * pad, 24, 14)
    imaging.draw_text(draw, (width // 2, height - 80), footer, size, on_primary, anchor='ma')
    return imaging.png_bytes(canvas)


def png_filename(issued):
    return f'ticket-{issued.code}.png'


# ---------------------------------------------------------------------------
# Email delivery
# ---------------------------------------------------------------------------
def email_tickets(issued_list, recipient, *, forwarded=False):
    """Send the given tickets (PNG attachments) to ``recipient``. Returns True
    when the message was handed to the mail backend."""
    from django.core.mail import EmailMessage

    issued_list = list(issued_list)
    if not issued_list or not recipient or recipient.endswith('@ussd.vote'):
        return False
    first = issued_list[0]
    event, purchase = first.event, first.purchase
    lines = []
    for t in issued_list:
        lines.append(f'  • {t.attendee_name or purchase.buyer_name or "Guest"}: {t.ticket.name}, '
                     f'ticket {t.seat} of {purchase.quantity}, code {t.code}\n    {ticket_url(t.code)}')
    start = timezone.localtime(event.start_date).strftime('%A, %d %B %Y at %I:%M %p')
    if forwarded:
        subject = f'Your ticket for {event.title}'
        intro = f'{purchase.buyer_name or "Someone"} sent you a ticket for {event.title}.'
    else:
        subject = f'Your tickets for {event.title}' if len(issued_list) > 1 else f'Your ticket for {event.title}'
        intro = (f'Thank you for your purchase. You have {len(issued_list)} ticket(s), each with its own QR code. '
                 'Forward each ticket to the person who will use it: every ticket admits one person once.')
    body = (f'Hi,\n\n{intro}\n\nEvent: {event.title}\nWhen: {start}\nOrder: {purchase.paystack_reference}\n\n'
            + '\n'.join(lines)
            + '\n\nShow the QR code at the entrance. Anyone can check that a ticket is valid at '
            f'{base_url()}{reverse("verify_ticket")}: checking it does not use it up.\n\n{settings.PLATFORM_NAME}')
    message = EmailMessage(subject=subject, body=body, from_email=settings.DEFAULT_FROM_EMAIL, to=[recipient])
    for t in issued_list:
        message.attach(png_filename(t), render_png(t), 'image/png')
    try:
        message.send(fail_silently=False)
    except Exception as exc:  # noqa: BLE001 - mail outages are logged, the purchase stays valid
        logger.warning('Ticket email for %s failed: %s', purchase.paystack_reference, exc.__class__.__name__)
        return False
    IssuedTicket.objects.filter(pk__in=[t.pk for t in issued_list]).update(last_sent_to=recipient)
    return True


def queue_delivery(purchase):
    """Email every ticket to the buyer after the payment commits."""
    if purchase.is_ussd or not purchase.buyer_email:
        return
    from .tasks import deliver_tickets

    transaction.on_commit(lambda: deliver_tickets.delay(purchase.pk))


# ---------------------------------------------------------------------------
# Sales
# ---------------------------------------------------------------------------
def revenue():
    """Sum of what was paid; purchases from before amounts were stored fall
    back to price x quantity."""
    money = DecimalField(max_digits=14, decimal_places=2)
    return Sum(Coalesce(F('amount'), ExpressionWrapper(F('ticket__price') * F('quantity'), output_field=money),
                        output_field=money))


def date_range(params):
    """Optional ?start=YYYY-MM-DD&end=YYYY-MM-DD (both inclusive, local time).
    Returns (start, end_exclusive, cleaned_values)."""
    from datetime import datetime, timedelta

    bounds, values = [], {}
    for key in ('start', 'end'):
        raw = (params.get(key) or '').strip()[:10]
        values[key] = ''
        try:
            day = datetime.strptime(raw, '%Y-%m-%d') if raw else None
        except ValueError:
            day = None
        if day is not None:
            values[key] = raw
            day = timezone.make_aware(day + timedelta(days=1) if key == 'end' else day)
        bounds.append(day)
    return bounds[0], bounds[1], values


def sales_queryset(events=None, start=None, end=None):
    qs = TicketPurchase.objects.filter(status=PAID)
    if events is not None:
        qs = qs.filter(event__in=events)
    if start:
        qs = qs.filter(purchased_at__gte=start)
    if end:
        qs = qs.filter(purchased_at__lt=end)
    return qs


def _fee(amount, pct):
    return (Decimal(amount or 0) * Decimal(pct or 0) / Decimal(100)).quantize(Decimal('0.01'))


def sales_summary(events=None, start=None, end=None):
    """Totals per event and overall. Revenue uses the amount stored when the
    ticket was bought; the platform fee uses each event's fee percentage."""
    from .models import Event

    qs = sales_queryset(events, start, end)
    per_event = {row['event_id']: row for row in qs.values('event_id').annotate(
        orders=Count('id'), sold=Sum('quantity'), gross=revenue())}
    event_rows = []
    event_map = Event.objects.in_bulk(list(per_event))
    issued = IssuedTicket.objects.filter(purchase__in=qs)
    checked = dict(issued.filter(is_checked_in=True).values('event_id').annotate(n=Count('id')).values_list('event_id', 'n'))
    totals = {'orders': 0, 'sold': 0, 'gross': Decimal('0'), 'fee': Decimal('0'), 'payout': Decimal('0'), 'checked_in': 0}
    currencies = set()
    for event_id, row in per_event.items():
        event = event_map.get(event_id)
        if event is None:
            continue
        gross = Decimal(row['gross'] or 0)
        fee = _fee(gross, event.platform_fee_percentage)
        entry = {'event': event, 'orders': row['orders'], 'sold': row['sold'] or 0, 'gross': gross, 'fee': fee,
                 'payout': gross - fee, 'checked_in': checked.get(event_id, 0), 'currency': event.currency,
                 'fee_pct': event.platform_fee_percentage}
        event_rows.append(entry)
        currencies.add(event.currency)
        for key in ('orders', 'sold', 'gross', 'fee', 'payout', 'checked_in'):
            totals[key] += entry[key]
    event_rows.sort(key=lambda r: (-r['gross'], r['event'].title))
    totals['currency'] = currencies.pop() if len(currencies) == 1 else ('' if not currencies else 'mixed')
    return {'events': event_rows, 'totals': totals}


def event_sales_detail(event, start=None, end=None):
    """By ticket type, by day and by channel for one event."""
    from .models import Ticket

    qs = sales_queryset([event], start, end)
    by_type = []
    for ticket in Ticket.objects.filter(event=event).order_by('price', 'name'):
        row = qs.filter(ticket=ticket).aggregate(orders=Count('id'), sold=Sum('quantity'), gross=revenue())
        sold = row['sold'] or 0
        pending = ticket.purchases.filter(status='Pending').aggregate(n=Sum('quantity'))['n'] or 0
        by_type.append({'ticket': ticket, 'orders': row['orders'], 'sold': sold, 'gross': Decimal(row['gross'] or 0),
                        'remaining': max(ticket.quantity_available - ticket.sold_count, 0), 'pending': pending,
                        'checked_in': IssuedTicket.objects.filter(ticket=ticket, purchase__in=qs, is_checked_in=True).count()})
    by_day = list(qs.annotate(day=TruncDate('purchased_at')).values('day')
                  .annotate(orders=Count('id'), sold=Sum('quantity'), gross=revenue()).order_by('-day')[:60])
    by_method = list(qs.values('purchase_method').annotate(orders=Count('id'), sold=Sum('quantity'), gross=revenue())
                     .order_by('purchase_method'))
    summary = sales_summary([event], start, end)
    totals = summary['events'][0] if summary['events'] else {
        'orders': 0, 'sold': 0, 'gross': Decimal('0'), 'fee': Decimal('0'), 'payout': Decimal('0'), 'checked_in': 0,
        'currency': event.currency, 'fee_pct': event.platform_fee_percentage}
    issued_total = IssuedTicket.objects.filter(purchase__in=qs).count()
    failed = TicketPurchase.objects.filter(event=event, status='Failed')
    if start:
        failed = failed.filter(purchased_at__gte=start)
    if end:
        failed = failed.filter(purchased_at__lt=end)
    return {'totals': totals, 'by_type': by_type, 'by_day': by_day, 'by_method': by_method,
            'issued_total': issued_total, 'failed_orders': failed.count(),
            'recent': qs.select_related('ticket').order_by('-purchased_at')[:25]}


def guest_rows(event, search=''):
    """Issued tickets for the guest list (issuing any missing legacy seats)."""
    missing = (TicketPurchase.objects.filter(event=event, status=PAID)
               .annotate(n=Count('issued')).filter(n__lt=F('quantity')))
    for purchase in missing:
        issue_tickets(purchase)
    rows = IssuedTicket.objects.filter(event=event, purchase__status=PAID).select_related('purchase', 'ticket',
                                                                                         'checked_in_by')
    search = (search or '').strip()
    if search:
        rows = rows.filter(Q(code__icontains=search) | Q(attendee_name__icontains=search)
                           | Q(purchase__buyer_name__icontains=search) | Q(purchase__buyer_email__icontains=search)
                           | Q(purchase__paystack_reference__icontains=search.upper()))
    return rows.order_by('-purchase__purchased_at', 'purchase_id', 'seat')
