"""Item 1: the vote payment form has Email / Phone tabs and a phone number on
its own is enough (Paystack gets a valid placeholder email, not '.invalid')."""
import json

import responses
from django.test import TestCase, override_settings
from django.urls import reverse

from core.tests.factories import add_position, make_event
from payments import paystack
from payments.models import Payment
from payments.views import payer_contact
from voting.models import Event

SECRET = 'sk_test_unit'
BASE = 'https://api.paystack.co'
UA = {'HTTP_USER_AGENT': 'Mozilla/5.0 (Test)'}


class PayerContactTests(TestCase):
    def test_email_tab_uses_only_email(self):
        self.assertEqual(payer_contact({'contact_method': 'email', 'email': 'fan@gmail.com', 'phone': '0241234567'}),
                         ('fan@gmail.com', '', None))

    def test_phone_tab_uses_only_phone(self):
        self.assertEqual(payer_contact({'contact_method': 'phone', 'email': 'fan@gmail.com', 'phone': '0241234567'}),
                         ('', '0241234567', None))

    def test_selected_field_is_required_and_validated(self):
        self.assertIn('Phone tab', payer_contact({'contact_method': 'email', 'email': ''})[2])
        self.assertIn('Email tab', payer_contact({'contact_method': 'phone', 'phone': ''})[2])
        self.assertIn('valid email', payer_contact({'contact_method': 'email', 'email': 'not-an-email'})[2])
        self.assertIn('valid phone', payer_contact({'contact_method': 'phone', 'phone': '12'})[2])
        self.assertIn('valid phone', payer_contact({'contact_method': 'phone', 'phone': 'call me maybe'})[2])
        # A bad value in the tab the payer did NOT choose is ignored.
        self.assertIsNone(payer_contact({'contact_method': 'phone', 'phone': '+233 24 123 4567', 'email': 'junk'})[2])

    def test_forms_without_tabs_keep_email_or_phone_rule(self):
        self.assertEqual(payer_contact({'phone': '0241234567'}), ('', '0241234567', None))
        self.assertEqual(payer_contact({'email': 'a@b.com'}), ('a@b.com', '', None))
        self.assertTrue(payer_contact({})[2])


class PlaceholderEmailTests(TestCase):
    @override_settings(SITE_URL='https://flexyvotes.com', PAYSTACK_PLACEHOLDER_EMAIL_DOMAIN='')
    def test_uses_site_domain_and_phone_digits(self):
        self.assertEqual(paystack.placeholder_email('+233 24 123 4567'), '233241234567@flexyvotes.com')

    @override_settings(SITE_URL='https://www.flexyvotes.com', PAYSTACK_PLACEHOLDER_EMAIL_DOMAIN='')
    def test_strips_www(self):
        self.assertEqual(paystack.placeholder_domain(), 'flexyvotes.com')

    @override_settings(SITE_URL='http://13.140.200.94:5000', PAYSTACK_PLACEHOLDER_EMAIL_DOMAIN='')
    def test_ip_or_localhost_site_falls_back_to_flexyvotes_domain(self):
        self.assertEqual(paystack.placeholder_domain(), 'flexyvotes.com')
        with self.settings(SITE_URL='http://localhost:8000'):
            self.assertEqual(paystack.placeholder_domain(), 'flexyvotes.com')

    @override_settings(PAYSTACK_PLACEHOLDER_EMAIL_DOMAIN='pay.example.org')
    def test_setting_overrides(self):
        self.assertEqual(paystack.placeholder_email('0241234567'), '0241234567@pay.example.org')

    def test_no_phone_uses_reference_and_never_invalid_tld(self):
        email = paystack.placeholder_email('', 'FV-ABC123')
        self.assertEqual(email.split('@')[0], 'fv-abc123')
        self.assertNotIn('.invalid', email)


@override_settings(PAYSTACK_SECRET_KEY=SECRET, PAYMENTS_FAKE_GATEWAY=False, SITE_URL='https://flexyvotes.com',
                   PAYSTACK_PLACEHOLDER_EMAIL_DOMAIN='')
class PayFormTabsTests(TestCase):
    def setUp(self):
        self.event = make_event(institutional=False, status=Event.Status.OPEN)
        _, (self.alice, *_rest) = add_position(self.event, 'Best Singer')
        self.url = reverse('payments:pay', args=[self.event.pk, self.alice.pk])

    def mock_init(self):
        responses.add(responses.POST, f'{BASE}/transaction/initialize', json={
            'status': True, 'data': {'authorization_url': 'https://checkout.paystack.com/abc', 'access_code': 'abc'}})

    def test_form_shows_tabs_not_side_by_side_fields(self):
        page = self.client.get(self.url, **UA)
        self.assertContains(page, 'name="contact_method"', count=2)
        self.assertContains(page, 'id="cm-email"')
        self.assertContains(page, 'id="cm-phone"')
        self.assertNotContains(page, 'or phone')

    @responses.activate
    def test_phone_only_payment_reaches_paystack_with_valid_email(self):
        self.mock_init()
        response = self.client.post(self.url, {'votes': '3', 'contact_method': 'phone', 'phone': '024 123 4567',
                                               'email': '', 'idempotency_key': 'k-phone'}, **UA)
        self.assertRedirects(response, 'https://checkout.paystack.com/abc', fetch_redirect_response=False)
        payment = Payment.objects.get()
        self.assertEqual((payment.payer_email, payment.payer_phone), ('', '+233241234567'))
        sent = json.loads(responses.calls[0].request.body)
        self.assertEqual(sent['email'], '233241234567@flexyvotes.com')

    @responses.activate
    def test_phone_tab_ignores_leftover_email(self):
        self.mock_init()
        self.client.post(self.url, {'votes': '1', 'contact_method': 'phone', 'phone': '0241234567',
                                    'email': 'old@gmail.com', 'idempotency_key': 'k-mixed'}, **UA)
        payment = Payment.objects.get()
        self.assertEqual(payment.payer_email, '')
        self.assertEqual(json.loads(responses.calls[0].request.body)['email'], '233241234567@flexyvotes.com')

    @responses.activate
    def test_email_tab_sends_real_email(self):
        self.mock_init()
        self.client.post(self.url, {'votes': '1', 'contact_method': 'email', 'email': 'fan@gmail.com',
                                    'phone': '0241234567', 'idempotency_key': 'k-email'}, **UA)
        payment = Payment.objects.get()
        self.assertEqual((payment.payer_email, payment.payer_phone), ('fan@gmail.com', ''))
        self.assertEqual(json.loads(responses.calls[0].request.body)['email'], 'fan@gmail.com')

    def test_empty_selected_tab_is_rejected_and_keeps_tab(self):
        response = self.client.post(self.url, {'votes': '1', 'contact_method': 'phone', 'phone': '',
                                               'idempotency_key': 'k-empty'}, **UA)
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'Enter your phone number', status_code=400)
        self.assertContains(response, 'id="cm-phone" value="phone" autocomplete="off" checked', status_code=400)
        self.assertEqual(Payment.objects.count(), 0)
