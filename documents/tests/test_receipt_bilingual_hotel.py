import importlib
from io import StringIO

import pytest
from django.core.management import call_command

from documents import services, views
from documents.receipt_client_pdf_finalizer import _bilingual_hotel_details, _same_hotel_term
from documents.receipt_parser_patch_safe import _hotel_details

SOURCE = """
Ваучер отеля Hotel voucher
Print and present this voucher upon arrival
Тестовый отель (Example Olympia
Garden Hotel) 4* Example Olympia Garden Hotel 4*
08.12.2026 14:00 09.12.2026 12:00
ФИ гостя Guest name MR ИВАН ПЕТРОВ
Тип номера Room type Стандарт Double
Тип питания Meal type Завтрак Шведский стол
Номер бронирования Booking reference number 1234567
Если Вы прибываете в отель после 21:00 часа по местному времени,
предупредите отель. В случае незаезда гостя отель вправе отменить
бронирование, а также применить штрафные санкции за «no-show».
По правилам отеля при регистрации Вас могут попросить предоставить
кредитную карту или наличный депозит как гарантию оплаты дополнительных услуг.
Неиспользованный депозит возвращается при выезде из отеля.
Заселение граждан России осуществляется при предъявлении паспорта.
Граждане иностранных государств предъявляют действительный документ
в соответствии с международными договорами Российской Федерации).
При отмене или изменении заказа применяются штрафные санкции
в соответствии с условиями тарифа и договора.
Контакты для экстренной связи (Москва) Emergency contacts (Moscow)
"""


@pytest.mark.django_db
def test_receipt_entrypoints_keep_the_complete_canonical_parser():
    parser = services.extract_receipt_fields
    # Force URL initialization even when another test imported it earlier.
    importlib.reload(importlib.import_module("documents.urls"))
    assert services.extract_receipt_fields is parser
    assert views.extract_receipt_fields is parser
    call_command("reprocess_receipts", "--dry-run", stdout=StringIO())
    assert services.extract_receipt_fields is parser


def test_bilingual_hotel_keeps_real_guests_and_all_source_conditions():
    fields = {
        "passenger_name": "ИВАН ПЕТРОВ",
        "passengers": [{"name": "ИВАН ПЕТРОВ", "document": "123"}, {"name": "Тип номера"}],
        "hotel": {"name": "Склеенное название", "phone": "+7 000 123-45-67"},
        "segments": [{"to": "Повтор английского названия", "date": "08.12.2026"}],
        "hotelTerms": {},
    }
    _bilingual_hotel_details(fields, SOURCE)

    assert fields["passengers"] == [{"name": "ИВАН ПЕТРОВ", "document": "123"}]
    assert fields["hotel"]["name"] == "Тестовый отель (Example Olympia Garden Hotel) 4*"
    assert fields["issuer"] == fields["segments"][0]["to"] == fields["hotel"]["name"]
    assert fields["segments"][0]["date"] == "08.12.2026"
    assert fields["hotel"]["phone"] == "+7 000 123-45-67"
    terms = fields["hotelTerms"]
    assert "Неиспользованный депозит возвращается" in terms["deposit"]
    assert "после 21:00" in terms["important"]
    assert "предъявлении паспорта" in terms["important"]
    assert "Граждане иностранных государств" in terms["important"]
    assert "В случае незаезда" not in terms["important"]
    assert "no-show" in terms["noShow"]
    assert "отмене или изменении" in terms["cancellation"]


def test_bilingual_labels_never_add_a_guest_or_remove_a_real_second_guest():
    fields = {"passengers": [{"name": "ИВАН ПЕТРОВ"}, {"name": "АННА ПЕТРОВА"}, {"name": "Room type"}]}
    _bilingual_hotel_details(fields, SOURCE)
    assert [row["name"] for row in fields["passengers"]] == ["ИВАН ПЕТРОВ", "АННА ПЕТРОВА"]


def test_other_hotel_formats_and_existing_manual_values_are_not_replaced():
    fields = {"passengers": [{"name": "ИВАН ПЕТРОВ"}], "hotelTerms": {"important": "Другая форма"}}
    _bilingual_hotel_details(fields, "Другой документ")
    assert fields["hotelTerms"]["important"] == "Другая форма"


def test_hotel_contact_accepts_multiple_phone_numbers_without_emergency_contacts():
    fields = {"issuer": "Тестовый отель", "passenger_name": "ИВАН ПЕТРОВ", "segments": []}
    result = _hotel_details("""
        Телефон Phone 8 (812) 123-45-67,7-812-1234568,+7(812) 123-45-69
        Электронный адрес Email hotel@example.invalid
        Контакты для экстренной связи +7 999 000-00-00
    """, fields)
    assert result["hotel"]["phone"] == "8 (812) 123-45-67,7-812-1234568,+7(812) 123-45-69"
    assert "999" not in result["hotel"]["phone"]


def test_repeated_cancellation_text_is_not_a_second_amendment_condition():
    fields = {"hotelTerms": {"amendment": "При отмене или изменении заказа применяются штрафные санкции в соответствии с условиями тарифа и договора ."}}
    _bilingual_hotel_details(fields, SOURCE)
    assert fields["hotelTerms"]["amendment"] == ""
    assert _same_hotel_term("Возврат депозита , при выезде .", "Возврат депозита, при выезде.")
    assert not _same_hotel_term("Штраф 1000 рублей.", "Штраф 2000 рублей.")
