"""Tenant (organization) resolution helpers."""
from django.db import transaction

from . import audit
from .models import Organization, Role, RoleAssignment
from .rbac import clear_cache, is_platform_admin, organizations_for_user

SESSION_KEY = 'fv_org'


PERSONAL_ORG_ROLE = 'ORGANIZER'


def ensure_personal_organization(user, actor=None):
    """Approved organizers work in their own personal organization with the
    Organizer role: they build elections there but cannot approve, open,
    pause, resume or close them (those privileges are requested from a
    platform admin)."""
    existing = RoleAssignment.objects.filter(
        user=user, organization__isnull=False, event__isnull=True,
        role__code__in=[PERSONAL_ORG_ROLE, 'ORG_ADMIN']).select_related('organization') \
        .order_by('-organization__is_personal').first()
    if existing:
        return existing.organization
    with transaction.atomic():
        org = Organization.objects.create(name=f"{user.get_full_name() or user.username}'s organization",
                                          is_personal=True, contact_email=user.email or '')
        # Platform staff hold every permission regardless; everyone else
        # gets the restricted organizer role.
        role_code = 'ORG_ADMIN' if is_platform_admin(user) else PERSONAL_ORG_ROLE
        role = Role.objects.get(code=role_code)
        RoleAssignment.objects.create(user=user, role=role, organization=org, granted_by=actor)
        audit.record('ORGANIZATION_CREATED', actor=actor, organization=org, target=org,
                     summary=f'Personal organization created for {user.username}')
    clear_cache(user)
    return org


def current_organization(request, perm='election.create'):
    user = request.user
    if not user.is_authenticated:
        return None
    candidates = organizations_for_user(user, perm)
    selected = request.session.get(SESSION_KEY)
    if selected:
        org = candidates.filter(pk=selected).first()
        if org:
            return org
    org = candidates.order_by('-is_personal', 'name').first()
    if org is None and is_platform_admin(user):
        org = ensure_personal_organization(user, actor=user)
    return org


def switch_organization(request, organization_id):
    org = organizations_for_user(request.user).filter(pk=organization_id).first()
    if org is not None:
        request.session[SESSION_KEY] = org.pk
    return org


def grant_role(organization, user, role_code, actor, event=None, request=None):
    role = Role.objects.get(code=role_code)
    assignment, created = RoleAssignment.objects.get_or_create(user=user, role=role, organization=organization,
                                                               event=event, defaults={'granted_by': actor})
    if created:
        audit.record('ROLE_GRANTED', request=request, actor=actor, organization=organization, event=event,
                     target=user, summary=f'{role.name} granted to {user.username}',
                     metadata={'role': role_code, 'scope': f'election:{event.pk}' if event else 'organization'})
    clear_cache(user)
    return assignment


def revoke_role(assignment, actor, request=None):
    user, role, organization, event = assignment.user, assignment.role, assignment.organization, assignment.event
    if role.code == 'ORG_ADMIN' and organization is not None and not organization.is_personal and \
            RoleAssignment.objects.filter(organization=organization, role__code='ORG_ADMIN',
                                          event__isnull=True).count() <= 1:
        raise ValueError('An organization must keep at least one Organization Admin.')
    assignment.delete()
    audit.record('ROLE_REVOKED', request=request, actor=actor, organization=organization, event=event, target=user,
                 summary=f'{role.name} revoked from {user.username}', metadata={'role': role.code})
    clear_cache(user)


# ---------------------------------------------------------------------------
# Assigning existing organizers to one event / election (platform admins)
# ---------------------------------------------------------------------------
# Organization-wide and platform roles make no sense on a single election.
EVENT_ASSIGNMENT_EXCLUDED_ROLES = frozenset({'SUPER_ADMIN', 'VOTER', 'ORG_ADMIN'})


class AssignmentError(ValueError):
    pass


def assignable_event_roles():
    return Role.objects.exclude(code__in=EVENT_ASSIGNMENT_EXCLUDED_ROLES).order_by('name')


def approved_organizers():
    from django.contrib.auth import get_user_model

    return get_user_model().objects.filter(is_active=True, profile__is_approved_organizer=True).order_by('username')


def event_assignments(event):
    """Role assignments scoped to exactly this election."""
    return RoleAssignment.objects.filter(event=event).select_related('user', 'role', 'granted_by').order_by(
        'user__username', 'role__name')


def assign_to_event(event, user, role_code, actor, request=None):
    """A platform admin gives an approved organizer ``role_code`` on one election,
    e.g. to stand in for the main organizer. Returns the RoleAssignment."""
    from django.core.exceptions import PermissionDenied

    if not is_platform_admin(actor):
        raise PermissionDenied('Only platform admins can assign organizers to elections.')
    role = Role.objects.filter(code=role_code).exclude(code__in=EVENT_ASSIGNMENT_EXCLUDED_ROLES).first()
    if role is None:
        raise AssignmentError('Choose a valid role.')
    if user is None or not approved_organizers().filter(pk=user.pk).exists():
        raise AssignmentError('Only active, approved organizers can be assigned.')
    if RoleAssignment.objects.filter(user=user, role=role, event=event).exists():
        raise AssignmentError(f'{user.username} already has the {role.name} role on this election.')
    with transaction.atomic():
        assignment = grant_role(event.organization, user, role.code, actor, event=event, request=request)
        audit.record('EVENT_ASSIGNMENT_GRANTED', request=request, actor=actor, event=event, target=user,
                     summary=f'{user.username} assigned to "{event.title}" as {role.name}',
                     metadata={'role': role.code, 'assignment': assignment.pk})
        context = {'username': user.username, 'role': role.name, 'title': event.title, 'event_id': event.pk,
                   'assigned_by': actor.get_username(), 'assigned': True}
        transaction.on_commit(lambda: _notify_assignment(user, 'event_assigned', context, event))
    return assignment


def unassign_from_event(assignment, actor, request=None):
    from django.core.exceptions import PermissionDenied

    if not is_platform_admin(actor):
        raise PermissionDenied('Only platform admins can remove organizers from elections.')
    if assignment.event_id is None:
        raise AssignmentError('That is not an election assignment.')
    user, role, event = assignment.user, assignment.role, assignment.event
    with transaction.atomic():
        revoke_role(assignment, actor, request=request)
        audit.record('EVENT_ASSIGNMENT_REVOKED', request=request, actor=actor, event=event, target=user,
                     summary=f'{user.username} removed from "{event.title}" ({role.name})', metadata={'role': role.code})
        context = {'username': user.username, 'role': role.name, 'title': event.title, 'event_id': event.pk,
                   'assigned_by': actor.get_username(), 'assigned': False}
        transaction.on_commit(lambda: _notify_assignment(user, 'event_unassigned', context, event))


def _notify_assignment(user, template, context, event):
    from notifications.service import notify_user

    notify_user(user, template, context, event=event)
