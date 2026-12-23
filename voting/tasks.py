from celery import shared_task


@shared_task(name='voting.tasks.deliver_tickets', bind=True, max_retries=3, acks_late=True)
def deliver_tickets(self, purchase_id):
    """Email a paid purchase's tickets (one PNG per ticket) to the buyer."""
    from . import tickets
    from .models import TicketPurchase

    purchase = TicketPurchase.objects.select_related('event', 'ticket').filter(pk=purchase_id).first()
    if purchase is None or purchase.status != tickets.PAID or purchase.is_ussd:
        return 'skipped'
    issued = tickets.tickets_for(purchase)
    if tickets.email_tickets(issued, purchase.buyer_email):
        return 'sent'
    if not self.request.is_eager:
        raise self.retry(countdown=120)
    return 'failed'
