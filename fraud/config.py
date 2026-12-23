"""Admin-editable fraud settings.

The risk engine reads its decision thresholds, the weight of every signal and
the velocity/volume limits from here. Values saved by a platform admin
(console > Fraud settings) live in the single ``FraudSettings`` row; anything
not saved falls back to the defaults below (thresholds and proxy flagging
come from the FRAUD_* environment settings), so a fresh install behaves
exactly as before.
"""
from dataclasses import dataclass, field

from django.conf import settings
from django.core.cache import cache

CACHE_KEY = 'fv:fraud:settings:v1'
CACHE_SECONDS = 60

# code: (default weight, label shown to admins). Weight 0 switches a signal off.
SIGNAL_WEIGHTS = {
    'blocklisted': (60, 'Blocklisted IP, email, phone, device or card'),
    'blocklisted_domain': (60, 'Blocklisted email domain'),
    'anonymizer': (25, 'IP in a Tor / VPN / proxy range'),
    'proxy_headers': (10, 'Request relayed through an open proxy'),
    'disposable_email': (35, 'Disposable email address'),
    'missing_user_agent': (15, 'No browser user agent'),
    'automation_user_agent': (30, 'Bot / script user agent'),
    'ip_velocity': (20, 'Many attempts from one IP'),
    'ip_velocity_high': (35, 'Very many attempts from one IP'),
    'device_velocity': (20, 'Many attempts from one device'),
    'email_velocity': (15, 'Many attempts by one email'),
    'failed_payments': (15, 'Several failed / abandoned payments'),
    'repeated_failed_payments': (25, 'Many failed / abandoned payments'),
    'device_shared_by_accounts': (25, 'One device used by many payer emails'),
    'ip_shared_by_accounts': (15, 'One IP used by many payer emails'),
    'chargeback_history': (50, 'Previous chargeback or reversal'),
    'card_shared_by_accounts': (30, 'One card used by many payer emails'),
    'card_vote_limit': (85, 'Card exceeds the per-voter vote limit'),
    'unexpected_country': (20, 'Card / IP country not allowed for the election'),
    'high_amount': (10, 'High payment amount'),
    'candidate_vote_burst': (15, 'Burst of payments for one candidate'),
}

# code: (default, label, minimum). "more than" / "at least" is the engine's
# comparison for that limit (unchanged from the original hard-coded rules).
LIMITS = {
    'ip_velocity': (10, 'Attempts from one IP in 10 minutes (more than)', 1),
    'ip_velocity_high': (30, 'Attempts from one IP in 10 minutes for "very many" (more than)', 1),
    'device_velocity': (10, 'Attempts from one device in 10 minutes (more than)', 1),
    'email_velocity': (15, 'Attempts by one email in 10 minutes (more than)', 1),
    'failed_payments': (3, 'Failed / abandoned payments in the last hour (at least)', 1),
    'repeated_failed_payments': (6, 'Failed / abandoned payments in the last hour for "many" (at least)', 1),
    'device_shared_by_accounts': (4, 'Distinct payer emails on one device in 24 hours (at least)', 1),
    'ip_shared_by_accounts': (8, 'Distinct payer emails from one IP in an hour (at least)', 1),
    'card_shared_by_accounts': (3, 'Distinct payer emails on one card in 24 hours (at least)', 1),
    'high_amount': (1000, 'Payment amount counted as high (at least, election currency)', 1),
    'candidate_vote_burst': (200, 'Payment attempts for one candidate in 5 minutes (more than)', 1),
    # Background anomaly scan (every few minutes, open paid elections).
    'anomaly_vote_burst': (100, 'Anomaly scan: votes for one candidate in 5 minutes, and 5x the usual rate (at least)', 1),
    'anomaly_devices': (30, 'Anomaly scan: distinct devices paying for one candidate in 5 minutes (at least)', 1),
    'anomaly_geo_payments': (20, 'Anomaly scan: payments in an hour before checking for >50% foreign cards (at least)', 1),
}


def default_thresholds():
    return {
        'monitor_threshold': int(settings.FRAUD_MONITOR_THRESHOLD),
        'challenge_threshold': int(settings.FRAUD_CHALLENGE_THRESHOLD),
        'hold_threshold': int(settings.FRAUD_HOLD_THRESHOLD),
        'flag_proxies': bool(settings.FRAUD_FLAG_PROXIES),
    }


@dataclass
class FraudConfig:
    monitor_threshold: int
    challenge_threshold: int
    hold_threshold: int
    flag_proxies: bool
    weights: dict = field(default_factory=dict)
    limits: dict = field(default_factory=dict)
    customized: bool = False

    def weight(self, code):
        if code in self.weights:
            return self.weights[code]
        return SIGNAL_WEIGHTS.get(code, (0, ''))[0]

    def limit(self, code):
        if code in self.limits:
            return self.limits[code]
        return LIMITS[code][0]


def _stored():
    """The saved row as a plain dict, or None. Cached briefly; cleared on save."""
    data = cache.get(CACHE_KEY)
    if data is None:
        from .models import FraudSettings

        row = FraudSettings.objects.filter(pk=FraudSettings.SINGLETON_ID).first()
        data = {'absent': True} if row is None else {
            'monitor_threshold': row.monitor_threshold, 'challenge_threshold': row.challenge_threshold,
            'hold_threshold': row.hold_threshold, 'flag_proxies': row.flag_proxies,
            'weights': dict(row.weights or {}), 'limits': dict(row.limits or {})}
        cache.set(CACHE_KEY, data, CACHE_SECONDS)
    return None if data.get('absent') else data


def current():
    stored = _stored()
    if stored is None:
        return FraudConfig(**default_thresholds())
    weights = {k: int(v) for k, v in stored['weights'].items() if k in SIGNAL_WEIGHTS}
    limits = {k: int(v) for k, v in stored['limits'].items() if k in LIMITS}
    return FraudConfig(stored['monitor_threshold'], stored['challenge_threshold'], stored['hold_threshold'],
                       stored['flag_proxies'], weights, limits, customized=True)


def invalidate():
    cache.delete(CACHE_KEY)


class FraudSettingsError(ValueError):
    pass


def _int(raw, label, minimum, maximum):
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise FraudSettingsError(f'{label}: enter a whole number.') from None
    if not minimum <= value <= maximum:
        raise FraudSettingsError(f'{label}: must be between {minimum} and {maximum}.')
    return value


def parse_form(post):
    """Validate the settings form. Returns the values to save or raises FraudSettingsError."""
    values = {
        'monitor_threshold': _int(post.get('monitor_threshold'), 'Monitor threshold', 1, 100),
        'challenge_threshold': _int(post.get('challenge_threshold'), 'Challenge threshold', 1, 100),
        'hold_threshold': _int(post.get('hold_threshold'), 'Hold threshold', 1, 100),
        'flag_proxies': post.get('flag_proxies') in ('on', 'true', '1', 'True'),
    }
    if not values['monitor_threshold'] < values['challenge_threshold'] < values['hold_threshold']:
        raise FraudSettingsError('Thresholds must increase: Monitor < Challenge < Hold.')
    values['weights'] = {code: _int(post.get(f'w_{code}', default), f'Weight of "{label}"', 0, 100)
                         for code, (default, label) in SIGNAL_WEIGHTS.items()}
    limits = {code: _int(post.get(f'l_{code}', default), label, minimum, 10 ** 9)
              for code, (default, label, minimum) in LIMITS.items()}
    if limits['ip_velocity_high'] <= limits['ip_velocity']:
        raise FraudSettingsError('The "very many attempts from one IP" limit must be above the IP velocity limit.')
    if limits['repeated_failed_payments'] <= limits['failed_payments']:
        raise FraudSettingsError('The "many failed payments" limit must be above the "failed payments" limit.')
    values['limits'] = limits
    return values
