"""Candidate editing: bulk-added candidates are editable (item 7) and nominee
codes are locked once voting starts (item 8)."""
from datetime import timedelta

from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.models import AuditEvent
from core.tests.factories import add_position, grant, make_event, make_org, make_user
from voting.models import Candidate, Category, Event, NomineeCodeLocked


def _edit_form(candidate, **overrides):
    data = {'name': candidate.name, 'category': candidate.category_id or '', 'nominee_code': candidate.nominee_code or '',
            'status': candidate.status, 'affiliation': '', 'email': '', 'bio': '', 'manifesto': ''}
    data.update(overrides)
    return data


class BulkAddedCandidatesAreEditableTests(TestCase):
    """Regression: editing a candidate without a photo crashed (500) in the audit snapshot."""

    def setUp(self):
        self.admin = make_user('boss', staff=True, superuser=True)
        self.organizer = make_user('organizer')
        self.org = make_org('Org')
        grant(self.organizer, 'ORGANIZER', self.org)

    def _bulk_then_edit(self, user, event):
        self.client.force_login(user)
        category = Category.objects.create(event=event, name='Best Act')
        response = self.client.post(reverse('bulk_add_candidates', args=[event.pk]),
                                    {'bulk_category': category.pk, 'bulk_names': 'Ama\nKojo\nEsi'})
        self.assertEqual(response.status_code, 302)
        candidate = Candidate.objects.get(event=event, name='Kojo')
        self.assertFalse(candidate.image)
        self.assertEqual(self.client.get(reverse('edit_candidate', args=[candidate.pk])).status_code, 200)
        response = self.client.post(reverse('edit_candidate', args=[candidate.pk]),
                                    _edit_form(candidate, name='Kojo Mensah', affiliation='Team Gold', bio='Singer'))
        self.assertRedirects(response, reverse('elections:console_ballot', args=[event.pk]), fetch_redirect_response=False)
        candidate.refresh_from_db()
        self.assertEqual((candidate.name, candidate.affiliation, candidate.bio), ('Kojo Mensah', 'Team Gold', 'Singer'))
        change = AuditEvent.objects.filter(event_type='ELECTION_CANDIDATE_UPDATED').latest('pk')
        self.assertEqual(change.changes['name'], {'old': 'Kojo', 'new': 'Kojo Mensah'})
        return candidate

    def test_admin_can_edit_bulk_added_contestant(self):
        event = make_event(institutional=False, status=Event.Status.OPEN)
        self._bulk_then_edit(self.admin, event)

    def test_organizer_can_edit_bulk_added_candidate(self):
        event = make_event(org=self.org, organizer=self.organizer, institutional=False)
        self._bulk_then_edit(self.organizer, event)

    def test_institutional_bulk_added_candidate_editable_in_draft(self):
        event = make_event(org=self.org, organizer=self.organizer, institutional=True)
        self._bulk_then_edit(self.organizer, event)

    def test_editing_event_without_images_works(self):
        event = make_event(org=self.org, organizer=self.organizer, institutional=False)
        self.client.force_login(self.organizer)
        start = timezone.localtime(timezone.now() + timedelta(days=1))
        end = start + timedelta(days=2)
        response = self.client.post(reverse('edit_event', args=[event.pk]), {
            'title': 'Renamed show', 'voting_mode': event.voting_mode, 'timezone': 'Africa/Accra', 'currency': 'GHS',
            'start_date_date': start.strftime('%Y-%m-%d'), 'start_date_time': '10:00',
            'end_date_date': end.strftime('%Y-%m-%d'), 'end_date_time': '10:00', 'vote_price': '1.00'})
        self.assertEqual(response.status_code, 302)
        event.refresh_from_db()
        self.assertEqual(event.title, 'Renamed show')

    def test_snapshot_handles_empty_and_filled_files(self):
        from django.core.files.base import ContentFile

        from core import audit

        event = make_event(institutional=False)
        candidate = Candidate.objects.create(event=event, name='No photo')
        self.assertEqual(audit.snapshot(candidate, ['image', 'name']), {'image': None, 'name': 'No photo'})
        candidate.image.save('p.png', ContentFile(b'\x89PNG fake'), save=False)
        self.assertTrue(audit.snapshot(candidate, ['image'])['image'].startswith('candidate_images/'))
        candidate.image.delete(save=False)


class NomineeCodeLockTests(TestCase):
    def setUp(self):
        self.admin = make_user('boss', staff=True, superuser=True)
        self.client.force_login(self.admin)

    def _event(self, status, **kwargs):
        event = make_event(institutional=False, status=status, **kwargs)
        _, (alice, *_rest) = add_position(event, 'Best Act')
        return event, alice

    def test_code_editable_before_voting_starts(self):
        for status in (Event.Status.DRAFT, Event.Status.APPROVED):
            event, alice = self._event(status, start_offset=timedelta(days=1))
            self.assertFalse(event.nominee_codes_locked)
            self.client.post(reverse('edit_candidate', args=[alice.pk]), _edit_form(alice, nominee_code=f'NEW{status[:3]}'))
            alice.refresh_from_db()
            self.assertEqual(alice.nominee_code, f'NEW{status[:3]}')

    def test_code_locked_while_open_and_paused(self):
        for status in (Event.Status.OPEN, Event.Status.PAUSED):
            event, alice = self._event(status)
            original = alice.nominee_code
            self.assertTrue(event.nominee_codes_locked)
            response = self.client.post(reverse('edit_candidate', args=[alice.pk]), _edit_form(alice, nominee_code='HACK1'))
            self.assertIn(NomineeCodeLocked.message, [str(m) for m in get_messages(response.wsgi_request)])
            alice.refresh_from_db()
            self.assertEqual(alice.nominee_code, original)

    def test_other_fields_still_editable_while_open_and_blank_code_keeps_original(self):
        event, alice = self._event(Event.Status.OPEN)
        original = alice.nominee_code
        page = self.client.get(reverse('edit_candidate', args=[alice.pk]))
        self.assertContains(page, 'readonly')
        self.assertContains(page, 'Locked: voting has started')
        # A blank code used to regenerate a new one; once locked it keeps the original.
        self.client.post(reverse('edit_candidate', args=[alice.pk]), _edit_form(alice, name='Alice B', nominee_code=''))
        alice.refresh_from_db()
        self.assertEqual((alice.name, alice.nominee_code), ('Alice B', original))

    def test_lock_survives_close_and_restart(self):
        event, _ = self._event(Event.Status.CLOSED)
        self.assertTrue(event.nominee_codes_locked)
        # Restarted back to SCHEDULED: it was opened before, so codes stay locked.
        Event.objects.filter(pk=event.pk).update(status=Event.Status.SCHEDULED, opened_at=timezone.now() - timedelta(days=1),
                                                 start_date=timezone.now() + timedelta(days=1))
        event.refresh_from_db()
        self.assertTrue(event.nominee_codes_locked)

    def test_scheduled_past_start_is_locked(self):
        event, _ = self._event(Event.Status.SCHEDULED, start_offset=timedelta(minutes=-5))
        self.assertTrue(event.nominee_codes_locked)
        future, _ = self._event(Event.Status.SCHEDULED, start_offset=timedelta(days=2))
        self.assertFalse(future.nominee_codes_locked)

    def test_model_guard_blocks_any_other_path(self):
        _, alice = self._event(Event.Status.OPEN)
        alice.nominee_code = 'ZZ999'
        with self.assertRaises(NomineeCodeLocked):
            alice.save()
        with self.assertRaises(ValidationError):
            alice.full_clean()

    def test_new_candidate_added_during_paid_voting_still_gets_code(self):
        event, _ = self._event(Event.Status.OPEN)
        late = Candidate.objects.create(event=event, name='Late entry', category=event.categories.first())
        self.assertTrue(late.nominee_code)

    def test_organizer_also_blocked(self):
        organizer = make_user('org2')
        org = make_org('O2')
        grant(organizer, 'ORGANIZER', org)
        event = make_event(org=org, organizer=organizer, institutional=False, status=Event.Status.OPEN)
        _, (alice, *_r) = add_position(event, 'Cat')
        original = alice.nominee_code
        self.client.force_login(organizer)
        self.client.post(reverse('edit_candidate', args=[alice.pk]), _edit_form(alice, nominee_code='ORG99'))
        alice.refresh_from_db()
        self.assertEqual(alice.nominee_code, original)
