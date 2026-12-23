"""Contestant flyers (PNG, one per contestant, ZIP grouped by category) and
the contestant export (CSV / Excel)."""
import csv
import io
import re
import zipfile

from django.conf import settings
from django.db.models import Q, Sum
from django.urls import reverse
from django.utils import timezone

from . import imaging
from .models import Candidate, VoteTransaction

WIDTH, HEIGHT = 1080, 1350
UNCATEGORIZED = 'Uncategorized'
MAX_SPONSORS = 6


def base_url(request=None):
    from core.utils import public_base_url

    return public_base_url(request).rstrip('/')


def voting_link(candidate, request=None):
    """Where a supporter votes for this contestant."""
    event = candidate.event
    if event.is_paid:
        return f"{base_url(request)}{reverse('payments:pay', args=[event.pk, candidate.pk])}"
    return f"{base_url(request)}{reverse('elections:vote_start', args=[event.pk])}"


def short_link(url):
    return re.sub(r'^https?://(www\.)?', '', url).rstrip('/')


def ussd_line(candidate):
    code = candidate.event.ussd_dial_code
    if not (code and candidate.event.is_paid and candidate.nominee_code):
        return ''
    return f'Dial {code}, choose 1 (Vote) and enter {candidate.nominee_code}'


def _date_range_text(event):
    start, end = timezone.localtime(event.start_date), timezone.localtime(event.end_date)
    if start.date() == end.date():
        return f"{start.strftime('%d %b %Y')}, {start.strftime('%I:%M %p').lstrip('0')} to {end.strftime('%I:%M %p').lstrip('0')}"
    return f"{start.strftime('%d %b %Y')} to {end.strftime('%d %b %Y')}"


def safe_filename(text, fallback='file'):
    cleaned = re.sub(r'[^A-Za-z0-9._ -]+', '', text or '').strip().replace(' ', '-')
    return (re.sub(r'-{2,}', '-', cleaned)[:60].strip('-.') or fallback)


def flyer_filename(candidate):
    return f"{safe_filename(candidate.name, 'contestant')}-{candidate.nominee_code or candidate.pk}.png"


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
class Branding:
    """Images shared by every flyer of an event, loaded once per export."""

    def __init__(self, event):
        self.event = event
        self.primary = imaging.hex_rgb(event.primary_color)
        self.accent = imaging.hex_rgb(event.accent_color, default=(255, 215, 0))
        self.background = imaging.open_upload(event.background_image, 'RGB')
        self.logo = imaging.open_upload(event.logo)
        self.sponsors = [img for img in (imaging.open_upload(s.logo) for s in event.sponsors.all()[:MAX_SPONSORS])
                         if img is not None]
        self._backdrop = None

    def backdrop(self):
        if self._backdrop is None:
            top, bottom = imaging.shade(self.primary, 0.95), imaging.shade(self.primary, 0.35)
            canvas = imaging.gradient(WIDTH, HEIGHT, top, bottom)
            if self.background is not None:
                photo = imaging.cover(self.background, WIDTH, HEIGHT)
                tint = imaging.gradient(WIDTH, HEIGHT, imaging.shade(self.primary, 0.6), imaging.shade(self.primary, 0.25))
                canvas = imaging.Image.blend(photo, tint, 0.72)
            self._backdrop = canvas
        return self._backdrop.copy()


_UNSET = object()


def render_flyer(candidate, branding=None, request=None, photo=_UNSET):
    """PNG bytes. ``photo`` may be passed pre-loaded (see flyers_zip)."""
    event = candidate.event
    branding = branding or Branding(event)
    primary, accent = branding.primary, branding.accent
    canvas = branding.backdrop()
    draw = imaging.ImageDraw.Draw(canvas)
    white, pad = (255, 255, 255), 70
    institutional = event.is_institutional

    # Bottom-up fixed blocks: sponsors band, how-to-vote card.
    band_h = 118 if branding.sponsors else 54
    band_top = HEIGHT - band_h
    card_bottom = band_top - 18
    card_top = card_bottom - 228

    # Top: logo + event title
    y = 46
    if branding.logo is not None:
        logo = imaging.contain(branding.logo, 300, 96)
        imaging.paste(canvas, logo, ((WIDTH - logo.width) // 2, y))
        y += logo.height + 18
    size = imaging.fit_size(draw, event.title, WIDTH - 2 * pad, 50, 30, bold=True)
    lines = imaging.wrap(draw, event.title.upper(), WIDTH - 2 * pad, size, bold=True, max_lines=2)
    y = imaging.draw_lines(draw, WIDTH // 2, y, lines, size, accent, bold=True)
    y += 10
    imaging.draw_text(draw, (WIDTH // 2, y), 'VOTE FOR' if not institutional else 'CANDIDATE', 28, white, bold=True,
                      anchor='ma')
    y += 48

    # Name / category / code block sits just above the card.
    name_size = imaging.fit_size(draw, candidate.name, WIDTH - 2 * pad, 66, 34, bold=True)
    name_lines = imaging.wrap(draw, candidate.name, WIDTH - 2 * pad, name_size, bold=True, max_lines=2)
    category = candidate.category.name if candidate.category else ''
    show_code = bool(candidate.nominee_code) and not institutional
    block_h = int(name_size * 1.18) * len(name_lines) + (44 if category else 0) + (92 if show_code else 0) + 16
    block_top = card_top - 22 - block_h

    # Photo fills the space between the header and the block; when there is
    # room to spare, photo + block are centred in it.
    diameter = max(200, min(440, block_top - y - 26))
    spare = block_top - y - 26 - diameter
    cx, photo_top = WIDTH // 2, y + max(0, spare // 2)
    block_top = photo_top + diameter + 26 if spare > 0 else block_top
    ring = 10
    draw.ellipse((cx - diameter // 2 - ring, photo_top - ring, cx + diameter // 2 + ring, photo_top + diameter + ring),
                 fill=accent)
    if photo is _UNSET:
        photo = imaging.open_upload(candidate.image)
    if photo is not None:
        imaging.paste(canvas, imaging.circle(photo, diameter), (cx - diameter // 2, photo_top))
    else:
        draw.ellipse((cx - diameter // 2, photo_top, cx + diameter // 2, photo_top + diameter),
                     fill=imaging.shade(primary, 1.35))
        imaging.draw_text(draw, (cx, photo_top + diameter // 2), imaging.initials(candidate.name), diameter // 3,
                          imaging.readable_on(imaging.shade(primary, 1.35)), bold=True, anchor='mm')

    y = block_top
    y = imaging.draw_lines(draw, WIDTH // 2, y, name_lines, name_size, white, bold=True)
    if category:
        cat_size = imaging.fit_size(draw, category, WIDTH - 2 * pad, 32, 18)
        imaging.draw_text(draw, (WIDTH // 2, y + 4), category, cat_size, accent, anchor='ma')
        y += 44
    if show_code:
        label = f'CODE: {candidate.nominee_code}'
        code_w = imaging.text_width(draw, label, 44, bold=True) + 80
        x0 = (WIDTH - code_w) // 2
        draw.rounded_rectangle((x0, y + 12, x0 + code_w, y + 84), radius=36, fill=white)
        imaging.draw_text(draw, (WIDTH // 2, y + 48), label, 44, primary, bold=True, anchor='mm')

    # How to vote card
    draw.rounded_rectangle((pad - 20, card_top, WIDTH - pad + 20, card_bottom), radius=28, fill=white)
    link = voting_link(candidate, request)
    qr_size = card_bottom - card_top - 36
    canvas.paste(imaging.qr(link, qr_size, dark=imaging.shade(primary, 0.5)), (pad, card_top + 18))
    tx = pad + qr_size + 30
    max_w = WIDTH - pad + 10 - tx
    ink, muted = (24, 24, 32), (95, 95, 110)
    ty = card_top + 24
    imaging.draw_text(draw, (tx, ty), 'HOW TO VOTE', 24, primary, bold=True)
    ty += 40
    steps = []
    if institutional:
        steps.append(f'Sign in at {short_link(link)} with your voter credentials.')
    else:
        steps.append(f'Scan the QR code or visit {short_link(link)}')
        usd = ussd_line(candidate)
        if usd:
            steps.append(usd)
        if event.vote_price and event.vote_price > 0:
            steps.append(f'{event.currency} {event.vote_price:,.2f} per vote')
    steps.append(f'Voting: {_date_range_text(event)}')
    for step in steps:
        step_size = imaging.fit_size(draw, step, max_w, 26, 17)
        for line in imaging.wrap(draw, step, max_w, step_size, max_lines=2):
            if ty > card_bottom - 30:
                break
            imaging.draw_text(draw, (tx, ty), line, step_size, ink if step is steps[0] else muted)
            ty += int(step_size * 1.3)
        ty += 6

    # Sponsors band / footer
    if branding.sponsors:
        draw.rectangle((0, band_top, WIDTH, HEIGHT), fill=white)
        imaging.draw_text(draw, (WIDTH // 2, band_top + 8), 'SPONSORED BY', 16, muted, bold=True, anchor='ma')
        slot_w = (WIDTH - 2 * pad) // len(branding.sponsors)
        for i, logo in enumerate(branding.sponsors):
            fitted = imaging.contain(logo, min(slot_w - 24, 170), band_h - 44)
            x = pad + i * slot_w + (slot_w - fitted.width) // 2
            imaging.paste(canvas, fitted, (x, band_top + 32 + (band_h - 44 - fitted.height) // 2))
    else:
        imaging.draw_text(draw, (WIDTH // 2, band_top + 16), f'Powered by {settings.PLATFORM_NAME}', 20, white,
                          anchor='ma')
    return imaging.png_bytes(canvas)


def flyer_candidates(event, category_id=None):
    qs = (Candidate.objects.filter(event=event).exclude(status__in=[Candidate.Status.WITHDRAWN,
                                                                     Candidate.Status.DISQUALIFIED])
          .select_related('category', 'event').order_by('category__name', 'display_order', 'name', 'id'))
    if category_id == 'none':
        qs = qs.filter(category__isnull=True)
    elif category_id:
        qs = qs.filter(category_id=category_id)
    return qs


PHOTO_BATCH = 12


def _load_photo(candidate):
    photo = imaging.open_upload(candidate.image)
    return imaging.contain(photo, 900, 900) if photo is not None else None


def flyers_zip(event, candidates, request=None):
    """ZIP with one folder per category. Photos are fetched from media
    storage a batch at a time, in parallel (remote storage is the slow part)."""
    from concurrent.futures import ThreadPoolExecutor

    branding = Branding(event)
    buffer = io.BytesIO()
    used = set()
    candidates = list(candidates)
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive, ThreadPoolExecutor(max_workers=6) as pool:
        for start in range(0, len(candidates), PHOTO_BATCH):
            batch = candidates[start:start + PHOTO_BATCH]
            photos = list(pool.map(_load_photo, batch))
            for candidate, photo in zip(batch, photos):
                folder = safe_filename(candidate.category.name if candidate.category else UNCATEGORIZED, 'Category')
                name = f'{folder}/{flyer_filename(candidate)}'
                if name in used:
                    name = f'{folder}/{candidate.pk}-{flyer_filename(candidate)}'
                used.add(name)
                archive.writestr(name, render_flyer(candidate, branding, request, photo=photo))
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Contestant export
# ---------------------------------------------------------------------------
def export_rows(event, include_votes=False, request=None):
    candidates = list(Candidate.objects.filter(event=event).select_related('category', 'event')
                      .order_by('category__name', 'display_order', 'name', 'id'))
    header = ['Category', 'Name', 'Nominee code', 'Status', 'Affiliation', 'Voting link']
    votes = {}
    if include_votes:
        header += ['Votes', 'Tie-breaker votes']
        success = VoteTransaction.objects.filter(candidate__event=event, status=VoteTransaction.Status.SUCCESS)
        for row in success.values('candidate_id').annotate(
                main=Sum('number_of_votes', filter=Q(vote_type=VoteTransaction.VoteType.MAIN)),
                tie=Sum('number_of_votes', filter=Q(vote_type=VoteTransaction.VoteType.TIE_BREAKER))):
            votes[row['candidate_id']] = (row['main'] or 0, row['tie'] or 0)
    rows = []
    for c in candidates:
        row = [c.category.name if c.category else UNCATEGORIZED, c.name, c.nominee_code or '', c.get_status_display(),
               c.affiliation, voting_link(c, request)]
        if include_votes:
            row += list(votes.get(c.pk, (0, 0)))
        rows.append(row)
    return header, rows


def _safe(value):
    from .views import sanitize_csv_value

    return sanitize_csv_value(value)


def export_csv(event, include_votes=False, request=None):
    header, rows = export_rows(event, include_votes, request)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)
    for row in rows:
        writer.writerow([_safe(v) for v in row])
    return buffer.getvalue().encode('utf-8-sig')


def export_xlsx(event, include_votes=False, request=None):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    header, rows = export_rows(event, include_votes, request)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Contestants'
    sheet.append(header)
    fill = PatternFill('solid', fgColor='%02X%02X%02X' % imaging.hex_rgb(event.primary_color))
    for cell in sheet[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = fill
    for row in rows:
        sheet.append([_safe(v) for v in row])
    for index, column in enumerate(header, start=1):
        longest = max([len(str(column))] + [len(str(r[index - 1])) for r in rows])
        sheet.column_dimensions[get_column_letter(index)].width = min(max(12, longest + 2), 70)
    sheet.freeze_panes = 'A2'
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
