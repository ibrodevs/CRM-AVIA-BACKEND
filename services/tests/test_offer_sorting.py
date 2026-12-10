from datetime import timedelta
from math import inf

import pytest
from django.utils import timezone

from services.models import SearchSession, ServiceOffer
from services.offer_sorting import offer_duration_minutes


def segment(start, end, journey_index=0):
    return {"departure": start, "arrival": end, "journey_index": journey_index}


def test_duration_includes_connections_but_not_return_stay():
    assert offer_duration_minutes({"segments": [
        segment("2026-12-10T08:00:00Z", "2026-12-10T10:00:00Z"),
        segment("2026-12-10T12:00:00Z", "2026-12-10T14:00:00Z"),
        segment("2026-12-17T10:00:00Z", "2026-12-17T12:00:00Z", 1),
    ]}) == 480
    assert offer_duration_minutes(segment("2026-12-10T23:30:00+03:00", "2026-12-11T02:45:00+03:00")) == 195
    for invalid in [None, {}, {"departure": "broken"}, {"segments": [None]}, {"segments": "invalid"}]:
        assert offer_duration_minutes(invalid) == inf


@pytest.mark.django_db
@pytest.mark.parametrize('kind', ['avia', 'rail'])
def test_fast_sort_uses_journey_time_before_pagination(admin_client, admin_user, tenant, kind):
    session = SearchSession.objects.create(tenant=tenant, user=admin_user, kind=kind, criteria={}, status='completed')
    expires = timezone.now() + timedelta(hours=1)
    for key, hours, price in [('slow', 10, 10), ('unknown', None, 1), ('fast', 2, 100)]:
        itinerary = segment('2026-12-10T00:00:00Z', f'2026-12-10T{hours:02}:00:00Z') if hours else {}
        if kind == 'avia':
            itinerary = {'segments': [itinerary]}
        ServiceOffer.objects.create(tenant=tenant, session=session, kind=kind, external_key=key,
                                   itinerary=itinerary, price_amount=price, price_currency='RUB', expires_at=expires)
    path = f'/api/v1/service-searches/{session.pk}/offers/'
    response = admin_client.get(path, {'sort': 'fast', 'page_size': 1})
    assert response.status_code == 200, response.content
    assert response.json()['results'][0]['external_key'] == 'fast'
    assert admin_client.get(path, {'sort': 'cheap'}).json()['results'][0]['external_key'] == 'unknown'
    assert admin_client.get(path, {'sort': 'fast', 'max_price': '50'}).json()['results'][0]['external_key'] == 'slow'
    for bad in [{'max_price': 'not-a-price'}, {'max_price': '-1'}, {'supplier': 'bad-id'}, {'sort': 'bad'}]:
        assert admin_client.get(path, bad).status_code == 400
