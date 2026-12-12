"""Public bounded errors for temporary checkout-map lifetime and storage guards."""


class CheckoutMapError(ValueError):
    """Carry a stable code/status without reflecting private index contents."""

    def __init__(self, message, status=400, code='checkout_map_invalid'):
        super().__init__(message)
        self.status, self.code = status, code


class CheckoutMapBuilding(CheckoutMapError):
    """Unpinned search needs the current job. Prior snapshots require an explicit pin."""

    def __init__(self, session_id, project_id, build_status, job_id):
        """Carry only the bounded facts needed to continue the same session."""
        message = 'Карта строится. Проверьте состояние или найдите объявление по файлу.'
        super().__init__(message, 409, 'CHECKOUT_MAP_BUILDING')
        self.details = {
            'state': 'building', 'checkoutSessionId': session_id, 'projectId': project_id,
            'temporary': True, 'buildStatus': build_status, 'jobId': job_id, 'retryAfterMs': 1000,
        }


class CheckoutCapacity(CheckoutMapError):
    """Describe a full catalog without disclosing any other task's location or identity."""

    def __init__(self, capacity, eligible, retry_seconds, attempted):
        """Keep older HTTP readers actionable even when they only surface the error string."""
        if eligible and not attempted:
            hint = (f'{eligible} idle. Retry once with ensure_checkout_map_with_reclaim using the same '
                    'checkout and ownerKey. This may delete one idle temporary map.')
        else:
            hint = (f'No slot admitted. Retry ensure_checkout_map with the same ownerKey in '
                    f'{retry_seconds}s. Only finish your own unused map.')
        super().__init__(f'Temporary checkout map limit reached ({capacity}). {hint} '
                         'Use list_checkout_maps to inspect inactivity and expiry.',
                         429, 'checkout_map_capacity')
        self.details = {'state': 'capacity', 'capacity': capacity, 'eligibleCount': eligible,
                        'retryAfterMs': retry_seconds * 1000}
