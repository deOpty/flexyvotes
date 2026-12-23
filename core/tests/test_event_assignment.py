"""Item 5: platform admins assign existing organizers to events / elections
with a chosen role, so they can help oversee them."""
from datetime import timedelta

from django.test import TestCase
from django.urls import reverse

from core import tenancy
from core.models import AuditEvent, RoleAssignment
from core.rbac import events_for_user, has_perm
from core.tests.factories import add_position, grant, make_event, make_org, make_user
from core.tests.test_organizer_access import approved_organizer
from notifications.models import Notification
from voting.models import Event, Profile


class EventAssignmentTests(TestCase):
    def setUp(self):
        self.admin = make_user('platform', staff=True, superuser=True)
        self.owner, self.owner_org = approved_organizer('owner', admin=self.admin)
        self.helper, _ = approved_organizer('helper', admin=self.admin)
        self.event = make_event(org=self.owner_org, organizer=self.owner, institutional=False,
                                status=Event.Status.OPEN)
        _, (self.alice, *_r) = add_position(self.event, 'Best Act')
        self.other_event = make_event(org=self.owner_org, organizer=self.owner, institutional=False, title='Other show')
        self.team_url = reverse('elections:console_team', args=[self.event.pk])

    def assign(self, role='ORGANIZER', user=None):
        self.client.force_login(self.admin)
        return self.client.post(self.team_url, {'action': 'assign', 'user': (user or self.helper).pk, 'role': role})

    def test_helper_has_no_access_before_assignment(self):
        self.assertFalse(has_perm(self.helper, 'election.view', self.event))
        self.client.force_login(self.helper)
        self.assertEqual(self.client.get(reverse('elections:console_overview', args=[self.event.pk])).status_code, 403)

    def test_assign_as_organizer_gives_organizer_rights_on_that_event_only(self):
        response = self.assign('ORGANIZER')
        self.assertRedirects(response, self.team_url)
        assignment = RoleAssignment.objects.get(user=self.helper, event=self.event)
        self.assertEqual((assignment.role.code, assignment.granted_by), ('ORGANIZER', self.admin))
        self.assertIn(self.event, events_for_user(self.helper))
        self.assertNotIn(self.other_event, events_for_user(self.helper))
        self.assertTrue(has_perm(self.helper, 'candidate.edit', self.event))
        self.assertFalse(has_perm(self.helper, 'election.pause', self.event))
        self.client.force_login(self.helper)
        self.assertEqual(self.client.get(reverse('elections:console_overview', args=[self.event.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('edit_candidate', args=[self.alice.pk])).status_code, 200)
        self.assertContains(self.client.get(reverse('dashboard')), 'Star Search Season 5')
        # Still no admin powers: pausing is refused.
        self.client.post(reverse('elections:console_transition', args=[self.event.pk]), {'action': 'pause'})
        self.event.refresh_from_db()
        self.assertEqual(self.event.status, Event.Status.OPEN)

    def test_assign_as_election_admin_allows_pause(self):
        self.assign('ELECTION_ADMIN')
        self.assertTrue(has_perm(self.helper, 'election.pause', self.event))
        self.client.force_login(self.helper)
        self.client.post(reverse('elections:console_transition', args=[self.event.pk]),
                         {'action': 'pause', 'reason': 'Organizer away'})
        self.event.refresh_from_db()
        self.assertEqual(self.event.status, Event.Status.PAUSED)

    def test_notified_and_audited(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.assign('ELECTION_OFFICER')
        note = Notification.objects.filter(user=self.helper, template='event_assigned', channel='IN_APP').get()
        self.assertEqual(note.context['role'], 'Election Officer')
        self.assertTrue(Notification.objects.filter(user=self.helper, template='event_assigned', channel='EMAIL').exists())
        self.assertTrue(AuditEvent.objects.filter(event_type='EVENT_ASSIGNMENT_GRANTED', election_id=self.event.pk).exists())

    def test_remove_revokes_access(self):
        self.assign('ORGANIZER')
        assignment = RoleAssignment.objects.get(user=self.helper, event=self.event)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.team_url, {'action': 'remove', 'assignment': assignment.pk})
        self.assertFalse(RoleAssignment.objects.filter(pk=assignment.pk).exists())
        self.helper.refresh_from_db()
        self.assertFalse(has_perm(self.helper, 'election.view', self.event))
        self.assertTrue(AuditEvent.objects.filter(event_type='EVENT_ASSIGNMENT_REVOKED').exists())
        self.assertTrue(Notification.objects.filter(user=self.helper, template='event_unassigned').exists())

    def test_only_approved_organizers_and_valid_roles(self):
        stranger = make_user('stranger')
        self.assign('ORGANIZER', user=stranger)
        pending = make_user('pending')
        Profile.objects.create(user=pending, is_approved_organizer=False)
        self.assign('ORGANIZER', user=pending)
        for bad_role in ('SUPER_ADMIN', 'ORG_ADMIN', 'VOTER', 'NOPE'):
            self.assign(bad_role)
        self.assertFalse(RoleAssignment.objects.filter(event=self.event).exists())

    def test_duplicate_assignment_is_reported(self):
        self.assign('ORGANIZER')
        response = self.client.post(self.team_url, {'action': 'assign', 'user': self.helper.pk, 'role': 'ORGANIZER'},
                                    follow=True)
        self.assertContains(response, 'already has the Organizer role')
        self.assertEqual(RoleAssignment.objects.filter(user=self.helper, event=self.event).count(), 1)

    def test_non_platform_admins_cannot_assign(self):
        org_admin = make_user('orgadmin')
        grant(org_admin, 'ORG_ADMIN', self.owner_org)
        for user in (self.owner, org_admin):
            self.client.force_login(user)
            self.assertEqual(self.client.get(self.team_url).status_code, 403)
            self.client.post(self.team_url, {'action': 'assign', 'user': self.helper.pk, 'role': 'ORGANIZER'})
            self.client.post(reverse('console:organizers'), {'action': 'assign', 'user': self.helper.pk,
                                                             'event': self.event.pk, 'role': 'ORGANIZER'})
        self.assertFalse(RoleAssignment.objects.filter(user=self.helper, event=self.event).exists())
        from django.core.exceptions import PermissionDenied

        with self.assertRaises(PermissionDenied):
            tenancy.assign_to_event(self.event, self.helper, 'ORGANIZER', self.owner)

    def test_team_tab_only_for_platform_admins(self):
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse('elections:console_overview', args=[self.event.pk])), self.team_url)
        self.client.force_login(self.owner)
        self.assertNotContains(self.client.get(reverse('elections:console_overview', args=[self.event.pk])), self.team_url)

    def test_team_page_lists_main_organizer_and_assignees(self):
        self.assign('FINANCE_OFFICER')
        page = self.client.get(self.team_url)
        self.assertContains(page, 'Main organizer (creator)')
        self.assertContains(page, 'helper')
        self.assertContains(page, 'Finance Officer')

    def test_assign_and_unassign_from_organizer_approvals_page(self):
        self.client.force_login(self.admin)
        url = reverse('console:organizers')
        self.client.post(url, {'action': 'assign', 'user': self.helper.pk, 'event': self.other_event.pk,
                               'role': 'CANDIDATE_MANAGER'})
        assignment = RoleAssignment.objects.get(user=self.helper, event=self.other_event)
        self.assertEqual(assignment.role.code, 'CANDIDATE_MANAGER')
        page = self.client.get(url)
        self.assertContains(page, 'Other show')
        self.assertContains(page, 'Candidate Manager')
        self.client.post(url, {'action': 'unassign', 'assignment': assignment.pk})
        self.assertFalse(RoleAssignment.objects.filter(pk=assignment.pk).exists())

    def test_assignment_works_for_institutional_elections(self):
        org = make_org('University')
        election = make_event(org=org, institutional=True, start_offset=timedelta(days=1))
        self.client.force_login(self.admin)
        self.client.post(reverse('elections:console_team', args=[election.pk]),
                         {'action': 'assign', 'user': self.helper.pk, 'role': 'ELECTION_OFFICER'})
        self.assertTrue(has_perm(self.helper, 'voter.credentials', election))
        self.assertFalse(has_perm(self.helper, 'voter.credentials', self.event))
