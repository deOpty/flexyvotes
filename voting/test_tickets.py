"""Tickets: one code per admission (item 3), read-only public checks and
explicit staff check-in (item 2), ticket sales screens (item 9)."""
import csv
import io
from decimal import Decimal

import responses
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from core.models import AuditEvent
from core.tests.factories import PASSWORD, add_position, grant, make_event, make_org, make_user
from core.tests.test_organizer_access import approved_organizer
from payments.service import apply_ticket_result
from voting import tickets
from voting.models import Event, IssuedTicket, Ticket, TicketPurchase, VoteTransaction

BASE = 'https://api.paystack.co'


def paid(purchase, test_case=None):
    """Simulate the verified gateway result for a purchase."""
    amount = int(purchase.expected_amount * 100)
    if test_case is not None:
        with test_case.captureOnCommitCallbacks(execute=True):
            apply_ticket_result(purchase.paystack_reference, {'status': 'success', 'amount': amount})
    else:
        apply_ticket_result(purchase.paystack_reference, {'status': 'success', 'amount': amount})
    purchase.refresh_from_db()
    return purchase


class TicketFixture(TestCase):
    def setUp(self):
        self.owner = make_user('owner')
        self.org = make_org('Show Co', admin=self.owner)
        self.event = make_event(org=self.org, organizer=self.owner, institutional=False, status=Event.Status.OPEN,
                                title='Gala Night', platform_fee_percentage=Decimal('20'))
        self.vip = Ticket.objects.create(event=self.event, name='VIP', price=Decimal('10'), quantity_available=100)

    def buy(self, quantity=4, names=None, email='ama@gmail.com', reference='TK-ORDER00001', status='Pending', **kw):
        return TicketPurchase.objects.create(ticket=self.vip, event=self.event, buyer_name='Ama Buyer',
                                             buyer_email=email, quantity=quantity, paystack_reference=reference,
                                             status=status, attendee_names=names or [], **kw)


class IssuingTests(TicketFixture):
    def test_four_tickets_give_four_distinct_codes_named_per_attendee(self):
        purchase = paid(self.buy(4, names=['Kofi', '', 'Esi']), self)
        issued = list(purchase.issued.order_by('seat'))
        self.assertEqual([t.seat for t in issued], [1, 2, 3, 4])
        self.assertEqual(len({t.code for t in issued}), 4)
        for t in issued:
            self.assertRegex(t.code, r'^TK-[A-Z2-9]{12}$')
            self.assertNotEqual(t.code, purchase.paystack_reference)
        # Blank names fall back to the buyer's name.
        self.assertEqual([t.attendee_name for t in issued], ['Kofi', 'Ama Buyer', 'Esi', 'Ama Buyer'])

    def test_issuing_is_idempotent_and_needs_payment(self):
        purchase = self.buy(2)
        self.assertEqual(tickets.issue_tickets(purchase), [])
        paid(purchase)
        codes = set(purchase.issued.values_list('code', flat=True))
        tickets.issue_tickets(purchase)
        apply_ticket_result(purchase.paystack_reference, {'status': 'success', 'amount': 2000})
        self.assertEqual(set(purchase.issued.values_list('code', flat=True)), codes)

    def test_failed_or_underpaid_purchase_issues_nothing(self):
        purchase = self.buy(2)
        apply_ticket_result(purchase.paystack_reference, {'status': 'success', 'amount': 1000})
        self.assertFalse(IssuedTicket.objects.exists())

    def test_buyer_is_emailed_every_ticket_as_a_png(self):
        paid(self.buy(3), self)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ['ama@gmail.com'])
        self.assertEqual(len(message.attachments), 3)
        name, content, mimetype = message.attachments[0]
        self.assertEqual(mimetype, 'image/png')
        self.assertTrue(content.startswith(b'\x89PNG'))
        for t in IssuedTicket.objects.all():
            self.assertIn(t.code, message.body)
            self.assertEqual(t.last_sent_to, 'ama@gmail.com')

    def test_ussd_buyers_are_not_emailed(self):
        paid(self.buy(1, email='233241234567@ussd.vote', purchase_method='USSD'), self)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(IssuedTicket.objects.count(), 1)

    def test_clean_attendee_names(self):
        self.assertEqual(tickets.clean_attendee_names(['  Ama  K ', '', 'x' * 200, 'extra'], 3), ['Ama K', '', 'x' * 150])
        self.assertEqual(tickets.clean_attendee_names(['A', '', ''], 3), ['A'])

    def test_legacy_purchase_gets_its_tickets_on_first_view(self):
        purchase = self.buy(2, status='Success', reference='TK-LEGACY0001')
        TicketPurchase.objects.filter(pk=purchase.pk).update(is_checked_in=True)
        purchase.refresh_from_db()
        issued = tickets.tickets_for(purchase)
        self.assertEqual(len(issued), 2)
        self.assertTrue(all(t.is_checked_in for t in issued))  # a used group stays used

    def test_data_migration_splits_paid_purchases(self):
        from importlib import import_module

        from django.apps import apps

        migration = import_module('voting.migrations.0040_split_existing_ticket_purchases')
        purchase = self.buy(3, status='Success', reference='TK-LEGACY0002')
        TicketPurchase.objects.filter(pk=purchase.pk).update(has_voted=True, amount=None)
        self.buy(2, status='Pending', reference='TK-PENDING001')
        migration.forwards(apps, None)
        purchase.refresh_from_db()
        self.assertEqual(purchase.amount, Decimal('30'))
        self.assertEqual(purchase.issued.count(), 3)
        self.assertTrue(all(purchase.issued.values_list('has_voted', flat=True)))
        self.assertEqual(IssuedTicket.objects.count(), 3)  # pending purchases get none
        migration.forwards(apps, None)
        self.assertEqual(IssuedTicket.objects.count(), 3)


@override_settings(PAYSTACK_SECRET_KEY='sk_test_unit', PAYMENTS_FAKE_GATEWAY=False, SITE_URL='https://vote.example.com')
class CheckoutTests(TicketFixture):
    @responses.activate
    def test_checkout_stores_amount_and_attendee_names(self):
        responses.add(responses.POST, f'{BASE}/transaction/initialize', json={
            'status': True, 'data': {'authorization_url': 'https://checkout.paystack.com/x', 'access_code': 'x'}})
        response = self.client.post(reverse('buy_ticket', args=[self.vip.pk]), {
            'name': 'Ama', 'email': 'ama@gmail.com', 'quantity': 3, 'attendee_name': ['Kofi', '', 'Esi', 'ignored']})
        self.assertEqual(response.status_code, 302)
        purchase = TicketPurchase.objects.get()
        self.assertEqual(purchase.amount, Decimal('30'))
        self.assertEqual(purchase.attendee_names, ['Kofi', '', 'Esi'])
        import json

        self.assertEqual(json.loads(responses.calls[0].request.body)['amount'], 3000)

    def test_buy_modal_has_per_ticket_name_fields(self):
        page = self.client.get(reverse('event_tickets', args=[self.event.pk]))
        self.assertContains(page, 'id="attendeeList"')
        self.assertContains(page, "input.name = 'attendee_name'")


class BuyerPagesTests(TicketFixture):
    def setUp(self):
        super().setUp()
        self.purchase = paid(self.buy(2, names=['Kofi', 'Esi']))
        self.t1, self.t2 = self.purchase.issued.order_by('seat')

    def test_success_page_lists_each_ticket_with_its_own_qr_and_actions(self):
        page = self.client.get(reverse('ticket_success') + f'?reference={self.purchase.paystack_reference}')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(len(page.context['cards']), 2)
        for t in (self.t1, self.t2):
            self.assertContains(page, t.code)
            self.assertContains(page, reverse('e_ticket_png', args=[t.code]))
            self.assertContains(page, reverse('e_ticket', args=[t.code]))
        self.assertContains(page, 'Ticket 2 of 2')
        self.assertNotContains(page, 'html2canvas')

    def test_single_ticket_page_and_png(self):
        page = self.client.get(reverse('e_ticket', args=[self.t2.code.lower()]))
        self.assertContains(page, 'Esi')
        self.assertContains(page, 'Ticket 2 of 2')
        png = self.client.get(reverse('e_ticket_png', args=[self.t2.code]))
        self.assertEqual(png['Content-Type'], 'image/png')
        self.assertIn(f'ticket-{self.t2.code}.png', png['Content-Disposition'])
        image = Image.open(io.BytesIO(png.content))
        self.assertEqual(image.size, (1080, 1500))

    def test_unpaid_ticket_pages_are_404(self):
        TicketPurchase.objects.filter(pk=self.purchase.pk).update(status='Failed')
        self.assertEqual(self.client.get(reverse('e_ticket', args=[self.t1.code])).status_code, 404)
        self.assertEqual(self.client.get(reverse('e_ticket_png', args=[self.t1.code])).status_code, 404)

    def test_send_one_ticket_to_its_recipient(self):
        response = self.client.post(reverse('send_ticket_email'), {'code': self.t2.code, 'email': 'esi@example.com'})
        self.assertRedirects(response, reverse('e_ticket', args=[self.t2.code]), fetch_redirect_response=False)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ['esi@example.com'])
        self.assertEqual(len(message.attachments), 1)
        self.assertIn(self.t2.code, message.body)
        self.assertNotIn(self.t1.code, message.body)
        self.t2.refresh_from_db()
        self.assertEqual(self.t2.last_sent_to, 'esi@example.com')

    def test_send_rejects_bad_email_and_unknown_code(self):
        self.client.post(reverse('send_ticket_email'), {'code': self.t1.code, 'email': 'not-an-email'})
        self.client.post(reverse('send_ticket_email'), {'code': 'TK-NOPE', 'email': 'a@b.com'})
        self.assertEqual(len(mail.outbox), 0)

    def test_send_is_limited_per_ticket(self):
        for _ in range(6):
            self.client.post(reverse('send_ticket_email'), {'code': self.t1.code, 'email': 'x@example.com'})
        self.assertEqual(len(mail.outbox), 5)

    def test_retrieve_by_single_ticket_code_opens_that_ticket(self):
        response = self.client.post(reverse('retrieve_ticket'), {'phone_or_ref': self.t1.code})
        self.assertRedirects(response, reverse('e_ticket', args=[self.t1.code]))


class PublicVerifyTests(TicketFixture):
    def setUp(self):
        super().setUp()
        self.purchase = paid(self.buy(2, names=['Kofi']))
        self.t1, self.t2 = self.purchase.issued.order_by('seat')

    def check(self, code):
        return self.client.get(reverse('verify_ticket'), {'code': code})

    def test_valid_ticket_is_reported_without_checking_in(self):
        page = self.check(self.t1.code)
        self.assertContains(page, 'Valid ticket, not used yet')
        self.assertContains(page, 'Kofi')
        self.assertContains(page, 'ticket 1 of 2')
        self.assertContains(page, 'never checks anyone in')
        self.t1.refresh_from_db()
        self.assertFalse(self.t1.is_checked_in)
        self.assertFalse(AuditEvent.objects.filter(event_type='TICKET_CHECKED_IN').exists())

    def test_scanned_qr_url_and_legacy_qr_text_are_understood(self):
        self.assertContains(self.check(tickets.verify_url(self.t2.code)), self.t2.code)
        self.assertContains(self.check(f'EVENT: Gala\nREF: {self.purchase.paystack_reference}'), 'Paid order')

    def test_used_unknown_and_unpaid_tickets(self):
        IssuedTicket.objects.filter(pk=self.t1.pk).update(is_checked_in=True)
        self.assertContains(self.check(self.t1.code), 'already used')
        self.assertContains(self.check('TK-DOESNOTEXIST'), 'Not a valid ticket')
        pending = self.buy(1, reference='TK-PENDING002')
        self.assertContains(self.check(pending.paystack_reference), 'has not been paid')

    def test_tickets_page_verify_action_still_works(self):
        response = self.client.post(reverse('tickets'), {'action': 'verify', 'reference': self.t1.code.lower()})
        self.assertEqual(response.context['ticket_found'], self.purchase)
        self.assertContains(response, 'Valid ticket')

    def test_verify_page_offers_camera_scanner(self):
        page = self.client.get(reverse('verify_ticket'))
        self.assertContains(page, 'id="qr-reader"')
        self.assertContains(page, 'Scan with camera')

    def test_extract_code(self):
        self.assertEqual(tickets.extract_code('https://x.com/verify-ticket/?code=TK-AAAABBBBCCCC'), 'TK-AAAABBBBCCCC')
        self.assertEqual(tickets.extract_code('https://x.com/e-ticket/TK-AAAABBBBCCCC/'), 'TK-AAAABBBBCCCC')
        self.assertEqual(tickets.extract_code('NAME: A\nREF: tk-abc1234567'), 'TK-ABC1234567')
        self.assertEqual(tickets.extract_code('  tk-abc1234567 '), 'TK-ABC1234567')
        self.assertEqual(tickets.extract_code(''), '')


class StaffCheckInTests(TicketFixture):
    def setUp(self):
        super().setUp()
        self.purchase = paid(self.buy(3, names=['Kofi', 'Esi', 'Yaw']))
        self.t1, self.t2, self.t3 = self.purchase.issued.order_by('seat')
        self.client.login(username='owner', password=PASSWORD)
        self.scanner = reverse('event_scanner', args=[self.event.pk])
        self.checkin = reverse('ticket_checkin', args=[self.event.pk])

    def test_scan_shows_ticket_and_check_in_button_but_does_not_check_in(self):
        page = self.client.get(self.scanner, {'code': tickets.verify_url(self.t2.code)})
        self.assertContains(page, 'Valid ticket')
        self.assertContains(page, 'Check in Esi')
        self.assertContains(page, self.checkin)
        self.t2.refresh_from_db()
        self.assertFalse(self.t2.is_checked_in)

    def test_check_in_button_admits_once_and_is_audited(self):
        response = self.client.post(self.checkin, {'code': self.t2.code, 'lookup': self.t2.code})
        self.assertEqual(response.status_code, 302)
        self.t2.refresh_from_db()
        self.assertTrue(self.t2.is_checked_in)
        self.assertEqual(self.t2.checked_in_by, self.owner)
        self.assertTrue(AuditEvent.objects.filter(event_type='TICKET_CHECKED_IN').exists())
        self.assertFalse(IssuedTicket.objects.get(pk=self.t1.pk).is_checked_in)  # other seats untouched
        page = self.client.post(self.checkin, {'code': self.t2.code, 'lookup': self.t2.code}, follow=True)
        self.assertContains(page, 'Already checked in')
        self.assertContains(page, 'Do not admit again')

    def test_order_reference_lists_tickets_and_checks_in_all_remaining(self):
        self.client.post(self.checkin, {'code': self.t1.code})
        page = self.client.get(self.scanner, {'code': self.purchase.paystack_reference})
        self.assertContains(page, 'Check in all 2 remaining')
        self.client.post(self.checkin, {'code': [self.t2.code, self.t3.code], 'lookup': self.purchase.paystack_reference})
        self.purchase.refresh_from_db()
        self.assertTrue(self.purchase.is_checked_in)
        self.assertEqual(self.purchase.issued.filter(is_checked_in=True).count(), 3)

    def test_ticket_from_another_event_or_unpaid_is_refused(self):
        other = make_event(org=self.org, organizer=self.owner, institutional=False, status=Event.Status.OPEN)
        page = self.client.get(reverse('event_scanner', args=[other.pk]), {'code': self.t1.code})
        self.assertContains(page, 'different event')
        self.client.post(reverse('ticket_checkin', args=[other.pk]), {'code': self.t1.code})
        self.assertFalse(IssuedTicket.objects.get(pk=self.t1.pk).is_checked_in)
        TicketPurchase.objects.filter(pk=self.purchase.pk).update(status='Failed')
        page = self.client.post(self.checkin, {'code': self.t1.code}, follow=True)
        self.assertContains(page, 'not paid')
        self.assertFalse(IssuedTicket.objects.get(pk=self.t1.pk).is_checked_in)

    def test_guest_list_has_a_row_and_check_in_button_per_ticket(self):
        page = self.client.get(reverse('event_guestlist', args=[self.event.pk]))
        for t in (self.t1, self.t2, self.t3):
            self.assertContains(page, t.code)
        self.assertContains(page, '0 of 3 tickets checked in')
        self.client.post(self.checkin, {'code': self.t3.code, 'return_to': 'guestlist'})
        page = self.client.get(reverse('event_guestlist', args=[self.event.pk]), {'q': 'yaw'})
        self.assertContains(page, self.t3.code)
        self.assertNotContains(page, self.t1.code)
        self.assertContains(page, 'Undo check-in')

    def test_undo_check_in(self):
        self.client.post(self.checkin, {'code': self.t1.code})
        self.client.post(reverse('ticket_checkin_undo', args=[self.event.pk]), {'code': self.t1.code})
        self.assertFalse(IssuedTicket.objects.get(pk=self.t1.pk).is_checked_in)
        self.assertTrue(AuditEvent.objects.filter(event_type='TICKET_CHECK_IN_UNDONE').exists())

    def test_guest_list_csv_has_one_row_per_ticket(self):
        response = self.client.get(reverse('download_guestlist', args=[self.event.pk]))
        rows = list(csv.reader(io.StringIO(response.content.decode())))
        self.assertEqual(rows[0][:3], ['Ticket Code', 'Ticket', 'Attendee'])
        self.assertEqual(len(rows), 4)
        self.assertEqual({r[0] for r in rows[1:]}, {self.t1.code, self.t2.code, self.t3.code})

    def test_process_scan_json_is_lookup_only(self):
        url = reverse('process_scan', args=[self.event.pk])
        body = {'text': tickets.verify_url(self.t1.code)}
        data = self.client.post(url, body, content_type='application/json').json()
        self.assertEqual(data['status'], 'valid')
        self.assertEqual(data['tickets'][0]['attendee'], 'Kofi')
        self.assertFalse(IssuedTicket.objects.get(pk=self.t1.pk).is_checked_in)
        self.assertEqual(self.client.post(url, {'text': 'TK-NOPE00000'}, content_type='application/json').status_code, 404)


class TicketPermissionTests(TicketFixture):
    def setUp(self):
        super().setUp()
        self.admin = make_user('platform', staff=True, superuser=True)
        self.organizer, org = approved_organizer(admin=self.admin)
        self.own = make_event(org=org, organizer=self.organizer, institutional=False, status=Event.Status.OPEN)
        self.own_ticket = Ticket.objects.create(event=self.own, name='Regular', price=Decimal('5'))
        purchase = paid(TicketPurchase.objects.create(ticket=self.own_ticket, event=self.own, buyer_name='Abena',
                                                      buyer_email='abena@x.com', quantity=1,
                                                      paystack_reference='TK-OWNORDER01', status='Pending'))
        self.own_code = purchase.issued.get().code

    def test_organizer_checks_in_and_sees_sales_for_own_event_only(self):
        self.client.login(username='organizer', password=PASSWORD)
        self.assertEqual(self.client.get(reverse('event_scanner', args=[self.own.pk])).status_code, 200)
        self.client.post(reverse('ticket_checkin', args=[self.own.pk]), {'code': self.own_code})
        self.assertTrue(IssuedTicket.objects.get(code=self.own_code).is_checked_in)
        self.assertEqual(self.client.get(reverse('event_ticket_sales', args=[self.own.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('event_guestlist', args=[self.own.pk])).status_code, 200)
        # Ticket types and prices stay with administrators.
        self.assertEqual(self.client.get(reverse('create_ticket', args=[self.own.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('ticket_checkin_undo', args=[self.own.pk]),
                                          {'code': self.own_code}).status_code, 403)
        # Someone else's event: nothing.
        for name in ('event_scanner', 'event_ticket_sales', 'event_guestlist'):
            self.assertEqual(self.client.get(reverse(name, args=[self.event.pk])).status_code, 403)

    def test_auditor_sees_sales_but_cannot_check_in(self):
        auditor = make_user('auditor')
        grant(auditor, 'ELECTION_AUDITOR', event=self.event)
        self.client.login(username='auditor', password=PASSWORD)
        self.assertEqual(self.client.get(reverse('event_ticket_sales', args=[self.event.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('event_scanner', args=[self.event.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('ticket_checkin', args=[self.event.pk]), {'code': 'x'}).status_code, 403)
        page = self.client.get(reverse('event_guestlist', args=[self.event.pk]))
        self.assertNotContains(page, reverse('ticket_checkin', args=[self.event.pk]))

    def test_officer_checks_in_but_cannot_see_sales(self):
        officer = make_user('officer')
        grant(officer, 'ELECTION_OFFICER', event=self.own)
        self.client.login(username='officer', password=PASSWORD)
        self.assertEqual(self.client.get(reverse('event_scanner', args=[self.own.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('event_ticket_sales', args=[self.own.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse('download_guestlist', args=[self.own.pk])).status_code, 403)

    def test_outsider_is_refused(self):
        make_user('nobody')
        self.client.login(username='nobody', password=PASSWORD)
        for name in ('event_scanner', 'event_ticket_sales', 'event_guestlist'):
            self.assertEqual(self.client.get(reverse(name, args=[self.own.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse('console:ticket_sales')).status_code, 302)


class SalesTests(TicketFixture):
    def setUp(self):
        super().setUp()
        self.regular = Ticket.objects.create(event=self.event, name='Regular', price=Decimal('5'), quantity_available=50)
        paid(self.buy(2, reference='TK-SALE000001'))                       # 2 x 10 = 20
        paid(TicketPurchase.objects.create(ticket=self.regular, event=self.event, buyer_name='Kojo',
                                           buyer_email='k@x.com', quantity=2, paystack_reference='TK-SALE000002',
                                           status='Pending'))               # 2 x 5 = 10
        self.buy(5, reference='TK-SALE000003', status='Failed')            # not counted
        Ticket.objects.filter(pk=self.vip.pk).update(price=Decimal('99'))  # price edits never rewrite revenue
        self.admin = make_user('platform', staff=True, superuser=True)

    def test_summary_numbers(self):
        totals = tickets.sales_summary([self.event])['totals']
        self.assertEqual((totals['sold'], totals['orders']), (4, 2))
        self.assertEqual(totals['gross'], Decimal('30'))
        self.assertEqual(totals['fee'], Decimal('6.00'))
        self.assertEqual(totals['payout'], Decimal('24.00'))
        detail = tickets.event_sales_detail(self.event)
        by_type = {row['ticket'].name: row for row in detail['by_type']}
        self.assertEqual((by_type['VIP']['sold'], by_type['VIP']['gross']), (2, Decimal('20')))
        self.assertEqual((by_type['Regular']['sold'], by_type['Regular']['gross']), (2, Decimal('10')))
        self.assertEqual(detail['failed_orders'], 1)

    def test_event_sales_page(self):
        self.client.login(username='platform', password=PASSWORD)
        page = self.client.get(reverse('event_ticket_sales', args=[self.event.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['sales']['totals']['gross'], Decimal('30'))
        self.assertContains(page, 'Organizer payout')
        self.assertContains(page, 'Platform fee (20')

    def test_console_ticket_sales_page_and_filters(self):
        self.client.login(username='platform', password=PASSWORD)
        page = self.client.get(reverse('console:ticket_sales'))
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['summary']['totals']['sold'], 4)
        self.assertContains(page, 'Gala Night')
        page = self.client.get(reverse('console:ticket_sales'), {'start': '2001-01-01', 'end': '2001-01-02'})
        self.assertEqual(page.context['summary']['totals']['sold'], 0)
        page = self.client.get(reverse('console:ticket_sales'), {'event': self.event.pk, 'start': 'bad-date'})
        self.assertEqual(page.context['selected'], self.event)
        self.assertEqual(page.context['filters']['start'], '')

    def test_dashboard_tiles_and_sidebar(self):
        self.client.login(username='platform', password=PASSWORD)
        page = self.client.get(reverse('dashboard'))
        self.assertEqual(page.context['stats']['tickets_sold_30d'], 4)
        self.assertEqual(page.context['stats']['ticket_revenue_30d'], Decimal('30'))
        self.assertContains(page, 'Ticket revenue (30 days)')
        self.assertContains(page, reverse('console:ticket_sales'))

    def test_organizer_console_sales_are_scoped_to_own_events(self):
        organizer, org = approved_organizer(admin=self.admin)
        own = make_event(org=org, organizer=organizer, institutional=False, status=Event.Status.OPEN, title='Mine')
        ticket = Ticket.objects.create(event=own, name='Gate', price=Decimal('3'))
        paid(TicketPurchase.objects.create(ticket=ticket, event=own, buyer_name='Z', buyer_email='z@x.com', quantity=1,
                                           paystack_reference='TK-SALE000004', status='Pending'))
        self.client.login(username='organizer', password=PASSWORD)
        page = self.client.get(reverse('console:ticket_sales'))
        self.assertEqual(page.context['summary']['totals']['sold'], 1)
        self.assertNotContains(page, 'Gala Night')


@override_settings(PAYSTACK_SECRET_KEY='sk_test_unit')
class TieBreakerTicketTests(TicketFixture):
    def setUp(self):
        super().setUp()
        Event.objects.filter(pk=self.event.pk).update(enable_tie_breaker=True)
        _, (self.alice, *_rest) = add_position(self.event, 'Best Singer')
        self.purchase = paid(self.buy(3))
        self.t1, self.t2, self.t3 = self.purchase.issued.order_by('seat')
        self.url = reverse('cast_vote_with_code', args=[self.alice.pk])

    def test_each_ticket_code_votes_once(self):
        self.client.post(self.url, {'code': self.t1.code})
        self.client.post(self.url, {'code': self.t1.code})
        self.assertEqual(VoteTransaction.objects.get().number_of_votes, 1)
        # The order reference then votes for the two tickets that have not voted.
        self.client.post(self.url, {'code': self.purchase.paystack_reference})
        self.assertEqual(sorted(VoteTransaction.objects.values_list('number_of_votes', flat=True)), [1, 2])
        self.client.post(self.url, {'code': self.t2.code})
        self.assertEqual(VoteTransaction.objects.count(), 2)
        self.purchase.refresh_from_db()
        self.assertTrue(self.purchase.has_voted)


class TicketImageTests(TicketFixture):
    def test_png_uses_event_theme_and_survives_odd_input(self):
        Event.objects.filter(pk=self.event.pk).update(primary_color='not-a-colour', title='x' * 200)
        purchase = paid(self.buy(1, names=['Ọlá Ñandú 李']))
        issued = purchase.issued.get()
        issued.event.refresh_from_db()
        image = Image.open(io.BytesIO(tickets.render_png(issued)))
        self.assertEqual(image.format, 'PNG')
        self.assertEqual(image.size, (1080, 1500))
