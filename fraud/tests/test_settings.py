"""Item 6: platform admins set and edit the fraud settings from the console."""
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from core.models import AuditEvent
from core.tests.factories import grant, make_event, make_org, make_user
from fraud import config, engine
from fraud.models import FraudEvent, FraudSettings


def _form(**overrides):
    data = {'monitor_threshold': '31', 'challenge_threshold': '61', 'hold_threshold': '81', 'flag_proxies': 'on'}
    for code, (default, _label) in config.SIGNAL_WEIGHTS.items():
        data[f'w_{code}'] = str(default)
    for code, (default, _label, _min) in config.LIMITS.items():
        data[f'l_{code}'] = str(default)
    data.update(overrides)
    return data


class FraudConfigTests(TestCase):
    def test_defaults_match_previous_behaviour(self):
        cfg = config.current()
        self.assertFalse(cfg.customized)
        self.assertEqual((cfg.monitor_threshold, cfg.challenge_threshold, cfg.hold_threshold), (31, 61, 81))
        self.assertEqual((cfg.weight('disposable_email'), cfg.limit('ip_velocity_high')), (35, 30))
        self.assertEqual(engine.decide(80), 'CHALLENGE')

    @override_settings(FRAUD_HOLD_THRESHOLD=90)
    def test_env_values_remain_the_defaults(self):
        self.assertEqual(config.current().hold_threshold, 90)

    def test_saved_values_drive_decisions(self):
        FraudSettings.objects.create(monitor_threshold=10, challenge_threshold=20, hold_threshold=50, flag_proxies=True)
        self.assertTrue(config.current().customized)
        self.assertEqual(engine.decide(15), 'MONITOR')
        self.assertEqual(engine.decide(50), 'HOLD')

    def test_saved_weights_change_scores_and_zero_disables(self):
        request = RequestFactory().post('/', HTTP_USER_AGENT='python-requests/2.0', REMOTE_ADDR='41.66.1.1')
        before = engine.assess(FraudEvent.Kind.PAYMENT, request=request, email='a@gmail.com', record=False)
        self.assertIn('automation_user_agent', [s['code'] for s in before.signals])
        FraudSettings.objects.create(monitor_threshold=31, challenge_threshold=61, hold_threshold=81, flag_proxies=True,
                                     weights={'automation_user_agent': 90})
        heavy = engine.assess(FraudEvent.Kind.PAYMENT, request=request, email='a@gmail.com', record=False,
                              count_velocity=False)
        self.assertEqual((heavy.score, heavy.decision), (90, 'HOLD'))
        row = FraudSettings.objects.get()
        row.weights = {'automation_user_agent': 0}
        row.save()
        off = engine.assess(FraudEvent.Kind.PAYMENT, request=request, email='a@gmail.com', record=False,
                            count_velocity=False)
        self.assertNotIn('automation_user_agent', [s['code'] for s in off.signals])

    def test_saved_limits_change_velocity_rule(self):
        FraudSettings.objects.create(monitor_threshold=31, challenge_threshold=61, hold_threshold=81, flag_proxies=True,
                                     limits={'ip_velocity': 2, 'ip_velocity_high': 100})
        request = RequestFactory().post('/', HTTP_USER_AGENT='Mozilla/5.0', REMOTE_ADDR='41.66.9.9')
        for _ in range(3):
            result = engine.assess(FraudEvent.Kind.PAYMENT, request=request, email='b@gmail.com', record=False)
        self.assertIn('ip_velocity', [s['code'] for s in result.signals])

    def test_proxy_flag_from_settings(self):
        from fraud import service
        from fraud.models import BlocklistEntry

        service.add_block(BlocklistEntry.Kind.ANONYMIZER, '185.220.100.0/22', None)
        request = RequestFactory().post('/', HTTP_USER_AGENT='Mozilla/5.0', REMOTE_ADDR='185.220.101.5')
        self.assertIn('anonymizer', [s['code'] for s in engine.assess(
            FraudEvent.Kind.PAYMENT, request=request, record=False, count_velocity=False).signals])
        FraudSettings.objects.create(monitor_threshold=31, challenge_threshold=61, hold_threshold=81, flag_proxies=False)
        self.assertNotIn('anonymizer', [s['code'] for s in engine.assess(
            FraudEvent.Kind.PAYMENT, request=request, record=False, count_velocity=False).signals])

    def test_validation(self):
        with self.assertRaisesMessage(config.FraudSettingsError, 'must increase'):
            config.parse_form(_form(monitor_threshold='70', challenge_threshold='60'))
        with self.assertRaisesMessage(config.FraudSettingsError, 'between 0 and 100'):
            config.parse_form(_form(w_blocklisted='150'))
        with self.assertRaisesMessage(config.FraudSettingsError, 'whole number'):
            config.parse_form(_form(l_ip_velocity='abc'))
        with self.assertRaisesMessage(config.FraudSettingsError, 'must be above'):
            config.parse_form(_form(l_ip_velocity='40', l_ip_velocity_high='30'))
        with self.assertRaisesMessage(config.FraudSettingsError, 'between 1 and'):
            config.parse_form(_form(l_device_velocity='0'))
        self.assertEqual(config.parse_form(_form())['weights']['blocklisted'], 60)

    def test_singleton_and_cache_invalidation(self):
        self.assertEqual(config.current().hold_threshold, 81)  # caches "absent"
        FraudSettings(monitor_threshold=5, challenge_threshold=6, hold_threshold=7).save()
        FraudSettings(monitor_threshold=5, challenge_threshold=6, hold_threshold=70).save()
        self.assertEqual(FraudSettings.objects.count(), 1)
        self.assertEqual(config.current().hold_threshold, 70)
        FraudSettings.objects.get().delete()
        self.assertEqual(config.current().hold_threshold, 81)


class FraudSettingsPageTests(TestCase):
    def setUp(self):
        self.admin = make_user('boss', staff=True, superuser=True)
        self.url = reverse('fraud:settings')

    def test_only_platform_admins(self):
        analyst = make_user('analyst')
        org = make_org('Org')
        grant(analyst, 'FRAUD_ANALYST', org)
        make_event(org=org, institutional=False)
        organizer = make_user('organizer')
        grant(organizer, 'ORGANIZER', org)
        for user in (analyst, organizer):
            self.client.force_login(user)
            self.assertEqual(self.client.get(self.url).status_code, 403)
            self.assertEqual(self.client.post(self.url, _form()).status_code, 403)
        self.assertFalse(FraudSettings.objects.exists())
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)  # login

    def test_admin_sees_defaults_and_sidebar_link(self):
        self.client.force_login(self.admin)
        page = self.client.get(self.url)
        self.assertContains(page, 'Fraud settings')
        self.assertContains(page, 'name="w_disposable_email"')
        self.assertContains(page, 'name="l_anomaly_devices"')
        self.assertContains(page, 'Using the defaults')
        self.assertContains(self.client.get(reverse('dashboard')), reverse('fraud:settings'))

    def test_admin_saves_and_it_is_audited(self):
        self.client.force_login(self.admin)
        response = self.client.post(self.url, _form(hold_threshold='75', w_disposable_email='50', l_high_amount='500'))
        self.assertRedirects(response, self.url)
        row = FraudSettings.objects.get()
        self.assertEqual((row.hold_threshold, row.weights['disposable_email'], row.limits['high_amount'], row.updated_by),
                         (75, 50, 500, self.admin))
        self.assertEqual(engine.decide(76), 'HOLD')
        entry = AuditEvent.objects.filter(event_type='FRAUD_SETTINGS_UPDATED').get()
        self.assertEqual(entry.changes['hold'], {'old': 81, 'new': 75})
        self.assertContains(self.client.get(self.url), 'Customized')

    def test_invalid_form_shows_error_and_saves_nothing(self):
        self.client.force_login(self.admin)
        response = self.client.post(self.url, _form(monitor_threshold='90'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'must increase')
        self.assertContains(response, 'value="90"')  # keeps what was typed
        self.assertFalse(FraudSettings.objects.exists())

    def test_unchecked_proxy_box_turns_flagging_off(self):
        self.client.force_login(self.admin)
        data = _form()
        data.pop('flag_proxies')
        self.client.post(self.url, data)
        self.assertFalse(config.current().flag_proxies)

    def test_reset_to_defaults(self):
        self.client.force_login(self.admin)
        self.client.post(self.url, _form(hold_threshold='90'))
        self.client.post(self.url, {'action': 'reset'})
        self.assertFalse(FraudSettings.objects.exists())
        self.assertEqual(config.current().hold_threshold, 81)
        self.assertTrue(AuditEvent.objects.filter(event_type='FRAUD_SETTINGS_RESET').exists())

    def test_alerts_page_shows_live_thresholds(self):
        FraudSettings.objects.create(monitor_threshold=25, challenge_threshold=55, hold_threshold=77)
        self.client.force_login(self.admin)
        page = self.client.get(reverse('fraud:alerts'))
        self.assertContains(page, 'from 77 held for review')
