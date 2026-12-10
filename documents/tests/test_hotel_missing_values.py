from documents.receipt_parser_patch_safe import _hotel_details


def test_missing_meal_is_not_reported_as_without_meals():
    details = _hotel_details('', {'issuer': 'Example Hotel', 'segments': []})
    assert details['rooms'][0]['meal'] == ''
    assert details['bookingStatus'] == ''
    assert all(not value for value in details['hotelTerms'].values())


def test_city_is_read_from_labelled_address_without_a_short_city_whitelist():
    details = _hotel_details(
        'Адрес Address 190005, Россия , Санкт - Петербург , Батайский переулок, 3А Телефон Phone +74951234567 Электронный',
        {'issuer': 'Example Hotel', 'segments': []},
    )
    assert details['hotel']['city'] == 'Санкт-Петербург'
    assert details['hotel']['country'] == 'Россия'


def test_hotel_status_requires_a_label_or_an_existing_verified_value():
    fields = {'issuer': 'Example Hotel', 'segments': []}
    assert _hotel_details('Booking status: Confirmed', fields)['bookingStatus'] == 'Confirmed'
    assert _hotel_details('Статус бронирования: Отменено', fields)['bookingStatus'] == 'Отменено'
    assert _hotel_details('Conditions: all requests must be confirmed', fields)['bookingStatus'] == ''
    assert _hotel_details('', {**fields, 'booking_status': 'CONFIRMED'})['bookingStatus'] == 'CONFIRMED'
