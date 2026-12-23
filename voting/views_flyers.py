"""Contestant flyers, branding (logo, sponsors, USSD code) and the contestant export."""
from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Count
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render

from core import audit
from core.ratelimit import ratelimit
from core.rbac import event_permission_required, has_perm

from . import flyers
from .models import Candidate, Category, EventSponsor, validate_file_size

MAX_ZIP_CONTESTANTS = 400


def _clean_image(upload):
    """Validate an uploaded logo: a real image within the size limit."""
    image = forms.ImageField().clean(upload)
    validate_file_size(image)
    return image


@event_permission_required('election.view')
def event_flyers(request, event):
    can_brand = has_perm(request.user, 'election.edit', event)
    if request.method == 'POST':
        if not can_brand:
            audit.record('ACCESS_DENIED', request=request, event=event, result='DENIED',
                         summary=f'Missing election.edit on election {event.pk}', metadata={'permission': 'election.edit'})
            return HttpResponse(status=403)
        _update_branding(request, event)
        return redirect('event_flyers', event_id=event.pk)
    categories = list(Category.objects.filter(event=event).annotate(n=Count('candidates')).order_by('name'))
    contestants = list(flyers.flyer_candidates(event))
    uncategorized = sum(1 for c in contestants if c.category_id is None)
    return render(request, 'voting/flyers.html', {
        'event': event, 'categories': categories, 'contestants': contestants, 'uncategorized': uncategorized,
        'can_brand': can_brand, 'sponsors': event.sponsors.all(), 'max_sponsors': flyers.MAX_SPONSORS,
        'can_see_votes': event.is_paid and has_perm(request.user, 'vote.view', event),
        'platform_ussd': getattr(settings, 'USSD_DIAL_CODE', ''),
    })


def _update_branding(request, event):
    action = request.POST.get('action')
    try:
        if action == 'branding':
            changes = {}
            if request.FILES.get('logo'):
                event.logo = _clean_image(request.FILES['logo'])
                changes['logo'] = 'uploaded'
            elif request.POST.get('remove_logo') and event.logo:
                event.logo = None
                changes['logo'] = 'removed'
            ussd = ' '.join((request.POST.get('ussd_code') or '').split())[:40]
            if ussd and not all(ch.isdigit() or ch in '*#' for ch in ussd):
                raise ValidationError('A USSD code may only contain digits, * and #, e.g. *920*123#.')
            if ussd != event.ussd_code:
                changes['ussd_code'] = [event.ussd_code, ussd]
                event.ussd_code = ussd
            event.save(update_fields=['logo', 'ussd_code', 'updated_at'])
            audit.record('EVENT_BRANDING_UPDATED', request=request, event=event, target=event,
                         summary='Flyer branding updated', changes=changes)
            messages.success(request, 'Branding saved.')
        elif action == 'add_sponsor':
            if event.sponsors.count() >= flyers.MAX_SPONSORS:
                raise ValidationError(f'A flyer shows at most {flyers.MAX_SPONSORS} sponsor logos.')
            name = ' '.join((request.POST.get('name') or '').split())[:120]
            if not name:
                raise ValidationError('Enter the sponsor name.')
            if not request.FILES.get('logo'):
                raise ValidationError('Choose the sponsor logo.')
            sponsor = EventSponsor.objects.create(event=event, name=name, logo=_clean_image(request.FILES['logo']),
                                                  display_order=event.sponsors.count())
            audit.record('EVENT_SPONSOR_ADDED', request=request, event=event, target=sponsor,
                         summary=f'Sponsor "{name}" added')
            messages.success(request, f'Sponsor "{name}" added.')
        elif action == 'remove_sponsor':
            sponsor = get_object_or_404(EventSponsor, pk=request.POST.get('sponsor_id') or 0, event=event)
            audit.record('EVENT_SPONSOR_REMOVED', request=request, event=event, target=sponsor,
                         summary=f'Sponsor "{sponsor.name}" removed')
            sponsor.delete()
            messages.success(request, 'Sponsor removed.')
        else:
            messages.error(request, 'Unknown action.')
    except ValidationError as exc:
        messages.error(request, ' '.join(exc.messages))


def _png(data, filename, inline=False):
    response = HttpResponse(data, content_type='image/png')
    response['Content-Disposition'] = f'{"inline" if inline else "attachment"}; filename="{filename}"'
    response['Cache-Control'] = 'private, no-store'
    return response


@event_permission_required('election.view')
@ratelimit('flyer-png', 60, 60, key='user', methods=('GET',))
def candidate_flyer(request, event, candidate_id):
    candidate = get_object_or_404(Candidate.objects.select_related('category', 'event'), pk=candidate_id, event=event)
    return _png(flyers.render_flyer(candidate, request=request), flyers.flyer_filename(candidate),
                inline=request.GET.get('inline') == '1')


@event_permission_required('election.view')
@ratelimit('flyer-zip', 6, 60, key='user', methods=('GET',))
def flyers_zip(request, event):
    category = (request.GET.get('category') or '').strip()
    category_id = 'none' if category == 'none' else (int(category) if category.isdigit() else None)
    if category_id not in (None, 'none'):
        get_object_or_404(Category, pk=category_id, event=event)
    contestants = list(flyers.flyer_candidates(event, category_id))
    if not contestants:
        messages.error(request, 'There are no contestants to make flyers for.')
        return redirect('event_flyers', event_id=event.pk)
    if len(contestants) > MAX_ZIP_CONTESTANTS:
        messages.error(request, f'Too many contestants for one download ({len(contestants)}). Download one category at a time.')
        return redirect('event_flyers', event_id=event.pk)
    data = flyers.flyers_zip(event, contestants, request)
    audit.record('FLYERS_EXPORTED', request=request, event=event,
                 summary=f'{len(contestants)} contestant flyer(s) downloaded', metadata={'category': category or 'all'})
    name = flyers.safe_filename(event.title, 'event')
    if category_id == 'none':
        name += '-' + flyers.UNCATEGORIZED
    elif category_id:
        name += '-' + flyers.safe_filename(contestants[0].category.name, 'category')
    response = HttpResponse(data, content_type='application/zip')
    response['Content-Disposition'] = f'attachment; filename="{name}-flyers.zip"'
    return response


@event_permission_required('election.view')
def export_contestants(request, event):
    fmt = request.GET.get('format', 'csv')
    include_votes = event.is_paid and has_perm(request.user, 'vote.view', event)
    name = f"{flyers.safe_filename(event.title, 'event')}-contestants"
    if fmt == 'xlsx':
        response = HttpResponse(flyers.export_xlsx(event, include_votes, request),
                                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename="{name}.xlsx"'
    else:
        fmt = 'csv'
        response = HttpResponse(flyers.export_csv(event, include_votes, request), content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="{name}.csv"'
    audit.record('CONTESTANTS_EXPORTED', request=request, event=event, summary=f'Contestant list exported ({fmt})',
                 metadata={'format': fmt, 'votes_included': include_votes})
    return response
