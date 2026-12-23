"""Backfill TicketPurchase.amount and split every paid purchase into one
IssuedTicket per seat.

Legacy purchases admitted the whole group with one QR (the purchase
reference). Their check-in and tie-breaker state is carried over to every
seat, so nobody can be admitted or vote twice; the old QR keeps working at
the door (the scanner lists the order's tickets)."""
import secrets
import string

from django.db import migrations

ALPHABET = ''.join(c for c in string.ascii_uppercase + string.digits if c not in '0O1IL')


def _code(existing):
    while True:
        code = 'TK-' + ''.join(secrets.choice(ALPHABET) for _ in range(12))
        if code not in existing:
            existing.add(code)
            return code


def forwards(apps, schema_editor):
    TicketPurchase = apps.get_model('voting', 'TicketPurchase')
    IssuedTicket = apps.get_model('voting', 'IssuedTicket')
    existing = set(IssuedTicket.objects.values_list('code', flat=True))
    for purchase in TicketPurchase.objects.select_related('ticket').iterator():
        if purchase.amount is None:
            purchase.amount = purchase.ticket.price * purchase.quantity
            purchase.save(update_fields=['amount'])
        if purchase.status != 'Success':
            continue
        have = set(IssuedTicket.objects.filter(purchase=purchase).values_list('seat', flat=True))
        rows = [IssuedTicket(purchase=purchase, ticket_id=purchase.ticket_id, event_id=purchase.event_id, seat=seat,
                             code=_code(existing), attendee_name=(purchase.buyer_name or '')[:150],
                             is_checked_in=purchase.is_checked_in, checked_in_at=purchase.checked_in_at,
                             has_voted=purchase.has_voted)
                for seat in range(1, purchase.quantity + 1) if seat not in have]
        IssuedTicket.objects.bulk_create(rows)


class Migration(migrations.Migration):
    dependencies = [('voting', '0039_issued_tickets')]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
