"""Item 4: contestant export (CSV / Excel) and PNG flyers (single, or a ZIP
grouped by category) in the event's theme with its logo and sponsors."""
import csv
import io
import shutil
import tempfile
import zipfile
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook
from PIL import Image

from core.models import AuditEvent
from core.tests.factories import PASSWORD, add_position, grant, make_event, make_org, make_user
from core.tests.test_organizer_access import approved_organizer
from voting import flyers
from voting.models import Candidate, Event, EventSponsor, VoteTransaction

MEDIA = tempfile.mkdtemp(prefix='fv-flyers-')


def png_upload(name='logo.png', size=(300, 120), color=(200, 30, 30)):
    buffer = io.BytesIO()
    Image.new('RGB', size, color).save(buffer, 'PNG')
    return SimpleUploadedFile(name, buffer.getvalue(), content_type='image/png')


@override_settings(MEDIA_ROOT=MEDIA, SITE_URL='https://vote.example.com', USSD_DIAL_CODE='')
class FlyerFixture(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        self.admin = make_user('platform', staff=True, superuser=True)
        self.organizer, org = approved_organizer(admin=self.admin)
        self.event = make_event(org=org, organizer=self.organizer, institutional=False, status=Event.Status.OPEN,
                                title='Campus Awards', primary_color='#1B3A6B', accent_color='#F4B400',
                                vote_price=Decimal('1.50'))
        self.singers, (self.alice, self.bob, self.chidi) = add_position(self.event, 'Best Singer')
        self.dancers, (self.dee,) = add_position(self.event, 'Best Dancer', candidates=('Dee',))
        self.loner = Candidate.objects.create(event=self.event, name='No Category')
        self.client.login(username='organizer', password=PASSWORD)


class FlyerPageTests(FlyerFixture):
    def test_page_lists_contestants_categories_and_downloads(self):
        page = self.client.get(reverse('event_flyers', args=[self.event.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Flyers & export')
        self.assertContains(page, reverse('flyers_zip', args=[self.event.pk]) + f'?category={self.singers.pk}')
        self.assertContains(page, reverse('flyers_zip', args=[self.event.pk]) + '?category=none')
        self.assertContains(page, reverse('candidate_flyer', args=[self.event.pk, self.alice.pk]))
        self.assertContains(page, reverse('export_contestants', args=[self.event.pk]) + '?format=xlsx')

    def test_outsider_and_other_events_are_refused(self):
        make_user('nobody')
        self.client.login(username='nobody', password=PASSWORD)
        for url in (reverse('event_flyers', args=[self.event.pk]), reverse('flyers_zip', args=[self.event.pk]),
                    reverse('candidate_flyer', args=[self.event.pk, self.alice.pk]),
                    reverse('export_contestants', args=[self.event.pk])):
            self.assertEqual(self.client.get(url).status_code, 403)
        self.client.login(username='organizer', password=PASSWORD)
        other = make_event(institutional=False)
        _, (stranger, *_rest) = add_position(other, 'X')
        self.assertEqual(self.client.get(reverse('candidate_flyer', args=[self.event.pk, stranger.pk])).status_code, 404)


class FlyerImageTests(FlyerFixture):
    def test_single_flyer_png(self):
        response = self.client.get(reverse('candidate_flyer', args=[self.event.pk, self.alice.pk]))
        self.assertEqual(response['Content-Type'], 'image/png')
        self.assertIn('attachment;', response['Content-Disposition'])
        self.assertIn(f'Alice-{self.alice.nominee_code}.png', response['Content-Disposition'])
        image = Image.open(io.BytesIO(response.content))
        self.assertEqual(image.size, (1080, 1350))
        # Theme colour at the top of the flyer.
        r, g, b = image.convert('RGB').getpixel((5, 5))
        self.assertLess(abs(r - 0x1B) + abs(g - 0x3A) + abs(b - 0x6B), 40)
        inline = self.client.get(reverse('candidate_flyer', args=[self.event.pk, self.alice.pk]) + '?inline=1')
        self.assertIn('inline;', inline['Content-Disposition'])

    def test_zip_of_all_flyers_is_grouped_by_category(self):
        Candidate.objects.filter(pk=self.chidi.pk).update(status=Candidate.Status.WITHDRAWN)
        response = self.client.get(reverse('flyers_zip', args=[self.event.pk]))
        self.assertEqual(response['Content-Type'], 'application/zip')
        self.assertIn('Campus-Awards-flyers.zip', response['Content-Disposition'])
        names = zipfile.ZipFile(io.BytesIO(response.content)).namelist()
        self.assertEqual(sorted(names), sorted([
            f'Best-Singer/Alice-{self.alice.nominee_code}.png', f'Best-Singer/Bob-{self.bob.nominee_code}.png',
            f'Best-Dancer/Dee-{self.dee.nominee_code}.png',
            f'Uncategorized/No-Category-{self.loner.nominee_code}.png']))  # withdrawn Chidi left out
        archive = zipfile.ZipFile(io.BytesIO(response.content))
        self.assertEqual(Image.open(io.BytesIO(archive.read(names[0]))).size, (1080, 1350))
        self.assertTrue(AuditEvent.objects.filter(event_type='FLYERS_EXPORTED').exists())

    def test_zip_of_one_category(self):
        response = self.client.get(reverse('flyers_zip', args=[self.event.pk]), {'category': self.dancers.pk})
        names = zipfile.ZipFile(io.BytesIO(response.content)).namelist()
        self.assertEqual(names, [f'Best-Dancer/Dee-{self.dee.nominee_code}.png'])
        self.assertIn('Campus-Awards-Best-Dancer-flyers.zip', response['Content-Disposition'])
        response = self.client.get(reverse('flyers_zip', args=[self.event.pk]), {'category': 'none'})
        self.assertEqual(len(zipfile.ZipFile(io.BytesIO(response.content)).namelist()), 1)
        other = make_event(institutional=False)
        foreign, _ = add_position(other, 'Foreign')
        self.assertEqual(self.client.get(reverse('flyers_zip', args=[self.event.pk]),
                                         {'category': foreign.pk}).status_code, 404)

    def test_flyer_renders_with_logo_background_photo_and_sponsors(self):
        self.event.logo = png_upload('logo.png')
        self.event.background_image = png_upload('bg.png', (1200, 900), (10, 80, 10))
        self.event.save()
        self.alice.image = png_upload('alice.png', (600, 800), (180, 140, 120))
        self.alice.save()
        for i in range(3):
            EventSponsor.objects.create(event=self.event, name=f'Sponsor {i}', logo=png_upload(f's{i}.png'))
        data = flyers.render_flyer(Candidate.objects.select_related('event', 'category').get(pk=self.alice.pk))
        self.assertEqual(Image.open(io.BytesIO(data)).size, (1080, 1350))

    def test_institutional_flyer_links_to_the_ballot(self):
        event = make_event(institutional=True, status=Event.Status.OPEN)
        _, (cand, *_rest) = add_position(event, 'President')
        self.assertTrue(flyers.voting_link(cand).endswith(reverse('elections:vote_start', args=[event.pk])))
        self.assertEqual(flyers.ussd_line(cand), '')
        self.assertEqual(Image.open(io.BytesIO(flyers.render_flyer(cand))).size, (1080, 1350))

    def test_voting_link_and_ussd_line(self):
        self.assertEqual(flyers.voting_link(self.alice),
                         'https://vote.example.com' + reverse('payments:pay', args=[self.event.pk, self.alice.pk]))
        self.assertEqual(flyers.ussd_line(self.alice), '')  # no code anywhere: web link only
        with self.settings(USSD_DIAL_CODE='*920*1#'):
            self.assertEqual(flyers.ussd_line(self.alice), f'Dial *920*1#, choose 1 (Vote) and enter {self.alice.nominee_code}')
            self.event.ussd_code = '*713*44#'
            self.assertIn('*713*44#', flyers.ussd_line(self.alice))


class BrandingTests(FlyerFixture):
    def post(self, data):
        return self.client.post(reverse('event_flyers', args=[self.event.pk]), data, follow=True)

    def test_logo_and_ussd_code(self):
        self.post({'action': 'branding', 'logo': png_upload(), 'ussd_code': '*920*55#'})
        self.event.refresh_from_db()
        self.assertTrue(self.event.logo)
        self.assertEqual(self.event.ussd_code, '*920*55#')
        self.assertEqual(self.event.ussd_dial_code, '*920*55#')
        self.assertTrue(AuditEvent.objects.filter(event_type='EVENT_BRANDING_UPDATED').exists())
        self.post({'action': 'branding', 'remove_logo': '1', 'ussd_code': ''})
        self.event.refresh_from_db()
        self.assertFalse(self.event.logo)
        with self.settings(USSD_DIAL_CODE='*1#'):
            self.assertEqual(self.event.ussd_dial_code, '*1#')

    def test_bad_input_is_rejected(self):
        page = self.post({'action': 'branding', 'ussd_code': 'call me'})
        self.assertContains(page, 'only contain digits')
        bogus = SimpleUploadedFile('logo.png', b'not an image', content_type='image/png')
        self.post({'action': 'branding', 'logo': bogus})
        self.event.refresh_from_db()
        self.assertFalse(self.event.logo)
        self.assertEqual(self.event.ussd_code, '')

    def test_sponsors_add_limit_and_remove(self):
        for i in range(flyers.MAX_SPONSORS):
            self.post({'action': 'add_sponsor', 'name': f'Sponsor {i}', 'logo': png_upload(f's{i}.png')})
        self.assertEqual(self.event.sponsors.count(), flyers.MAX_SPONSORS)
        page = self.post({'action': 'add_sponsor', 'name': 'One too many', 'logo': png_upload('x.png')})
        self.assertContains(page, 'at most')
        self.assertEqual(self.event.sponsors.count(), flyers.MAX_SPONSORS)
        sponsor = self.event.sponsors.first()
        self.post({'action': 'remove_sponsor', 'sponsor_id': sponsor.pk})
        self.assertFalse(EventSponsor.objects.filter(pk=sponsor.pk).exists())

    def test_view_only_users_cannot_change_branding(self):
        viewer = make_user('viewer')
        grant(viewer, 'ELECTION_AUDITOR', event=self.event)
        self.client.login(username='viewer', password=PASSWORD)
        self.assertEqual(self.client.get(reverse('event_flyers', args=[self.event.pk])).status_code, 200)
        response = self.client.post(reverse('event_flyers', args=[self.event.pk]), {'action': 'branding', 'ussd_code': '*1#'})
        self.assertEqual(response.status_code, 403)
        self.event.refresh_from_db()
        self.assertEqual(self.event.ussd_code, '')


class ContestantExportTests(FlyerFixture):
    def setUp(self):
        super().setUp()
        VoteTransaction.objects.create(candidate=self.alice, voter_email='a@x.com', amount=Decimal('15'),
                                       paystack_reference='R1', status='Success', number_of_votes=10)
        VoteTransaction.objects.create(candidate=self.alice, voter_email='b@x.com', amount=0, paystack_reference='R2',
                                       status='Success', vote_type='Tie-Breaker', number_of_votes=2)
        VoteTransaction.objects.create(candidate=self.alice, voter_email='c@x.com', amount=Decimal('3'),
                                       paystack_reference='R3', status='Failed', number_of_votes=99)
        self.alice.affiliation = '=HYPERLINK("http://evil")'
        self.alice.save()

    def rows(self, response):
        return list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))

    def test_csv_with_votes_for_users_who_may_see_them(self):
        response = self.client.get(reverse('export_contestants', args=[self.event.pk]), {'format': 'csv'})
        self.assertIn('Campus-Awards-contestants.csv', response['Content-Disposition'])
        rows = self.rows(response)
        self.assertEqual(rows[0], ['Category', 'Name', 'Nominee code', 'Status', 'Affiliation', 'Voting link', 'Votes',
                                   'Tie-breaker votes'])
        alice = next(r for r in rows if r[1] == 'Alice')
        self.assertEqual(alice[0], 'Best Singer')
        self.assertEqual(alice[2], self.alice.nominee_code)
        self.assertTrue(alice[5].startswith('http'))
        self.assertTrue(alice[5].endswith(reverse('payments:pay', args=[self.event.pk, self.alice.pk])))
        self.assertEqual(alice[6:], ['10', '2'])  # failed payments are not counted
        self.assertEqual(alice[4], "'=HYPERLINK(\"http://evil\")")  # formula neutralised
        self.assertTrue(any(r[0] == 'Uncategorized' and r[1] == 'No Category' for r in rows))
        self.assertEqual(len(rows), 6)
        self.assertTrue(AuditEvent.objects.filter(event_type='CONTESTANTS_EXPORTED').exists())

    def test_no_vote_columns_without_vote_permission(self):
        manager = make_user('manager')
        grant(manager, 'CANDIDATE_MANAGER', event=self.event)
        self.client.login(username='manager', password=PASSWORD)
        rows = self.rows(self.client.get(reverse('export_contestants', args=[self.event.pk])))
        self.assertEqual(rows[0][-1], 'Voting link')

    def test_institutional_export_never_includes_votes(self):
        owner = make_user('owner')
        org = make_org('Uni', admin=owner)
        event = make_event(org=org, institutional=True)
        add_position(event, 'President')
        self.client.login(username='owner', password=PASSWORD)
        rows = self.rows(self.client.get(reverse('export_contestants', args=[event.pk])))
        self.assertNotIn('Votes', rows[0])
        self.assertEqual(len(rows), 4)

    def test_excel_export(self):
        response = self.client.get(reverse('export_contestants', args=[self.event.pk]), {'format': 'xlsx'})
        self.assertIn('spreadsheetml', response['Content-Type'])
        sheet = load_workbook(io.BytesIO(response.content)).active
        header = [c.value for c in sheet[1]]
        self.assertEqual(header[:3], ['Category', 'Name', 'Nominee code'])
        rows = {row[1].value: row for row in sheet.iter_rows(min_row=2)}
        self.assertEqual(rows['Alice'][6].value, 10)
        self.assertEqual(rows['Alice'][4].data_type, 's')  # text, never a formula
        self.assertTrue(rows['Alice'][4].value.startswith("'="))
